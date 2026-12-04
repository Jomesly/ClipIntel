"""Concrete independent review findings, isolated fixtures and no network."""
from datetime import timedelta
from uuid import uuid4

import pytest

from clipintel.discovery.models import stamp
from clipintel.discovery.youtube_scheduler import YouTubeScheduler
from clipintel.integrations.http import ProviderError
from clipintel.management.errors import ManagementError
from test_youtube_scheduler import setup_youtube, channel, page, NOW
from test_manual_discovery import service


def test_many_selection_operation_reserves_actual_snapshot_before_any_mutation(store):
    manual=service(store)
    link=manual.create({'url':'https://example.com/fixture'},'first',NOW)
    with store.transaction():
        store.conn.executemany('INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,created_at) VALUES(?,?,?,?,?,?,?,?)',
            [(str(uuid4()),store.owner_id,link['id'],i*1000,i*1000+500,'human-selected','user',stamp(NOW)) for i in range(1100)])
        store.conn.execute('CREATE TABLE fixture_padding(value BLOB)')
        store.conn.execute('INSERT INTO fixture_padding VALUES(zeroblob(20000000))')
    paths=(store.path,store.path.with_name(store.path.name+'-wal'),store.path.with_name(store.path.name+'-shm'))
    managed=sum(p.stat().st_size for p in paths if p.exists())
    settings=manual.discovery.settings()
    manual.discovery.update_settings({'metadata_budget_bytes':managed+60_000},settings['revision'])
    with pytest.raises(ManagementError) as failure:
        manual.add_segment(link['id'],{'expected_link_revision':1,'start_ms':2_000_000},'must-not-write',NOW)
    assert failure.value.code == 'storage_reserve'
    assert store.conn.execute('SELECT count(*) FROM manual_segments').fetchone()[0] == 1100
    assert store.conn.execute('SELECT revision FROM manual_links').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM manual_operations').fetchone()[0] == 1


def test_confirmed_handle_rename_refreshes_known_canonical_id_with_one_request(store):
    yt,manager,source,_=setup_youtube(store)
    manager.update_entity('sources',source['id'],{'url':'https://www.youtube.com/@old_handle'},source['revision'])
    source=manager.get('sources',source['id'])
    yt.bind_channel(source['id'],channel(handle='@old_handle'),source['revision'],NOW,enabled=True)
    later=NOW+timedelta(days=29)
    seen=[]
    class Adapter:
        def resolve(self,source):
            seen.append(source)
            if source.get('canonical_id')!='UCfixture' or '/channel/UCfixture' not in source['url']:
                raise ProviderError('account_unavailable',404)
            return channel(handle='@new_handle',observed_at=later)
        def list_uploads(self,channel,page_token=None):return page()
        def get_videos(self,ids):return ()
    result=YouTubeScheduler(yt,Adapter(),clock=lambda:later).tick()
    assert result.status == 'complete'
    assert len(seen) == 1
    assert manager.get('sources',source['id'])['url'] == 'https://www.youtube.com/@old_handle'
    assert store.conn.execute('SELECT login FROM provider_accounts').fetchone()[0] == '@new_handle'


def test_whole_backup_cannot_be_authorized_with_only_one_of_its_provider_policies(store):
    from clipintel.discovery.lifecycle import DiscoveryLifecycle
    from clipintel.discovery.youtube_policy import YouTubeCachePolicy
    from test_discovery_read_policy import populated
    yt,_,_,_=setup_youtube(store)
    # The shared configuration is already unpaused by the first fixture helper.
    store.conn.execute("DELETE FROM settings WHERE owner_id=? AND key='discovery'",(store.owner_id,))
    populated(store,fixture=True)
    backup=store.path.parent/'mixed-provider-fixture.sqlite3'
    store.backup(backup)
    policy=YouTubeCachePolicy(allowed_uses=frozenset({'discovery'}),authority_reference='Synthetic fixture authority',authority_checked_at=NOW)
    decision=DiscoveryLifecycle(yt.discovery,policy,namespace='youtube').check_backup_restore(backup,NOW)
    assert not decision.allowed
    assert 'snapshot_requires_all_provider_policies' in decision.reasons
