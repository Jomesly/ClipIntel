"""Real SQLite persistence, fixture sync and session-only restart boundaries."""
from uuid import uuid4
from test_sync_api import connected
from test_sync_apply import setup_sync,incoming,NOW


class FixtureRemote:
    fixture=True
    def __init__(self):self.pages=[];self.calls=[];self.down=False;self.epoch=0;self.staged={}
    def rpc(self,name,request):
        self.calls.append(name)
        if self.down:raise ConnectionError('SYNTHETIC_UNTRUSTED_DETAIL')
        if name=='read_health':return {'server_time':NOW.isoformat(),'config_epoch':self.epoch,'scopes':[{'scope_id':p.scope_id,'stream_epoch':p.stream_epoch,'upper_watermark':p.upper_watermark,'account_id':p.events[0].account_id,'namespace':p.events[0].namespace} for p in self.pages]}
        if name=='stage_config':
            key=request['snapshot_id'];self.staged.setdefault(key,{})[request['index']]=request
            next_index=next((n for n in range(request['total']) if n not in self.staged[key]),request['total'])
            return {'accepted':True,'next_index':next_index}
        if name=='commit_config':
            self.epoch=self.staged[request['snapshot_id']][0]['epoch'];return {'accepted':True,'epoch':self.epoch}
        if name=='read_events':
            page=next(p for p in self.pages if p.scope_id==request['scope_id'])
            if request['after_cursor']==page.next_cursor:
                return page.model_copy(update={'after_cursor':page.next_cursor,'events':[]}).model_dump(mode='json')
            return page.model_dump(mode='json')
        if name=='ack_events':return {'accepted':True,'cursor':request['cursor']}
        raise AssertionError(name)


def test_fixture_sync_persists_cursor_then_restart_replays_no_duplicates(artifact_dir):
    remote=FixtureRemote();app,c,config=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote)
    with app.state.discovery.store() as d:
        d,b=setup_sync(d.store);remote.pages=[incoming(d.store,d,b)]
    first=c.post('/api/v1/synchronization/refresh',json={})
    assert first.status_code==200,first.text
    assert first.json()['fixture'] and first.json()['last_success'] and first.json()['pending_ack']==0
    assert 'stage_config' in remote.calls and remote.calls.index('commit_config')<remote.calls.index('read_events')
    app.state.synchronization.close();app.state.discovery.close();c.close()
    other,c,_=connected(artifact_dir,**{k:v for k,v in config.items() if k not in ('data_dir',)})
    try:
        c.post('/api/v1/synchronization/refresh',json={})
        with other.state.discovery.store() as d:
            assert d.db.execute('SELECT count(*) FROM content_items').fetchone()[0]==1
            assert d.db.execute('SELECT count(*) FROM sync_inbox').fetchone()[0]==1
    finally:c.close();other.state.synchronization.close();other.state.discovery.close()


def test_pause_revision_persistence_and_outage_never_blocks_manual_work(artifact_dir):
    remote=FixtureRemote();app,c,_=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote)
    try:
        status=c.get('/api/v1/synchronization/status').json();revision=status['revision']
        paused=c.post('/api/v1/synchronization/pause',json={'paused':True,'expected_revision':revision})
        assert paused.status_code==200 and paused.json()['state']=='paused'
        assert c.post('/api/v1/synchronization/pause',json={'paused':False,'expected_revision':revision}).status_code==409
        c.post('/api/v1/synchronization/pause',json={'paused':False,'expected_revision':paused.json()['revision']})
        remote.down=True
        result=c.post('/api/v1/synchronization/refresh',json={}).json()
        assert result['state']=='offline' and 'SYNTHETIC' not in str(result)
        assert c.post('/api/v1/groups',json={'display_name':'Works during outage'}).status_code==200
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()


def test_runtime_retries_failures_five_total_then_stops_automatic_network(artifact_dir):
    from datetime import timedelta
    clock=[NOW];remote=FixtureRemote();remote.down=True
    app,c,_=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote,discovery_clock=lambda:clock[0])
    try:
        for _ in range(7):app.state.synchronization.tick();clock[0]+=timedelta(minutes=5)
        assert len(remote.calls)==5
        assert app.state.synchronization.status()['last_error']=='retry_exhausted'
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()


def test_runtime_recovers_same_epoch_historical_gap_without_erasing_human_state(artifact_dir):
    remote=FixtureRemote();app,c,_=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote)
    try:
        with app.state.discovery.store() as d:
            d,b=setup_sync(d.store);first=incoming(d.store,d,b);remote.pages=[first]
        assert app.state.synchronization.tick(force=True)['state']=='fixture'
        with app.state.discovery.store() as d:d.db.execute("UPDATE clip_candidates SET review_state='human-kept'")
        replacement=first.model_copy(update={'after_cursor':0,'next_cursor':9,'upper_watermark':9,'events':[first.events[0].model_copy(update={'sequence':9,'id':str(uuid4())})]})
        remote.pages=[replacement];original=remote.rpc
        def snapshot_rpc(name,request):
            if name=='read_events':return {'status':'resnapshot_required'}
            if name=='read_snapshot':return {'page':replacement.model_dump(mode='json'),'coverage':'historical_gap','complete':True}
            return original(name,request)
        remote.rpc=snapshot_rpc
        status=app.state.synchronization.tick(force=True)
        assert status['state']=='partial' and status['coverage']=='historical_gap'
        with app.state.discovery.store() as d:
            assert d.db.execute('SELECT cursor FROM sync_cursors').fetchone()[0]==9
            assert d.db.execute('SELECT count(*) FROM content_items').fetchone()[0]==1
            assert d.db.execute('SELECT review_state FROM clip_candidates').fetchone()[0]=='human-kept'
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()


def test_configuration_larger_than_turn_resumes_and_pending_scopes_drain_without_five_minute_delay(artifact_dir,monkeypatch):
    from clipintel.synchronization.capture import ConfigSnapshot
    from clipintel.synchronization.models import ConfigChunk,canonical
    import clipintel.synchronization.runtime as runtime
    import hashlib
    remote=FixtureRemote();app,c,_=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote)
    try:
        # Force21 legal chunks without a large fixture/database allocation.
        with app.state.discovery.store() as d:
            d,b=setup_sync(d.store);scope_ids=[str(uuid4()) for _ in range(6)]
            remote.pages=[incoming(d.store,d,b,scope=scope,provider_content_id='fixture'+str(n)) for n,scope in enumerate(scope_ids)]
        original=runtime.capture_configuration
        def many_chunks(store,epoch,**kwargs):
            snap=original(store,epoch,**kwargs)
            records=[r for chunk in snap.chunks for r in chunk.records]
            total=21;digest=hashlib.sha256(canonical([r.model_dump(mode='json') for r in records])).hexdigest()
            chunks=tuple(ConfigChunk(snapshot_id=snap.snapshot_id,owner_id=store.owner_id,epoch=epoch,index=n,total=total,digest=digest,records=records if n==0 else []) for n in range(total))
            return ConfigSnapshot(snap.snapshot_id,epoch,digest,chunks)
        monkeypatch.setattr(runtime,'capture_configuration',many_chunks)
        assert app.state.synchronization.tick()['state']=='pending-config'
        for _ in range(5):result=app.state.synchronization.tick()
        assert result['state']=='fixture' and result['pending_config']==0
        with app.state.discovery.store() as d:assert d.db.execute('SELECT count(*) FROM content_items').fetchone()[0]==6
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()


def test_transport_failure_becomes_honest_offline_status(artifact_dir):
    from clipintel.synchronization.transport import SyncTransportError
    remote=FixtureRemote()
    def unavailable(name,request):raise SyncTransportError('unavailable',retry_at=NOW)
    remote.rpc=unavailable
    app,c,_=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote)
    try:
        status=app.state.synchronization.tick()
        assert status['state']=='offline' and status['last_error']=='unavailable'
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()


def test_local_turn_uses_available_rpc_budget_for_small_scopes(artifact_dir):
    remote=FixtureRemote();app,c,_=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote)
    try:
        with app.state.discovery.store() as d:
            d,b=setup_sync(d.store)
            remote.pages=[incoming(d.store,d,b,scope=str(uuid4()),provider_content_id='budget'+str(n)) for n in range(13)]
        status=app.state.synchronization.tick()
        with app.state.discovery.store() as d:
            assert d.db.execute('SELECT count(*) FROM content_items').fetchone()[0]==8
        assert status['state']=='partial' and status['pending_ack']==0
        assert remote.calls.count('ack_events')==8
        assert len(remote.calls)<=20
        first_turn_calls=len(remote.calls)
        assert app.state.synchronization.tick()['state']=='fixture'
        with app.state.discovery.store() as d:
            assert d.db.execute('SELECT count(*) FROM content_items').fetchone()[0]==13
        assert remote.calls.count('ack_events')==13
        assert len(remote.calls)-first_turn_calls<=20
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()
