"""Authenticated local-only sync controls and zero-network disabled defaults."""
import json
from uuid import uuid4
from fastapi.testclient import TestClient
from clipintel.api import create_app
from test_sync_apply import NOW


def connected(artifact_dir,**extra):
    config={'data_dir':artifact_dir,'owner_id':str(uuid4()),'api_origin':'http://127.0.0.1:8765','web_origin':'http://127.0.0.1:3000','discovery_clock':lambda:NOW,**extra}
    app=create_app(config);client=TestClient(app,base_url=config['api_origin']);client.headers['Origin']=config['web_origin']
    token=json.loads((artifact_dir/'bootstrap.json').read_text())['token']
    csrf=client.post('/api/v1/session/bootstrap',json={'token':token}).json()['csrf_token'];client.headers['X-CSRF-Token']=csrf
    return app,client,config


def test_disabled_status_has_no_network_or_credential_setter(artifact_dir):
    app,c,config=connected(artifact_dir)
    try:
        response=c.get('/api/v1/synchronization/status')
        assert response.status_code==200,response.text
        value=response.json();assert value['state']=='disabled' and not value['live_enabled'] and not value['fixture']
        from clipintel.synchronization.models import SyncStatus
        assert SyncStatus.model_validate(value).state=='disabled'
        assert 'session_only_remote_credentials' in value['gate_reasons']
        assert app.state.synchronization.tick()['state']=='disabled'
        assert c.post('/api/v1/synchronization/refresh',json={}).json()['state']=='disabled'
        assert c.post('/api/v1/synchronization/credentials',json={'secret':'sentinel'}).status_code in (404,405)
        assert not (artifact_dir/'sync-recovery'/'sync-recovery.json').exists()
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()


def test_auth_csrf_strict_revision_and_manual_api_are_independent(artifact_dir):
    app,c,_=connected(artifact_dir)
    try:
        assert c.post('/api/v1/synchronization/pause',headers={'X-CSRF-Token':'bad'},json={'paused':True,'expected_revision':1}).status_code==403
        assert c.post('/api/v1/synchronization/pause',json={'paused':True,'expected_revision':1,'owner_id':str(uuid4())}).status_code==422
        assert c.post('/api/v1/groups',json={'display_name':'Independent fixture group'}).status_code==200
        c.cookies.clear();assert c.get('/api/v1/synchronization/status').status_code==401
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()


def test_live_runtime_requires_independent_recovery_even_with_policy_credentials(artifact_dir,monkeypatch):
    app,c,_=connected(artifact_dir,secure_cookies=True)
    try:
        from clipintel.discovery.retention import GateDecision
        import clipintel.discovery.service as service
        monkeypatch.setattr(service,'check_live_readiness',lambda *a:GateDecision(True,()))
        monkeypatch.setattr(app.state.discovery.secret_store,'status',lambda:{'configured':True,'generation':'synthetic'})
        gate=app.state.discovery.gate()
        assert not gate.allowed and 'synchronization_recovery_required' in gate.reasons
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()
