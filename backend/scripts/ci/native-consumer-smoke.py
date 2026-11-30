"""Exercise Native listener switches and ingestion against disposable infrastructure."""
import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

registry = os.environ['REGISTRY']
revision = os.environ['SOURCE_REVISION']
release_tag = os.environ['RELEASE_TAG']
app_version = os.environ['APP_VERSION']
arch = os.environ['NATIVE_ARCH']
password = os.environ['CI_PASSWORD']
selected_services = set(json.loads(os.environ['JAVA_IMAGES']))
image_refs = json.loads(os.environ.get('IMAGE_REFS_JSON', '{}'))
module_versions = json.loads(os.environ.get('MODULE_VERSIONS_JSON', '{}'))
authorization = 'Basic ' + base64.b64encode(f'ircs:{password}'.encode()).decode()


def token_part(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')


claims = {'sub': 'native-smoke', 'role': 'ROLE_ADMIN', 'permissions': ['*'], 'scopes': ['admin:*', 'data:*'],
          'contentVisibility': ['PUBLIC', 'MEMBER', 'ADMIN', 'DRAFT', 'HIDDEN'],
          'dataCategories': ['*'], 'dataGenres': ['*'], 'dataTags': ['*'],
          'iat': int(time.time()), 'exp': int(time.time()) + 3600}
signed_part = token_part({'alg': 'HS384', 'typ': 'JWT'}) + '.' + token_part(claims)
signature = base64.urlsafe_b64encode(hmac.new(password.encode(), signed_part.encode(), hashlib.sha384).digest()).decode().rstrip('=')
admin_authorization = 'Bearer ' + signed_part + '.' + signature
current_service = None
current_port = 18080


def signed_identity_headers(path, issued_at=None, method='GET'):
    headers = {
        'X-Authenticated-User': 'api-token:native-smoke',
        'X-IRCS-Auth-Subject': 'api-token:native-smoke',
        'X-IRCS-Auth-Role': 'ROLE_ADMIN', 'X-IRCS-Auth-Permissions': '*',
        'X-IRCS-Auth-Scopes': 'admin:*,data:*', 'X-IRCS-Data-Categories': '*',
        'X-IRCS-Data-Genres': '*', 'X-IRCS-Data-Tags': '*',
        'X-IRCS-Content-Visibility': 'PUBLIC,MEMBER,ADMIN,DRAFT,HIDDEN',
        'X-IRCS-Client-IP': '127.0.0.1',
        'X-IRCS-Gateway-Timestamp': str(int(time.time()) if issued_at is None else issued_at),
    }
    values = [method, path, *headers.values()]
    canonical = 'IRCS-GATEWAY-IDENTITY-V1\n' + ''.join(
        base64.urlsafe_b64encode(value.encode()).decode().rstrip('=') + '\n' for value in values)
    key_file = Path(os.environ['CI_GATEWAY_SIGNING_KEY_FILE'])
    message_file = key_file.with_name('message.bin')
    message_file.write_bytes(canonical.encode())
    signed = subprocess.check_output(['openssl', 'pkeyutl', '-sign', '-rawin', '-keyform', 'DER',
                                      '-inkey', str(key_file), '-in', str(message_file)])
    headers['X-IRCS-Gateway-Signature'] = base64.urlsafe_b64encode(signed).decode().rstrip('=')
    return headers


def gateway_envelope_probe():
    path = '/api/v1/native-gateway-boundary-probe'

    def status(headers, target=path):
        try:
            with urlopen(Request(f'http://127.0.0.1:{current_port}' + target, headers=headers), timeout=5) as response:
                return response.status
        except HTTPError as error:
            return error.code

    assert status({}) == 401, 'Unsigned direct API request must be denied'
    assert status({'Authorization': admin_authorization, 'X-IRCS-Auth-Subject': 'admin',
                   'X-IRCS-Auth-Role': 'ROLE_ADMIN'}) == 401, 'Bearer/raw headers must not bypass gateway boundary'
    headers = signed_identity_headers(path)
    assert status(headers) == 404, 'Valid Ed25519 envelope must reach application routing'
    assert status(headers, path + '?tampered=1') == 401, 'Signature must bind the exact query'
    assert status(signed_identity_headers(path, int(time.time()) - 60)) == 401, 'Expired envelope must fail'


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True).strip()


def image(service):
    if service in selected_services:
        return f'{registry}/{service}:{release_tag}-{arch}'
    if service not in image_refs:
        raise AssertionError(f'Missing verified baseline image for fixture {service}')
    return image_refs[service]


def version_for(service):
    if service in selected_services:
        return app_version
    if service not in module_versions:
        raise AssertionError(f'Missing verified baseline version for fixture {service}')
    return module_versions[service]


def requires_search_fixture():
    return 'ircs-search-service' in selected_services


def request(path, data=None, broker=False, authenticated=False, method=None):
    url = ('http://127.0.0.1:15672' if broker else f'http://127.0.0.1:{current_port}') + path
    headers = {'Content-Type': 'application/json'}
    if broker:
        headers['Authorization'] = authorization
    elif authenticated:
        headers['Authorization'] = admin_authorization
        if current_service != 'ircs-api-gateway':
            headers.update(signed_identity_headers(path, method=method or ('POST' if data is not None else 'GET')))
            headers.update({'X-IRCS-SERVICE-ID': 'native-smoke', 'X-IRCS-SERVICE-TOKEN': password,
                            'X-IRCS-SERVICE-SCOPES': 'ops:read,ops:run'})
    payload = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
    with urlopen(Request(url, data=payload, headers=headers, method=method), timeout=5) as response:
        return json.load(response)


def wait_for(description, condition):
    for _ in range(90):
        try:
            if condition():
                return
        except (HTTPError, URLError, TimeoutError, ConnectionError, ValueError):
            pass
        time.sleep(2)
    raise AssertionError(f'Timed out waiting for {description}')


def queue(name):
    try:
        result = request('/api/queues/%2F/' + name, broker=True)
        if 'consumers' not in result or 'messages' not in result:
            raise ValueError(f'Broker statistics for {name} are not initialized yet')
        return result
    except HTTPError as error:
        if error.code == 404:
            return {'consumers': 0, 'messages': 0}
        raise


def start(service, values, container_name='ircs-native-consumer', listen_port=18080, baseline=False):
    global current_service, current_port
    current_service = service
    current_port = listen_port
    common = {
        'SPRING_DATASOURCE_URL': 'jdbc:postgresql://ircs-native-postgres:5432/ircs',
        'SPRING_DATASOURCE_USERNAME': 'ircs', 'SPRING_DATASOURCE_PASSWORD': password,
        'SPRING_DATASOURCE_HIKARI_MAXIMUMPOOLSIZE': '2', 'SPRING_DATASOURCE_HIKARI_MINIMUMIDLE': '0',
        'SPRING_DATASOURCE_HIKARI_CONNECTIONTIMEOUT': '10000', 'SPRING_DATASOURCE_HIKARI_IDLETIMEOUT': '30000',
        'SPRING_RABBITMQ_HOST': 'ircs-native-broker', 'SPRING_RABBITMQ_USERNAME': 'ircs',
        'SPRING_RABBITMQ_PASSWORD': password, 'SPRING_DATA_REDIS_HOST': 'ircs-native-key-value',
        'APP_IDENTITY_JWT_SECRET': password,
        'IRCS_GATEWAY_IDENTITY_VERIFICATION_KEY': os.environ['CI_GATEWAY_VERIFICATION_KEY'],
        'APP_OPS_SERVICE_TOKEN': password,
        'MANAGEMENT_OTLP_METRICS_EXPORT_ENABLED': 'false', 'MANAGEMENT_TRACING_EXPORT_ENABLED': 'false',
        'MANAGEMENT_OPENTELEMETRY_TRACING_SAMPLER': 'always-off',
        'SPRING_ELASTICSEARCH_URIS': 'http://ircs-native-search:9200',
        'APP_CREDENTIAL_SERVICE_TOKEN': password, 'APP_CREDENTIAL_INITIALIZER_ENABLED': 'false',
        'APP_TASK_SCHEDULER_ENABLED': 'false', 'APP_TASK_MEDIA_REQUEST_ENABLED': 'false',
        'APP_TASK_DEFAULT_SEED_ENABLED': 'false', 'APP_MAGNET_AUTO_SEARCH_ENABLED': 'false',
        'APP_SCRAPER_TREND_SYNC_ENABLED': 'false', 'APP_SCRAPER_TREND_DISCOVERY_ENABLED': 'false',
        'APP_TASK_CATALOG_DISCOVERY_ENABLED': 'false', 'APP_METADATA_CATALOG_ENABLED': 'false',
        'APP_STORAGE_R2_WORK_QUEUE_WORKER_ENABLED': 'false',
        'OPS_ALERT_NOTIFICATION_MAIL_ENABLED': 'false', 'APP_OPS_MAINTENANCE_NOTIFICATION_MAIL_ENABLED': 'false',
        'APP_TASK_TREND_DISCOVERY_ENABLED': 'false', 'APP_MAIL_ENABLED': 'false',
        'APP_CONTENT_RESOLVER_PRESET_SEED_ENABLED': 'false',
    }
    common.update(values)
    if service == 'ircs-api-gateway':
        common['IRCS_GATEWAY_IDENTITY_SIGNING_KEY'] = os.environ['CI_GATEWAY_SIGNING_KEY']
    args = ['run', '-d', '--name', container_name, '--network', 'ircs-native-consumers',
            '-p', f'127.0.0.1:{listen_port}:8080', '--memory', '1g']
    for key, value in common.items():
        args += ['-e', f'{key}={value}']
    docker(*args, image_refs[service] if baseline else image(service), '-Xmx384m')

    def ready():
        state = json.loads(docker('inspect', '--format', '{{json .State}}', container_name))
        if not state['Running']:
            raise RuntimeError(f'{service} exited before readiness: exit code {state["ExitCode"]}')
        return request('/actuator/health/readiness')['status'] == 'UP'

    wait_for(f'{service} health', ready)
    expected_version = module_versions[service] if baseline else version_for(service)
    assert request('/actuator/info')['build']['version'] == expected_version, service
    with urlopen(f'http://127.0.0.1:{listen_port}/actuator/prometheus', timeout=5) as response:
        metrics = response.read().decode()
    maxima = re.findall(r'^(?:hikaricp_connections_max|jdbc_connections_max)(?:\{[^\n]*\})? ([\d.]+)', metrics, re.M)
    assert maxima or service == 'ircs-content-safety-service', (service, 'Missing datasource pool metrics')
    assert all(float(value) == 2 for value in maxima), (service, maxima)
    if service != 'ircs-api-gateway':
        gateway_envelope_probe()


def stop(container_name='ircs-native-consumer'):
    subprocess.run(['docker', 'stop', '--time', '10', container_name], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    result = subprocess.run(['docker', 'logs', container_name], check=False, text=True, capture_output=True)
    logs = result.stdout + result.stderr
    if result.returncode == 0:
        print('\n'.join(logs.splitlines()[-60:]), flush=True)
    subprocess.run(['docker', 'rm', '-f', container_name], check=False, stdout=subprocess.DEVNULL)
    return [failure for failure in ('UnsupportedFeatureError', 'NumberFormatException', 'Unknown redis exception',
                                    'Redis command timed out', 'Invalid runtime queue claim response')
            if failure in logs]


def gateway_forwarding_probe(backend):
    global current_service, current_port
    try:
        start('ircs-api-gateway', {
            'APP_GATEWAY_OPS_BASE_URL': 'http://ircs-native-consumer:8080',
            'APP_GATEWAY_IDENTITY_BASE_URL': 'http://ircs-native-consumer:8080',
            'APP_GATEWAY_OPS_SERVICE_TOKEN': password,
        }, container_name='ircs-native-gateway', listen_port=18081)
        if backend == 'ircs-ops-service':
            path = '/api/v1/ops/runtime-dlq?sampleLimit=0'
            assert isinstance(request(path, authenticated=True), list)
            try:
                request(path)
            except HTTPError as error:
                assert error.code == 401
            else:
                raise AssertionError('Gateway must reject unauthenticated ops access')
            try:
                request(path + '&token=' + admin_authorization.removeprefix('Bearer '))
            except HTTPError as error:
                assert error.code == 401
            else:
                raise AssertionError('Query credentials must not authenticate an API request')
            if 'ircs-api-gateway' in selected_services:
                gateway_mcp_probe()
        else:
            for path in ('/api/v1/auth/pow', '/api/portal/auth/pow'):
                challenge = request(path)
                assert challenge.get('id') and challenge.get('scope'), challenge
        print(f'Native Gateway -> {backend}: signed upstream request and authorization verified.', flush=True)
    finally:
        failures = stop('ircs-native-gateway')
        current_service, current_port = backend, 18080
        assert not failures, failures


def gateway_mcp_probe():
    endpoint = f'http://127.0.0.1:{current_port}/api/v1/mcp'
    protocol = '2025-11-25'

    def rpc(message, token=None, origin=None):
        headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json',
                   'MCP-Protocol-Version': protocol}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        if origin:
            headers['Origin'] = origin
        payload = json.dumps({'jsonrpc': '2.0', **message}).encode()
        try:
            with urlopen(Request(endpoint, data=payload, headers=headers), timeout=8) as response:
                body = response.read()
                return response.status, json.loads(body) if body else None
        except HTTPError as error:
            return error.code, None

    init = {'id': 1, 'method': 'initialize', 'params': {'protocolVersion': protocol, 'capabilities': {},
                                                      'clientInfo': {'name': 'native-smoke', 'version': '1'}}}
    assert rpc(init)[0] == 401, 'MCP initialize requires an admin credential'
    token = request('/api/v1/auth/api-tokens', {'name': 'native-mcp-smoke'}, authenticated=True)
    try:
        secret = token['token']
        assert rpc(init, secret, 'https://untrusted.example.invalid')[0] == 403, 'MCP must check Origin'
        status, initialized = rpc(init, secret)
        assert status == 200 and initialized['result']['serverInfo']['name'] == 'ircs-admin'
        assert initialized['result']['protocolVersion'] == protocol
        assert rpc({'method': 'notifications/initialized'}, secret)[0] == 202
        status, listed = rpc({'id': 2, 'method': 'tools/list'}, secret)
        names = {tool['name'] for tool in listed['result']['tools']}
        assert status == 200 and {'ircs_runtime_dlq_list', 'ircs_raw_video_reenrich',
                                  'ircs_collection_task_start'} <= names, 'MCP should expose site operations'
        status, response = rpc({'id': 3, 'method': 'tools/call', 'params': {
            'name': 'ircs_runtime_dlq_list', 'arguments': {'query': {'sampleLimit': 0}}}}, secret)
        assert status == 200, 'MCP tool transport must return a JSON-RPC response'
        result = response['result']
        assert not result.get('isError', False) and result['structuredContent']['status'] == 200
        assert isinstance(result['structuredContent']['data'], list), 'MCP tool must reach the real ops backend'
    finally:
        revoke = Request(f'http://127.0.0.1:{current_port}/api/v1/auth/api-tokens/{token["id"]}',
                         method='DELETE', headers={'Authorization': admin_authorization})
        with urlopen(revoke, timeout=5) as response:
            assert response.status == 204
    assert rpc(init, secret)[0] == 401, 'A revoked PAT must stop working for MCP'
    print('Native MCP initialize, authorization, tool listing and signed admin requests verified.', flush=True)


def runtime_queue_buffer_probe():
    task_type = 'normalization.llm-cleaning'
    prefix = 'ircs:work:v1:' + task_type
    task_id = 'native-buffer-probe'
    task_key = prefix + ':task:' + task_id
    now = str(int(time.time() * 1000))
    docker('exec', 'ircs-native-key-value', 'valkey-cli', 'HSET', task_key,
           'taskType', task_type, 'taskId', task_id, 'submissionId', 'native-smoke',
           'aggregateId', 'native-smoke', 'version', 'native-smoke', 'status', 'PERMANENT_FAILURE',
           'attempt', '1', 'createdAt', now, 'updatedAt', now)
    subprocess.run(['docker', 'exec', '-i', 'ircs-native-key-value', 'valkey-cli', '-x', 'HSET', task_key, 'payload'],
                   input='n' * (2 * 1024 * 1024), text=True, check=True, stdout=subprocess.DEVNULL)
    docker('exec', 'ircs-native-key-value', 'valkey-cli', 'ZADD', prefix + ':dlq', now, task_id)
    pending_ids = ['native-probe-pending-' + str(index) for index in range(3)]
    inflight_ids = ['native-probe-inflight-' + str(index) for index in range(2)]
    for item in pending_ids:
        docker('exec', 'ircs-native-key-value', 'valkey-cli', 'ZADD', prefix + ':pending', now, item)
    for item in inflight_ids:
        docker('exec', 'ircs-native-key-value', 'valkey-cli', 'ZADD', prefix + ':inflight', str(int(now) + 3600000), item)
    try:
        for _ in range(10):
            queues = request('/api/v1/ops/runtime-dlq?sampleLimit=1', authenticated=True)
            result = next(queue for queue in queues if queue['taskType'] == task_type)
            assert (result['pending'], result['inflight'], result['dlq']) == (3, 2, 1), result
            assert len(result['samples']) == 1 and result['samples'][0]['taskId'] == task_id, result
            time.sleep(2)
        print('Native 384 MiB heap: repeated 2 MiB queue reads preserved exact counts and buffer cleanup.', flush=True)
    finally:
        docker('exec', 'ircs-native-key-value', 'valkey-cli', 'ZREM', prefix + ':pending', *pending_ids)
        docker('exec', 'ircs-native-key-value', 'valkey-cli', 'ZREM', prefix + ':inflight', *inflight_ids)
        docker('exec', 'ircs-native-key-value', 'valkey-cli', 'ZREM', prefix + ':dlq', task_id)
        docker('exec', 'ircs-native-key-value', 'valkey-cli', 'DEL', task_key)


def gateway_config_cache_probe():
    cache_key = 'ircs:system-config:v1:security.jwt.iat-floor'
    docker('exec', 'ircs-native-postgres', 'psql', '-U', 'ircs', '-d', 'ircs', '-v', 'ON_ERROR_STOP=1', '-c',
           "INSERT INTO system_configs(id,created_at,updated_at,version,config_key,config_value) "
           "VALUES(gen_random_uuid(),now(),now(),1,'security.jwt.iat-floor','0') "
           "ON CONFLICT(config_key) DO UPDATE SET config_value='0'")

    def status():
        try:
            request('/api/v1/ops/runtime-dlq?sampleLimit=0', authenticated=True)
            return 200
        except HTTPError as error:
            return error.code

    def database_loads():
        with urlopen('http://127.0.0.1:18080/actuator/prometheus', timeout=5) as response:
            lines = response.read().decode().splitlines()
        return sum(float(line.rsplit(' ', 1)[1]) for line in lines
                   if line.startswith('ircs_system_config_cache_requests_total{')
                   and 'category="security"' in line and 'level="L3"' in line and 'outcome="load"' in line)

    before = database_loads()
    docker('exec', 'ircs-native-key-value', 'valkey-cli', 'SET', cache_key, str(int(time.time()) + 60), 'PX', '30000')
    actual_status = status()
    assert actual_status == 401, f'A shared revocation must reject the old token: expected 401, got {actual_status}'
    docker('exec', 'ircs-native-key-value', 'valkey-cli', 'SET', cache_key, '0', 'PX', '30000')
    # The configured upstream is intentionally unavailable. Reaching its 502
    # response proves authorization passed after observing the updated L2 value.
    actual_status = status()
    assert actual_status == 502, (
        f'A newer shared value must be observed without waiting for L1 expiry: expected 502, got {actual_status}')
    assert database_loads() == before, 'L2 hits must not load database configuration'
    docker('exec', 'ircs-native-key-value', 'valkey-cli', 'DEL', cache_key)
    for attempt in range(5):
        actual_status = status()
        assert actual_status == 502, (
            f'Cold-cache authorization {attempt + 1} must reach the unavailable upstream: '
            f'expected 502, got {actual_status}')
    assert database_loads() == before + 1, 'One cold miss must fill L2 for subsequent authorizations'
    remaining_ttl = int(docker('exec', 'ircs-native-key-value', 'valkey-cli', 'PTTL', cache_key))
    assert 0 < remaining_ttl <= 30000, remaining_ttl
    print('Native JWT cache: shared revocation observed, hot authorizations used no L3 reads, one cold miss loaded once.', flush=True)


def ingestion_round_trip():
    episode_count = 513
    episodes = [{'name': f'EP{n:03d}', 'url': f'https://media.example/episode/{n}.m3u8?quality=hd'}
                for n in range(1, episode_count + 1)]
    item = {'video': {'sourceVid': 'native-smoke', 'sourceHash': 'native-smoke-source',
                      'dataHash': 'native-smoke-version', 'title': 'Native 消费验证',
                      'playlists': [
                          {'name': ' Native fixture ', 'episodes': episodes},
                          {'name': '  Native fixture  ', 'episodes': [
                              {'name': 'Bonus', 'url': 'https://media.example/episode/bonus.m3u8?quality=hd'}]},
                      ]},
            'forceIngest': False}

    def publish(routing_key, payload):
        result = request('/api/exchanges/%2F/amq.default/publish', {
            'routing_key': routing_key, 'properties': {'content_type': 'application/json', 'delivery_mode': 2},
            'payload': json.dumps(payload, ensure_ascii=False), 'payload_encoding': 'string'}, broker=True)
        assert result['routed'] is True

    def database(statement):
        return docker('exec', 'ircs-native-postgres', 'psql', '-U', 'ircs', '-d', 'ircs', '-Atc', statement)

    def persisted():
        return database("select count(*) from raw_videos where source_hash='native-smoke-source'") == '1'

    def expected_playlist():
        record = json.loads(database("""
            select json_build_object('playlists',count(distinct p.id),'episodes',count(e.id),
                'domains',count(distinct e.source_domain_id),
                'mainEpisodes',count(*) filter (where p.name='Native fixture'),
                'lastEpisode',count(*) filter (where p.name='Native fixture' and e.name='EP513'
                    and e.url='/episode/513.m3u8?quality=hd'),
                'bonusEpisode',count(*) filter (where p.name='Native fixture (2)' and e.name='Bonus'
                    and e.url='/episode/bonus.m3u8?quality=hd'))
              from raw_videos rv
              join playlists p on p.video_id=rv.id
              join episodes e on e.playlist_id=p.id
              join source_domains sd on sd.id=e.source_domain_id
             where rv.source_hash='native-smoke-source' and sd.domain_value='https://media.example'
            """))
        return record == {'playlists': 2, 'episodes': episode_count + 1, 'domains': 1,
                          'mainEpisodes': episode_count, 'lastEpisode': 1, 'bonusEpisode': 1}

    def handed_off():
        pending = docker('exec', 'ircs-native-key-value', 'valkey-cli', 'zcard',
                         'ircs:work:v1:pipeline.normalize-video:pending')
        return pending == '1' and queue('q.ingest.video')['messages'] == 0 and queue('q.process.playlist_sync')['messages'] == 0

    publish('q.ingest.video', item)
    wait_for('Native PostgreSQL persistence', persisted)
    wait_for('confirmed playlist consumption and normalization handoff', handed_off)
    wait_for('complete multi-batch playback resources', expected_playlist)
    wait_for('first ingestion acknowledgement', lambda: queue('q.ingest.video').get('message_stats', {}).get('ack', 0) > 0)
    acknowledgements = queue('q.ingest.video')['message_stats']['ack']
    publish('q.ingest.video', item)
    wait_for('duplicate ingestion acknowledgement', lambda: queue('q.ingest.video').get('message_stats', {}).get('ack', 0) > acknowledgements)
    wait_for('duplicate message acknowledgement', handed_off)
    wait_for('deduplicated playback resources', expected_playlist)
    playlist_queue = 'q.process.playlist_sync'
    playlist_ack = queue(playlist_queue).get('message_stats', {}).get('ack', 0)
    video_id = database("select id from raw_videos where source_hash='native-smoke-source'")
    publish(playlist_queue, {'videoId': video_id, 'sourceHash': 'native-smoke-source',
                             'dataHash': 'obsolete-fixture-version', 'playlists': []})
    wait_for('stale playlist acknowledgement', lambda: queue(playlist_queue).get('message_stats', {}).get('ack', 0) > playlist_ack)
    assert expected_playlist(), 'An obsolete message must not erase the latest playable resources'
    assert persisted()
    assert queue('q.ingest.video.dlq')['messages'] == 0
    assert queue('q.process.playlist_sync.dlq')['messages'] == 0
    print('Native ingestion persisted 513 main episodes and one bonus episode on separately named playlists, '
          'reused the media domain, ignored a stale playlist message and deduplicated normalization work.', flush=True)


def normalization_round_trip():
    import uuid

    raw_id = str(uuid.uuid4())
    version = 'native-normalization-v1'
    source_hash = 'native-normalization-' + raw_id
    metadata = json.dumps({'title': '國王的演講', 'description': '音楽與繁體國語', 'year': '2010'}, ensure_ascii=False)
    docker('exec', 'ircs-native-postgres', 'psql', '-U', 'ircs', '-d', 'ircs', '-v', 'ON_ERROR_STOP=1', '-c',
           "INSERT INTO raw_videos(id,created_at,updated_at,version,source_vid,source_hash,data_hash,title,description,"
           "raw_metadata,normalization_status,enrichment_status,aggregation_status) VALUES('" + raw_id + "',now(),now(),0,"
           "'native-normalization','" + source_hash + "','" + version + "','國王的演講','音楽與繁體國語','"
           + metadata.replace("'", "''") + "'::jsonb,'PENDING','PENDING','PENDING')")
    task_type = 'pipeline.normalize-video'
    task_id = task_type + ':' + raw_id + ':' + version
    prefix = 'ircs:work:v1:' + task_type
    task_key = prefix + ':task:' + task_id
    now = str(int(time.time() * 1000))
    docker('exec', 'ircs-native-key-value', 'valkey-cli', 'HSET', task_key,
           'taskType', task_type, 'taskId', task_id, 'submissionId', 'native-normalization-' + raw_id,
           'aggregateId', raw_id, 'version', version, 'payload', '{}', 'status', 'PENDING',
           'attempt', '0', 'attemptCycleStart', '0', 'createdAt', now, 'updatedAt', now, 'dueAt', now,
           'ownerId', '', 'visibleAt', '', 'lastError', '')
    docker('exec', 'ircs-native-key-value', 'valkey-cli', 'ZADD', prefix + ':pending', now, task_id)

    def consumed():
        status = docker('exec', 'ircs-native-key-value', 'valkey-cli', 'HGET', task_key, 'status')
        error = docker('exec', 'ircs-native-key-value', 'valkey-cli', 'HGET', task_key, 'lastError')
        assert not error, 'Native normalization task failed: ' + error
        return status == 'SUCCESS'

    wait_for('Native normalization consumed actual Chinese/Japanese text', consumed)
    row = json.loads(docker('exec', 'ircs-native-postgres', 'psql', '-U', 'ircs', '-d', 'ircs', '-Atc',
                            "select json_build_object('status',normalization_status,'title',title,'description',description) "
                            "from raw_videos where id='" + raw_id + "'"))
    assert row['status'] == 'READY', 'Native normalization did not persist READY'
    assert row['title'] == '国王的演讲', 'Native title conversion did not use the expected dictionaries'
    assert '音乐' in row['description'], 'Native Japanese variant conversion failed'
    enrich_key = 'ircs:work:v1:pipeline.enrich-metadata:task:pipeline.enrich-metadata:' + raw_id + ':' + version
    aggregation_key = 'ircs:work:v1:aggregation.raw-video:task:raw_video:' + raw_id
    assert docker('exec', 'ircs-native-key-value', 'valkey-cli', 'HGET', enrich_key, 'status') == 'PENDING', (
        'Normalization must hand off this version to authority enrichment')
    assert docker('exec', 'ircs-native-key-value', 'valkey-cli', 'EXISTS', aggregation_key) == '0', (
        'Normalization must wait for the authority decision before aggregation')
    print('Native normalization: text conversion and exclusive authority handoff verified.', flush=True)
    return raw_id, aggregation_key


def authority_handoff_probe(raw_id, aggregation_key):
    global current_service, current_port
    try:
        start('ircs-metadata-worker', {
            'APP_METADATA_TMDB_ENABLED': 'false', 'APP_METADATA_IMDB_ENABLED': 'false',
            'APP_METADATA_DOUBAN_ENABLED': 'false', 'APP_METADATA_RT_ENABLED': 'false',
        }, container_name='ircs-native-metadata-handoff', listen_port=18081)

        def finalized():
            queued = docker('exec', 'ircs-native-key-value', 'valkey-cli', 'HGET', aggregation_key, 'payload')
            if not queued:
                return False
            payload = json.loads(queued)
            assert payload['reason'] == 'metadata-immediate-finalized'
            status = docker('exec', 'ircs-native-postgres', 'psql', '-U', 'ircs', '-d', 'ircs', '-Atc',
                            "select enrichment_status from raw_videos where id='" + raw_id + "'")
            return status == 'PERMANENT_FAILURE'

        wait_for('Native authority decision precedes aggregation', finalized)
        print('Native authority stage: terminal source-only decision triggered aggregation after normalization.', flush=True)
    finally:
        failures = stop('ircs-native-metadata-handoff')
        current_service, current_port = 'ircs-normalization-worker', 18080
        assert not failures, failures


def aggregation_evaluation_probe():
    import uuid

    def table_counts():
        result = docker('exec', 'ircs-native-postgres', 'psql', '-U', 'ircs', '-d', 'ircs',
                        '-v', 'ON_ERROR_STOP=1', '-Atc',
                        'select (select count(*) from unified_videos), '
                        '(select count(*) from raw_videos), '
                        '(select count(*) from raw_video_unified_video)')
        counts = tuple(int(value) for value in result.split('|'))
        assert len(counts) == 3, 'Aggregation fixture count query must return three counts'
        return counts

    def evaluate(raw_ids, authenticated):
        headers = {'Content-Type': 'application/json'}
        if authenticated:
            headers.update({'X-IRCS-SERVICE-ID': 'native-aggregation-smoke',
                            'X-IRCS-SERVICE-TOKEN': password,
                            'X-IRCS-SERVICE-SCOPES': 'aggregation:maintenance'})
        payload = json.dumps({'rawVideoIds': raw_ids}).encode()
        try:
            with urlopen(Request(f'http://127.0.0.1:{current_port}/internal/v1/aggregation/evaluate',
                                 data=payload, headers=headers, method='POST'), timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            status = error.code
            error.close()
            return status, None

    raw_id = str(uuid.uuid4())
    before = table_counts()
    try:
        status, _ = evaluate([raw_id], False)
        assert status == 401, 'Aggregation evaluation must reject missing internal authentication'
        for raw_ids in ([raw_id], [raw_id, raw_id]):
            status, result = evaluate(raw_ids, True)
            assert status == 200, 'Authenticated aggregation evaluation must succeed'
            assert result.get('scope') == 'SNAPSHOT_ONLY', 'Evaluation must explicitly remain snapshot-only'
            assert result.get('autoUnifiedMergeEnabled') is False, 'Automatic unified merge must default to disabled'
            decisions = result.get('decisions', [])
            assert len(decisions) == 1, 'Evaluation must deduplicate raw UUIDs'
            assert decisions[0].get('rawVideoId') == raw_id, 'Evaluation must preserve the requested raw UUID'
            assert decisions[0].get('decision') == 'MISSING', 'Disposable random raw UUID must remain missing'
        status, _ = evaluate([], True)
        assert status == 400, 'Native request validation must reject an empty raw UUID list'
    finally:
        assert table_counts() == before, 'Read-only evaluation must preserve raw, unified and binding counts'
    print('Native aggregation evaluation: internal authentication, snapshot DTOs, deduplication, validation and read-only counts verified.',
          flush=True)


def magnet_search_round_trip():
    global current_service, current_port
    import uuid

    unified_id, provider_id, job_id = (str(uuid.uuid4()) for _ in range(3))
    provider_code = 'native_fixture_' + provider_id.replace('-', '')
    task_type = 'magnet.search'
    task_id = task_type + ':' + job_id
    prefix = 'ircs:work:v1:' + task_type
    task_key = prefix + ':task:' + task_id
    submission_id = 'native-magnet-' + job_id
    now = str(int(time.time() * 1000))
    visible_at = str(int(now) + 3600000)
    payload = json.dumps({'jobId': job_id, 'unifiedVideoId': unified_id, 'triggerType': 'ADMIN_MANUAL'})
    portal_fixture = 'ircs-native-magnet-portal'
    portal_port = 18083
    portal_started = False
    portal_detail = '/api/portal/movies/' + unified_id
    verify_portal = 'ircs-portal-service' in selected_services

    def portal_get(path):
        headers = signed_identity_headers(path)
        with urlopen(Request(f'http://127.0.0.1:{portal_port}' + path, headers=headers), timeout=5) as response:
            return response.headers, json.load(response)

    def sql(statement, output=False):
        return docker('exec', 'ircs-native-postgres', 'psql', '-U', 'ircs', '-d', 'ircs',
                      '-v', 'ON_ERROR_STOP=1', '-Atc' if output else '-c', statement)

    def redis(*args):
        return docker('exec', 'ircs-native-key-value', 'valkey-cli', *args)

    def queue_state():
        fields = ('status', 'ownerId', 'submissionId', 'attempt', 'dueAt', 'visibleAt',
                  'createdAt', 'updatedAt', 'payload')
        state = json.loads(redis('--json', 'HMGET', task_key, *fields))
        return (dict(zip(fields, state)),
                tuple(redis('ZSCORE', prefix + ':' + lane, task_id) for lane in ('pending', 'inflight', 'dlq')),
                tuple(redis('ZCARD', prefix + ':' + lane) for lane in ('pending', 'inflight', 'dlq')))

    # This database and Valkey are the workflow's disposable containers. Disable every
    # seeded network provider before any work can resolve the enabled-provider cache.
    sql("UPDATE magnet_providers SET enabled=false; "
        "UPDATE system_configs SET config_value='false' WHERE config_key IN "
        "('app.magnet.auto-search.enabled','app.magnet.real-provider.enabled'); "
        "INSERT INTO unified_videos(id,created_at,updated_at,version,title,\"year\",season,category_code,"
        "imdb_id,metadata_status,content_visibility) VALUES('" + unified_id + "',now(),now(),0,"
        "'IRCS dev-safe fixture','2024',1,'series','tt1234567','SYNCED','PUBLIC'); "
        "INSERT INTO magnet_providers(id,code,name,provider_type,base_url,enabled,priority,"
        "supported_external_ids,min_delay_ms,max_delay_ms,auto_approve_allowed) VALUES('" + provider_id + "','"
        + provider_code + "','Native smoke fixture','FIXTURE','https://native-smoke.invalid',true,0,"
        "'[\"IMDB\",\"TITLE_YEAR\"]'::jsonb,0,0,true); "
        "INSERT INTO magnet_search_jobs(id,version,unified_video_id,trigger_type,status) VALUES('"
        + job_id + "',0,'" + unified_id + "','ADMIN_MANUAL','PENDING')")
    try:
        # Keep one synthetic claim far from expiry while the real API republishes
        # this same durable job. An unconditional shared submit would reset it.
        redis('HSET', task_key, 'taskType', task_type, 'taskId', task_id, 'submissionId', submission_id,
              'aggregateId', unified_id, 'version', 'ADMIN_MANUAL', 'payload', payload, 'status', 'PROCESSING',
              'ownerId', 'native-magnet-protected-claim', 'attempt', '2', 'attemptCycleStart', '0',
              'dlqReplayCount', '0', 'createdAt', now, 'updatedAt', now, 'dueAt', now,
              'visibleAt', visible_at, 'lastError', '')
        redis('ZADD', prefix + ':inflight', visible_at, task_id)
        before = queue_state()
        path = '/api/v1/magnets/search/unified/' + unified_id
        for _ in range(2):
            result = request(path, {}, authenticated=True)
            assert result.get('id') == job_id, 'Duplicate Native magnet submission created a second job'
            assert queue_state() == before, 'Duplicate Native magnet submission reset the protected queue claim'

        # Release only the probe-owned claim; actual claim/lease/processing/completion
        # now run through the Native worker and its short database transactions.
        redis('ZREM', prefix + ':inflight', task_id)
        redis('HSET', task_key, 'status', 'PENDING', 'ownerId', '', 'attempt', '0', 'visibleAt', '')
        redis('ZADD', prefix + ':pending', now, task_id)

        def consumed():
            status = redis('HGET', task_key, 'status')
            error = redis('HGET', task_key, 'lastError')
            assert not error, 'Native magnet task failed: ' + error
            assert status != 'PERMANENT_FAILURE', 'Native magnet task entered the DLQ'
            return status == 'SUCCESS'

        wait_for('Native magnet queue consumption', consumed)
        final, membership, _ = queue_state()
        assert final['submissionId'] == submission_id and final['attempt'] == '1', \
            'Native magnet worker must preserve the submission and complete on its first real claim'
        assert membership == ('', '', ''), 'Completed Native magnet task must leave every queue lane'
        result = json.loads(sql(
            "select json_build_object('job',(select row_to_json(j) from magnet_search_jobs j where id='" + job_id + "'),"
            "'jobCount',(select count(*) from magnet_search_jobs where unified_video_id='" + unified_id + "'),"
            "'runs',(select coalesce(json_agg(r), '[]'::json) from magnet_provider_runs r where job_id='" + job_id + "'),"
            "'links',(select coalesce(json_agg(l), '[]'::json) from magnet_links l where unified_video_id='" + unified_id + "'))",
            output=True))
        job, runs, links = result['job'], result['runs'], result['links']
        assert result['jobCount'] == 1, 'Native magnet duplicate submission must preserve one durable job'
        assert job['status'] == 'SUCCESS' and job['finished_at'], 'Native magnet job must persist SUCCESS'
        assert job['provider_codes'] == [provider_code], 'Native magnet must run only its disposable fixture provider'
        assert len(runs) == 2 and {run['external_id_type']: run['external_id_value'] for run in runs} == {
            'IMDB': 'tt1234567', 'TITLE_YEAR': 'IRCS dev-safe fixture S01 2024'}, \
            'Native magnet must execute both external-ID and season/title/year queries'
        assert all(run['status'] == 'SUCCESS' and run['provider_code'] == provider_code
                   and run['candidate_count'] == 1 and run['accepted_count'] == 1
                   and run['request_url'].startswith('fixture://') for run in runs), \
            'Native magnet provider runs must durably persist both fixture results'
        assert job['total_candidates'] == job['accepted_count'] == len(links) == 2, \
            'Native magnet must persist exactly two accepted fixture candidates'
        assert all(link['status'] == 'CANDIDATE' and link['provider_code'] == provider_code
                   and link['provider_evidence'].get('identityDisposition') == 'CANDIDATE'
                   and link['provider_evidence'].get('mode') == 'fixture' for link in links), \
            'Uncorroborated Native fixture results must remain valid CANDIDATE links even with provider auto-approval enabled'
        assert all(re.fullmatch(r'[0-9A-F]{40}', link['info_hash']) for link in links), \
            'Native magnet info hashes must use canonical uppercase hexadecimal'
        assert all('xt=urn:btih:' + link['info_hash'].lower() in link['magnet_uri'].lower() for link in links), \
            'Native magnet URI must encode the same hash, allowing equivalent hexadecimal letter case'
        assert all(link['provider_evidence']['sourceTrackerCount'] == 0
                   and 'tr' not in parse_qs(urlsplit(link['magnet_uri']).query) for link in links), \
            'Generated public trackers must stay out of source rows'
        queue_path = '/api/v1/magnets/links?status=CANDIDATE&size=1&page='
        first = request(queue_path + '0', authenticated=True)
        last = request(queue_path + '1', authenticated=True)
        assert first['page']['totalElements'] == 2 and not first['page']['last'] and last['page']['last']
        assert {first['content'][0]['id'], last['content'][0]['id']} == {link['id'] for link in links}

        delivery_path = '/api/v1/magnets/unified/' + unified_id
        status_path = delivery_path + '/links/' + first['content'][0]['id'] + '/status'
        assert request(delivery_path, authenticated=True) == [], 'Unreviewed links must stay out of delivery'
        if verify_portal:
            magnet_service, magnet_port = current_service, current_port
            portal_started = True
            try:
                start('ircs-portal-service', {'APP_MAGNET_SERVICE_TOKEN': password,
                                              'APP_GATEWAY_MAGNET_BASE_URL': 'http://ircs-native-consumer:8080'},
                      container_name=portal_fixture, listen_port=portal_port)
            finally:
                current_service, current_port = magnet_service, magnet_port
            headers, movie = portal_get(portal_detail + '?includeMagnets=false')
            assert headers['X-IRCS-Detail-Mode'] == 'base' and movie['magnets'] == []
            headers, links_before = portal_get(portal_detail + '/magnets')
            assert 'no-store' in headers['Cache-Control'] and links_before == []
            internal_path = '/internal/v1/magnets/unified/' + unified_id + '/approved'
            try:
                request(internal_path)
            except HTTPError as error:
                assert error.code == 401, 'The internal magnet route must require a caller token and scope'
            else:
                raise AssertionError('Unauthenticated request reached the internal magnet route')
        approved = request(status_path, {'status': 'APPROVED'}, authenticated=True, method='PUT')
        assert approved['status'] == 'APPROVED'
        assert approved['approvalEvidence']['origin'] == 'MANUAL'
        delivered = request(delivery_path, authenticated=True)
        assert [link['id'] for link in delivered] == [approved['id']]
        trackers = parse_qs(urlsplit(delivered[0]['magnetUri']).query).get('tr', [])
        assert trackers and len(set(trackers)) == delivered[0]['trackerCount']
        if verify_portal:
            headers, live_links = portal_get(portal_detail + '/magnets')
            assert 'no-store' in headers['Cache-Control']
            assert [link['id'] for link in live_links] == [approved['id']]
            assert live_links[0]['link'] == delivered[0]['magnetUri']
            assert 'approvalEvidence' not in live_links[0], 'Public magnet projection must omit audit evidence'
            headers, detail = portal_get(portal_detail)
            assert 'no-store' in headers['Cache-Control'] and detail['magnets'] == live_links
        request(status_path, {'status': 'HIDDEN'}, authenticated=True, method='PUT')
        assert request(delivery_path, authenticated=True) == [], 'Hiding must evict the approved link'
        if verify_portal:
            assert portal_get(portal_detail + '/magnets')[1] == [], 'Portal must stop delivering the hidden link'
            print('Native portal: base detail, scoped magnet delivery, Tracker parity and review freshness verified.',
                  flush=True)

        def pool_released():
            state = json.loads(sql(
                "select json_build_object('connections',count(*),'transactions',count(*) filter (where xact_start is not null)) "
                "from pg_stat_activity where application_name='native-magnet-smoke'", output=True))
            assert 1 <= state['connections'] <= 2, 'Native magnet must stay within its two-connection pool'
            return state['transactions'] == 0

        wait_for('Native magnet database transactions released', pool_released)
        assert request('/actuator/health/readiness')['status'] == 'UP', 'Native magnet must remain healthy after work'
        print('Native magnet: signed duplicate publishing preserved claim ownership; real queue consumption, '
              'short transactions, candidate pagination, review and cached delivery verified with a two-connection pool.',
              flush=True)
    finally:
        for lane in ('pending', 'inflight', 'dlq'):
            redis('ZREM', prefix + ':' + lane, task_id)
        redis('DEL', task_key)
        sql("DELETE FROM unified_videos WHERE id='" + unified_id + "'; "
            "DELETE FROM magnet_providers WHERE id='" + provider_id + "'")
        if portal_started:
            assert not stop(portal_fixture), 'Native portal magnet fixture emitted a transport error'


def main():
    cases = [
        ('ircs-ingestion-worker', 'APP_INGESTION_LISTENER_ENABLED', ['q.ingest.video', 'q.process.playlist_sync']),
        ('ircs-content-service', 'APP_CONTENT_LISTENER_ENABLED', ['q.storage.image_unlink']),
        ('ircs-interaction-service', 'APP_INTERACTION_LISTENER_ENABLED', ['q.interaction.watch_progress']),
    ]
    try:
        for service, flag, queues in cases:
            if service not in selected_services:
                continue
            for enabled in ('false', 'true'):
                start(service, {flag: enabled})
                if enabled == 'true':
                    wait_for(f'{service} consumers enabled', lambda: all(queue(q)['consumers'] > 0 for q in queues))
                    if service == 'ircs-ingestion-worker':
                        ingestion_round_trip()
                else:
                    wait_for(f'{service} consumers disabled', lambda: all(queue(q)['consumers'] == 0 for q in queues))
                print(f'{service}: runtime {flag}={enabled} verified', flush=True)
                assert not stop(), f'{service}: Native transport errors'
                wait_for('consumer shutdown', lambda: all(queue(q)['consumers'] == 0 for q in queues))
        checked = {case[0] for case in cases}
        if {'ircs-magnet-service', 'ircs-portal-service'} <= selected_services:
            checked.add('ircs-portal-service')
        failures = []
        for service in sorted(selected_services):
            if service in checked or service == 'ircs-migrator':
                continue
            values = {}
            if service == 'ircs-storage-service':
                values = {'APP_STORAGE_R2_ENABLED': 'true', 'APP_STORAGE_R2_ACCOUNT_ID': 'native-smoke',
                          'APP_STORAGE_R2_ACCESS_KEY': password, 'APP_STORAGE_R2_SECRET_KEY': password,
                          'APP_STORAGE_R2_ENDPOINT': 'http://127.0.0.1:9'}
            if service == 'ircs-ops-service':
                values['APP_OPS_RUNTIME_DLQ_REPLAY_WORKER_ENABLED'] = 'false'
            if service == 'ircs-api-gateway':
                values['APP_GATEWAY_OPS_BASE_URL'] = 'http://127.0.0.1:9'
            if service == 'ircs-aggregation-worker':
                values.update({'APP_AGGREGATION_INTERNAL_ACCESS_REQUIRE_TOKEN': 'true',
                               'APP_AGGREGATION_INTERNAL_ACCESS_TOKEN': password,
                               'APP_AGGREGATION_INTERNAL_ACCESS_REQUIRED_SCOPE': 'aggregation:maintenance',
                               'APP_AGGREGATION_WORK_QUEUE_WORKER_INITIAL_DELAY_MS': '3600000'})
            if service == 'ircs-magnet-service':
                values.update({'SPRING_PROFILES_ACTIVE': 'native-smoke', 'APP_MAGNET_FIXTURE_ENABLED': 'true',
                               'APP_MAGNET_SERVICE_TOKEN': password,
                               'APP_MAGNET_AUTO_SEARCH_ENABLED': 'false',
                               'APP_MAGNET_AUTO_SEARCH_INITIAL_DELAY_MS': '3600000',
                               'APP_MAGNET_RECOVERY_ENABLED': 'false', 'APP_MAGNET_REAL_PROVIDER_ENABLED': 'false',
                               'SPRING_DATASOURCE_URL': 'jdbc:postgresql://ircs-native-postgres:5432/ircs'
                                                        '?ApplicationName=native-magnet-smoke'})
            try:
                start(service, values)
                if service == 'ircs-aggregation-worker':
                    aggregation_evaluation_probe()
                if service == 'ircs-normalization-worker':
                    authority_input = normalization_round_trip()
                    if 'ircs-metadata-worker' in selected_services:
                        authority_handoff_probe(*authority_input)
                if service == 'ircs-magnet-service':
                    magnet_search_round_trip()
                if service == 'ircs-ops-service':
                    runtime_queue_buffer_probe()
                    gateway_forwarding_probe(service)
                if service == 'ircs-identity-service':
                    gateway_forwarding_probe(service)
                if service == 'ircs-api-gateway':
                    gateway_config_cache_probe()
                print(f'{service}: Native application startup and pool budget verified', flush=True)
            except Exception as error:
                # Docker startup exceptions may include command arguments containing this probe's token.
                detail = (str(error) if isinstance(error, AssertionError) else type(error).__name__) \
                    if service in ('ircs-aggregation-worker', 'ircs-magnet-service') else str(error)
                failures.append(f'{service}: {detail}')
                print(f'Native startup failed: {service}: {detail}', flush=True)
            finally:
                failures.extend(f'{service}: {error}' for error in stop())
        if 'ircs-magnet-service' in selected_services and 'ircs-migrator' in selected_services and 'ircs-magnet-service' in image_refs:
            service = 'ircs-magnet-service'
            try:
                start(service, {'APP_MAGNET_AUTO_SEARCH_ENABLED': 'false',
                                'APP_MAGNET_RECOVERY_ENABLED': 'false',
                                'APP_MAGNET_REAL_PROVIDER_ENABLED': 'false'}, baseline=True)
                assert request('/api/v1/magnets/unified/00000000-0000-0000-0000-000000000001',
                               authenticated=True) == []
                print('Baseline Native magnet reads the upgraded database for rollback.', flush=True)
            except Exception as error:
                failures.append(f'Magnet rollback: {type(error).__name__}')
            finally:
                failures.extend(f'Magnet rollback: {error}' for error in stop())
        # A changed gateway must exercise both forwarding contracts with unchanged
        # verified backend fixtures; their versions remain the ledger versions.
        if 'ircs-api-gateway' in selected_services:
            for backend in ('ircs-ops-service', 'ircs-identity-service'):
                if backend in selected_services:
                    continue
                values = {'APP_OPS_RUNTIME_DLQ_REPLAY_WORKER_ENABLED': 'false'} if backend == 'ircs-ops-service' else {}
                try:
                    start(backend, values)
                    gateway_forwarding_probe(backend)
                except Exception as error:
                    failures.append(f'{backend} baseline fixture: {error}')
                finally:
                    failures.extend(f'{backend} fixture: {error}' for error in stop())
        assert not failures, failures
    finally:
        stop()


if __name__ == '__main__':
    import sys
    if sys.argv[1:] == ['--requires-search-fixture']:
        print(str(requires_search_fixture()).lower())
    else:
        main()
