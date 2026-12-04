"""Credential/transport tests use dummy values and isolated artifact directories."""
from datetime import datetime, timedelta, timezone
import importlib
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
import httpx
import pytest

UTC = timezone.utc
NOW = datetime(2026, 11, 29, 0, 0, tzinfo=UTC)


def integration(name):
    return importlib.import_module('clipintel.integrations.' + name)


class Clock:
    def __init__(self):
        self.now = NOW
    def __call__(self):
        return self.now


def test_dpapi_roundtrip_acl_and_no_plaintext(artifact_dir):
    module = integration('secrets')
    store = module.SecretStore(artifact_dir / 'private')
    assert not store.status()['configured']
    status = store.store_twitch('fixtureclient123', 'fixturesecret456')
    assert status['configured'] is True
    credentials = store.load_twitch()
    assert credentials.client_id == 'fixtureclient123'
    assert credentials.secret == 'fixturesecret456'
    assert 'fixturesecret456' not in repr(credentials)
    assert 'fixtureclient123' not in repr(credentials)
    path = artifact_dir / 'private/credentials/twitch.dpapi'
    raw = path.read_bytes()
    assert b'fixturesecret456' not in raw and b'fixtureclient123' not in raw
    assert store.status()['generation'] == credentials.generation


def test_corrupt_or_foreign_profile_fails_closed(artifact_dir):
    module = integration('secrets')
    store = module.SecretStore(artifact_dir / 'private')
    store.store_twitch('client', 'secret')
    path = artifact_dir / 'private/credentials/twitch.dpapi'
    envelope = json.loads(path.read_text())
    envelope['ciphertext'] = 'AAAA'
    path.write_text(json.dumps(envelope))
    with pytest.raises(module.CredentialError, match='credential'):
        store.load_twitch()
    assert 'secret' not in json.dumps(store.status())


def test_encryption_failure_writes_no_plaintext(artifact_dir, monkeypatch):
    module = integration('secrets')
    store = module.SecretStore(artifact_dir / 'private')
    def fail(*args):
        raise OSError('fixture encryption failure')
    monkeypatch.setattr(module, '_protect', fail)
    with pytest.raises(module.CredentialError):
        store.store_twitch('client', 'do-not-write')
    assert not list((artifact_dir / 'private').rglob('*.dpapi'))


def test_junction_and_explicit_acl_rejected_or_replaced(artifact_dir):
    module = integration('secrets')
    target = artifact_dir / 'outside'
    target.mkdir()
    linked = artifact_dir / 'link'
    import subprocess
    result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(linked), str(target)], capture_output=True)
    assert result.returncode == 0
    with pytest.raises(module.CredentialError):
        module.SecretStore(linked).store_twitch('client', 'secret')
    assert not list(target.iterdir())


def test_interrupted_rotation_retains_previous_ciphertext(artifact_dir, monkeypatch):
    module = integration('secrets')
    store = module.SecretStore(artifact_dir / 'private')
    original = store.store_twitch('client', 'original')
    def fail(*args):
        raise OSError('fixture interrupted replace')
    monkeypatch.setattr(module.os, 'replace', fail)
    with pytest.raises(module.CredentialError):
        store.store_twitch('client', 'replacement')
    assert store.load_twitch().secret == 'original'
    assert store.status()['generation'] == original['generation']


def test_explicit_broad_file_acl_is_replaced_on_load(artifact_dir):
    module = integration('secrets')
    store = module.SecretStore(artifact_dir / 'private')
    store.store_twitch('client', 'secret')
    import subprocess
    path = artifact_dir / 'private/credentials/twitch.dpapi'
    subprocess.run(['icacls', str(path), '/grant', '*S-1-1-0:R'], capture_output=True, check=True)
    store.load_twitch()
    acl = subprocess.run(['powershell','-NoProfile','-Command',"(Get-Acl -LiteralPath '" + str(path).replace("'","''") + "').Sddl"],capture_output=True,text=True,check=True).stdout
    assert ';;;WD)' not in acl and ';;;BU)' not in acl


def test_owner_mismatch_rejects_decrypted_credentials(artifact_dir):
    module = integration('secrets')
    root = artifact_dir / 'private'
    root.mkdir()
    (root / 'owner.json').write_text(json.dumps({'id':'owner-a'}))
    module.SecretStore(root, 'owner-a').store_twitch('client','secret')
    with pytest.raises(module.CredentialError):
        module.SecretStore(root, 'owner-b').load_twitch()


def test_fixed_endpoint_and_public_dns_pinning():
    module = integration('http')
    seen = []
    def respond(request):
        seen.append((str(request.url), request.headers['host'], request.extensions.get('sni_hostname')))
        return httpx.Response(200, json={'data': []})
    pinned = module.PinnedTwitchTransport(resolver=lambda host, port: ['93.184.216.34'], transport=httpx.MockTransport(respond))
    http = module.TwitchHttp(transport=pinned, clock=Clock())
    assert http.request('users', {'login': 'fixture'}, token='dummy', client_id='client').data == {'data': []}
    assert seen == [('https://93.184.216.34/helix/users?login=fixture', 'api.twitch.tv', 'api.twitch.tv')]
    with pytest.raises(module.ProviderError) as err:
        http.request('https://127.0.0.1/private')
    assert err.value.code == 'endpoint'
    http.close()


@pytest.mark.parametrize('address', ['127.0.0.1', '10.0.0.1', '169.254.169.254', '::1', '::ffff:127.0.0.1'])
def test_private_dns_is_denied_before_transport(address):
    module = integration('http')
    def forbidden(request):
        pytest.fail('Private address reached transport')
    transport = module.PinnedTwitchTransport(resolver=lambda host, port: [address], transport=httpx.MockTransport(forbidden))
    http = module.TwitchHttp(transport=transport)
    with pytest.raises(module.ProviderError) as error:
        http.request('users', token='dummy', client_id='client')
    assert error.value.code == 'unsafe_address'
    http.close()


def test_redirect_private_host_proxy_and_oversize_denied(monkeypatch):
    module = integration('http')
    monkeypatch.setenv('HTTPS_PROXY', 'http://127.0.0.1:1')
    cases = [(302, {'location':'http://127.0.0.1'}, b'', 'redirect'),
             (200, {}, b'x' * (2 * 1024 * 1024 + 1), 'response_limit'),
             (200, {}, b'not json dummy-secret', 'invalid_response')]
    for status, headers, body, code in cases:
        http = module.TwitchHttp(transport=httpx.MockTransport(lambda req: httpx.Response(status, headers=headers, content=body)))
        with pytest.raises(module.ProviderError) as error:
            http.request('users', token='dummy-secret', client_id='client')
        assert error.value.code == code
        assert 'dummy-secret' not in str(error.value)
        http.close()


def test_rate_headers_limit_shared_budget_without_sleep():
    module = integration('http')
    clock = Clock()
    calls = []
    def response(request):
        calls.append(request.url)
        return httpx.Response(200, headers={'Ratelimit-Limit':'100','Ratelimit-Remaining':'9','Ratelimit-Reset':str(int((NOW + timedelta(seconds=60)).timestamp()))}, json={'data':[]})
    http = module.TwitchHttp(transport=httpx.MockTransport(response), clock=clock)
    http.request('users', token='dummy', client_id='client')
    with pytest.raises(module.ProviderError) as error:
        http.request('clips', token='dummy', client_id='client')
    assert error.value.code == 'rate_limited'
    assert error.value.retry_at == NOW + timedelta(seconds=60)
    assert len(calls) == 1
    clock.now += timedelta(seconds=61)
    http.request('clips', token='dummy', client_id='client')
    assert len(calls) == 2


def test_429_retry_headers_and_sanitized_errors():
    module = integration('http')
    http = module.TwitchHttp(transport=httpx.MockTransport(lambda req: httpx.Response(429,headers={'Retry-After':'30'},json={'message':'dummy-secret'})),clock=Clock())
    with pytest.raises(module.ProviderError) as error:
        http.request('clips', token='dummy-secret', client_id='client')
    assert error.value.retry_at == NOW + timedelta(seconds=30)
    assert error.value.retryable
    assert 'dummy-secret' not in repr(error.value)


def test_compressed_response_limit_is_enforced_before_large_expansion():
    import gzip
    module = integration('http')
    compressed = gzip.compress(b'x' * (8 * 1024 * 1024))
    http = module.TwitchHttp(transport=httpx.MockTransport(lambda req: httpx.Response(200, headers={'Content-Encoding':'gzip'}, content=compressed)))
    with pytest.raises(module.ProviderError) as error:
        http.request('users',token='dummy',client_id='client')
    assert error.value.code == 'response_limit'


def test_stale_deadline_does_not_spend_network_budget():
    module = integration('http')
    http = module.TwitchHttp(transport=httpx.MockTransport(lambda req: pytest.fail('Expired deadline made a call')),clock=Clock())
    with pytest.raises(module.ProviderError) as error:
        http.request('users',deadline=NOW)
    assert error.value.code == 'timeout' and http.request_count == 0


def test_total_deadline_covers_blocked_dns_or_transport_without_unbounded_threads():
    import time
    module = integration('http')
    release = threading.Event()
    def blocked(request):
        release.wait(2)
        return httpx.Response(200,json={'data':[]})
    http = module.TwitchHttp(transport=httpx.MockTransport(blocked),clock=Clock(),pace=False)
    started = time.monotonic()
    try:
        for _ in range(2):
            with pytest.raises(module.ProviderError) as error:
                http.request('users',deadline=NOW + timedelta(seconds=.02))
            assert error.value.code == 'timeout'
        assert time.monotonic() - started < .3
        with pytest.raises(module.ProviderError) as error:
            http.request('users')
        assert error.value.code == 'transport_busy'
        assert error.value.retryable
    finally:
        release.set()


def test_provider_headers_are_not_arbitrary_diagnostic_text():
    module = integration('http')
    http = module.TwitchHttp(transport=httpx.MockTransport(lambda req: httpx.Response(200,headers={'Ratelimit-Limit':'dummy-secret','Ratelimit-Remaining':'private text'},json={'data':[]})))
    http.request('users')
    assert 'dummy-secret' not in json.dumps(http.status()) and 'private text' not in json.dumps(http.status())


@pytest.mark.parametrize('status,code,retryable',[(400,'invalid_request',False),(403,'forbidden',False),(404,'unavailable',False),(500,'provider_error',True)])
def test_provider_fault_classification(status,code,retryable):
    module = integration('http')
    http = module.TwitchHttp(transport=httpx.MockTransport(lambda req: httpx.Response(status,json={'message':'do-not-echo'})))
    with pytest.raises(module.ProviderError) as error:
        http.request('users')
    assert error.value.code == code and error.value.retryable == retryable
    assert 'do-not-echo' not in str(error.value)


class DummyCredentials:
    def __init__(self, module):
        self.module = module
        self.generation = 'generation-1'
    def load_twitch(self):
        return self.module.TwitchCredentials('fixtureclient', 'fixturesecret', self.generation)
    def status(self):
        return {'configured':True, 'generation':self.generation}


def auth_fixture(handler, clock=None):
    secrets = integration('secrets')
    httpmod = integration('http')
    authmod = integration('twitch_auth')
    credentials = DummyCredentials(secrets)
    http = httpmod.TwitchHttp(transport=httpx.MockTransport(handler),clock=clock or Clock(), pace=False)
    return credentials, authmod.TwitchTokenProvider(credentials,http,clock=clock or Clock()), http


def test_startup_hourly_expiry_and_401_single_renewal():
    clock, requests = Clock(), []
    def handler(request):
        requests.append(request.url.path)
        if request.url.path.endswith('/token'):
            assert 'scope' not in request.content.decode()
            return httpx.Response(200,json={'access_token':'dummy-token','expires_in':7200,'token_type':'bearer'})
        return httpx.Response(200,json={'client_id':'fixtureclient','scopes':[],'expires_in':7200})
    credentials, provider, http = auth_fixture(handler,clock)
    token = provider.get_token()
    assert token.client_id == 'fixtureclient'
    assert requests == ['/oauth2/token','/oauth2/validate']
    provider.get_token()
    assert len(requests) == 2
    clock.now += timedelta(hours=1)
    provider.get_token()
    assert requests[-1] == '/oauth2/validate' and len(requests) == 3
    provider.invalidate()
    provider.get_token()
    assert requests[-2:] == ['/oauth2/token','/oauth2/validate']
    assert 'dummy-token' not in repr(token)


def test_wrong_client_id_and_repeated_401_pause():
    module = integration('http')
    for mode in ['wrong_id', '401']:
        def handler(request):
            if request.url.path.endswith('/token'):
                return httpx.Response(200,json={'access_token':'dummy-token','expires_in':3600,'token_type':'bearer'})
            if mode == '401':
                return httpx.Response(401,json={'message':'secret'})
            return httpx.Response(200,json={'client_id':'wrong','scopes':[],'expires_in':3600})
        credentials, provider, http = auth_fixture(handler)
        with pytest.raises(module.ProviderError):
            provider.get_token()
        assert provider.status()['state'] == 'blocked'


def test_rotation_fences_inflight_token():
    credentials = None
    def handler(request):
        if request.url.path.endswith('/token'):
            credentials.generation = 'generation-2'
            return httpx.Response(200,json={'access_token':'old-token','expires_in':3600,'token_type':'bearer'})
        return httpx.Response(200,json={'client_id':'fixtureclient','scopes':[],'expires_in':3600})
    credentials, provider, http = auth_fixture(handler)
    with pytest.raises(integration('http').ProviderError) as error:
        provider.get_token()
    assert error.value.code == 'credentials_changed'
    assert provider.status()['state'] != 'ready'


def test_app_token_renewal_single_flight():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/token'):
            return httpx.Response(200,json={'access_token':'dummy-token','expires_in':3600,'token_type':'bearer'})
        return httpx.Response(200,json={'client_id':'fixtureclient','scopes':[],'expires_in':3600})
    credentials, provider, http = auth_fixture(handler)
    with ThreadPoolExecutor(max_workers=4) as pool:
        tokens = list(pool.map(lambda _: provider.get_token(),range(8)))
    assert len({token.access_token for token in tokens}) == 1
    assert calls == ['/oauth2/token','/oauth2/validate']


def test_expired_token_is_renewed_with_no_refresh_token_assumption():
    calls, clock = [], Clock()
    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith('/token'):
            assert 'grant_type=client_credentials' in request.content.decode()
            return httpx.Response(200,json={'access_token':'dummy-token','expires_in':120,'token_type':'bearer'})
        return httpx.Response(200,json={'client_id':'fixtureclient','scopes':[],'expires_in':120})
    credentials, provider, http = auth_fixture(handler,clock)
    provider.get_token()
    clock.now += timedelta(seconds=61)
    provider.get_token()
    assert calls == ['/oauth2/token','/oauth2/validate','/oauth2/token','/oauth2/validate']


def test_user_scope_or_user_identity_token_is_rejected():
    for extra in [{'scopes':['channel:manage:clips']}, {'scopes':[],'user_id':'123'}]:
        def handler(request):
            if request.url.path.endswith('/token'):
                return httpx.Response(200,json={'access_token':'dummy-token','expires_in':3600,'token_type':'bearer'})
            return httpx.Response(200,json={'client_id':'fixtureclient','expires_in':3600,**extra})
        credentials, provider, http = auth_fixture(handler)
        with pytest.raises(integration('http').ProviderError):
            provider.get_token()
        assert provider.status()['state'] == 'blocked'


def test_verify_cli_without_owner_is_blocked_and_creates_nothing(artifact_dir,capsys):
    module = integration('twitch_auth')
    path = artifact_dir / 'nonexistent-private'
    assert module.verify_main(['--data-dir',str(path),'--live']) == 2
    output = json.loads(capsys.readouterr().out)
    assert output['state'] == 'blocked' and output['reasons'] == ['local_owner_missing']
    assert not path.exists()


def test_verify_cli_blocked_gate_cannot_call_api(artifact_dir,capsys,monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4
    import sys
    owner = str(uuid4())
    (artifact_dir / 'owner.json').write_text(json.dumps({'id':owner}))
    class Runtime:
        def __init__(self,*args):
            pass
        def status(self):
            return {'state':'blocked'}
        def gate(self):
            return SimpleNamespace(allowed=False,reasons=('credentials_missing','provider_authority_missing'))
        def tick(self):
            pytest.fail('Blocked verification made live calls')
    monkeypatch.setitem(sys.modules,'clipintel.discovery.service',SimpleNamespace(DiscoveryRuntime=Runtime))
    assert integration('twitch_auth').verify_main(['--data-dir',str(artifact_dir),'--live','--source-id',str(uuid4())]) == 2
    output = json.loads(capsys.readouterr().out)
    assert output['state'] == 'blocked' and 'credentials_missing' in output['reasons']


def test_verify_script_runs_status_without_credentials_or_bootstrap(artifact_dir):
    from pathlib import Path
    import subprocess
    root = Path(__file__).resolve().parents[3]
    result = subprocess.run(['powershell','-NoProfile','-File',str(root / 'scripts/verify-twitch.ps1'),'-DataDirectory',str(artifact_dir / 'missing')],capture_output=True,text=True)
    assert result.returncode == 2
    assert json.loads(result.stdout)['state'] == 'blocked'
    assert not (artifact_dir / 'missing').exists()


def test_configuration_refuses_noninteractive_secret_fallback(artifact_dir,monkeypatch,capsys):
    import sys
    module = integration('secrets')
    monkeypatch.setattr(sys,'argv',['secrets','--data-dir',str(artifact_dir / 'private')])
    monkeypatch.setattr(module.getpass,'getpass',lambda prompt: pytest.fail('Noninteractive terminal tried to read a secret'))
    assert module.main() == 1
    assert not (artifact_dir / 'private').exists()


def test_secrets_absent_from_logs_export_errors(artifact_dir,caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    secrets_module = integration('secrets')
    store = secrets_module.SecretStore(artifact_dir / 'private')
    store.store_twitch('fixtureclient','fixture-secret-sensitive')
    http = integration('http').TwitchHttp(transport=httpx.MockTransport(lambda request: httpx.Response(401,json={'message':'fixture-secret-sensitive'})))
    provider = integration('twitch_auth').TwitchTokenProvider(store,http)
    with pytest.raises(integration('http').ProviderError) as error:
        provider.get_token()
    public = json.dumps(store.status()) + json.dumps(provider.status()) + json.dumps(http.status()) + repr(error.value) + caplog.text
    assert 'fixture-secret-sensitive' not in public and 'fixtureclient' not in public
