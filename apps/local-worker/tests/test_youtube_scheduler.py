"""Synthetic upload pages exercise real SQLite leases/checkpoints and restarts."""
from datetime import timedelta
from uuid import uuid4
import pytest
from clipintel.discovery.models import stamp
from clipintel.discovery.store import DiscoveryStore
from clipintel.discovery.youtube_policy import YouTubeCachePolicy
from clipintel.management.errors import ManagementError
from clipintel.management.service import ManagementService
from test_discovery_migration import NOW


def setup_youtube(store):
    from clipintel.discovery.youtube_store import YouTubeStore
    m=ManagementService(store)
    creator=m.create_creator({'display_name':'Synthetic creator'})
    platform=m.create_platform({'display_name':'Synthetic YouTube','adapter_key':'youtube'})
    source=m.upsert_source({'platform_id':platform['id'],'label':'Synthetic channel',
        'url':'https://www.youtube.com/channel/UCfixture','creator_ids':[creator['id']]})
    d=DiscoveryStore(store,provenance='fixture'); d.update_settings({'paused':False},1)
    yt=YouTubeStore(d)
    binding=yt.bind_channel(source['id'],channel(),source['revision'],NOW,enabled=True)
    return yt,m,source,binding


def channel(**changes):
    return {'channel_id':'UCfixture','uploads_playlist_id':'UUfixture','title':'Synthetic channel',
        'handle':'@fixture','observed_at':NOW,'provenance':'fixture',**changes}


def upload(ident='video001',**changes):
    return {'playlist_item_id':'playlist-'+ident,'video_id':ident,'playlist_id':'UUfixture',
        'channel_id':'UCfixture','added_at':NOW-timedelta(hours=1),'video_published_at':None,**changes}


def details(ident='video001',**changes):
    return {'video_id':ident,'channel_id':'UCfixture','title':'Synthetic '+ident,'published_at':None,
        'duration_seconds':None,'reported_live_state':'none','actual_start':None,'actual_end':None,
        'privacy_status':None,'upload_status':None,'availability':'available','observed_at':NOW,
        'provenance':'fixture',**changes}


def page(*ids,cursor=None):
    return {'items':tuple(upload(i) for i in ids),'next_page_token':cursor}


def commit(yt,lease,p,vs=None,now=NOW):
    return yt.commit_upload_page(lease,p,vs if vs is not None else tuple(details(i['video_id']) for i in p['items']),now,'fixture-generation')


def test_upload_page_checkpoint_persists_and_reclaimed_lease_rejects_old_writer(store):
    from clipintel.discovery.youtube_store import YouTubeStore
    yt,_,_,_=setup_youtube(store)
    old=yt.claim_uploads_due(NOW,'old')
    assert yt.scan_for(old)['next_page_token'] is None
    committed=commit(yt,old,page('one',cursor='next-page'))
    assert committed.inserted==1 and not committed.complete
    restored=YouTubeStore(DiscoveryStore(store,provenance='fixture'))
    current=restored.claim_uploads_due(NOW+timedelta(seconds=121),'new')
    assert current.job_id==old.job_id and current.fence>old.fence
    assert restored.scan_for(current)['next_page_token']=='next-page'
    with pytest.raises(ManagementError):
        commit(yt,old,page('stale'))
    commit(restored,current,page('two'),now=NOW+timedelta(seconds=121))
    restored.finish_scan(current,NOW+timedelta(seconds=121),outcome='complete',coverage='full-accessible-collection')
    assert restored.videos(now=NOW+timedelta(seconds=122))['total']==2


def test_page_and_checkpoint_rollback_together_on_wrong_account(store):
    yt,_,_,_=setup_youtube(store); lease=yt.claim_uploads_due(NOW,'worker')
    with pytest.raises(ManagementError):
        commit(yt,lease,page('one','two',cursor='next'),(details('one'),details('two',channel_id='UCwrong')))
    assert yt.videos(now=NOW)['total']==0 and yt.scan_for(lease)['page_count']==0


def test_discovery_clock_and_nullable_fields_survive_refresh_without_candidates(store):
    yt,_,source,_=setup_youtube(store); lease=yt.claim_uploads_due(NOW,'first')
    commit(yt,lease,page('one'),(details('one',duration_seconds=0),))
    yt.finish_scan(lease,NOW,outcome='complete',coverage='full-accessible-collection')
    before=yt.videos(now=NOW)['items'][0]
    assert before['discovery_date']=='2026-11-30' and before['discovery_time']=='000000'
    assert before['published_at'] is None and before['duration_seconds']==0
    later=NOW+timedelta(days=1)
    yt.request_refresh(source['id'],source['revision'],later)
    lease=yt.claim_uploads_due(later,'second')
    commit(yt,lease,page('one'),(details('one',title='Refreshed synthetic',duration_seconds=30,observed_at=later),),later)
    after=yt.videos(now=later)['items'][0]
    assert after['id']==before['id'] and after['discovered_at']==before['discovered_at']
    assert after['title']=='Refreshed synthetic' and after['fixture']
    for table in ('clip_candidates','metric_snapshots','ranking_results','discovery_windows'):
        assert store.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]==0


def test_shared_channel_is_one_job_with_two_source_observations(store):
    yt,m,source,_=setup_youtube(store)
    other=m.upsert_source({'platform_id':source['platform_id'],'label':'Shared synthetic alias',
        'url':'https://www.youtube.com/@fixture','creator_ids':source['creator_ids']})
    yt.bind_channel(other['id'],channel(),other['revision'],NOW,enabled=True)
    lease=yt.claim_uploads_due(NOW,'worker');commit(yt,lease,page('one'))
    assert store.conn.execute('SELECT count(*) FROM processing_jobs').fetchone()[0]==1
    assert set(yt.videos(now=NOW)['items'][0]['source_ids'])=={source['id'],other['id']}


def test_head_and_backfill_jobs_are_independent_and_fresh_heads_have_priority(store):
    yt,_,_,_=setup_youtube(store)
    head=yt.claim_uploads_due(NOW,'head');commit(yt,head,page('one'))
    yt.finish_scan(head,NOW,outcome='complete',coverage='full-accessible-collection')
    backfill=yt.claim_uploads_due(NOW,'backfill',mode='backfill')
    assert backfill.job_id!=head.job_id
    assert {r[0] for r in store.conn.execute('SELECT kind FROM processing_jobs')}=={'youtube-head','youtube-backfill'}
    commit(yt,backfill,page('old',cursor='older'))
    later=NOW+timedelta(minutes=31)
    fresh=yt.claim_uploads_due(later,'new-head')
    assert fresh is not None and yt.scan_for(fresh)['mode']=='head'
    assert yt.scan_for(fresh)['next_page_token'] is None


def test_playlist_mutation_never_claims_false_complete_coverage(store):
    yt,_,source,_=setup_youtube(store)
    first=yt.claim_uploads_due(NOW,'initial');commit(yt,first,page('anchor'))
    yt.finish_scan(first,NOW,outcome='complete',coverage='full-accessible-collection')
    later=NOW+timedelta(minutes=31);yt.request_refresh(source['id'],source['revision'],later)
    lease=yt.claim_uploads_due(later,'next')
    assert not commit(yt,lease,page('new','anchor',cursor='p2'),now=later).complete
    assert not commit(yt,lease,page('reordered','anchor',cursor='p3'),now=later).complete
    result=commit(yt,lease,page('older',cursor='p4'),now=later)
    assert result.complete and result.coverage=='incremental-observed'
    assert yt.scan_for(lease)['coverage']=='incremental-observed'


def test_repeated_and_invalid_tokens_restart_once_then_show_gap(store):
    yt,_,_,_=setup_youtube(store);lease=yt.claim_uploads_due(NOW,'worker')
    commit(yt,lease,page('one',cursor='same'))
    result=commit(yt,lease,page('two',cursor='same'))
    assert not result.complete and yt.scan_for(lease)['next_page_token'] is None
    commit(yt,lease,page('one',cursor='again'))
    result=commit(yt,lease,page('two',cursor='again'))
    assert result.complete and result.coverage=='gap'
    assert yt.scan_for(lease)['gap_reason']=='repeated_page_token'


@pytest.mark.parametrize('action',['source-pause','creator-pause','pause-resume','identity','adapter','detach'])
def test_configuration_actions_fence_pending_page(store,action):
    yt,m,source,_=setup_youtube(store);lease=yt.claim_uploads_due(NOW,'worker')
    creator=source['creator_ids'][0]
    if action=='source-pause':m.set_active('sources',source['id'],False,source['revision'])
    elif action=='creator-pause':m.set_active('creators',creator,False,1)
    elif action=='pause-resume':
        m.set_active('sources',source['id'],False,1);m.set_active('sources',source['id'],True,2)
    elif action=='identity':m.update_entity('sources',source['id'],{'url':'https://www.youtube.com/channel/UCchanged'},1)
    elif action=='adapter':m.update_entity('platforms',source['platform_id'],{'adapter_key':'other'},1)
    else:m.set_association(source['id'],'creator',creator,False,1,detach=True)
    with pytest.raises(ManagementError):commit(yt,lease,page('stale'))
    assert yt.videos(now=NOW)['total']==0


def test_missing_video_details_remain_unknown_and_do_not_invent_a_short(store):
    yt,_,_,_=setup_youtube(store);lease=yt.claim_uploads_due(NOW,'worker')
    commit(yt,lease,page('missing'),())
    value=yt.videos(now=NOW)['items'][0]
    assert value['availability']=='unknown' and value['duration_seconds'] is None
    assert value['content_type']=='UNKNOWN' and value['privacy_status'] is None


def test_scheduler_budget_yields_durable_partial_and_key_rotation_discards_page(store):
    from clipintel.discovery.youtube_scheduler import YouTubeScheduler
    yt,_,_,_=setup_youtube(store)
    class Adapter:
        count=0
        def list_uploads(self,channel,page_token=None):
            self.count+=1;return page('v'+str(self.count),cursor='p'+str(self.count))
        def get_videos(self,ids):return tuple(details(i) for i in ids)
    adapter=Adapter()
    result=YouTubeScheduler(yt,adapter,clock=lambda:NOW).tick()
    assert result.status=='yielded' and result.requests==20 and result.discovered==10
    assert yt.videos(now=NOW)['total']==10
    generation=['first']
    class Rotated(Adapter):
        def get_videos(self,ids):generation[0]='second';return tuple(details(i) for i in ids)
    result=YouTubeScheduler(yt,Rotated(),key_generation=lambda:generation[0],clock=lambda:NOW).tick()
    assert result.status=='cancelled' and yt.videos(now=NOW)['total']==10


def test_quota_error_retains_checkpoint_and_does_not_charge_failed_job_attempt(store):
    from clipintel.discovery.youtube_scheduler import YouTubeScheduler
    from clipintel.integrations.http import ProviderError
    yt,_,_,_=setup_youtube(store)
    class Adapter:
        def list_uploads(self,channel,page_token=None):raise ProviderError('quota_exceeded',403,NOW+timedelta(hours=2))
    result=YouTubeScheduler(yt,Adapter(),clock=lambda:NOW).tick()
    assert result.status=='rate-limited'
    job=store.conn.execute('SELECT * FROM processing_jobs').fetchone()
    assert job['state']=='pending' and job['attempts']==0
    assert yt.claim_uploads_due(NOW,'again') is None


def test_local_quota_budget_waits_until_pacific_reset_without_cancelling_job(store):
    from clipintel.discovery.youtube_scheduler import YouTubeScheduler
    from clipintel.integrations.youtube_quota import next_reset
    yt,_,_,_=setup_youtube(store)
    class Adapter:
        def list_uploads(self,channel,page_token=None):
            raise ManagementError(429,'quota_exhausted','Local quota is exhausted.')
    result=YouTubeScheduler(yt,Adapter(),clock=lambda:NOW).tick()
    assert result.status=='rate-limited'
    job=store.conn.execute('SELECT * FROM processing_jobs').fetchone()
    assert job['state']=='pending' and job['attempts']==0
    assert job['retry_at']==stamp(next_reset(NOW))


def test_two_channels_rotate_without_starvation(store):
    yt,m,source,_=setup_youtube(store)
    second=m.upsert_source({'platform_id':source['platform_id'],'label':'Second synthetic channel',
        'url':'https://www.youtube.com/channel/UCsecond','creator_ids':source['creator_ids']})
    yt.bind_channel(second['id'],channel(channel_id='UCsecond',uploads_playlist_id='UUsecond'),1,NOW,enabled=True)
    first=yt.claim_uploads_due(NOW,'one');commit(yt,first,{'items':(),'next_page_token':None},())
    yt.finish_scan(first,NOW,outcome='complete',coverage='full-accessible-collection')
    second_lease=yt.claim_uploads_due(NOW,'two')
    assert second_lease.account_id!=first.account_id


def test_video_pagination_filters_are_owner_scoped_and_stable(store):
    yt,_,source,_=setup_youtube(store);lease=yt.claim_uploads_due(NOW,'worker')
    commit(yt,lease,page('one','two','three'))
    first=yt.videos(limit=2,source_id=source['id'],now=NOW)
    second=yt.videos(limit=2,source_id=source['id'],cursor=first['next_cursor'],now=NOW)
    assert first['total']==3 and len(second['items'])==1
    assert not ({v['id'] for v in first['items']} & {v['id'] for v in second['items']})
    with pytest.raises(ManagementError):yt.videos(cursor=first['next_cursor'],now=NOW)


def test_expired_channel_blocks_acquisition_without_renewing_from_video_page(store):
    yt,_,_,binding=setup_youtube(store)
    later=NOW+timedelta(days=31)
    assert yt.claim_uploads_due(later,'late') is None
    assert store.conn.execute('SELECT observed_at FROM youtube_channels WHERE account_id=?',(binding['account_id'],)).fetchone()[0]==stamp(NOW)


def test_old_key_forbidden_does_not_block_replacement_credentials(store):
    from clipintel.discovery.youtube_scheduler import YouTubeScheduler
    from clipintel.integrations.http import ProviderError
    yt,_,_,_=setup_youtube(store);generation=['first']
    class Adapter:
        def list_uploads(self,channel,page_token=None):return page('one')
        def get_videos(self,ids):
            generation[0]='replacement';raise ProviderError('forbidden',403)
    result=YouTubeScheduler(yt,Adapter(),clock=lambda:NOW,key_generation=lambda:generation[0]).tick()
    assert result.status=='cancelled'
    assert store.conn.execute('SELECT blocked_code FROM discovery_schedules').fetchone()[0] is None
    assert yt.videos(now=NOW)['total']==0


def test_no_transaction_spans_provider_io_and_revoked_policy_cannot_commit(store):
    from clipintel.discovery.youtube_scheduler import YouTubeScheduler
    yt,_,_,_=setup_youtube(store);ready=[True]
    class Adapter:
        def list_uploads(self,channel,page_token=None):
            assert not store.conn.in_transaction;return page('one')
        def get_videos(self,ids):
            assert not store.conn.in_transaction;ready[0]=False;return (details('one'),)
    result=YouTubeScheduler(yt,Adapter(),clock=lambda:NOW,ready=lambda:ready[0]).tick()
    assert result.status=='cancelled' and yt.videos(now=NOW)['total']==0


def test_expired_lease_cannot_finalize_success_or_block_provider(store):
    yt,_,_,_=setup_youtube(store);lease=yt.claim_uploads_due(NOW,'expired')
    later=NOW+timedelta(seconds=121)
    with pytest.raises(ManagementError):
        yt.finish_scan(lease,later,outcome='failed',coverage='partial',error='forbidden')
    assert store.conn.execute('SELECT blocked_code FROM discovery_schedules').fetchone()[0] is None


def test_manual_source_for_different_channel_cannot_gain_false_reference(store):
    yt,m,source,_=setup_youtube(store)
    second=m.upsert_source({'platform_id':source['platform_id'],'label':'Other fixture channel',
        'url':'https://www.youtube.com/channel/UCsecond','creator_ids':source['creator_ids']})
    yt.bind_channel(second['id'],channel(channel_id='UCsecond',uploads_playlist_id='UUsecond'),1,NOW,enabled=True)
    ident=str(uuid4())
    store.conn.execute('INSERT INTO manual_links(id,owner_id,platform_id,source_id,url,canonical_identity,title,notes,discovered_at,discovery_date,discovery_time,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        (ident,store.owner_id,source['platform_id'],second['id'],'https://youtu.be/one','youtube:one','','',stamp(NOW),'2026-11-30','000000','fixture'))
    # Bind the intended lease deterministically without depending on random UUID order.
    yt.request_refresh(source['id'],1,NOW)
    store.conn.execute('UPDATE discovery_schedules SET next_due=? WHERE account_id<>?',(stamp(NOW+timedelta(hours=1)),
        store.conn.execute('SELECT account_id FROM source_bindings WHERE source_id=?',(source['id'],)).fetchone()[0]))
    lease=yt.claim_uploads_due(NOW,'correct-channel');assert lease.provider_account_id=='UCfixture'
    commit(yt,lease,page('one'))
    assert not store.conn.execute('SELECT * FROM manual_content_references WHERE link_id=?',(ident,)).fetchall()


def test_invalid_page_token_http_error_restarts_once_and_preserves_gap(store):
    from clipintel.discovery.youtube_scheduler import YouTubeScheduler
    from clipintel.integrations.http import ProviderError
    yt,_,_,_=setup_youtube(store)
    class Adapter:
        def list_uploads(self,channel,page_token=None):
            if page_token:raise ProviderError('invalid_request',400)
            return page('one',cursor='expired-token')
        def get_videos(self,ids):return (details('one'),)
    scheduler=YouTubeScheduler(yt,Adapter(),clock=lambda:NOW)
    assert scheduler.tick().status=='retrying'
    # The retry is bounded by the original scan and cannot be disguised as a new head.
    scan=store.conn.execute('SELECT * FROM youtube_upload_scans').fetchone()
    assert scan['reset_count']==1 and scan['next_page_token'] is None
    store.conn.execute('UPDATE processing_jobs SET retry_at=?',(stamp(NOW),))
    assert scheduler.tick().status=='partial'
    scan=store.conn.execute('SELECT * FROM youtube_upload_scans').fetchone()
    assert scan['state']=='coverage_gap' and scan['coverage']=='gap'


def test_known_manual_link_attaches_only_reference_without_copying_fields(store):
    yt,_,source,_=setup_youtube(store)
    ident=str(uuid4())
    store.conn.execute('INSERT INTO manual_links(id,owner_id,platform_id,source_id,url,canonical_identity,title,notes,discovered_at,discovery_date,discovery_time,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        (ident,store.owner_id,source['platform_id'],source['id'],'https://youtu.be/one','youtube:one','Human title','Human notes',stamp(NOW),'2026-11-30','000000','fixture'))
    lease=yt.claim_uploads_due(NOW,'worker');commit(yt,lease,page('one'))
    ref=store.conn.execute('SELECT content_id FROM manual_content_references WHERE link_id=?',(ident,)).fetchone()
    assert ref and ref[0]==yt.videos(now=NOW)['items'][0]['content_id']
    original=store.conn.execute('SELECT title,notes FROM manual_links WHERE id=?',(ident,)).fetchone()
    assert tuple(original)==('Human title','Human notes')


def test_sqlite_upload_checkpoint_survives_two_separate_processes(artifact_dir):
    import os
    from pathlib import Path
    import subprocess
    import sys
    owner=str(uuid4());path=artifact_dir/'process-restart.sqlite3'
    first='''
import sys
from clipintel.management.store import open_store
from test_youtube_scheduler import setup_youtube,commit,page,NOW
db=open_store(sys.argv[1],sys.argv[2])
yt,_,_,_=setup_youtube(db)
lease=yt.claim_uploads_due(NOW,'before-exit')
commit(yt,lease,page('one',cursor='durable-next'))
db.close()
'''
    second='''
import sys
from datetime import timedelta
from clipintel.management.store import open_store
from clipintel.discovery.store import DiscoveryStore
from clipintel.discovery.youtube_store import YouTubeStore
from test_youtube_scheduler import NOW
db=open_store(sys.argv[1],sys.argv[2])
yt=YouTubeStore(DiscoveryStore(db,provenance='fixture'))
lease=yt.claim_uploads_due(NOW+timedelta(seconds=121),'after-restart')
assert lease.fence==2
assert yt.scan_for(lease)['next_page_token']=='durable-next'
assert yt.videos(now=NOW)['total']==1
db.close()
print('PERSISTENCE_PASS')
'''
    root=Path(__file__).resolve().parents[3]
    env={**os.environ,'PYTHONPATH':str(root/'apps/local-worker')+os.pathsep+str(Path(__file__).parent),'PYTHONDONTWRITEBYTECODE':'1'}
    for script in (first,second):
        result=subprocess.run([sys.executable,'-B','-c',script,str(path),owner],cwd=root,env=env,capture_output=True,text=True,timeout=30)
        assert result.returncode==0,result.stderr
    assert result.stdout.strip()=='PERSISTENCE_PASS'
