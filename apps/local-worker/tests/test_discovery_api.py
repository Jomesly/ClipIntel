"""Authenticated local discovery/control contract against real isolated SQLite."""
from datetime import timedelta
import json
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from clipintel.api import create_app
from clipintel.adapters.base import ProviderAccount, DiscoveredItem, DiscoveryPage
from test_discovery_migration import NOW


class FixtureAdapter:
    def __init__(self): self.calls=0
    def resolve(self,source):
        self.calls+=1
        return ProviderAccount('1001','fixture_one','Labeled fixture account')
    def discover(self,account,start,end,cursor=None):
        self.calls+=1
        return DiscoveryPage((DiscoveredItem('FixtureClip','1001','https://clips.twitch.tv/FixtureClip','Labeled fixture clip',NOW-timedelta(minutes=5),30,None,0,100),),None,start,end)


@pytest.fixture
def connected(artifact_dir):
    adapter=FixtureAdapter()
    config={'data_dir':artifact_dir,'owner_id':str(uuid4()),'api_origin':'http://127.0.0.1:8765','web_origin':'http://127.0.0.1:3000',
            'discovery_adapters':{'twitch':adapter},'discovery_fixture_mode':True,'discovery_clock':lambda:NOW}
    app=create_app(config)
    c=TestClient(app,base_url=config['api_origin'])
    c.headers['Origin']=config['web_origin']
    token=json.loads((artifact_dir/'bootstrap.json').read_text())['token']
    unlock=c.post('/api/v1/session/bootstrap',json={'token':token})
    c.headers['X-CSRF-Token']=unlock.json()['csrf_token']
    yield app,c,adapter
    c.close()


def source(c):
    creator=c.post('/api/v1/creators',json={'display_name':'API fixture creator'}).json()
    platform=c.post('/api/v1/platforms',json={'display_name':'Configurable API fixture','adapter_key':'twitch'}).json()
    return c.post('/api/v1/sources',json={'platform_id':platform['id'],'label':'API fixture source','url':'https://www.twitch.tv/fixture_one','creator_ids':[creator['id']]}).json()


def test_status_get_has_no_network_or_side_effect(connected):
    _,c,adapter=connected
    for route in ('/integrations','/discovery/settings','/discovery/candidates','/discovery/runs'):
        result=c.get('/api/v1'+route)
        assert result.status_code==200,result.text
    assert adapter.calls==0
    assert c.get('/api/v1/discovery/settings').json()['paused'] is True
    assert c.get('/api/v1/discovery/settings').json()['fixture_mode'] is True


def test_binding_revision_confirm_refresh_and_persistence(connected):
    app,c,adapter=connected;s=source(c)
    before=c.get('/api/v1/exports/configuration').json()
    preview=c.post('/api/v1/discovery/bindings/preview',json={'source_id':s['id'],'expected_revision':1})
    assert preview.status_code==200,preview.text
    p=preview.json()
    confirmed=c.post('/api/v1/discovery/bindings/confirm',json={'preview_id':p['preview_id'],'digest':p['digest'],'expected_revision':1,'enabled':True})
    assert confirmed.status_code==200,confirmed.text
    assert c.get('/api/v1/exports/configuration').json()==before
    assert c.post('/api/v1/discovery/bindings/confirm',json={'preview_id':p['preview_id'],'digest':p['digest'],'expected_revision':1,'enabled':True}).status_code==409
    settings=c.patch('/api/v1/discovery/settings',json={'expected_revision':1,'patch':{'paused':False}})
    assert settings.status_code==200,settings.text
    refresh=c.post('/api/v1/discovery/refresh',json={'source_id':s['id'],'expected_revision':1})
    assert refresh.status_code==202,refresh.text
    assert c.post('/api/v1/discovery/refresh',json={'source_id':s['id'],'expected_revision':1}).json()['id']==refresh.json()['id']
    result=app.state.discovery.tick()
    assert result.status=='complete'
    data=c.get('/api/v1/discovery/candidates').json()
    assert data['total']==1 and data['items'][0]['vod_offset']==0
    assert data['items'][0]['fixture'] is True
    assert c.get('/api/v1/discovery/runs').json()['items'][0]['fixture'] is True
    assert c.get('/api/v1/discovery/candidates/'+data['items'][0]['id']).status_code==200
    assert c.patch('/api/v1/discovery/settings',json={'expected_revision':1,'patch':{'paused':True}}).status_code==409


def test_live_gate_requires_privacy_and_secure_session(artifact_dir):
    app=create_app({'data_dir':artifact_dir,'api_origin':'http://127.0.0.1:8765','web_origin':'http://127.0.0.1:3000'})
    status=app.state.discovery.status()
    assert not status['live_enabled'] and status['gate_reasons']
    assert app.state.discovery.tick().status=='blocked'
    assert not (artifact_dir/'credentials').exists()


def test_new_api_auth_csrf_validation_and_foreign_owner(connected):
    _,c,adapter=connected;s=source(c)
    assert c.post('/api/v1/discovery/bindings/preview',headers={'X-CSRF-Token':'bad'},json={'source_id':s['id'],'expected_revision':1}).status_code==403
    assert c.post('/api/v1/discovery/bindings/preview',json={'source_id':str(uuid4()),'expected_revision':1}).status_code==404
    assert c.patch('/api/v1/discovery/settings',json={'expected_revision':1,'patch':{'live_enabled':True}}).status_code==422
    assert c.get('/api/v1/discovery/candidates?limit=100000').status_code==422
    assert c.get('/api/v1/discovery/candidates?cursor=bad').status_code==422
    c.cookies.clear()
    assert c.get('/api/v1/discovery/candidates').status_code==401
    assert adapter.calls==0


def test_global_refresh_queues_confirmed_accounts_once(connected):
    app,c,_=connected;s=source(c)
    p=c.post('/api/v1/discovery/bindings/preview',json={'source_id':s['id'],'expected_revision':1}).json()
    c.post('/api/v1/discovery/bindings/confirm',json={'preview_id':p['preview_id'],'digest':p['digest'],'expected_revision':1,'enabled':True})
    c.patch('/api/v1/discovery/settings',json={'expected_revision':1,'patch':{'paused':False}})
    result=c.post('/api/v1/discovery/refresh',json={})
    assert result.status_code==202,result.text
    assert result.json()['queued']==1
