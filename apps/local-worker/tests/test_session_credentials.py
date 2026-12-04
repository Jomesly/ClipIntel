"""Session lifetime checks; dummy values, real isolated runtime/SQLite, no provider I/O."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from clipintel.api import create_app
from clipintel.discovery.service import DiscoveryRuntime
from clipintel.integrations import secrets
from clipintel.integrations.http import ProviderError
from clipintel.integrations.twitch_auth import TwitchTokenProvider
from test_discovery_policy_fence import policy_runtime
from test_discovery_scheduler import item, page
from clipintel.discovery.store import DiscoveryStore

CLIENT = 'SessionFixtureClient947'
SECRET = 'SessionFixtureSecret682'
TOKEN = 'SessionFixtureToken531'


def memory():
    return secrets.MemoryCredentialStore()


def test_memory_credentials_never_write_files_or_call_dpapi(monkeypatch, artifact_dir):
    def forbidden(*args, **kwargs):
        pytest.fail('Memory provider attempted persistence or encryption')
    monkeypatch.setattr(secrets, '_protect', forbidden)
    monkeypatch.setattr(secrets, '_unprotect', forbidden)
    monkeypatch.setattr(Path, 'open', forbidden)
    store = memory()
    assert store.status() == {'configured': False, 'generation': None, 'state': 'missing'}
    assert store.store_twitch(CLIENT, SECRET)['state'] == 'memory'
    assert store.load_twitch().secret == SECRET
    store.clear()
    assert not list(artifact_dir.iterdir())


def test_default_runtime_ignores_existing_encrypted_file(store, artifact_dir, monkeypatch):
    directory = artifact_dir / 'credentials'
    directory.mkdir()
    path = directory / 'twitch.dpapi'
    original = b'{"version":1,"generation":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","ciphertext":"AAAA"}'
    path.write_bytes(original)
    def forbidden(*args, **kwargs):
        pytest.fail('Runtime constructed persistent credential store')
    monkeypatch.setattr(secrets.SecretStore, '__init__', forbidden)
    runtime = DiscoveryRuntime({'data_dir': artifact_dir}, store.path, store.owner_id)
    try:
        assert runtime.secret_store.status()['state'] == 'missing'
        assert 'credentials_missing' in runtime.gate().reasons
        assert path.read_bytes() == original
    finally:
        runtime.close()


def test_explicit_falsey_provider_is_preserved(store, artifact_dir):
    class FalseyStore(secrets.MemoryCredentialStore):
        def __bool__(self):
            return False
    provider = FalseyStore()
    provider.store_twitch(CLIENT, SECRET)
    runtime = DiscoveryRuntime({'data_dir': artifact_dir}, store.path, store.owner_id,
                               credential_store=provider)
    try:
        assert runtime.secret_store is provider
        assert runtime.token_provider.credentials is provider
    finally:
        runtime.close()


@pytest.mark.parametrize('client,secret', [(CLIENT, ''), (CLIENT, 'bad\n' + SECRET),
                                         ('bad-' + CLIENT, SECRET), (None, SECRET),
                                         (CLIENT, 'x' * 4097)])
def test_status_repr_and_failures_redact_values(client, secret):
    store = memory()
    store.store_twitch(CLIENT, SECRET)
    before = store.status()
    with pytest.raises(secrets.CredentialError) as error:
        store.store_twitch(client, secret)
    output = repr(error.value) + repr(store) + repr(store.load_twitch()) + json.dumps(store.status())
    assert all(value not in output for value in (CLIENT, SECRET))
    assert store.status() == before


def test_clear_and_replacement_change_authorization_generation(store, artifact_dir):
    provider = memory()
    runtime = DiscoveryRuntime({'data_dir': artifact_dir}, store.path, store.owner_id,
                               credential_store=provider)
    try:
        missing = runtime.authorization_generation()
        first = provider.store_twitch(CLIENT, SECRET)['generation']
        configured = runtime.authorization_generation()
        second = provider.store_twitch(CLIENT, SECRET)['generation']
        assert second != first
        assert runtime.authorization_generation() not in (missing, configured)
        provider.clear()
        assert provider.status() == {'configured': False, 'generation': None, 'state': 'missing'}
        assert runtime.authorization_generation() == missing
        with pytest.raises(secrets.CredentialError):
            provider.load_twitch()
    finally:
        runtime.close()


@pytest.mark.parametrize('change', ['clear', 'replace'])
def test_clear_during_token_validation_discards_old_response(change):
    store = memory()
    store.store_twitch(CLIENT, SECRET)
    entered, release = threading.Event(), threading.Event()
    def request(endpoint, **kwargs):
        if endpoint == 'token':
            return SimpleNamespace(data={'access_token': TOKEN, 'expires_in': 3600, 'token_type': 'bearer'})
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(data={'client_id': CLIENT, 'scopes': [], 'expires_in': 3600})
    provider = TwitchTokenProvider(store, SimpleNamespace(request=request))
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(provider.get_token)
        try:
            assert entered.wait(5)
            if change == 'clear':
                store.clear()
            else:
                store.store_twitch(CLIENT, SECRET)
        finally:
            release.set()
        with pytest.raises(ProviderError) as error:
            pending.result(timeout=5)
    assert error.value.code == 'credentials_changed'
    assert provider.status()['expires_at'] is None


def test_runtime_close_clears_credentials_and_tokens(store, artifact_dir):
    provider = memory()
    provider.store_twitch(CLIENT, SECRET)
    runtime = DiscoveryRuntime({'data_dir': artifact_dir}, store.path, store.owner_id,
                               credential_store=provider)
    def request(endpoint, **kwargs):
        return SimpleNamespace(data=({'access_token': TOKEN, 'expires_in': 3600, 'token_type': 'bearer'}
            if endpoint == 'token' else {'client_id': CLIENT, 'scopes': [], 'expires_in': 3600}))
    runtime.token_provider.http = SimpleNamespace(request=request)
    assert runtime.token_provider.get_token().access_token == TOKEN
    runtime.close()
    assert not provider.status()['configured']
    assert runtime.token_provider.status()['expires_at'] is None
    assert runtime.gate().reasons == ('worker_stopping',)
    runtime.close()  # Idempotent cleanup.


def test_new_process_starts_missing_after_prior_configured_process():
    # Values come from test source, never argv/env or a secret handoff file.
    script = """from test_session_credentials import CLIENT, SECRET
from clipintel.integrations.secrets import MemoryCredentialStore
import json, sys
store = MemoryCredentialStore()
if sys.argv[1] == 'configure': store.store_twitch(CLIENT, SECRET)
print(json.dumps(store.status()))
"""
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(Path(__file__).parents[1]), str(Path(__file__).parent)))}
    def run(mode):
        result = subprocess.run([sys.executable, '-B', '-c', script, mode], env=env,
                                capture_output=True, text=True, timeout=20, check=True)
        assert CLIENT not in result.stdout + result.stderr
        assert SECRET not in result.stdout + result.stderr
        return json.loads(result.stdout)
    assert run('configure')['configured']
    assert run('restart') == {'configured': False, 'generation': None, 'state': 'missing'}


def test_app_config_export_and_files_never_contain_credentials(artifact_dir):
    provider = memory()
    provider.store_twitch(CLIENT, SECRET)
    config = {'data_dir': artifact_dir, 'web_origin': 'http://127.0.0.1:3000',
              'api_origin': 'http://127.0.0.1:8765'}
    app = create_app(config, credential_store=provider)
    assert app.state.discovery.secret_store is provider
    with TestClient(app, base_url=config['api_origin']) as client:
        client.headers['Origin'] = config['web_origin']
        bootstrap = json.loads((artifact_dir / 'bootstrap.json').read_text())['token']
        assert client.post('/api/v1/session/bootstrap', json={'token': bootstrap}).status_code == 200
        exported = client.get('/api/v1/exports/configuration')
        assert exported.status_code == 200
        status = app.state.discovery.status()
        assert not status['live_enabled'] and status['gate_reasons']
        serialized = exported.text + json.dumps(app.state.config, default=str) + json.dumps(status)
        assert all(value not in serialized for value in (CLIENT, SECRET, TOKEN))
    assert not provider.status()['configured']
    assert not (artifact_dir / 'credentials').exists()
    for path in artifact_dir.rglob('*'):
        if path.is_file():
            assert all(value.encode() not in path.read_bytes() for value in (CLIENT, SECRET, TOKEN))


@pytest.mark.parametrize('change', ['clear', 'replace'])
def test_memory_change_during_discovery_cannot_commit_stale_page(policy_runtime, change):
    original, discovery, _, _, _ = policy_runtime
    provider = memory()
    provider.store_twitch(CLIENT, SECRET)
    runtime = DiscoveryRuntime(original.config, original.database, original.owner_id,
                               credential_store=provider)
    class Adapter:
        def discover(self, account, start, end, cursor=None):
            if change == 'clear':
                provider.clear()
            else:
                provider.store_twitch(CLIENT, SECRET)
            return {'items': [item()], 'next_cursor': None,
                    'window_start': start, 'window_end': end}
    runtime.adapters = {'twitch': Adapter()}
    try:
        assert runtime.gate().allowed
        assert runtime.tick().status == 'cancelled'
        assert discovery.candidates()['total'] == 0
    finally:
        runtime.close()


def test_shutdown_fences_blocked_validation_without_lock_inversion(store, artifact_dir):
    cleared, entered, release = threading.Event(), threading.Event(), threading.Event()
    class ObservedStore(secrets.MemoryCredentialStore):
        def clear(self):
            super().clear()
            cleared.set()
    provider = ObservedStore()
    provider.store_twitch(CLIENT, SECRET)
    runtime = DiscoveryRuntime({'data_dir': artifact_dir}, store.path, store.owner_id,
                               credential_store=provider)
    def request(endpoint, **kwargs):
        if endpoint == 'token':
            return SimpleNamespace(data={'access_token': TOKEN, 'expires_in': 3600, 'token_type': 'bearer'})
        entered.set()
        assert release.wait(5)
        return SimpleNamespace(data={'client_id': CLIENT, 'scopes': [], 'expires_in': 3600})
    runtime.token_provider.http = SimpleNamespace(request=request)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(runtime.token_provider.get_token)
        try:
            assert entered.wait(5)
            closing = pool.submit(runtime.close)
            assert cleared.wait(5)
            assert runtime.gate().reasons == ('worker_stopping',)
        finally:
            release.set()
        with pytest.raises(ProviderError, match='credentials_changed'):
            pending.result(timeout=5)
        closing.result(timeout=5)
    assert runtime.token_provider.status()['expires_at'] is None


@pytest.mark.parametrize('stage', ['page', 'refresh'])
@pytest.mark.parametrize('change', ['clear', 'replace'])
def test_generation_change_is_atomic_with_sqlite_commit(policy_runtime, monkeypatch, stage, change):
    original, discovery, _, _, state = policy_runtime
    provider = memory()
    provider.store_twitch(CLIENT, SECRET)
    runtime = DiscoveryRuntime(original.config, original.database, original.owner_id,
                               credential_store=provider)
    if stage == 'refresh':
        lease = discovery.claim_due(state.now, 'seed')
        discovery.upsert_page(lease, page(lease, discovery.next_window(lease), [item()]),
                              state.now, metrics_permitted=True, ranking_permitted=True)
        discovery.release(lease, state.now)
        state.now += timedelta(minutes=16)
    class Adapter:
        def discover(self, account, start, end, cursor=None):
            return {'items': [item()] if stage == 'page' else [], 'next_cursor': None,
                    'window_start': start, 'window_end': end}
        def refresh(self, ids):
            return [item(title='Updated fixture title', view_count=99)]
    runtime.adapters = {'twitch': Adapter()}
    method = 'upsert_page' if stage == 'page' else 'apply_refresh'
    real = getattr(DiscoveryStore, method)
    changed_before_commit = []
    finished = threading.Event()
    def mutate():
        if change == 'clear':
            provider.clear()
        else:
            provider.store_twitch(CLIENT, SECRET)
        finished.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        changes = []
        def paused_commit(self, *args, **kwargs):
            changes.append(pool.submit(mutate))
            changed_before_commit.append(finished.wait(.1))
            return real(self, *args, **kwargs)
        monkeypatch.setattr(DiscoveryStore, method, paused_commit)
        try:
            runtime.tick()
            for pending in changes:
                pending.result(timeout=5)
            assert changed_before_commit == [False], 'Credential change completed before stale SQLite commit'
            candidate = discovery.candidates()['items'][0]
            assert candidate['view_count'] == (20 if stage == 'page' else 99)
        finally:
            runtime.close()


@pytest.mark.parametrize('cached', [False, True])
def test_token_generation_publication_and_cached_status_are_fenced(monkeypatch, cached):
    store = memory()
    store.store_twitch(CLIENT, SECRET)
    def request(endpoint, **kwargs):
        return SimpleNamespace(data=({'access_token': TOKEN, 'expires_in': 3600, 'token_type': 'bearer'}
            if endpoint == 'token' else {'client_id': CLIENT, 'scopes': [], 'expires_in': 3600}))
    provider = TwitchTokenProvider(store, SimpleNamespace(request=request))
    if cached:
        provider.get_token()
        store.clear()
        assert provider.status()['state'] != 'ready'
        return
    real_check = provider._current_generation
    changed = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = []
        checks = []
        def check(expected):
            real_check(expected)
            checks.append(True)
            # Pause the last validation check, after token-exchange generation check.
            if len(checks) == 2:
                def clear():
                    store.clear()
                    changed.set()
                pending.append(pool.submit(clear))
                assert not changed.wait(.1), 'Clear completed inside token publication boundary'
        monkeypatch.setattr(provider, '_current_generation', check)
        try:
            provider.get_token()
        except ProviderError as error:
            # Clear may win after publication's lock is released and before the
            # final guarded return. Discarding that result is the safe outcome.
            assert error.code == 'credentials_changed'
        for future in pending:
            future.result(timeout=5)
    assert provider.status()['state'] != 'ready'


def test_old_validation_failure_cannot_block_replacement_credentials():
    store = memory()
    store.store_twitch(CLIENT, SECRET)
    attempts = []
    def request(endpoint, **kwargs):
        if endpoint == 'token':
            attempts.append(True)
            return SimpleNamespace(data={'access_token': TOKEN, 'expires_in': 3600, 'token_type': 'bearer'})
        if len(attempts) == 1:
            store.store_twitch(CLIENT, SECRET)
            return SimpleNamespace(data={'client_id': 'wrongclient', 'scopes': [], 'expires_in': 3600})
        return SimpleNamespace(data={'client_id': CLIENT, 'scopes': [], 'expires_in': 3600})
    provider = TwitchTokenProvider(store, SimpleNamespace(request=request))
    with pytest.raises(ProviderError) as error:
        provider.get_token()
    assert error.value.code == 'credentials_changed'
    assert provider.get_token().access_token == TOKEN
    assert len(attempts) == 2


def test_clear_during_failed_token_exchange_does_not_retry_old_credentials():
    store = memory()
    store.store_twitch(CLIENT, SECRET)
    calls = []
    def request(endpoint, **kwargs):
        calls.append(endpoint)
        store.clear()
        raise ProviderError('authentication', 401)
    provider = TwitchTokenProvider(store, SimpleNamespace(request=request))
    with pytest.raises(ProviderError) as error:
        provider.get_token()
    assert calls == ['token']
    assert error.value.code == 'credentials_changed'


@pytest.mark.parametrize('change', ['clear', 'replace'])
def test_identity_confirmation_is_atomic_with_generation_change(policy_runtime, monkeypatch, change):
    from clipintel.adapters.base import ProviderAccount
    from test_discovery_api import source
    original, _, _, _, _ = policy_runtime
    provider = memory()
    provider.store_twitch(CLIENT, SECRET)
    config = {**original.config, 'owner_id': original.owner_id,
              'api_origin': 'http://127.0.0.1:8765', 'web_origin': 'http://127.0.0.1:3000'}
    app = create_app(config, credential_store=provider)
    app.state.discovery.adapters = {'twitch': SimpleNamespace(resolve=lambda _: ProviderAccount('1001', 'fixture_one', 'Fixture'))}
    changed = threading.Event()
    real = DiscoveryStore.bind_account
    with TestClient(app, base_url='https://127.0.0.1:8765') as client, ThreadPoolExecutor(max_workers=1) as pool:
        client.headers['Origin'] = config['web_origin']
        token = json.loads((Path(config['data_dir']) / 'bootstrap.json').read_text())['token']
        client.headers['X-CSRF-Token'] = client.post('/api/v1/session/bootstrap', json={'token': token}).json()['csrf_token']
        record = source(client)
        preview = client.post('/api/v1/discovery/bindings/preview',
                              json={'source_id': record['id'], 'expected_revision': 1}).json()
        changes, changed_before_commit = [], []
        def paused_bind(self, *args, **kwargs):
            def mutate():
                if change == 'clear':
                    provider.clear()
                else:
                    provider.store_twitch(CLIENT, SECRET)
                changed.set()
            changes.append(pool.submit(mutate))
            changed_before_commit.append(changed.wait(.1))
            return real(self, *args, **kwargs)
        monkeypatch.setattr(DiscoveryStore, 'bind_account', paused_bind)
        response = client.post('/api/v1/discovery/bindings/confirm', json={
            'preview_id': preview['preview_id'], 'digest': preview['digest'],
            'expected_revision': 1, 'enabled': True})
        for future in changes:
            future.result(timeout=5)
        assert changed_before_commit == [False], 'Generation changed before stale binding commit'
        assert response.status_code == 200
