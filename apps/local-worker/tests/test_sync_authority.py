"""Fenced handoff and scheduler denial through real SQLite state."""
from datetime import timedelta
from uuid import uuid4
import pytest
from clipintel.discovery.models import stamp
from clipintel.management.errors import ManagementError
from test_sync_apply import setup_sync,NOW


class RemoteAuthority:
    def __init__(self,owner):self.owner=owner;self.wait=False;self.down=False;self.states={};self.operations={};self.now=NOW
    def rpc(self,name,payload):
        if self.down:raise ConnectionError('fixture outage')
        if name=='transfer_authority':
            operation=payload['operation_id']
            previous=self.operations.get(operation)
            if previous and previous['authority']!='quiescing':return previous
            waiting=self.wait or self.now < __import__('clipintel.discovery.models',fromlist=['utc']).utc(payload.get('drain_until',self.now))
            value={'owner_id':self.owner,'account_id':payload['account_id'],'authority':'quiescing' if waiting else payload['target'],
                'generation':payload['expected_generation']+1,'server_time':stamp(self.now),'grant_until':stamp(self.now+timedelta(seconds=120))}
            self.operations[operation]=value;self.states[value['account_id']]=value
            return value
        if name=='read_health':return {'owner_id':self.owner,'server_time':stamp(self.now),'authorities':list(self.states.values()),'quotas':[]}
        raise AssertionError(name)


def coordinator(store,artifact_dir):
    from clipintel.synchronization.authority import AuthorityCoordinator
    from clipintel.synchronization.recovery import RecoveryFence
    remote=RemoteAuthority(store.owner_id)
    fence=RecoveryFence(artifact_dir/'recovery',store.owner_id,clock=lambda:remote.now);fence.initialize_new(confirmed_new=True)
    return AuthorityCoordinator(store,remote,lambda:remote.now,recovery=fence,fixture=True),remote,fence


def handoff(c,remote,account,target,generation,operation=None):
    operation=operation or str(uuid4())
    state=c.begin_handoff(account,target,generation,operation)
    if state.authority=='quiescing':
        remote.now+=timedelta(seconds=151)
        state=c.resume_handoff(operation)
    return state


def test_handoff_blocks_local_claim_and_rejects_inflight_commit(store,artifact_dir):
    d,b=setup_sync(store);old=d.claim_due(NOW,'old')
    c,remote,_=coordinator(store,artifact_dir)
    op=str(uuid4());result=handoff(c,remote,b['account_id'],'cloud',0,op)
    assert result.authority=='cloud' and result.generation==1
    assert d.claim_due(NOW+timedelta(hours=1),'other') is None
    with pytest.raises(ManagementError):d._check_lease(old,NOW)
    assert c.begin_handoff(b['account_id'],'cloud',0,op)==result


def test_partition_stays_quiescing_and_resume_waits_for_server(store,artifact_dir):
    d,b=setup_sync(store);c,remote,_=coordinator(store,artifact_dir);op=str(uuid4());remote.down=True
    with pytest.raises(ConnectionError):c.begin_handoff(b['account_id'],'cloud',0,op)
    assert d.claim_due(NOW,'blocked') is None
    remote.down=False;remote.wait=True
    assert c.resume_handoff(op).authority=='quiescing'
    assert d.claim_due(NOW+timedelta(days=1),'still-blocked') is None
    remote.wait=False
    remote.now+=timedelta(seconds=151)
    assert c.resume_handoff(op).authority=='cloud'


def test_returned_local_authority_has_new_lease_generation(store,artifact_dir):
    d,b=setup_sync(store);c,remote,_=coordinator(store,artifact_dir)
    handoff(c,remote,b['account_id'],'cloud',0)
    result=handoff(c,remote,b['account_id'],'local',1)
    assert result.generation==2
    lease=d.claim_due(NOW,'local-again')
    assert lease is not None and lease.authority_generation==2
    d._check_lease(lease,NOW)


def test_youtube_cloud_authority_cannot_claim_uploads(store,artifact_dir):
    from clipintel.discovery.youtube_store import YouTubeStore
    d,b=setup_sync(store,'youtube');c,_,_=coordinator(store,artifact_dir)
    c.begin_handoff(b['account_id'],'cloud',0,str(uuid4()))
    assert YouTubeStore(d).claim_uploads_due(NOW,'no-local') is None


def test_operation_cannot_change_target_or_account(store,artifact_dir):
    d,b=setup_sync(store);c,remote,_=coordinator(store,artifact_dir);op=str(uuid4())
    handoff(c,remote,b['account_id'],'cloud',0,op)
    with pytest.raises(ValueError):c.begin_handoff(b['account_id'],'local',1,op)


def test_expired_grant_cannot_claim_or_commit(store,artifact_dir):
    d,b=setup_sync(store);c,remote,_=coordinator(store,artifact_dir)
    handoff(c,remote,b['account_id'],'cloud',0)
    handoff(c,remote,b['account_id'],'local',1)
    grant=c.authorize_claim(b['account_id'],remote.now+timedelta(seconds=20))
    with pytest.raises(ValueError):c.authorize_claim(b['account_id'],remote.now+timedelta(seconds=100))
    assert d.claim_due(remote.now+timedelta(minutes=3),'expired') is None
    with pytest.raises(ValueError):c.validate_commit(grant,remote.now+timedelta(minutes=3))


def test_premature_final_ack_never_promotes_new_scheduler(store,artifact_dir):
    d,b=setup_sync(store);old=d.claim_due(NOW,'active-request');c,remote,_=coordinator(store,artifact_dir)
    original=remote.rpc
    def premature(name,request):
        ack=original(name,request)
        if name=='transfer_authority':ack={**ack,'authority':request['target']}
        return ack
    remote.rpc=premature
    with pytest.raises(ValueError):c.begin_handoff(b['account_id'],'cloud',0,str(uuid4()))
    assert d.claim_due(NOW,'second') is None


def test_handoff_rechecks_generation_inside_transaction(store,artifact_dir,monkeypatch):
    d,b=setup_sync(store);c,remote,fence=coordinator(store,artifact_dir)
    original=fence.prepare_enrollment
    def concurrent_transfer(operation):
        original(operation)
        store.conn.execute("INSERT INTO sync_authorities(owner_id,account_id,authority,generation) VALUES(?,?,'cloud',5)",(store.owner_id,b['account_id']))
    monkeypatch.setattr(fence,'prepare_enrollment',concurrent_transfer)
    with pytest.raises(ValueError):c.begin_handoff(b['account_id'],'cloud',0,str(uuid4()))
    assert not remote.operations


def test_quiescing_ends_old_monitoring_run_and_short_grant_cannot_start_request(store,artifact_dir):
    d,b=setup_sync(store);old=d.claim_due(NOW,'old');c,remote,_=coordinator(store,artifact_dir)
    handoff(c,remote,b['account_id'],'cloud',0)
    assert store.conn.execute('SELECT outcome FROM monitoring_runs WHERE id=?',(old.run_id,)).fetchone()[0]!='running'
    handoff(c,remote,b['account_id'],'local',1)
    assert d.claim_due(remote.now+timedelta(seconds=100),'insufficient-deadline') is None


def test_handoff_between_selection_and_dispatch_sends_no_new_provider_request(store,artifact_dir,monkeypatch):
    from clipintel.discovery.scheduler import DiscoveryScheduler
    d,b=setup_sync(store);c,remote,_=coordinator(store,artifact_dir);calls=[]
    original=d.next_window
    def handing_off(lease):
        window=original(lease);c.begin_handoff(b['account_id'],'cloud',0,str(uuid4()));return window
    monkeypatch.setattr(d,'next_window',handing_off)
    class Adapter:
        def discover(self,*args,**kwargs):calls.append(True);return {'items':[],'next_cursor':None,'window_start':NOW,'window_end':NOW}
    DiscoveryScheduler(d,{'twitch':Adapter()},clock=lambda:NOW).tick()
    assert not calls
