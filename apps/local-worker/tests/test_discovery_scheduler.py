"""Controlled API pages drive real queue/persistence behavior; no live traffic."""
from datetime import timedelta
from types import SimpleNamespace
import pytest
from clipintel.management.errors import ManagementError
from test_discovery_migration import configured, bind, NOW


def setup(store):
    from clipintel.discovery.store import DiscoveryStore
    manager, source, _ = configured(store)
    discovery = DiscoveryStore(store)
    binding = bind(discovery, source)
    discovery.update_settings({'paused': False},1)
    return discovery,manager,source,binding


def page(lease, window, items=None, cursor=None):
    return {'items':items or [],'next_cursor':cursor,'window_start':window['started_at'],'window_end':window['ended_at']}


def item(clip_id='fixture-clip',**changes):
    return {'provider_id':clip_id,'account_id':'1001','url':'https://clips.twitch.tv/'+clip_id,
        'title':'Labeled synthetic clip','created_at':NOW-timedelta(minutes=5),'duration':30.0,
        'vod_id':None,'vod_offset':None,'view_count':20,'language':'en','thumbnail_url':None,**changes}


def test_crash_before_after_page_commit_idempotent(store):
    d,_,source,_ = setup(store)
    lease=d.claim_due(NOW,'worker-1');window=d.next_window(lease)
    result=d.upsert_page(lease,page(lease,window,[item(vod_offset=0)]),NOW,metrics_permitted=True,ranking_permitted=True)
    assert result.inserted==1 and result.complete
    d.release(lease,NOW)
    queued=d.candidates(); candidate=queued['items'][0]
    assert queued['total']==1 and candidate['vod_offset']==0
    assert candidate['discovery_date']=='2026-11-30' and candidate['discovery_time']=='000000'
    assert candidate['coverage']==0.2 and candidate['states']['acquisition_state']=='link-only'
    later=NOW+timedelta(minutes=16)
    d.request_refresh(source['id'],source['revision'],later)
    lease2=d.claim_due(later,'worker-2');window2=d.next_window(lease2)
    d.upsert_page(lease2,page(lease2,window2,[item(vod_offset=None)]),later,metrics_permitted=True,ranking_permitted=True)
    assert d.candidates()['total']==1
    assert d.candidates()['items'][0]['discovered_at']==candidate['discovered_at']
    assert d.candidates()['items'][0]['id']==candidate['id']


def test_expired_lease_fence_blocks_old_commit(store):
    d,_,_,_=setup(store)
    first=d.claim_due(NOW,'old')
    recovered=d.claim_due(NOW+timedelta(seconds=121),'new')
    assert recovered.job_id==first.job_id and recovered.fence>first.fence
    with pytest.raises(ManagementError,match='lease'):
        d.upsert_page(first,page(first,d.next_window(first),[item()]),NOW+timedelta(seconds=122))
    assert d.candidates()['total']==0


@pytest.mark.parametrize('action',['pause','detach','global-pause','identity'])
def test_pause_detach_deactivate_rotation_during_request(store,action):
    d,manager,source,_=setup(store);lease=d.claim_due(NOW,'first');window=d.next_window(lease)
    if action=='pause': manager.set_active('sources',source['id'],False,source['revision'])
    elif action=='detach': manager.set_association(source['id'],'creator',source['creator_ids'][0],False,source['revision'],detach=True)
    elif action=='identity': manager.update_entity('sources',source['id'],{'url':'https://www.twitch.tv/changed_fixture'},source['revision'])
    else: d.update_settings({'paused':True},2)
    with pytest.raises(ManagementError):d.upsert_page(lease,page(lease,window,[item()]),NOW)
    assert d.candidates()['total']==0


def test_dense_minute_reports_gap_without_stalling_new_windows(store):
    d,_,_,_=setup(store);lease=d.claim_due(NOW,'worker')
    store.conn.execute('UPDATE discovery_windows SET started_at=? WHERE job_id=?',((NOW-timedelta(minutes=1)).isoformat(timespec='microseconds'),lease.job_id))
    for i in range(9):
        window=d.next_window(lease)
        result=d.upsert_page(lease,page(lease,window,[item(f'x{i}-{j}') for j in range(100)],f'cursor{i}'),NOW)
    assert result.window_state=='coverage_gap'
    d.release(lease,NOW)
    assert d.runs()['items'][0]['coverage']=='gap'
    assert d.runs()['schedules'][0]['last_success'] is None


def test_invalid_repeated_cursor_bounded_restart(store):
    d,_,_,_=setup(store);lease=d.claim_due(NOW,'worker')
    for _ in range(4):
        window=d.next_window(lease)
        result=d.upsert_page(lease,page(lease,window,[], 'same'),NOW)
    assert result.window_state=='coverage_gap' and result.complete


def test_empty_success_is_not_failure(store):
    d,_,_,_=setup(store);lease=d.claim_due(NOW,'worker')
    d.upsert_page(lease,page(lease,d.next_window(lease)),NOW);d.release(lease,NOW)
    assert d.runs()['items'][0]['outcome']=='empty'
    assert d.runs()['schedules'][0]['last_success'] is not None


def test_manual_refresh_coalesces_and_shared_sources_observed_once(store):
    d,_,source,_=setup(store)
    _,second,_=configured(store,'fixture_two');bind(d,second)
    a=d.request_refresh(source['id'],1,NOW);b=d.request_refresh(second['id'],1,NOW)
    assert a['id']==b['id']
    lease=d.claim_due(NOW,'worker');d.upsert_page(lease,page(lease,d.next_window(lease),[item()]),NOW)
    assert len(d.candidates()['items'][0]['source_ids'])==2


def test_keyset_pagination_and_source_filters(store):
    d,_,source,_=setup(store);lease=d.claim_due(NOW,'worker')
    d.upsert_page(lease,page(lease,d.next_window(lease),[item('a'),item('b'),item('c')]),NOW)
    first=d.candidates(limit=2,source_id=source['id'])
    assert first['total']==3 and len(first['items'])==2 and first['next_cursor']
    second=d.candidates(limit=2,cursor=first['next_cursor'],source_id=source['id'])
    assert len(second['items'])==1
    assert not ({i['id'] for i in first['items']} & {i['id'] for i in second['items']})


def test_scheduler_runs_fixture_adapter_without_credentials(store):
    from clipintel.discovery.scheduler import DiscoveryScheduler
    d,_,_,_=setup(store)
    class Adapter:
        def discover(self,account,start,end,cursor=None):
            return {'items':[item()], 'next_cursor':None,'window_start':start,'window_end':end}
    result=DiscoveryScheduler(d,{'twitch':Adapter()},clock=lambda:NOW).tick(NOW)
    assert result.status=='complete' and result.requests==1 and d.candidates()['total']==1


def test_older_recent_clip_refreshes_metrics_and_missing_vod_without_rediscovery(store):
    from clipintel.discovery.scheduler import DiscoveryScheduler
    d,_,source,_=setup(store)
    lease=d.claim_due(NOW,'first')
    d.upsert_page(lease,page(lease,d.next_window(lease),[item(created_at=NOW-timedelta(hours=1))]),NOW,metrics_permitted=True,ranking_permitted=True)
    d.release(lease,NOW)
    later=NOW+timedelta(minutes=16)
    class Adapter:
        refresh_calls=[]
        def discover(self,account,start,end,cursor=None):
            return {'items':[], 'next_cursor':None,'window_start':start,'window_end':end}
        def refresh(self,ids):
            self.refresh_calls.append(ids)
            return [item(view_count=180,vod_id='2002',vod_offset=0,created_at=NOW-timedelta(hours=1))]
    adapter=Adapter()
    result=DiscoveryScheduler(d,{'twitch':adapter},clock=lambda:later,metrics_permitted=True,ranking_permitted=True).tick(later)
    candidate=d.candidates()['items'][0]
    assert adapter.refresh_calls==[['fixture-clip']]
    assert candidate['view_count']==180 and candidate['vod_id']=='2002' and candidate['vod_offset']==0
    assert candidate['coverage']==0.45 and candidate['discovered_at']==NOW.isoformat(timespec='microseconds')
    assert result.requests==2


def test_retry_429_uses_reset_without_consuming_failure_attempt(store):
    from clipintel.discovery.scheduler import DiscoveryScheduler
    from clipintel.integrations.http import ProviderError
    d,_,_,_=setup(store)
    class Adapter:
        def discover(self,*args,**kwargs):
            raise ProviderError('rate_limited',429,NOW+timedelta(minutes=2),True)
    result=DiscoveryScheduler(d,{'twitch':Adapter()},clock=lambda:NOW).tick(NOW)
    assert result.status=='rate-limited'
    job=dict(store.conn.execute('SELECT * FROM processing_jobs').fetchone())
    assert job['attempts']==0 and job['retry_at']==(NOW+timedelta(minutes=2)).isoformat(timespec='microseconds')
    assert d.claim_due(NOW+timedelta(seconds=30),'too-early') is None


def test_identity_rebind_preserves_actual_candidate_filter_provenance(store):
    d,manager,source,binding=setup(store);lease=d.claim_due(NOW,'worker')
    d.upsert_page(lease,page(lease,d.next_window(lease),[item()]),NOW);d.release(lease,NOW)
    manager.update_entity('sources',source['id'],{'url':'https://www.twitch.tv/fixture_new'},1)
    current=manager.get('sources',source['id'])
    d.reconcile_bindings(NOW);bind(d,current,'1002')
    historical=d.candidates(source_id=source['id'])['items'][0]
    assert historical['source_observations'][0]['provider_account_id']=='1001'
    assert historical['source_observations'][0]['account_id']==binding['account_id']


def test_invalid_provider_cursor_restarts_once_then_reports_gap(store):
    from clipintel.discovery.scheduler import DiscoveryScheduler
    from clipintel.integrations.http import ProviderError
    d,_,_,_=setup(store)
    class Adapter:
        def discover(self,account,start,end,cursor=None):
            if cursor: raise ProviderError('invalid_request',400)
            return {'items':[], 'next_cursor':'bad-cursor','window_start':start,'window_end':end}
    scheduler=DiscoveryScheduler(d,{'twitch':Adapter()},clock=lambda:NOW)
    first=scheduler.tick(NOW)
    assert first.status=='retrying'
    second=scheduler.tick(NOW+timedelta(seconds=1))
    # The same window gets one cursor restart; another malformed cursor becomes an explicit gap.
    assert second.status in ('partial','complete')
    assert any(run['coverage']=='gap' for run in d.runs()['items'])


def test_server_side_filters_sort_and_scoped_keysets(store):
    d,_,_,_=setup(store);lease=d.claim_due(NOW,'worker')
    d.upsert_page(lease,page(lease,d.next_window(lease),[item('long',duration=50),item('short',duration=10)]),NOW,ranking_permitted=True)
    assert d.candidates(min_duration=20,max_duration=60)['items'][0]['provider_content_id']=='long'
    assert d.candidates(min_duration=20,max_duration=60)['total']==1
    assert d.candidates(overnight=True)['total']==2
    assert d.candidates(availability='unavailable')['total']==0
    first=d.candidates(limit=1,sort='score');second=d.candidates(limit=1,sort='score',cursor=first['next_cursor'])
    assert first['items'][0]['id']!=second['items'][0]['id']
    with pytest.raises(ManagementError):d.candidates(sort='velocity',cursor=first['next_cursor'])


def test_storage_reserve_blocks_collection_without_deleting(store,monkeypatch):
    d,_,_,_=setup(store)
    import shutil
    monkeypatch.setattr(shutil,'disk_usage',lambda path:SimpleNamespace(free=1,total=100,used=99))
    from clipintel.discovery.scheduler import DiscoveryScheduler
    class Adapter:
        def discover(self,*args,**kwargs):raise AssertionError('No network before disk check')
    result=DiscoveryScheduler(d,{'twitch':Adapter()},clock=lambda:NOW).tick(NOW)
    assert result.status=='blocked' and 'storage_reserve' in result.errors
    assert store.path.exists()

