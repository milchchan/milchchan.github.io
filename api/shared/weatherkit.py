import base64
import hashlib
import json
import logging
import os
import select
import subprocess
import threading
from time import monotonic


# DER SubjectPublicKeyInfo for id-ecPublicKey and the named curve prime256v1.
_P256_ALGORITHM = bytes.fromhex('3013 06072a8648ce3d0201 06082a8648ce3d030107')
_UNCOMPRESSED_PREFIX = b'\x30\x59' + _P256_ALGORITHM + b'\x03\x42\x00\x04'
_COMPRESSED_PREFIXES = tuple(
    b'\x30\x39' + _P256_ALGORITHM + b'\x03\x22\x00' + tag for tag in (b'\x02', b'\x03')
)

_VALIDATION_TIMEOUT = 5.0
_validation_lock = threading.Lock()
# Store only the SHA-256 digest and compression flag of the last validated key.
_validated_key = None


def _openssl(args, data, *, timeout=5, pass_fds=()):
    try:
        result = subprocess.run(
            ['/usr/bin/openssl', *args], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            pass_fds=pass_fds, timeout=timeout, env={},
        )
    except (OSError, subprocess.SubprocessError) as e:
        logging.error('WeatherKit OpenSSL %s failed (%s)', args[0], type(e).__name__)
        return None

    if result.returncode != 0 or not result.stdout:
        logging.error('WeatherKit OpenSSL %s failed (exit %s)', args[0], result.returncode)
        return None

    return result.stdout


def _base64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=')


def _encode_json(value):
    return _base64url(json.dumps(value, separators=(',', ':')).encode('utf-8'))


def _raw_signature(der):
    # OpenSSL emits two DER INTEGERs. ES256 requires exactly 32 bytes each.
    if not der or len(der) < 8 or len(der) > 72 or der[0] != 0x30 or der[1] != len(der) - 2:
        return None

    raw = bytearray()
    offset = 2

    for _ in range(2):
        if offset + 2 > len(der) or der[offset] != 0x02:
            return None

        size = der[offset + 1]
        offset += 2

        if not 1 <= size <= 33 or offset + size > len(der):
            return None

        value = int.from_bytes(der[offset:offset + size], 'big', signed=True)

        if value <= 0 or value.bit_length() > 256:
            return None

        raw.extend(value.to_bytes(32, 'big'))
        offset += size

    if offset != len(der):
        return None

    return bytes(raw)


def _read_p256_compression(key, *, timeout):
    public_key = _openssl(['pkey', '-passin', 'pass:', '-pubout', '-outform', 'DER'], key, timeout=timeout)

    if public_key is None:
        return None

    if len(public_key) == 91 and public_key.startswith(_UNCOMPRESSED_PREFIX):
        return False

    if len(public_key) == 59 and public_key.startswith(_COMPRESSED_PREFIXES):
        return True

    logging.error('Expected a WeatherKit P-256 private key')
    return None


def _is_compressed_p256(key):
    """Return True for compressed keys, False for uncompressed keys, or None on failure."""
    global _validated_key

    fingerprint = hashlib.sha256(key).digest()
    cached = _validated_key

    if cached is not None and cached[0] == fingerprint:
        return cached[1]

    # Waiting for another request and running OpenSSL share one deadline.
    deadline = monotonic() + _VALIDATION_TIMEOUT

    if not _validation_lock.acquire(timeout=_VALIDATION_TIMEOUT):
        logging.error('WeatherKit key validation lock timed out')
        return None

    try:
        remaining = deadline - monotonic()

        if remaining <= 0:
            logging.error('WeatherKit key validation timed out')
            return None

        # Another request may have validated this key while we waited.
        if _validated_key is None or _validated_key[0] != fingerprint:
            compressed = _read_p256_compression(key, timeout=remaining)

            if compressed is None:
                return None

            if monotonic() >= deadline:
                logging.error('WeatherKit key validation timed out')
                return None

            _validated_key = (fingerprint, compressed)

        return _validated_key[1]
    finally:
        _validation_lock.release()


def _sign_es256(message, key):
    compressed = _is_compressed_p256(key)

    if compressed is None:
        return None

    if compressed:
        # LibreSSL can read a compressed point but needs it expanded for signing.
        key = _openssl(['ec', '-passin', 'pass:', '-conv_form', 'uncompressed'], key)

        if key is None:
            return None

    # The signing key must fit in the pipe before the reader starts.
    if not key or len(key) > select.PIPE_BUF:
        logging.error('Invalid WeatherKit key size')
        return None

    # Pass the key separately from stdin without putting it in argv, env or a file.
    read_fd, write_fd = os.pipe()

    with os.fdopen(read_fd, 'rb') as reader:
        with os.fdopen(write_fd, 'wb') as writer:
            writer.write(key)

        signature = _openssl(
            ['dgst', '-sha256', '-binary', '-passin', 'pass:', '-sign', f'/dev/fd/{reader.fileno()}'],
            message, pass_fds=(reader.fileno(),),
        )

    if signature is None:
        return None

    raw = _raw_signature(signature)

    if raw is None:
        logging.error('Invalid WeatherKit ES256 signature')

    return raw


def create_weatherkit_token(now):
    """Return a 30-minute WeatherKit developer token or None on failure."""
    team_id = os.environ.get('WEATHERKIT_TEAM_ID')
    services_id = os.environ.get('WEATHERKIT_SERVICES_ID')
    key_id = os.environ.get('WEATHERKIT_KEY_ID')
    private_key = os.environ.get('WEATHERKIT_PRIVATE_KEY')

    if not all((team_id, services_id, key_id, private_key)):
        return None

    try:
        key = private_key.replace('\\n', '\n').encode('ascii')
        issued_at = int(now)
        header = _encode_json({'alg': 'ES256', 'kid': key_id, 'id': f'{team_id}.{services_id}'})
        payload = _encode_json({'iss': team_id, 'iat': issued_at, 'exp': issued_at + 1800, 'sub': services_id})
        message = header + b'.' + payload
        signature = _sign_es256(message, key)

        if signature is None:
            return None

        return (message + b'.' + _base64url(signature)).decode('ascii')
    except (OSError, TypeError, ValueError, OverflowError) as e:
        logging.error('WeatherKit signing failed (%s)', type(e).__name__)
        return None
