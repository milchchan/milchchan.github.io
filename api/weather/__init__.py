import time
import json
import logging
import os
from uuid import uuid4
from datetime import datetime, timezone
from urllib.request import urlopen, Request
from shared import encode_geohash
from shared.weatherkit import create_weatherkit_token

import azure.functions as func
from azure.core.exceptions import AzureError
from azure.cosmos.cosmos_client import CosmosClient


def main(req: func.HttpRequest) -> func.HttpResponse:
    try:
        latitude = float(req.route_params.get('latitude'))
        longitude = float(req.route_params.get('longitude'))
        now = time.time()
        token = create_weatherkit_token(now)

        if token is None:
            return func.HttpResponse(status_code=500, mimetype='', charset='')

        request = Request(f'https://weatherkit.apple.com/api/v1/weather/en/{req.route_params.get("latitude")}/{req.route_params.get("longitude")}?dataSets=currentWeather', method='GET', headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {token}'})
        
        with urlopen(request) as response:
            data = response.read().decode('utf-8')
            identifier = str(uuid4())
            client = CosmosClient.from_connection_string(os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'])
            database = client.get_database_client('Milch')
            container = database.get_container_client('Logs')
            container.upsert_item({'id': identifier, 'slug': identifier[:7], 'path': '/api/weather', 'data': data, 'geohash': encode_geohash(latitude, longitude), 'location': {'type': 'Point', 'coordinates': [longitude, latitude]}, 'timestamp': datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})

            return func.HttpResponse(data, status_code=200, mimetype='application/json', charset='utf-8')

    except Exception as e:
        logging.error(f'{e}')

        if isinstance(e, AzureError) or isinstance(e, KeyError) and e.args == ('AZURE_COSMOS_DB_CONNECTION_STRING',):
            return func.HttpResponse(status_code=500, mimetype='', charset='')

        if isinstance(e, (KeyError, ValueError)) and e.__traceback__.tb_next is not None:
            frame = e.__traceback__.tb_next.tb_frame
            
            if (
                frame.f_code.co_name in ('from_connection_string', 'get_database_client', 'get_container_client')
                and frame.f_globals.get('__name__', '').startswith('azure.cosmos.')
            ):
                return func.HttpResponse(status_code=500, mimetype='', charset='')

        return func.HttpResponse(json.dumps({
            'error': {
                'message': str(e),
                'type': type(e).__name__}
        }),
            status_code=400,
            mimetype='application/json',
            charset='utf-8')
