"""Authenticated independent-provider routes, isolated synthetic records only."""
import json
from uuid import uuid4

from fastapi.testclient import TestClient

from clipintel.api import create_app
from clipintel.integrations.youtube_secrets import MemoryYouTubeKeyStore
from test_discovery_migration import NOW


def connect(artifact_dir, **extra):
    config = {'data_dir': artifact_dir, 'owner_id': str(uuid4()), 'api_origin': 'http://127.0.0.1:8871',
        'web_origin': 'http://127.0.0.1:3111', 'discovery_clock': lambda: NOW, **extra}
    app = create_app(config)
    client = TestClient(app, base_url=config['api_origin'])
    client.headers['Origin'] = config['web_origin']
    token = json.loads((artifact_dir/'bootstrap.json').read_text(encoding='utf-8'))['token']
    client.headers['X-CSRF-Token'] = client.post('/api/v1/session/bootstrap', json={'token': token}).json()['csrf_token']
    return app, client


def test_default_empty_youtube_session_and_gets_do_no_network(artifact_dir):
    app, client = connect(artifact_dir)
    try:
        assert app.state.discovery.youtube_key_store.status()['configured'] is False
        response = client.get('/api/v1/discovery/videos')
        assert response.status_code == 200, response.text
        assert response.json()['total'] == 0
        integrations = client.get('/api/v1/integrations').json()['items']
        youtube = next(row for row in integrations if row['namespace'] == 'youtube')
        assert not youtube['credentials_present'] and youtube['status'] == 'blocked'
        assert client.post('/api/v1/discovery/youtube/refresh', json={}).status_code == 409
        assert client.get('/api/v1/discovery/videos?limit=201').status_code == 422
        assert client.get('/api/v1/discovery/videos?cursor=bad').status_code == 422
        assert client.get('/api/v1/discovery/videos/'+str(uuid4())).status_code == 404
    finally:
        client.close(); app.state.discovery.close()


def test_key_store_injection_never_enters_serialized_configuration(artifact_dir):
    key = MemoryYouTubeKeyStore()
    config = {'data_dir': artifact_dir, 'api_origin': 'http://127.0.0.1:8871', 'web_origin': 'http://127.0.0.1:3111'}
    app = create_app(config, youtube_key_store=key)
    try:
        assert app.state.discovery.youtube_key_store is key
        assert 'youtube_key_store' not in app.state.config
    finally:
        app.state.discovery.close()


def test_expired_twitch_integrations_are_redacted_without_blocking_manual_or_youtube(artifact_dir):
    app, client = connect(artifact_dir)
    try:
        from test_discovery_read_policy import populated
        with app.state.discovery.store() as store:
            populated(store.store, fixture=True)
            store.db.execute("UPDATE provider_accounts SET checked_at='2020-01-01T00:00:00.000000+00:00'")
        result = client.get('/api/v1/integrations')
        assert result.status_code == 200, result.text
        assert 'fixture_one' not in result.text
        twitch = next(row for row in result.json()['items'] if row['namespace'] == 'twitch')
        assert twitch['source_bindings'] == []
        assert 'provider_cache_unavailable' in twitch['gate_reasons']
        assert client.get('/api/v1/discovery/videos').status_code == 200
        assert client.get('/api/v1/sources').status_code == 200
        assert client.get('/api/v1/discovery/manual/links').status_code == 200
        assert client.get('/api/v1/discovery/candidates').status_code == 409
    finally:
        client.close(); app.state.discovery.close()


def test_youtube_routes_share_existing_auth_host_origin_and_csrf(artifact_dir):
    app, client = connect(artifact_dir)
    try:
        assert client.get('/api/v1/discovery/videos', headers={'Host': 'evil.example'}).status_code == 403
        assert client.get('/api/v1/discovery/videos', headers={'Origin': 'https://evil.example'}).status_code == 403
        assert client.post('/api/v1/discovery/youtube/refresh', headers={'X-CSRF-Token': 'bad'}, json={}).status_code == 403
        client.cookies.clear()
        assert client.get('/api/v1/discovery/videos').status_code == 401
    finally:
        client.close(); app.state.discovery.close()


def test_youtube_identity_preview_serializes_observation_and_confirms(artifact_dir):
    from types import SimpleNamespace
    from clipintel.discovery.youtube_models import YouTubeChannel
    adapter=SimpleNamespace(resolve=lambda source:YouTubeChannel('UCfixture','UUfixture','Synthetic title',None,NOW,'fixture'))
    app,client=connect(artifact_dir,discovery_fixture_mode=True,discovery_adapters={'youtube':adapter})
    try:
        group=client.post('/api/v1/groups',json={'display_name':'Fixture group'}).json()
        platform=client.post('/api/v1/platforms',json={'display_name':'Fixture video provider','adapter_key':'youtube'}).json()
        source=client.post('/api/v1/sources',json={'platform_id':platform['id'],'label':'Fixture channel',
            'url':'https://www.youtube.com/channel/UCfixture','group_ids':[group['id']]}).json()
        preview=client.post('/api/v1/discovery/bindings/preview',json={'source_id':source['id'],'expected_revision':1})
        assert preview.status_code == 200,preview.text
        p=preview.json()
        confirmed=client.post('/api/v1/discovery/bindings/confirm',json={'preview_id':p['preview_id'],'digest':p['digest'],'expected_revision':1,'enabled':True})
        assert confirmed.status_code == 200,confirmed.text
        assert confirmed.json()['adapter_namespace']=='youtube'
        assert client.post('/api/v1/discovery/youtube/refresh',json={}).json()['queued']==1
    finally:
        client.close(); app.state.discovery.close()
