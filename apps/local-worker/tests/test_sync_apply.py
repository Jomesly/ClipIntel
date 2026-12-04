"""Real metadata merge preserves dates, identity and local human state."""
from datetime import timedelta
from uuid import uuid4
import pytest
from clipintel.discovery.models import stamp
from clipintel.discovery.store import DiscoveryStore
from clipintel.discovery.retention import GateDecision
from test_discovery_migration import configured,bind,NOW
from test_sync_contract import event,page


class FixturePolicy:
    def __init__(self,blocked=()):self.blocked=set(blocked)
    def authorize_metadata(self,envelope):return GateDecision(envelope.namespace not in self.blocked,())
    def preserve_local_state(self,content_id):return None


def setup_sync(store,namespace='twitch'):
    d=DiscoveryStore(store,provenance='fixture')
    if namespace=='twitch':
        _,source,_=configured(store);binding=bind(d,source)
    else:
        from test_youtube_scheduler import channel
        from clipintel.discovery.youtube_store import YouTubeStore
        from clipintel.management.service import ManagementService
        m=ManagementService(store);creator=m.create_creator({'display_name':'Synthetic YouTube owner'})
        platform=m.create_platform({'display_name':'YouTube fixture','adapter_key':'youtube'})
        source=m.upsert_source({'platform_id':platform['id'],'label':'channel','url':'https://www.youtube.com/channel/UCfixture','creator_ids':[creator['id']]})
        binding=YouTubeStore(d).bind_channel(source['id'],channel(),source['revision'],NOW,enabled=True)
        binding=next(b for b in d.bindings() if b['id']==binding['id'])
    if d.settings()['paused']:d.update_settings({'paused':False},d.settings()['revision'])
    return d,binding


def incoming(store,d,binding,*,scope=None,sequence=1,after=0,**changes):
    from clipintel.synchronization.models import SyncPage
    scope=scope or str(uuid4());namespace=binding['adapter_namespace']
    data=event(owner_id=store.owner_id,scope_id=scope,account_id=binding['account_id'],namespace=namespace,
        config_generation=d.configuration_generation(binding['account_id']),authority_generation=0,
        discovered_at=stamp(NOW-timedelta(seconds=1)),observed_at=stamp(NOW),expires_at=stamp(NOW+timedelta(hours=24)),sequence=sequence,
        metadata={'url':'https://clips.twitch.tv/SyntheticOne' if namespace=='twitch' else 'https://www.youtube.com/watch?v=fixture01', 'title':'Synthetic cloud fixture'})
    data.update(changes)
    return SyncPage.model_validate(page([data],owner_id=store.owner_id,scope_id=scope,after_cursor=after,upper_watermark=sequence,next_cursor=sequence))


def test_original_manila_midnight_identity_and_human_state_survive_refresh(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True)
    first=incoming(store,d,b)
    assert service.apply_page(first).inserted==1
    row=dict(store.conn.execute('SELECT * FROM content_items').fetchone())
    assert row['discovery_date']=='2026-11-29' and row['discovery_time']=='235959'
    store.conn.execute("UPDATE clip_candidates SET review_state='human-protected',render_state='human-cancelled',revision=9")
    second=incoming(store,d,b,scope=first.scope_id,sequence=2,after=1,discovered_at=stamp(NOW),metadata={'url':row['url'],'title':'Refreshed'})
    assert service.apply_page(second).updated==1
    refreshed=dict(store.conn.execute('SELECT * FROM content_items').fetchone())
    assert refreshed['id']==row['id'] and refreshed['discovered_at']==row['discovered_at']
    candidate=dict(store.conn.execute('SELECT * FROM clip_candidates').fetchone())
    assert (candidate['review_state'],candidate['render_state'],candidate['revision'])==('human-protected','human-cancelled',9)
    assert store.conn.execute('SELECT count(*) FROM sync_aliases').fetchone()[0]==2
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_youtube_is_visible_video_metadata_without_fake_candidate(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store,'youtube');service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True)
    service.apply_page(incoming(store,d,b,discovered_at=stamp(NOW)))
    assert store.conn.execute('SELECT discovery_date FROM content_items').fetchone()[0]=='2026-11-30'
    assert store.conn.execute('SELECT count(*) FROM youtube_video_details').fetchone()[0]==1
    assert store.conn.execute('SELECT count(*) FROM clip_candidates').fetchone()[0]==0


@pytest.mark.parametrize('change',[
    {'authority_generation':99},{'config_generation':'b'*64},{'provenance':'provider'},
    {'expires_at':stamp(NOW-timedelta(seconds=1)),'observed_at':stamp(NOW-timedelta(hours=1)),'discovered_at':stamp(NOW-timedelta(hours=1))},
])
def test_stale_untrusted_or_expired_events_do_not_advance(store,change):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);p=incoming(store,d,b,**change)
    with pytest.raises(ValueError):SyncService(store,FixturePolicy(),lambda:NOW,fixture=True).apply_page(p)
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]==0
    assert store.conn.execute('SELECT count(*) FROM sync_inbox').fetchone()[0]==0


def test_blocked_provider_scope_does_not_stall_permitted_scope(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);twitch=incoming(store,d,b)
    yd,yb=setup_sync(store,'youtube');youtube=incoming(store,yd,yb)
    # Creating the second graph does not alter the first account's config generation.
    service=SyncService(store,FixturePolicy(blocked=('twitch',)),lambda:NOW,fixture=True)
    results=service.apply_pages([twitch,youtube])
    assert [r.status for r in results]==['blocked','complete']
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]==1
    assert store.conn.execute('SELECT namespace FROM sync_cursors').fetchone()[0]=='youtube'


def test_same_event_id_cannot_be_mutated_in_a_later_page(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);first=incoming(store,d,b)
    service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True);service.apply_page(first)
    changed=incoming(store,d,b,scope=first.scope_id,sequence=2,after=1,id=first.events[0].id,
        metadata={'url':'https://clips.twitch.tv/SyntheticOne','title':'mutated event'})
    with pytest.raises(ValueError):service.apply_page(changed)
    assert store.conn.execute('SELECT title FROM content_items').fetchone()[0]=='Synthetic cloud fixture'


def test_scope_cannot_switch_provider_account_or_policy_between_pages(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);first=incoming(store,d,b)
    service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True);service.apply_page(first)
    yd,yb=setup_sync(store,'youtube')
    second=incoming(store,yd,yb,scope=first.scope_id,after=1,sequence=2)
    with pytest.raises(ValueError):service.apply_page(second)
    changed=incoming(store,d,b,scope=first.scope_id,after=1,sequence=2,policy_generation='changed-policy')
    with pytest.raises(ValueError):service.apply_page(changed)
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]==1
    assert store.conn.execute('SELECT cursor FROM sync_cursors').fetchone()[0]==1


def test_only_explicitly_permitted_twitch_metrics_produce_provisional_rank(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);p=incoming(store,d,b,metadata={'url':'https://clips.twitch.tv/SyntheticOne','title':'Synthetic','view_count':99})
    policy=FixturePolicy();policy.metrics_permitted=lambda e:True;policy.ranking_permitted=lambda e:True
    SyncService(store,policy,lambda:NOW,fixture=True).apply_page(p)
    assert store.conn.execute('SELECT view_count FROM metric_snapshots').fetchone()[0]==99
    assert store.conn.execute('SELECT count(*) FROM ranking_results').fetchone()[0]==1
    assert store.conn.execute('SELECT screening_state FROM clip_candidates').fetchone()[0]=='not-evaluated'


def test_synced_youtube_job_clocks_pass_existing_scoped_read_barrier(store):
    from clipintel.synchronization.service import SyncService
    from clipintel.discovery.access import assert_read_allowed
    from clipintel.discovery.youtube_policy import YouTubeCachePolicy
    d,b=setup_sync(store,'youtube')
    SyncService(store,FixturePolicy(),lambda:NOW,fixture=True).apply_page(incoming(store,d,b))
    assert not assert_read_allowed(d,YouTubeCachePolicy(),NOW,namespace='youtube').has_provider_records


def test_twitch_refresh_does_not_extend_original_identifier_retention(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True)
    first=incoming(store,d,b);service.apply_page(first)
    original=dict(store.conn.execute('SELECT acquired_at,expires_at FROM content_items').fetchone())
    refreshed=incoming(store,d,b,scope=first.scope_id,after=1,sequence=2,expires_at=stamp(NOW+timedelta(hours=48)))
    service.apply_page(refreshed)
    current=dict(store.conn.execute('SELECT acquired_at,expires_at FROM content_items').fetchone())
    assert current==original
