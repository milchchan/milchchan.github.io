import base64
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import weather
from shared import weatherkit


def generate_key(curve):
    return subprocess.check_output([
        '/usr/bin/openssl', 'genpkey', '-algorithm', 'EC',
        '-pkeyopt', f'ec_paramgen_curve:{curve}', '-pkeyopt', 'ec_param_enc:named_curve',
    ], env={}).decode('ascii')


def compressed_keys(key):
    sec1 = subprocess.check_output(
        ['/usr/bin/openssl', 'ec', '-conv_form', 'compressed'],
        input=key.encode('ascii'), stderr=subprocess.PIPE, env={},
    )
    pkcs8 = subprocess.check_output(
        ['/usr/bin/openssl', 'pkcs8', '-topk8', '-nocrypt'], input=sec1, env={},
    )
    return {'SEC1': sec1.decode('ascii'), 'PKCS8': pkcs8.decode('ascii')}


def decode(segment):
    return base64.urlsafe_b64decode(segment + '=' * (-len(segment) % 4))


def der_integer(raw):
    value = raw.lstrip(b'\0')
    if value[0] & 0x80:
        value = b'\0' + value
    return bytes([2, len(value)]) + value


class TestWeatherKit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = generate_key('prime256v1')

    def setUp(self):
        cache = mock.patch.object(weatherkit, '_validated_key', None)
        cache.start()
        self.addCleanup(cache.stop)
        self.request = SimpleNamespace(route_params={'latitude': '35.68', 'longitude': '139.77'})
        environment = mock.patch.dict(os.environ, {
            'WEATHERKIT_TEAM_ID': 'TEAM123456',
            'WEATHERKIT_KEY_ID': 'KEY1234567',
            'WEATHERKIT_SERVICES_ID': 'com.example.weather',
            'WEATHERKIT_PRIVATE_KEY': self.key,
            'AZURE_COSMOS_DB_CONNECTION_STRING': 'test',
        })
        environment.start()
        self.addCleanup(environment.stop)

    def test_signed_request(self):
        os.environ['WEATHERKIT_PRIVATE_KEY'] = self.key.replace('\n', '\\n')
        data = b'{"currentWeather":{"temperature":20}}'
        with mock.patch.object(weather, 'urlopen') as urlopen, \
                mock.patch.object(weather, 'CosmosClient') as cosmos, \
                mock.patch.object(weather.time, 'time', return_value=1700000000.5):
            urlopen.return_value.__enter__.return_value.read.return_value = data
            response = weather.main(self.request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_body(), data)
        cosmos.from_connection_string.assert_called_once_with('test')
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, 'https://weatherkit.apple.com/api/v1/weather/en/35.68/139.77?dataSets=currentWeather')
        authorization = request.get_header('Authorization')
        self.assertRegex(authorization, r'^Bearer [\w-]+\.[\w-]+\.[\w-]+$')
        token = authorization.removeprefix('Bearer ')
        header, payload, _ = token.split('.')
        self.assertEqual(json.loads(decode(header)), {
            'alg': 'ES256', 'kid': 'KEY1234567', 'id': 'TEAM123456.com.example.weather',
        })
        self.assertEqual(json.loads(decode(payload)), {
            'iss': 'TEAM123456', 'sub': 'com.example.weather', 'iat': 1700000000, 'exp': 1700001800,
        })

        self.assert_valid_signature(token)

    def test_compressed_keys(self):
        for kind, key in compressed_keys(self.key).items():
            with self.subTest(kind=kind):
                os.environ['WEATHERKIT_PRIVATE_KEY'] = key.replace('\n', '\\n')
                token = weatherkit.create_weatherkit_token(1700000000)
                self.assert_valid_signature(token)

    def test_same_key_reuses_validation_but_signs_each_token(self):
        with mock.patch.object(subprocess, 'run', wraps=subprocess.run) as run:
            first = weatherkit.create_weatherkit_token(1700000000)
            os.environ['WEATHERKIT_PRIVATE_KEY'] = self.key.replace('\n', '\\n')
            with mock.patch.object(weatherkit, '_validation_lock') as lock:
                second = weatherkit.create_weatherkit_token(1700000001)
                lock.acquire.assert_not_called()

        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['pkey', 'dgst', 'dgst'])
        self.assertEqual(weatherkit._validated_key, (hashlib.sha256(self.key.encode('ascii')).digest(), False))
        self.assertEqual(json.loads(decode(second.split('.')[1]))['iat'], 1700000001)
        self.assert_valid_signature(first)
        self.assert_valid_signature(second)

    def test_key_change_replaces_the_single_cache_entry_even_with_same_key_id(self):
        compressed = compressed_keys(self.key)['PKCS8']
        tokens = []
        with mock.patch.object(weatherkit, '_read_p256_compression', wraps=weatherkit._read_p256_compression) as read:
            for key in (self.key, compressed, compressed, self.key):
                os.environ['WEATHERKIT_PRIVATE_KEY'] = key
                tokens.append(weatherkit.create_weatherkit_token(1700000000))
        self.assertEqual(read.call_count, 3)
        for token in tokens:
            self.assert_valid_signature(token)

    def test_concurrent_first_requests_validate_once(self):
        start = threading.Barrier(4, timeout=10)

        def sign(now):
            start.wait()
            return weatherkit.create_weatherkit_token(now)

        with mock.patch.object(weatherkit, '_read_p256_compression', wraps=weatherkit._read_p256_compression) as read:
            with ThreadPoolExecutor(max_workers=4) as pool:
                tokens = list(pool.map(sign, range(1700000000, 1700000004)))
        self.assertEqual(read.call_count, 1)
        for token in tokens:
            self.assert_valid_signature(token)

    def test_lock_timeout_skips_validation_and_release(self):
        with mock.patch.object(weatherkit, '_validation_lock') as lock, mock.patch.object(subprocess, 'run') as run:
            lock.acquire.return_value = False
            with self.assertLogs(level='ERROR'):
                self.assertIsNone(weatherkit.create_weatherkit_token(1700000000))
        lock.acquire.assert_called_once_with(timeout=5)
        lock.release.assert_not_called()
        run.assert_not_called()
        self.assertIsNone(weatherkit._validated_key)

    def test_validation_only_uses_time_left_after_lock_wait(self):
        with mock.patch.object(weatherkit, 'monotonic', return_value=100) as clock, \
                mock.patch.object(weatherkit, '_validation_lock') as lock, \
                mock.patch.object(subprocess, 'run', wraps=subprocess.run) as run:
            def acquire(*, timeout):
                clock.return_value += 3
                return True

            lock.acquire.side_effect = acquire
            token = weatherkit.create_weatherkit_token(1700000000)

        lock.release.assert_called_once_with()
        self.assertEqual([(call.args[0][1], call.kwargs['timeout']) for call in run.call_args_list],
                         [('pkey', 2), ('dgst', 5)])
        self.assert_valid_signature(token)

    def test_no_validation_when_deadline_expires_during_lock_wait(self):
        with mock.patch.object(weatherkit, 'monotonic', return_value=100) as clock, \
                mock.patch.object(weatherkit, '_validation_lock') as lock, \
                mock.patch.object(subprocess, 'run') as run:
            def acquire(*, timeout):
                clock.return_value += timeout
                return True

            lock.acquire.side_effect = acquire
            with self.assertLogs(level='ERROR'):
                self.assertIsNone(weatherkit.create_weatherkit_token(1700000000))

        lock.release.assert_called_once_with()
        run.assert_not_called()
        self.assertIsNone(weatherkit._validated_key)

    def test_late_validation_does_not_replace_cached_key(self):
        weatherkit.create_weatherkit_token(1700000000)
        previous = weatherkit._validated_key
        self.key = generate_key('prime256v1')
        os.environ['WEATHERKIT_PRIVATE_KEY'] = self.key
        with mock.patch.object(weatherkit, 'monotonic', return_value=100) as clock:
            def late_result(key, *, timeout):
                clock.return_value += timeout + 1
                return False

            with mock.patch.object(weatherkit, '_read_p256_compression', side_effect=late_result):
                with self.assertLogs(level='ERROR'):
                    self.assertIsNone(weatherkit.create_weatherkit_token(1700000000))

        self.assertIs(weatherkit._validated_key, previous)
        self.assertFalse(weatherkit._validation_lock.locked())
        self.assert_valid_signature(weatherkit.create_weatherkit_token(1700000001))

    def test_validation_timeout_releases_lock_and_allows_retry(self):
        with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('openssl', 5)):
            with self.assertLogs(level='ERROR'):
                self.assertIsNone(weatherkit.create_weatherkit_token(1700000000))
        self.assertFalse(weatherkit._validation_lock.locked())
        self.assertIsNone(weatherkit._validated_key)
        self.assert_valid_signature(weatherkit.create_weatherkit_token(1700000001))

    def assert_valid_signature(self, token):
        header, payload, signature = token.split('.')
        raw = decode(signature)
        self.assertEqual(len(raw), 64)
        integers = der_integer(raw[:32]) + der_integer(raw[32:])
        public_key = subprocess.check_output(
            ['/usr/bin/openssl', 'pkey', '-pubout'], input=self.key.encode('ascii'), env={},
        )
        with tempfile.TemporaryDirectory() as directory:
            public_path = Path(directory) / 'public.pem'
            signature_path = Path(directory) / 'signature.der'
            public_path.write_bytes(public_key)
            signature_path.write_bytes(bytes([0x30, len(integers)]) + integers)
            subprocess.run(
                ['/usr/bin/openssl', 'dgst', '-sha256', '-verify', public_path, '-signature', signature_path],
                input=f'{header}.{payload}'.encode('ascii'), check=True, capture_output=True, env={},
            )

    def test_signature_padding(self):
        der = b'\x30\x26\x02\x21\x00' + b'\xff' * 32 + b'\x02\x01\x01'
        self.assertEqual(weatherkit._raw_signature(der), b'\xff' * 32 + b'\x00' * 31 + b'\x01')
        self.assertIsNone(weatherkit._raw_signature(der[:-1]))

    def test_invalid_key_is_not_disclosed(self):
        os.environ['WEATHERKIT_PRIVATE_KEY'] = 'invalid-private-key'
        with mock.patch.object(weather, 'urlopen') as urlopen, self.assertLogs(level='ERROR') as logs:
            response = weather.main(self.request)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_body(), b'')
        self.assertNotIn('invalid-private-key', str(logs.output))
        urlopen.assert_not_called()

    def test_missing_settings_stop_before_signing_or_sending(self):
        for name in ('WEATHERKIT_TEAM_ID', 'WEATHERKIT_SERVICES_ID', 'WEATHERKIT_KEY_ID', 'WEATHERKIT_PRIVATE_KEY'):
            with self.subTest(name=name), mock.patch.dict(os.environ), mock.patch.object(subprocess, 'run') as run, \
                    mock.patch.object(weather, 'urlopen') as urlopen, mock.patch.object(weather, 'CosmosClient') as cosmos:
                del os.environ[name]
                with self.assertNoLogs(level='DEBUG'):
                    response = weather.main(self.request)
                self.assertEqual(response.status_code, 500)
                self.assertEqual(response.get_body(), b'')
                run.assert_not_called()
                urlopen.assert_not_called()
                cosmos.from_connection_string.assert_not_called()

    def test_failed_openssl_commands_stop_at_the_failed_stage(self):
        os.environ['WEATHERKIT_PRIVATE_KEY'] = compressed_keys(self.key)['PKCS8']
        run = subprocess.run

        for stage in ('pkey', 'ec', 'dgst'):
            def fail_command(args, **kwargs):
                if args[1] == stage:
                    return subprocess.CompletedProcess(args, 1, stdout=b'sensitive output', stderr=b'sensitive error')
                return run(args, **kwargs)

            with self.subTest(stage=stage), mock.patch.object(weatherkit, '_validated_key', None), \
                    mock.patch.object(subprocess, 'run', side_effect=fail_command) as commands, self.assertLogs(level='ERROR') as logs:
                self.assertIsNone(weatherkit.create_weatherkit_token(1700000000))
                self.assertEqual(commands.call_args.args[0][1], stage)
                self.assertNotIn('sensitive', str(logs.output))
                self.assertFalse(weatherkit._validation_lock.locked())
                if stage == 'pkey':
                    self.assertIsNone(weatherkit._validated_key)

    def test_invalid_signature_stops_before_sending(self):
        with mock.patch.object(weatherkit, '_raw_signature', return_value=None), \
                mock.patch.object(weather, 'urlopen') as urlopen, self.assertLogs(level='ERROR'):
            response = weather.main(self.request)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_body(), b'')
        urlopen.assert_not_called()

    def test_other_curve_is_rejected(self):
        weatherkit.create_weatherkit_token(1700000000)
        previous = weatherkit._validated_key
        key = generate_key('secp384r1')
        for kind, other_key in {'original': key, **compressed_keys(key)}.items():
            with self.subTest(kind=kind):
                os.environ['WEATHERKIT_PRIVATE_KEY'] = other_key
                with self.assertLogs(level='ERROR'):
                    self.assertIsNone(weatherkit.create_weatherkit_token(1700000000))
                self.assertIs(weatherkit._validated_key, previous)

    def test_missing_openssl_is_reported_only_in_logs(self):
        with mock.patch.object(subprocess, 'run', side_effect=FileNotFoundError), self.assertLogs(level='ERROR') as logs:
            response = weather.main(self.request)
        self.assertIn('FileNotFoundError', str(logs.output))
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_body(), b'')
        self.assertIsNone(weatherkit._validated_key)
        self.assert_valid_signature(weatherkit.create_weatherkit_token(1700000000))

    def test_invalid_coordinates_do_not_invoke_openssl(self):
        self.request.route_params['latitude'] = 'invalid'
        with mock.patch.object(subprocess, 'run') as run, self.assertLogs(level='ERROR'):
            response = weather.main(self.request)
        self.assertEqual(response.status_code, 400)
        run.assert_not_called()
