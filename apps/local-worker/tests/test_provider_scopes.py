"""One expired provider must not block independent user records/providers."""
from dataclasses import replace
from datetime import timedelta

import pytest

from clipintel.discovery.access import assert_read_allowed
from clipintel.discovery.youtube_policy import YouTubeCachePolicy, ProviderPolicyRegistry
from clipintel.management.errors import ManagementError
from test_discovery_read_policy import populated, allowed_policy
from test_discovery_migration import NOW


def test_expired_twitch_is_isolated_from_youtube_scope(store):
    discovery = populated(store, fixture=True)
    later = NOW + timedelta(days=2)
    with pytest.raises(ManagementError):
        assert_read_allowed(discovery, allowed_policy(), later, namespace='twitch')
    assert not assert_read_allowed(discovery, YouTubeCachePolicy(), later, namespace='youtube').has_provider_records


def test_youtube_policy_never_allows_metrics_or_beyond_thirty_days():
    for changes in ({'expire_after': timedelta(days=31)}, {'allowed_uses': frozenset({'metrics'})},
                    {'allowed_uses': frozenset({'discovery', 'ranking'})}):
        with pytest.raises(ValueError):
            YouTubeCachePolicy(**changes)
    assert YouTubeCachePolicy().refresh_after == timedelta(days=29)
    registry = ProviderPolicyRegistry({'youtube': YouTubeCachePolicy()})
    assert registry.policy_for('youtube').version == 'youtube-public-v1'
    with pytest.raises(ManagementError):
        registry.policy_for('arbitrary-provider')


def test_youtube_independent_field_clocks_and_expiry(store):
    from clipintel.discovery.store import DiscoveryStore
    from clipintel.discovery.models import stamp
    from clipintel.management.service import ManagementService
    manager = ManagementService(store)
    group = manager.create_group({'display_name': 'Synthetic group'})
    platform = manager.create_platform({'display_name': 'Synthetic video provider', 'adapter_key': 'youtube'})
    source = manager.upsert_source({'platform_id': platform['id'], 'label': 'Channel',
        'url': 'https://www.youtube.com/@synthetic', 'group_ids': [group['id']]})
    discovery = DiscoveryStore(store, provenance='fixture')
    binding = discovery.bind_account(source['id'], {'namespace': 'youtube', 'provider_id': 'UCfixture',
        'login': 'synthetic', 'display_name': 'Synthetic channel'}, source['revision'], NOW, strategy='uploads-playlist')
    # Human association time is immutable, current identity fields were re-observed.
    later = NOW + timedelta(days=31)
    for table in ('provider_accounts', 'source_bindings'):
        store.conn.execute(f'UPDATE {table} SET observed_at=?,expires_at=? WHERE owner_id=?',
            (stamp(later), stamp(later+timedelta(days=30)), store.owner_id))
    assert_read_allowed(discovery, YouTubeCachePolicy(), later, namespace='youtube')
    store.conn.execute('UPDATE source_bindings SET expires_at=? WHERE id=?', (stamp(later), binding['id']))
    with pytest.raises(ManagementError):
        assert_read_allowed(discovery, YouTubeCachePolicy(), later, namespace='youtube')


def test_scope_does_not_hide_expired_backup(store):
    from clipintel.security import protect_directory
    discovery = populated(store, fixture=True)
    backup = protect_directory(store.path.parent/'migration-backups')/'fixture.sqlite3'
    store.backup(backup)
    # Current in-use observations refresh; retained backup is still old.
    from clipintel.discovery.access import ACQUISITION_TIMES
    from clipintel.discovery.models import stamp
    later = NOW+timedelta(hours=25)
    for table, column in ACQUISITION_TIMES:
        store.conn.execute(f'UPDATE {table} SET {column}=?', (stamp(later),))
    store.conn.execute('UPDATE content_items SET expires_at=?', (stamp(later+timedelta(hours=24)),))
    with pytest.raises(ManagementError):
        assert_read_allowed(discovery, allowed_policy(), later, namespace='twitch')
    assert_read_allowed(discovery, YouTubeCachePolicy(), later, namespace='youtube')


def test_queries_filter_namespace_before_counts_and_detail(store):
    discovery = populated(store, fixture=True)
    candidate_id = discovery.candidates()['items'][0]['id']
    assert discovery.candidates(namespace='youtube')['total'] == 0
    assert discovery.runs(namespace='youtube') == {'items': [], 'schedules': []}
    with pytest.raises(ManagementError):
        discovery.candidate(candidate_id, namespace='youtube')


def test_legacy_twitch_nullable_new_clocks_do_not_invalidate_current_cache(store):
    discovery = populated(store, fixture=True)
    assert_read_allowed(discovery, allowed_policy(), NOW, namespace='twitch')


def test_refreshed_current_youtube_item_does_not_renew_or_use_original_event_as_cache_clock(store):
    from uuid import uuid4
    from clipintel.discovery.models import stamp
    from clipintel.discovery.lifecycle import DiscoveryLifecycle
    from test_youtube_scheduler import setup_youtube
    yt, _, _, binding = setup_youtube(store)
    later = NOW+timedelta(days=31)
    for table in ('provider_accounts','source_bindings','youtube_channels'):
        store.conn.execute(f'UPDATE {table} SET observed_at=?,expires_at=?', (stamp(later),stamp(later+timedelta(days=30))))
    store.conn.execute('INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,discovered_at,discovery_date,discovery_time,acquired_at,expires_at,refreshed_at,provenance) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', (str(uuid4()),store.owner_id,binding['account_id'],'youtube','fixtureVideo',
        'https://www.youtube.com/watch?v=fixtureVideo','Refreshed title',stamp(NOW),'2026-11-30','000000',stamp(NOW),
        stamp(later+timedelta(days=30)),stamp(later),'fixture'))
    assert_read_allowed(yt.discovery,YouTubeCachePolicy(),later,namespace='youtube')
    preview = DiscoveryLifecycle(yt.discovery,YouTubeCachePolicy(),namespace='youtube').preview(later)
    assert preview['counts'] == {}
    assert store.conn.execute('SELECT discovered_at FROM content_items').fetchone()[0] == stamp(NOW)
