"""Every provider-bearing synchronization copy participates in retention."""
from datetime import timedelta
from uuid import uuid4
import pytest
from clipintel.discovery.models import stamp
from clipintel.discovery.lifecycle import DiscoveryLifecycle
from clipintel.discovery.access import assert_read_allowed
from clipintel.discovery.retention import RetentionPolicy
from clipintel.management.errors import ManagementError
from test_sync_apply import setup_sync,incoming,FixturePolicy,NOW


def test_sync_provider_copies_are_in_manifest_and_read_barrier(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);p=incoming(store,d,b)
    SyncService(store,FixturePolicy(),lambda:NOW,fixture=True).apply_page(p)
    nodes=DiscoveryLifecycle(d,RetentionPolicy(),namespace='twitch')._collect(store.conn)
    assert {'sync_cursors','sync_inbox','sync_aliases'}.issubset({n['table'] for n in nodes.values()})
    store.conn.execute('UPDATE sync_aliases SET expires_at=?',(stamp(NOW-timedelta(seconds=1)),))
    with pytest.raises(ManagementError):assert_read_allowed(d,RetentionPolicy(),NOW,namespace='twitch')


def test_sync_authority_operation_manifest_is_provider_scoped(store,artifact_dir):
    from test_sync_authority import coordinator,handoff
    d,b=setup_sync(store);c,remote,fence=coordinator(store,artifact_dir)
    handoff(c,remote,b['account_id'],'cloud',0)
    nodes=DiscoveryLifecycle(d,RetentionPolicy(),namespace='twitch')._collect(store.conn)
    assert {'sync_authorities','sync_operations'}.issubset({n['table'] for n in nodes.values()})
    assert not DiscoveryLifecycle(d,RetentionPolicy(),namespace='youtube')._collect(store.conn)


def test_sync_lifecycle_backup_checks_scoped_receipts(store,artifact_dir):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);SyncService(store,FixturePolicy(),lambda:NOW,fixture=True).apply_page(incoming(store,d,b))
    store.conn.execute('UPDATE sync_inbox SET acquired_at=?',(stamp(NOW-timedelta(days=3)),))
    backup=artifact_dir/'expired-sync.sqlite3';store.backup(backup)
    lifecycle=DiscoveryLifecycle(d,RetentionPolicy(),namespace='twitch')
    manifest,_=lifecycle._read_backup(backup,NOW)
    assert manifest['requires_separate_erasure'] and manifest['counts']['sync_inbox']>=1


def test_runtime_rpc_digests_are_lifecycle_scoped_including_first_page_and_config(artifact_dir):
    from test_sync_api import connected
    from test_sync_session import FixtureRemote
    remote=FixtureRemote();app,c,_=connected(artifact_dir,sync_fixture_mode=True,sync_fixture_transport=remote)
    try:
        with app.state.discovery.store() as d:
            d,b=setup_sync(d.store);remote.pages=[incoming(d.store,d,b)]
        assert app.state.synchronization.tick(force=True)['state']=='fixture'
        with app.state.discovery.store() as d:
            nodes=DiscoveryLifecycle(d,RetentionPolicy(),namespace='twitch')._collect(d.db)
            operations=[n for n in nodes.values() if n['table']=='sync_operations']
            kinds={n['row']['kind'] for n in operations}
            assert {'sync:stage_config','sync:commit_config','sync:read_events','sync:ack_events'}<=kinds
            d.db.execute("UPDATE sync_operations SET result=json_set(result,'$.expires_at',?) WHERE kind='sync:read_events'",(stamp(NOW-timedelta(seconds=1)),))
            for namespace in (None,'twitch'):
                with pytest.raises(ManagementError):assert_read_allowed(d,RetentionPolicy(),NOW,namespace=namespace)
    finally:c.close();app.state.synchronization.close();app.state.discovery.close()
