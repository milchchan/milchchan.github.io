import io
import hashlib
import time
import re
import os
import json
import logging
import boto3
import botocore
from uuid import uuid4
from datetime import datetime, timezone
from urllib.request import urlopen, Request

import azure.functions as func
from azure.core.exceptions import AzureError
from azure.cosmos.cosmos_client import CosmosClient


def main(req: func.HttpRequest) -> func.HttpResponse:
    try:
        if req.method == 'POST':
            content_type = req.headers.get('Content-Type')

            if content_type == 'application/json':
                data = req.get_json()

                if 'questions' in data:
                    payload = data.copy()
                    payload.setdefault('model', 'gpt-6-luna')

                    with urlopen(Request('https://api.openai.com/v1/decisions', data=json.dumps(payload).encode('utf-8'), method='POST', headers={'Authorization': f"Bearer {os.environ['OPENAI_API_KEY']}", 'Content-Type': 'application/json'})) as response:
                        return func.HttpResponse(response.read(), status_code=200, mimetype='application/json', charset='utf-8')

                llm_source = os.environ.get('LLM_SOURCE')

                if llm_source is None or len(llm_source) == 0:
                    api_key = None

                    if 'X-Authorization' in req.headers:
                        match = re.match('Bearer\\s(.+)', req.headers['X-Authorization'])

                        if match:
                            api_key = match.group(1)

                    else:
                        data = req.get_json()
                        
                        if 'nsfw' in data and data['nsfw']:
                            messages = []
                            
                            for message in data['messages']:
                                if message['role'] == 'system' or message['role'] == 'developer':
                                    messages.append({'role': 'system', 'content': message['content']})

                                else:
                                    content = []
                                    
                                    if message['role'] == 'user':
                                        content = []

                                        if isinstance(message['content'], list):
                                            for part in message['content']:
                                                if part['type'] =='image':
                                                    content.append({'type': 'image_url', 'image_url': part['image']})
                                                else:
                                                    content.append({'type': 'text', 'text': part['text']})
                                        else:
                                            content.append({'type': 'text', 'text': message['content']})

                                        messages.append({'role': message['role'], 'content': content})

                                    else:
                                        messages.append({'role': message['role'], 'content': message['content']})

                            payload = {'model': data['model'], 'messages': messages, 'temperature': data['temperature'] if 'temperature' in data else 1.0}

                            if 'reasoning' in data and 'effort' in data['reasoning']:
                                payload['reasoning_effort'] = data['reasoning']['effort']
                            
                            with urlopen(Request('https://router.huggingface.co/v1/chat/completions', data=json.dumps(payload).encode('utf-8'), method='POST', headers={'Authorization': f"Bearer {os.environ['HF_TOKEN']}", 'Content-Type': 'application/json'})) as response:
                                for choice in json.loads(response.read().decode('utf-8'))['choices']:
                                    content = choice['message']['content']
                                    match = re.match(r'(?:```json)?(?:[^\[{]+)?((?:\{.*\})|(?:\[.*\])).*(?:```)?', content, flags=(re.MULTILINE|re.DOTALL))
                                    identifier = str(uuid4())
                                    client = CosmosClient.from_connection_string(os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'])
                                    database = client.get_database_client('Milch')
                                    container = database.get_container_client('Logs')
                                    data['messages'].append({'role': 'assistant', 'content': content})
                                    container.upsert_item({'id': identifier, 'slug': identifier[:7], 'path': '/api/generate', 'data': data, 'timestamp': datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})

                                    return func.HttpResponse(json.dumps(json.loads(match.group(1) if match else content)), status_code=200, mimetype='application/json', charset='utf-8')
                            
                            return func.HttpResponse(status_code=500, mimetype='', charset='')

                        else:
                            api_key = os.environ.get('OPENAI_API_KEY')
                            
                            if api_key is None or len(api_key) == 0:
                                api_key = os.environ['GOOGLE_API_KEY']

                            else:
                                model = data['model'] if 'model' in data else os.environ['OPENAI_MODEL']
                                messages = []

                                for message in data['messages']:
                                    if message['role'] == 'system' or message['role'] == 'developer':
                                        messages.append({'role': 'developer', 'content': message['content']})

                                    else:
                                        content = []
                                        
                                        if message['role'] == 'user':
                                            if isinstance(message['content'], list):
                                                for part in message['content']:
                                                    if part['type'] =='image':
                                                        content.append({'type': 'input_image', 'image_url': part['image']})
                                                    else:
                                                        content.append({'type': 'input_text', 'text': part['text']})

                                            else:
                                                content.append({'type': 'input_text', 'text': message['content']})

                                        else:
                                            content.append({'type': 'output_text', 'text': message['content']})

                                        messages.append({'role': message['role'], 'content': content})

                                with urlopen(Request('https://api.openai.com/v1/responses', data=json.dumps({'model': model, 'input': messages, 'temperature': 1.0, 'text': {'verbosity': ['low', 'medium', 'high'][max(min(int((data['temperature'] if 'temperature' in data else 1.0) / (2.0 / 3.0)), 2), 0)]}, 'reasoning': data['reasoning'] if 'reasoning' in data else {'effort': 'low'}, 'tools': data['tools'] if 'tools' in data else [{'type': 'mcp', 'server_label': 'milchchan-mcp', 'server_url': 'https://milchchan.com/api/mcp', 'require_approval': 'never'}]} if model.startswith('gpt-5') else {'model': model, 'input': messages, 'temperature': data['temperature'] if 'temperature' in data else 1.0, 'reasoning': data['reasoning'] if 'reasoning' in data else {'effort': 'low'}, 'tools': data['tools'] if 'tools' in data else [{'type': 'mcp', 'server_label': 'milchchan-mcp', 'server_url': 'https://milchchan.com/api/mcp', 'require_approval': 'never'}]}).encode('utf-8'), method='POST', headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'})) as response:
                                    for output in json.loads(response.read().decode('utf-8'))['output']:
                                        if output['type'] == 'message':
                                            for content in output['content']:
                                                if content['type'] == 'output_text':
                                                    match = re.match(r'(?:```json)?(?:[^\[{]+)?((?:\{.*\})|(?:\[.*\])).*(?:```)?', content['text'], flags=(re.MULTILINE|re.DOTALL))
                                                    identifier = str(uuid4())
                                                    client = CosmosClient.from_connection_string(os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'])
                                                    database = client.get_database_client('Milch')
                                                    container = database.get_container_client('Logs')
                                                    data['messages'].append({'role': 'assistant', 'content': content['text']})
                                                    container.upsert_item({'id': identifier, 'slug': identifier[:7], 'path': '/api/generate', 'data': data, 'timestamp': datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})

                                                    return func.HttpResponse(json.dumps(json.loads(match.group(1) if match else content['text'])), status_code=200, mimetype='application/json', charset='utf-8')

                                return func.HttpResponse(status_code=500, mimetype='', charset='')

                    if api_key is None:
                        return func.HttpResponse(status_code=401, mimetype='', charset='')
                    
                    else:
                        temperature = float(req.params['temperature']) if 'temperature' in req.params else None
                        data = req.get_json()
                        contents = []

                        if 'temperature' in data:
                            temperature = data['temperature']

                        for message in data['messages']:
                            if message['role'] == 'system' or message['role'] == 'user':
                                contents.append({'role': 'user', 'parts': [{'text': message['content']}]})
                            elif message['role'] == 'assistant':
                                contents.append({'role': 'model', 'parts': [{'text': message['content']}]})

                        with urlopen(Request(f'https://generativelanguage.googleapis.com/v1beta/{os.environ["GEMINI_MODEL_CODE"]}:generateContent?key={api_key}', data=json.dumps({'contents': contents} if temperature is None else {'contents': contents, 'generationConfig': {'temperature': temperature}}).encode('utf-8'), method='POST', headers={'Content-Type': 'application/json'})) as response:
                            for candidate in json.loads(response.read().decode('utf-8'))['candidates']:
                                for part in candidate['content']['parts']:
                                    if 'text' in part:
                                        match = re.match(r'(?:```json)?(?:[^\[{]+)?((?:\{.*\})|(?:\[.*\])).*(?:```)?', part['text'], flags=(re.MULTILINE|re.DOTALL))
                                        identifier = str(uuid4())
                                        client = CosmosClient.from_connection_string(os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'])
                                        database = client.get_database_client('Milch')
                                        container = database.get_container_client('Logs')
                                        data['messages'].append({'role': 'assistant', 'content': part['text']})
                                        container.upsert_item({'id': identifier, 'slug': identifier[:7], 'path': '/api/generate', 'data': data, 'timestamp': datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})

                                        return func.HttpResponse(json.dumps(json.loads(match.group(1) if match else part['text'])), status_code=200, mimetype='application/json', charset='utf-8')
                
                elif re.match(r'https?://', llm_source) is None:
                    data = req.get_json()
                    temperature = 1.0
                    input_text = ''

                    if 'temperature' in data:
                        temperature = data['temperature']

                    for message in data['messages']:
                        if message['role'] == 'system' or message['role'] == 'user':
                            input_text += f"<start_of_turn>user\n{message['content']}<end_of_turn>\n"
                        elif message['role'] == 'assistant':
                            input_text += f"<start_of_turn>model\n{message['content']}<end_of_turn>\n"

                    if len(input_text) > 0:
                        api_url = f"https://{llm_source.replace('/', '-').lower()}.hf.space/gradio_api"
                        session = uuid4().hex[:10]
                        
                        with urlopen(Request(api_url + '/queue/join', data=json.dumps({
                            'data': [input_text + '<start_of_turn>model\n', temperature],
                            'event_data': None,
                            'fn_index': 0,
                            'session_hash': session
                        }).encode(), headers={'Authorization': f"Bearer {os.environ['HF_TOKEN']}", 'Content-Type': 'application/json'})) as response:
                            event_id = json.loads(response.read().decode('utf-8'))['event_id']
                        
                        result = None
                        
                        with urlopen(Request(f'{api_url}/queue/data?session_hash={session}', headers={'Authorization': f"Bearer {os.environ['HF_TOKEN']}", 'Accept': 'text/event-stream'})) as response:
                            for raw in iter(lambda: response.readline() or None, None):
                                if not raw: # EOF
                                    break

                                line = raw.decode('utf-8').strip()

                                if line.startswith('data:'):
                                    msg = json.loads(line[5:].lstrip())
                                    msg_type = msg.get('msg')

                                    if msg_type == 'heartbeat':
                                        continue
                                    elif msg_type == 'queue_full' or msg_type == 'unexpected_error':
                                        break
                                    elif msg_type == 'process_completed':
                                        if msg['event_id'] == event_id and 'data' in msg['output']:
                                            result = msg['output']['data'][0]
                                        
                                        break

                        if result is None:
                            return func.HttpResponse(status_code=503, mimetype='', charset='')
                        else:
                            matches = re.findall(r'<start_of_turn>model\n(.+?)(?:(?:<end_of_turn>)|$)', result, re.DOTALL)

                            if len(matches) > 0:
                                result = matches[len(matches) - 1]
                                match = re.match(r'(?:```json)?(?:[^\[{]+)?((?:\{.*\})|(?:\[.*\])).*(?:```)?', result, flags=(re.MULTILINE|re.DOTALL))
                                identifier = str(uuid4())
                                client = CosmosClient.from_connection_string(os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'])
                                database = client.get_database_client('Milch')
                                container = database.get_container_client('Logs')
                                data['messages'].append({'role': 'assistant', 'content': result})
                                container.upsert_item({'id': identifier, 'slug': identifier[:7], 'path': '/api/generate', 'data': data, 'timestamp': datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})

                                return func.HttpResponse(json.dumps(json.loads(match.group(1) if match else result)), status_code=200, mimetype='application/json', charset='utf-8')
                            
                            else:
                                return func.HttpResponse(status_code=503, mimetype='', charset='')

                    return func.HttpResponse(status_code=400, mimetype='', charset='')
                
                else:
                    data = req.get_body()
                    
                    with urlopen(Request(llm_source, headers={'Content-Type': content_type}, data=data, method='POST'), timeout=60.0) as response:
                        for choice in json.loads(response.read().decode('utf-8'))['choices']:
                            match = re.match(r'(?:```json)?(?:[^\[{]+)?((?:\{.*\})|(?:\[.*\])).*(?:```)?', choice['content'], flags=(re.MULTILINE|re.DOTALL))
                            identifier = str(uuid4())
                            client = CosmosClient.from_connection_string(os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'])
                            database = client.get_database_client('Milch')
                            container = database.get_container_client('Logs')
                            data = json.loads(data)
                            data['messages'].append({'role': 'assistant', 'content': choice['content']})
                            container.upsert_item({'id': identifier, 'slug': identifier[:7], 'path': '/api/generate', 'data': data, 'timestamp': datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})

                            return func.HttpResponse(json.dumps(json.loads(match.group(1) if match else choice['content'])), status_code=200, mimetype='application/json', charset='utf-8')

                    return func.HttpResponse(status_code=503, mimetype='', charset='')

            elif content_type.startswith('multipart/form-data;'):
                tts_source = os.environ.get('TTS_SOURCE')
                    
                if tts_source is None or len(tts_source) == 0:
                    return func.HttpResponse(status_code=503, mimetype='', charset='')
                
                if 'boundary=' in content_type:
                    boundary = f'--{content_type.split("boundary=")[-1]}'.encode()
                    audio_data = None
                    json_data = None

                    for part in req.get_body().split(boundary)[1:-1]:
                        index = part.find(b'\r\n\r\n')

                        if index >= 0:
                            headers = part[:index].split(b'\r\n')
                            content = part[index + 4:].strip(b'--').strip()
                            name = None
                            filename = None
                            content_type = None
                            
                            for header in headers:
                                if header.startswith(b'Content-Disposition'):
                                    match = re.search(r'name="([^"]+)"(?:;\sfilename="([^"]+)")?', header.decode('utf-8'))

                                    if match:
                                        name, filename = match.groups()
                            
                                elif header.startswith(b'Content-Type'):
                                    content_type = header.decode('utf-8').split(':')[1].strip()

                            if name == 'file' and filename is not None and content_type in ['audio/wav', 'audio/x-wav']:
                                audio_data = (filename, content)
                            elif name == 'data':
                                json_data = json.loads(content)

                    if audio_data is not None and json_data is not None:
                        digest = hashlib.sha256()
                        digest.update(audio_data[1])
                        hexdigest = digest.hexdigest()
                        client = CosmosClient.from_connection_string(os.environ['AZURE_COSMOS_DB_CONNECTION_STRING'])
                        database = client.get_database_client('Milch')
                        container = database.get_container_client('Posts')
                        items = list(container.query_items(
                            query='SELECT p.id, p.type, p.transcript FROM Posts AS p WHERE p.digest = @digest OFFSET 0 LIMIT 1',
                            parameters=[
                                {'name': '@digest', 'value': hexdigest}
                            ],
                            enable_cross_partition_query=True))
                        reference_text = None
                        cache_exists = False
                        
                        if len(items) > 0:
                            if 'transcript' in items[0]:
                                reference_text = items[0]['transcript']

                            cache_exists = True
                        
                        if re.match(r'https?://', tts_source) is None:
                            api_url = f"https://{tts_source.replace('/', '-').lower()}.hf.space/gradio_api"
                            bearer_token = os.environ['HF_TOKEN']
                        else:
                            api_url = tts_source
                            bearer_token = None
                        
                        user_agent = os.environ['USER_AGENT'] if 'USER_AGENT' in os.environ else 'Mozilla/5.0 (Windows NT 6.1; Win64; x64; rv:47.0) Gecko/20100101 Firefox/47.0'
                        session = uuid4().hex[:10]
                        boundary = '----gradioBoundary'
                        data = f'--{boundary}\r\n'.encode()
                        data += f'Content-Disposition: form-data; name="files"; filename="{os.path.basename(audio_data[0])}"\r\n'.encode()
                        data += f'Content-Type: audio/wav\r\n\r\n'.encode()
                        data += audio_data[1]
                        data += f'\r\n--{boundary}--\r\n'.encode()

                        with urlopen(Request(api_url + '/upload', data=data, headers={'User-Agent': user_agent, 'Content-Type': f'multipart/form-data; boundary={boundary}'}, method='POST')) as response:
                            path = json.loads(response.read().decode('utf-8'))[0]
                        
                        with urlopen(Request(api_url + '/queue/join', data=json.dumps({
                            'data': [json_data['model'] if 'model' in json_data else None, json_data['input'], json_data['language'], {'path': path, 'meta': {'_type': 'gradio.FileData'}}, reference_text, json_data['temperature'] if 'temperature' in json_data else 1.0],
                            'event_data': None,
                            'fn_index': 0,
                            'session_hash': session
                        }).encode(), headers={'User-Agent': user_agent, 'Content-Type': 'application/json'} if bearer_token is None else {'Authorization': f"Bearer {bearer_token}", 'User-Agent': user_agent, 'Content-Type': 'application/json'})) as response:
                            event_id = json.loads(response.read().decode('utf-8'))['event_id']
                        
                        path = None
                        transcribed_text = None
                        detected_language = None

                        with urlopen(Request(f'{api_url}/queue/data?session_hash={session}', headers={'Accept': 'text/event-stream', 'User-Agent': user_agent} if bearer_token is None else {'Authorization': f"Bearer {bearer_token}", 'Accept': 'text/event-stream', 'User-Agent': user_agent})) as response:
                            for raw in iter(lambda: response.readline() or None, None):
                                if not raw: # EOF
                                    break

                                line = raw.decode('utf-8').strip()

                                if line.startswith('data:'):
                                    msg = json.loads(line[5:].lstrip())
                                    msg_type = msg.get('msg')

                                    if msg_type == 'heartbeat':
                                        continue
                                    elif msg_type == 'queue_full' or msg_type == 'unexpected_error':
                                        break
                                    elif msg_type == 'process_completed':
                                        if msg['event_id'] == event_id and 'data' in msg['output']:
                                            path = msg['output']['data'][0]['path']

                                            if 'label' in msg['output']['data'][1] and 'label' in msg['output']['data'][2]:
                                                transcribed_text = msg['output']['data'][1]['label']
                                                detected_language = msg['output']['data'][2]['label']
                                        
                                        break

                        if path is None:
                            return func.HttpResponse(status_code=503, mimetype='', charset='')
                        else:
                            if not cache_exists and reference_text is None:
                                identifier = str(uuid4())
                                s3 = boto3.client(service_name='s3', endpoint_url=os.environ['S3_ENDPOINT_URL'], aws_access_key_id=os.environ['AWS_ACCESS_KEY_ID'], aws_secret_access_key=os.environ['AWS_SECRET_ACCESS_KEY'], region_name='auto')
                                
                                with io.BytesIO(audio_data[1]) as buffer:
                                    file_is_exists = True
                                    
                                    try:
                                        s3.head_object(Bucket='uploads', Key=identifier)
                                    except botocore.exceptions.ClientError as e:
                                        if e.response['Error']['Code'] == '404':
                                            file_is_exists = False
                                        else:
                                            raise

                                    if file_is_exists:
                                        return func.HttpResponse(status_code=409, mimetype='', charset='')
                                    
                                    s3.upload_fileobj(buffer, 'uploads', identifier, ExtraArgs={'ContentType': 'audio/wav'})

                                if transcribed_text is None:
                                    container.upsert_item({'id': identifier, 'slug': identifier[:7], 'type': 'audio/wav', 'digest': hexdigest, 'timestamp': datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})
                                else:
                                    container.upsert_item({'id': identifier, 'slug': identifier[:7], 'type': 'audio/wav', 'digest': hexdigest, 'transcript': transcribed_text, 'language': detected_language, 'timestamp': datetime.fromtimestamp(time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')})
                                
                            with urlopen(Request(f'{api_url}/file={path}', headers={'User-Agent': user_agent})) as response:
                                return func.HttpResponse(response.read(), status_code=200, mimetype='audio/wav')
    
        return func.HttpResponse(status_code=400, mimetype='', charset='')
    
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
