import json
import os
import unittest
from unittest.mock import Mock, patch

from azure.core.exceptions import ServiceRequestError
from azure.cosmos.cosmos_client import CosmosClient
from azure.cosmos.exceptions import CosmosHttpResponseError, CosmosResourceNotFoundError
from azure.functions import HttpRequest
from botocore.exceptions import ClientError
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine

import feed
import logs
import posted
import posts
from shared import cache
from shared.models import Upload, Word

with patch.dict(os.environ, {'MYSQL_CONNECTION_URL': 'sqlite://'}):
    import uploaded
    import word


POST_ID = '1234567a-abcd-4def-8abc-123456789012'


def request(path, method='GET', identifier=None):
    route_params = {'id': identifier} if identifier is not None else {}
    return HttpRequest(method, f'https://example.com/api/{path}', body=b'', route_params=route_params)


@patch.dict(os.environ, {'AZURE_COSMOS_DB_CONNECTION_STRING': 'AccountEndpoint=https://example.com;AccountKey=test;'})
class TestCosmosQueries(unittest.TestCase):
    def setUp(self):
        connection = patch.object(CosmosClient, 'from_connection_string')
        self.connect = connection.start()
        self.addCleanup(connection.stop)
        self.database = self.connect.return_value.get_database_client.return_value
        self.container = self.database.get_container_client.return_value

    def test_post_missing_after_successful_lookup(self):
        self.container.query_items.return_value = []

        for method, identifier in [('GET', POST_ID), ('GET', POST_ID[:7]), ('PUT', POST_ID)]:
            with self.subTest(method=method, identifier=identifier):
                self.assertEqual(posted.main(request(f'post/{identifier}', method, identifier)).status_code, 404)

        self.container.upsert_item.assert_not_called()

    def test_post_database_error_during_query_iteration(self):
        read_item = Mock(side_effect=CosmosResourceNotFoundError(status_code=404, message='Container unavailable'))
        self.container.query_items.return_value = iter(read_item, None)

        with self.assertLogs(level='ERROR'):
            response = posted.main(request(f'post/{POST_ID}', identifier=POST_ID))

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_body(), b'')

    def test_post_database_error_during_write(self):
        self.container.query_items.return_value = [{'id': POST_ID, 'accesses': 0}]
        self.container.upsert_item.side_effect = ServiceRequestError('Database unavailable')

        with self.assertLogs(level='ERROR'):
            response = posted.main(request(f'post/{POST_ID}', identifier=POST_ID))

        self.assertEqual(response.status_code, 500)

    def test_post_lookup_success_and_malformed_id(self):
        slug = POST_ID[:7]
        self.container.query_items.return_value = [{'id': POST_ID, 'accesses': 0, 'timestamp': '2026-01-01T00:00:00Z'}]
        response = posted.main(request(f'post/{slug}', identifier=slug))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body())['accesses'], 1)
        self.assertEqual(posted.main(request('post/invalid', identifier='invalid')).status_code, 400)
        self.database.get_container_client.assert_called_once_with('Posts')

    def test_empty_post_collection_is_successful(self):
        self.container.query_items.return_value = []
        response = posts.main(request('posts'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body()), [])


class TestDatabaseResponses(unittest.TestCase):
    def test_invalid_cosmos_configuration_returns_server_error(self):
        with patch.dict(os.environ):
            os.environ.pop('AZURE_COSMOS_DB_CONNECTION_STRING', None)
            with self.assertLogs(level='ERROR'):
                self.assertEqual(posts.main(request('posts')).status_code, 500)

            os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'] = 'invalid'
            with self.assertLogs(level='ERROR'):
                self.assertEqual(posts.main(request('posts')).status_code, 500)

            req = HttpRequest('GET', 'https://example.com/api/posts', params={'offset': 'invalid'}, body=b'')
            with self.assertLogs(level='ERROR'):
                self.assertEqual(posts.main(req).status_code, 400)

    def test_logs_distinguishes_invalid_credentials_from_database_failure(self):
        req = HttpRequest('GET', 'https://example.com/api/logs', headers={'X-Authorization': 'Bearer test'}, body=b'')

        with patch.object(logs.CosmosClient, 'from_connection_string') as connect, self.assertLogs(level='ERROR'):
            connect.side_effect = CosmosHttpResponseError(status_code=401, message='Invalid credentials')
            response = logs.main(req)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(json.loads(response.get_body())['error']['type'], 'CosmosHttpResponseError')

            connect.side_effect = ServiceRequestError('Database unavailable')
            self.assertEqual(logs.main(req).status_code, 500)

    def test_word_input_errors_do_not_mask_database_failures(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        headers = {'Content-Type': 'application/json'}
        url = 'https://example.com/api/word'

        with patch.object(word, 'engine', engine), patch.object(word, 'scan_cache', return_value=[]):
            for name, language in [(None, 'ja'), ('a' * 257, 'ja'), ('valid', 'long')]:
                with self.subTest(name=name, language=language):
                    body = json.dumps({'name': name, 'language': language}).encode()
                    self.assertEqual(word.main(HttpRequest('POST', url, headers=headers, body=body)).status_code, 400)

            req = HttpRequest('POST', url, headers=headers, body=b'{"name":"valid","language":null}')
            with self.assertLogs(level='ERROR'):
                self.assertEqual(word.main(req).status_code, 500)

            Word.__table__.create(engine)
            self.assertEqual(word.main(req).status_code, 201)

    def test_upload_slug_missing_and_database_query_failure(self):
        engine = create_engine('sqlite://')
        slug = POST_ID[:7]
        try:
            with patch.object(uploaded, 'engine', engine):
                req = request(f'upload/{slug}', identifier=slug)
                with self.assertLogs(level='ERROR'):
                    self.assertEqual(uploaded.main(req).status_code, 500)

                Upload.__table__.create(engine)
                self.assertEqual(uploaded.main(req).status_code, 404)
        finally:
            engine.dispose()

    def test_upload_object_missing_and_storage_failure(self):
        settings = {'S3_ENDPOINT_URL': 'https://example.com', 'AWS_ACCESS_KEY_ID': 'test', 'AWS_SECRET_ACCESS_KEY': 'test'}
        req = request(f'upload/{POST_ID}', identifier=POST_ID)

        with patch.dict(os.environ, settings), patch.object(uploaded.boto3, 'client') as get_client:
            client = get_client.return_value
            client.head_object.side_effect = ClientError({'Error': {'Code': '404'}}, 'HeadObject')
            self.assertEqual(uploaded.main(req).status_code, 404)

            client.head_object.side_effect = ClientError({'Error': {'Code': 'NoSuchBucket'}}, 'HeadObject')
            with self.assertLogs(level='ERROR'):
                self.assertEqual(uploaded.main(req).status_code, 500)

            client.head_object.side_effect = None
            response = uploaded.main(req)
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers['Location'], f'https://static.milchchan.com/{POST_ID}')

    def test_feed_redis_failure_and_empty_feed(self):
        settings = {'REDIS_HOST': 'example.com', 'REDIS_PORT': '6379', 'REDIS_PASSWORD': 'test'}
        client = Mock()
        client.get.return_value = None
        client.scan_iter.side_effect = RedisConnectionError('Redis unavailable')

        with patch.dict(os.environ, settings), patch.object(cache.redis, 'Redis', return_value=client):
            self.assertEqual(cache.scan_cache('fetch/*'), [])
            with self.assertLogs(level='ERROR'):
                self.assertEqual(feed.main(request('feed')).status_code, 500)

            client.scan_iter.side_effect = None
            client.scan_iter.return_value = []
            response = feed.main(request('feed'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_body()), [])
