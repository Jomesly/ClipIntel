"""Official endpoint transport tests; no real network or credentials."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import gzip
import importlib
import importlib.util
import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from clipintel.integrations.http import ProviderError

KEY = 'fixture_youtube_key_never_live_123456789'
NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)


def module():
    name = 'clipintel.integrations.youtube_http'
    assert importlib.util.find_spec(name) is not None, 'Phase 3 bounded YouTube HTTP transport is missing'
    return importlib.import_module(name)


class Quota:
    def __init__(self):
        self.events = []
    def reserve(self, endpoint, now):
        reservation = SimpleNamespace(project_reference='fixture-project', id=str(len(self.events)))
        self.events.append(('reserve', reservation.id, endpoint))
        return reservation
    def record_attempt(self, reservation):
        self.events.append(('attempt', reservation.id))
    def finish(self, reservation, outcome):
        self.events.append(('finish', reservation.id, outcome))


def http(handler, *, key_store=None, quota=None, clock=None):
    transport = module()
    if key_store is None:
        from clipintel.integrations.youtube_secrets import MemoryYouTubeKeyStore
        key_store = MemoryYouTubeKeyStore()
        key_store.store_key(KEY, 'fixture-project')
    if quota is None:
        quota = Quota()
    client = transport.YouTubeHttp(key_store, quota, transport=httpx.MockTransport(handler), clock=clock or (lambda: NOW))
    return client, key_store, quota


def params():
    return {'part': 'snippet,contentDetails', 'id': 'UCfixture', 'maxResults': 50}


def test_fixed_url_private_key_header_safe_status_and_attempt_accounting(caplog, monkeypatch):
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:9876')
    seen = []
    def handle(request):
        seen.append(request)
        assert request.url.scheme == 'https' and request.url.host == 'www.googleapis.com'
        assert request.url.path == '/youtube/v3/channels' and request.method == 'GET'
        assert KEY not in str(request.url)
        assert request.headers['x-goog-api-key'] == KEY
        return httpx.Response(200, json={'items': []}, headers={'x-private-header': KEY})
    client, _, quota = http(handle)
    try:
        result = client.request('channels', params())
        assert result.data == {'items': []} and result.status_code == 200
        assert KEY not in repr(result) + json.dumps(result.headers) + json.dumps(client.status()) + caplog.text
        assert [row[0] for row in quota.events] == ['reserve', 'attempt', 'finish']
        assert quota.events[-1][-1] == 'success'
        assert len(seen) == 1
    finally:
        client.close()


@pytest.mark.parametrize('endpoint,query', [('https://evil.invalid/channels', {}), ('../videos', {}), ('search', {}),
    ('channels', {'key': KEY}), ('channels', {'access_token': KEY}), ('channels', {'host': 'evil.invalid'}),
    ('channels', {'id': KEY}), ('videos', {'maxResults': 51}), ('channels', {'id': 'x\r\nsecret'}),
    ('channels', {'id': ['unexpected']}), ('channels', {'id': 'x' * 4097})])
def test_endpoint_and_query_injection_rejected_before_quota_or_network(endpoint, query):
    def forbidden(request):
        pytest.fail('Invalid requests must not reach transport')
    client, _, quota = http(forbidden)
    try:
        with pytest.raises(ProviderError) as error:
            client.request(endpoint, query)
        assert error.value.code in ('endpoint', 'invalid_request')
        assert KEY not in str(error.value)
        assert not quota.events
    finally:
        client.close()


@pytest.mark.parametrize('addresses', [['127.0.0.1'], ['::1'], ['10.0.0.1'], ['169.254.1.2'],
    ['8.8.8.8', '127.0.0.1'], [], ['not-an-address'], ['::ffff:127.0.0.1']])
def test_dns_private_mixed_ipv6_or_invalid_addresses_rejected(addresses):
    def forbidden(request):
        pytest.fail('Unsafe DNS result must not reach socket transport')
    pinned = module().PinnedYouTubeTransport(resolver=lambda host, port: addresses,
                                            transport=httpx.MockTransport(forbidden))
    try:
        with pytest.raises(ProviderError) as error:
            pinned.handle_request(httpx.Request('GET', 'https://www.googleapis.com/youtube/v3/videos'))
        assert error.value.code == 'unsafe_address'
    finally:
        pinned.close()


def test_dns_is_pinned_to_numeric_address_and_rechecked_for_each_request():
    answers = iter([['8.8.8.8'], ['127.0.0.1']])
    seen = []
    def handle(request):
        seen.append(request)
        assert request.url.host == '8.8.8.8'
        assert request.headers['host'] == 'www.googleapis.com'
        assert request.extensions['sni_hostname'] == 'www.googleapis.com'
        return httpx.Response(200, json={})
    pinned = module().PinnedYouTubeTransport(resolver=lambda host, port: next(answers), transport=httpx.MockTransport(handle))
    request = httpx.Request('GET', 'https://www.googleapis.com/youtube/v3/videos')
    try:
        assert pinned.handle_request(request).status_code == 200
        with pytest.raises(ProviderError):
            pinned.handle_request(request)
        assert len(seen) == 1
    finally:
        pinned.close()


@pytest.mark.parametrize('url', ['http://www.googleapis.com/youtube/v3/videos',
    'https://evil.invalid/youtube/v3/videos', 'https://www.googleapis.com:444/youtube/v3/videos',
    'https://www.googleapis.com/youtube/v3/other', 'https://www.googleapis.com/youtube/v3/videos?key=bad'])
def test_pinned_transport_rejects_wrong_scheme_host_port_path_and_query_key(url):
    pinned = module().PinnedYouTubeTransport(resolver=lambda *args: ['8.8.8.8'],
                                            transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    try:
        with pytest.raises(ProviderError) as error:
            pinned.handle_request(httpx.Request('GET', url))
        assert error.value.code == 'endpoint'
    finally:
        pinned.close()


@pytest.mark.parametrize('status,body,code,retryable', [(302, {}, 'redirect', False),
    (400, {}, 'invalid_request', False), (401, {}, 'authentication', False),
    (403, {'error': {'errors': [{'reason': 'quotaExceeded'}]}}, 'quota_exceeded', True),
    (403, {'error': {'errors': [{'reason': 'keyInvalid'}]}}, 'forbidden', False),
    (404, {}, 'unavailable', False), (429, {}, 'rate_limited', True), (503, {}, 'provider_error', True)])
def test_error_classification_safe_body_and_nonblocking_retry(status, body, code, retryable):
    body['message'] = KEY
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(status, json=body, headers={'Retry-After': '7', 'Location': 'https://evil.invalid/'})
    client, _, quota = http(handler)
    try:
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == code and error.value.retryable is retryable
        assert KEY not in str(error.value) + repr(error.value) + json.dumps(client.status())
        assert len(calls) == 1  # Scheduler owns bounded retries; never follow redirects.
        assert quota.events[-1][-1] == code
        if status in (429, 503):
            assert error.value.retry_at >= NOW + timedelta(seconds=7)
        if code == 'quota_exceeded':
            assert error.value.retry_at == datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
    finally:
        client.close()


class Chunks(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
    def __iter__(self):
        yield from self.chunks


@pytest.mark.parametrize('body,encoding,code', [(b'not json', 'identity', 'invalid_response'),
    (b'[]', 'identity', 'invalid_response'), (b'{"x":NaN}', 'identity', 'invalid_response'),
    (b'x' * (2 * 1024 * 1024 + 1), 'identity', 'response_limit'),
    (gzip.compress(b' ' * (2 * 1024 * 1024 + 1)), 'gzip', 'response_limit'),
    (gzip.compress(b'{}')[:-2], 'gzip', 'invalid_response'),
    (gzip.compress(b'{}') + gzip.compress(b'{}'), 'gzip', 'invalid_response'),
    (b'{}', 'unsupported', 'invalid_response'),
    (('{"echo":"\\u0066' + KEY[1:] + '"}').encode(), 'identity', 'invalid_response'),
    (json.dumps({'echo': KEY}).encode(), 'identity', 'invalid_response')])
def test_bounded_wire_expansion_json_and_secret_echo(body, encoding, code):
    client, _, quota = http(lambda request: httpx.Response(200, stream=Chunks([body]), headers={'Content-Encoding': encoding}))
    try:
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == code
        assert quota.events[-1][-1] == code
    finally:
        client.close()


def test_valid_gzip_and_safe_retry_after_header_only():
    client, _, _ = http(lambda request: httpx.Response(200,
        stream=Chunks([gzip.compress(b'{"items":[]}')]), headers={'Content-Encoding': 'gzip', 'Retry-After': '8', 'Other': KEY}))
    try:
        response = client.request('channels', params())
        assert response.data == {'items': []}
        assert response.headers == {'retry-after': '8'}
    finally:
        client.close()


@pytest.mark.parametrize('change', ['clear', 'replace'])
def test_rotation_during_network_never_returns_old_response(change):
    entered, release = threading.Event(), threading.Event()
    def handler(request):
        entered.set()
        assert release.wait(3)
        return httpx.Response(200, json={'items': []})
    client, keys, quota = http(handler)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(client.request, 'channels', params())
            assert entered.wait(3)
            if change == 'clear':
                keys.clear()
            else:
                keys.store_key(KEY, 'fixture-project')
            release.set()
            with pytest.raises(ProviderError) as error:
                future.result(3)
        assert error.value.code == 'credentials_changed'
        assert quota.events[-1][-1] == 'credentials_changed'
    finally:
        release.set()
        client.close()


def test_deadline_timeout_has_no_late_quota_write_and_bounded_workers():
    entered = [threading.Event(), threading.Event()]
    release = threading.Event()
    lock = threading.Lock()
    count = [0]
    def handler(request):
        with lock:
            number = count[0]
            count[0] += 1
        entered[number].set()
        assert release.wait(3)
        return httpx.Response(200, json={'items': []})
    client, _, quota = http(handler)
    try:
        for number in range(2):
            with pytest.raises(ProviderError) as error:
                client.request('channels', params(), deadline=NOW + timedelta(seconds=.03))
            assert error.value.code == 'timeout'
            assert entered[number].is_set()
        before = list(quota.events)
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == 'transport_busy'
        assert quota.events == before
        release.set()
        # Wait for both background network calls to end without another write.
        for _ in range(2):
            assert client._workers.acquire(timeout=3)
        for _ in range(2):
            client._workers.release()
        assert quota.events == before
    finally:
        release.set()
        client.close()


def test_missing_key_closed_transport_and_expired_deadline_do_not_send():
    client, keys, quota = http(lambda request: pytest.fail('No request expected'))
    try:
        with pytest.raises(ProviderError) as error:
            client.request('channels', params(), deadline=NOW - timedelta(seconds=1))
        assert error.value.code == 'timeout'
        keys.clear()
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == 'credentials_missing'
        client.close()
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == 'worker_stopping'
        assert not quota.events
    finally:
        client.close()


def test_falsey_key_provider_is_used_and_rotation_before_attempt_releases_only_reservation():
    from clipintel.integrations.youtube_secrets import MemoryYouTubeKeyStore
    class FalseyKeys(MemoryYouTubeKeyStore):
        def __bool__(self):
            return False
    keys = FalseyKeys()
    keys.store_key(KEY, 'fixture-project')
    class RotatingQuota(Quota):
        def reserve(self, endpoint, now):
            value = super().reserve(endpoint, now)
            keys.clear()
            return value
    quota = RotatingQuota()
    client, _, _ = http(lambda request: pytest.fail('Cleared credentials must never be sent'), key_store=keys, quota=quota)
    try:
        assert client.key_store is keys
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == 'credentials_changed'
        assert [row[0] for row in quota.events] == ['reserve', 'finish']
        assert quota.events[-1][-1] == 'cancelled-before-attempt'
    finally:
        client.close()


def test_final_generation_check_after_quota_publication():
    client, keys, _ = http(lambda request: httpx.Response(200, json={'items': []}))
    class ClearingQuota(Quota):
        def finish(self, reservation, outcome):
            super().finish(reservation, outcome)
            keys.clear()
    client.quota = ClearingQuota()
    try:
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == 'credentials_changed'
    finally:
        client.close()


def test_network_exception_is_redacted_and_charged():
    def handler(request):
        raise httpx.ConnectError(KEY + ' private path', request=request)
    client, _, quota = http(handler)
    try:
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == 'network'
        assert KEY not in str(error.value) + repr(error.value)
        assert quota.events[-1][-1] == 'network'
    finally:
        client.close()


def test_wrong_project_reservation_is_cancelled_before_send():
    class OtherQuota(Quota):
        def reserve(self, endpoint, now):
            value = super().reserve(endpoint, now)
            value.project_reference = 'another-project'
            return value
    quota = OtherQuota()
    client, _, _ = http(lambda request: pytest.fail('Wrong project must not send key'), quota=quota)
    try:
        with pytest.raises(ProviderError) as error:
            client.request('channels', params())
        assert error.value.code == 'project_mismatch'
        assert [row[0] for row in quota.events] == ['reserve', 'finish']
    finally:
        client.close()
