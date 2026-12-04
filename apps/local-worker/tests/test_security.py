from uuid import uuid4
import json
import pytest
from fastapi.testclient import TestClient
from clipintel.api import create_app


@pytest.fixture
def config(artifact_dir):
    return {'data_dir':artifact_dir, 'owner_id':str(uuid4()), 'api_origin':'http://127.0.0.1:8765', 'web_origin':'http://127.0.0.1:3000'}


def connect(config):
    app = create_app(config)
    client = TestClient(app,base_url=config['api_origin'])
    client.headers['Origin'] = config['web_origin']
    secret = json.loads((config['data_dir']/'bootstrap.json').read_text())['token']
    result = client.post('/api/v1/session/bootstrap',json={'token':secret})
    assert result.status_code == 200, result.text
    assert 'httponly' in result.headers['set-cookie'].lower()
    assert 'samesite=strict' in result.headers['set-cookie'].lower()
    client.headers['X-CSRF-Token'] = result.json()['csrf_token']
    return app,client,secret


def test_unauthenticated_denied(config):
    app = create_app(config)
    with TestClient(app,base_url=config['api_origin']) as client:
        for collection in ('creators','groups','platforms','sources'):
            assert client.get('/api/v1/'+collection).status_code == 401
            assert client.post('/api/v1/'+collection,headers={'Origin':config['web_origin']},json={}).status_code == 401


def test_origin_host_csrf_denied(config):
    app,client,_ = connect(config)
    for headers in ({'Origin':'https://evil.example'}, {'Host':'evil.example'}, {'X-CSRF-Token':'wrong'}):
        response = client.post('/api/v1/groups',json={'display_name':'Denied fixture'},headers=headers)
        assert response.status_code == 403
    client.headers.pop('Origin')
    assert client.post('/api/v1/groups',json={'display_name':'No origin'}).status_code == 403
    assert client.get('/api/v1/groups',headers={'Origin':'null'}).status_code == 403
    assert client.get('/api/v1/groups').json()['total'] == 0
    client.close()


def test_bootstrap_expiry_replay_and_session_expiry(config):
    app,client,secret = connect(config)
    assert client.post('/api/v1/session/bootstrap',json={'token':secret}).status_code == 401
    app.state.security.sessions[next(iter(app.state.security.sessions))]['expires'] = 0
    assert client.get('/api/v1/groups').status_code == 401
    client.close()
    app = create_app(config)
    app.state.security.bootstrap_expires = 0
    with TestClient(app,base_url=config['api_origin']) as client:
        token = json.loads((config['data_dir']/'bootstrap.json').read_text())['token']
        assert client.post('/api/v1/session/bootstrap',headers={'Origin':config['web_origin']},json={'token':token}).status_code == 401


def test_crud_state_associations_stale_update_409(config):
    app,c,_ = connect(config)
    p = c.post('/api/v1/platforms',json={'display_name':'Fixture network'}).json()
    a = c.post('/api/v1/creators',json={'display_name':'Fixture creator'}).json()
    g = c.post('/api/v1/groups',json={'display_name':'Fixture group'}).json()
    r = c.post('/api/v1/sources',json={'platform_id':p['id'],'label':'Main','url':'https://example.com/main','creator_ids':[a['id']]}).json()
    changed = c.patch('/api/v1/creators/'+a['id'],json={'expected_revision':1,'patch':{'display_name':'Renamed'}})
    assert changed.status_code == 200
    assert c.patch('/api/v1/creators/'+a['id'],json={'expected_revision':1,'patch':{'display_name':'Stale'}}).status_code == 409
    r = c.post('/api/v1/sources/'+r['id']+'/associations',json={'expected_revision':r['revision'],'kind':'group','target_id':g['id'],'active':True}).json()
    assert r['group_ids'] == [g['id']]
    r = c.patch('/api/v1/sources/'+r['id']+'/associations',json={'expected_revision':r['revision'],'kind':'creator','target_id':a['id'],'detach':True}).json()
    assert r['creator_ids'] == [] and r['group_ids'] == [g['id']]
    assert c.patch('/api/v1/groups/'+g['id']+'/state',json={'expected_revision':1,'state':'paused'}).status_code == 200
    assert not c.get('/api/v1/sources/'+r['id']).json()['effective_enabled']
    c.close()


def test_other_owner_foreign_keys_denied(config):
    app,c,_ = connect(config)
    from clipintel.management.store import open_store
    from clipintel.management.service import ManagementService
    foreign = open_store(config['data_dir']/'management.sqlite3',str(uuid4()))
    group = ManagementService(foreign).create_group({'display_name':'Foreign fixture'})
    foreign.close()
    assert c.post('/api/v1/creators',json={'display_name':'Bad reference','group_ids':[group['id']]}).status_code == 403
    assert c.get('/api/v1/groups').json()['total'] == 0
    assert c.get('/api/v1/groups/'+group['id']).status_code == 404
    c.close()


def test_secrets_redacted_and_body_bounded(config,caplog):
    app,c,_ = connect(config)
    p = c.post('/api/v1/platforms',json={'display_name':'Fixture'}).json()
    r = c.post('/api/v1/sources',json={'platform_id':p['id'],'label':'Secret URL','url':'https://example.com/?token=fixture-secret','creator_ids':[]})
    assert r.status_code == 422
    assert 'fixture-secret' not in r.text + caplog.text
    r = c.post('/api/v1/creators',json={'display_name':{'secret':'fixture-secret'}})
    assert r.status_code == 422 and 'fixture-secret' not in r.text
    assert c.post('/api/v1/creators',content=b'x'*5_000_001).status_code == 413
    c.close()


def test_logout_and_preflight(config):
    app,c,_ = connect(config)
    assert c.options('/api/v1/groups',headers={'Access-Control-Request-Method':'POST','Access-Control-Request-Headers':'content-type,x-csrf-token'}).status_code == 204
    assert c.options('/api/v1/groups',headers={'Origin':'http://evil.example'}).status_code == 403
    assert c.post('/api/v1/session/logout').status_code == 200
    assert c.get('/api/v1/groups').status_code == 401
    c.close()


def test_import_export_api_uses_security_and_atomic_preview(config):
    app,c,_ = connect(config)
    data = {'schema_version':1,'groups':[{'display_name':'Imported fixture'}]}
    denied = c.post('/api/v1/imports/preview?format=json',json=data,headers={'X-CSRF-Token':'invalid'})
    assert denied.status_code == 403
    preview = c.post('/api/v1/imports/preview?format=json',json=data)
    assert preview.status_code == 200
    assert c.get('/api/v1/groups').json()['total'] == 0
    p = preview.json()
    response = c.post('/api/v1/imports/'+p['id']+'/confirm',json={'digest':p['digest']})
    assert response.status_code == 200
    assert c.get('/api/v1/exports/configuration').json()['groups'][0]['display_name'] == 'Imported fixture'
    csv = c.get('/api/v1/exports/configuration?format=csv')
    assert csv.status_code == 200 and 'record_type' in csv.text
    c.close()


def test_existing_explicit_acl_grants_removed_from_directory_and_files(artifact_dir):
    import os
    import subprocess
    from clipintel.security import LocalSecurity
    if os.name!='nt':
        pytest.skip('Windows ACL')
    data=artifact_dir/'previously-permissive'
    data.mkdir()
    existing=data/'bootstrap.json'
    existing.write_text('{}')
    for path,grant in ((data,'*S-1-1-0:(OI)(CI)RX'),(existing,'*S-1-1-0:R')):
        subprocess.run(['icacls',str(path),'/grant',grant],check=True,capture_output=True)
    LocalSecurity(data)
    for path in (data,existing,data/'owner.json'):
        command="(Get-Acl -LiteralPath '"+str(path).replace("'","''")+"').Access | ForEach-Object { $_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value }"
        sids=subprocess.run(['powershell','-NoProfile','-Command',command],capture_output=True,text=True,check=True).stdout.splitlines()
        assert 'S-1-1-0' not in sids
        assert len(set(sids))==1


def test_malformed_import_metadata_returns_all_rows_not_500(config):
    _,c,_=connect(config)
    result=c.post('/api/v1/imports/preview?format=json',json={'schema_version':1,'groups':[{'id':42,'display_name':'Bad ID'},{'id':[],'display_name':'Also bad'}]})
    assert result.status_code==200
    assert len(result.json()['errors'])==2
    assert c.get('/api/v1/groups').json()['total']==0
    c.close()


@pytest.mark.parametrize('bad_id',[42,{},[],None])
def test_association_ids_are_validated_without_internal_errors(config,bad_id):
    _,c,_=connect(config)
    p=c.post('/api/v1/platforms',json={'display_name':'Fixture'}).json()
    a=c.post('/api/v1/creators',json={'display_name':'Fixture'}).json()
    r=c.post('/api/v1/sources',json={'platform_id':p['id'],'label':'Fixture','url':'https://example.com/fixture','creator_ids':[a['id']]}).json()
    response=c.patch('/api/v1/sources/'+r['id']+'/associations',json={'expected_revision':r['revision'],'kind':'creator','target_id':bad_id})
    assert response.status_code==422
    c.close()
