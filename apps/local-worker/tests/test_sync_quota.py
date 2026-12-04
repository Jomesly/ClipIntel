"""One fixture remote project ledger for concurrent local/cloud attempts."""
from datetime import timedelta
import threading
from uuid import uuid4
import pytest
from clipintel.discovery.models import stamp
from clipintel.management.errors import ManagementError
from clipintel.integrations.youtube_quota import YouTubeQuota,pacific_day
from test_sync_apply import setup_sync,NOW


class RemoteQuota:
    def __init__(self,owner):self.owner=owner;self.lock=threading.Lock();self.spent={};self.reservations={};self.down=False;self.generation=0
    def rpc(self,name,payload):
        if self.down:raise ConnectionError('fixture outage')
        with self.lock:
            project=payload['project_reference'];day=payload.get('quota_day',pacific_day(NOW));key=(project,day)
            if name=='transfer_quota':
                self.generation=max(self.generation,payload['expected_generation']+1)
                self.spent[key]=max(self.spent.get(key,0),payload['spent_watermark'])
                return {'owner_id':self.owner,'project_reference':project,'quota_day':day,'generation':self.generation,
                    'mode':payload['mode'],'spent_watermark':self.spent[key],'limit_units':payload['limit_units'],'server_time':stamp(NOW)}
            if name=='reserve_quota':
                previous=self.reservations.get(payload['operation_id'])
                if previous:return previous
                if self.spent.get(key,0)>=payload['limit_units']:raise ManagementError(429,'quota_exhausted','Fixture central allowance exhausted')
                self.spent[key]=self.spent.get(key,0)+1
                result={'reservation_id':payload['operation_id'],'project_reference':project,'quota_day':day,'endpoint':payload['endpoint'],'units':1,'generation':self.generation}
                self.reservations[payload['operation_id']]=result;return result
            if name in ('record_attempt','finish_quota'):return {'ok':True}
            raise AssertionError(name)


def quota(store,artifact_dir):
    from clipintel.synchronization.quota import QuotaCoordinator
    from clipintel.synchronization.recovery import RecoveryFence
    d,_=setup_sync(store,'youtube');remote=RemoteQuota(store.owner_id)
    fence=RecoveryFence(artifact_dir/'quota-journal',store.owner_id,clock=lambda:NOW);fence.initialize_new(confirmed_new=True)
    return QuotaCoordinator(d,remote,clock=lambda:NOW,recovery=fence,console_limit=3),remote,d


def test_enrollment_transfers_spent_and_uncertain_local_baseline(store,artifact_dir):
    c,remote,d=quota(store,artifact_dir)
    local=YouTubeQuota(d,'project',clock=lambda:NOW,console_limit=3)
    a=local.reserve('channels');local.record_attempt(a)
    local.reserve('videos')  # Uncertain reservation must transfer too.
    ack=c.transfer('project','cloud',0,str(uuid4()),NOW)
    assert ack['spent_watermark']==2
    reservation=c.reserve('project','channels',str(uuid4()),NOW)
    c.record_attempt(reservation);c.finish(reservation,'success')
    with pytest.raises(ManagementError):c.reserve('project','channels',str(uuid4()),NOW)
    with pytest.raises(ManagementError):local.reserve('channels')


def test_remote_outage_never_falls_back_or_resets_on_key_rotation(store,artifact_dir):
    c,remote,d=quota(store,artifact_dir);c.transfer('project','cloud',0,str(uuid4()),NOW)
    first=c.reserve('project','videos',str(uuid4()),NOW)
    remote.down=True
    with pytest.raises(ConnectionError):c.reserve('project','videos',str(uuid4()),NOW)
    with pytest.raises(ManagementError):YouTubeQuota(d,'project',clock=lambda:NOW).reserve('videos')
    remote.down=False
    from clipintel.synchronization.quota import QuotaCoordinator
    restarted=QuotaCoordinator(d,remote,clock=lambda:NOW,recovery=c.recovery,console_limit=3)
    assert restarted.reserve('project','videos',first.id,NOW).id==first.id
    assert remote.spent[('project',pacific_day(NOW))]==1


def test_local_default_and_pacific_dst_are_preserved(store,artifact_dir):
    c,remote,d=quota(store,artifact_dir)
    reservation=c.reserve('unenrolled','channels',str(uuid4()),NOW)
    c.record_attempt(reservation);c.finish(reservation,'success')
    assert not remote.spent
    from datetime import datetime,timezone
    before=datetime(2026,11,1,6,59,tzinfo=timezone.utc);after=before+timedelta(minutes=2)
    assert pacific_day(before)=='2026-10-31' and pacific_day(after)=='2026-11-01'


def test_quota_journal_survives_pre_enrollment_sqlite_restore(store,artifact_dir):
    c,remote,d=quota(store,artifact_dir);before=artifact_dir/'quota-before.sqlite3';store.backup(before)
    c.transfer('project','cloud',0,str(uuid4()),NOW)
    from clipintel.management.store import open_store
    from clipintel.discovery.store import DiscoveryStore
    restored=open_store(before,store.owner_id)
    try:
        # The raw local ledger must consult the independent journal at live readiness;
        # coordinator itself must never infer an unenrolled project from rolled-back SQL.
        from clipintel.synchronization.quota import QuotaCoordinator
        other=QuotaCoordinator(DiscoveryStore(restored),remote,clock=lambda:NOW,recovery=c.recovery,console_limit=3)
        remote.down=True
        with pytest.raises((ConnectionError,ManagementError)):other.reserve('project','channels',str(uuid4()),NOW)
    finally:restored.close()


def test_transfer_baseline_includes_reservation_racing_enrollment(store,artifact_dir,monkeypatch):
    c,remote,d=quota(store,artifact_dir);original=c.recovery.prepare_quota;called=False
    def racing(request):
        nonlocal called
        original(request)
        if not called:
            called=True;YouTubeQuota(d,'project',clock=lambda:NOW).reserve('channels')
    monkeypatch.setattr(c.recovery,'prepare_quota',racing)
    ack=c.transfer('project','cloud',0,str(uuid4()),NOW)
    assert ack['spent_watermark']==1


def test_restored_local_quota_receives_remote_spent_baseline(store,artifact_dir):
    from clipintel.synchronization.recovery import RecoveryFence
    from test_sync_authority import RemoteAuthority
    c,remote,d=quota(store,artifact_dir)
    request={'project_reference':'project','mode':'local','expected_generation':1,'operation_id':str(uuid4()),'quota_day':pacific_day(NOW),'spent_watermark':3,'limit_units':3}
    c.recovery.prepare_quota(request)
    ack={'owner_id':store.owner_id,'project_reference':'project','mode':'local','generation':2,'quota_day':pacific_day(NOW),'spent_watermark':3,'limit_units':3,'server_time':stamp(NOW)}
    c.recovery.record_quota(ack,request['operation_id'])
    health=RemoteAuthority(store.owner_id)
    health.rpc=lambda name,payload:{'owner_id':store.owner_id,'server_time':stamp(NOW),'authorities':[],'quotas':[ack]}
    assert c.recovery.reconcile(store,health).ready
    assert YouTubeQuota(d,'project',clock=lambda:NOW,console_limit=3).status()['remaining_local_units']==0
