"""Provider cache reads use current authority and persisted original expiry.

All data is synthetic SQLite fixture data; no credentials or provider traffic.
"""
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from clipintel.discovery.models import stamp
from clipintel.discovery.retention import RetentionPolicy
from clipintel.management.errors import ManagementError
from test_discovery_migration import NOW
from test_discovery_scheduler import item, page, setup


def allowed_policy(**changes):
    return replace(RetentionPolicy(allowed_uses=frozenset({'discovery', 'metrics', 'ranking'}),
        authority_reference='Synthetic authority; no real provider grant',
        authority_checked_at=NOW-timedelta(minutes=1),
        authority_expires_at=NOW+timedelta(days=7)), **changes)


def populated(store, *, fixture=False):
    discovery, _, _, _ = setup(store)
    lease = discovery.claim_due(NOW, 'synthetic-read-policy')
    discovery.upsert_page(lease, page(lease, discovery.next_window(lease), [item()]), NOW,
                          metrics_permitted=True, ranking_permitted=True)
    discovery.release(lease, NOW)
    if fixture:
        for table in ('provider_accounts', 'source_bindings', 'content_items', 'monitoring_runs'):
            store.conn.execute(f"UPDATE {table} SET provenance='fixture' WHERE owner_id=?", (store.owner_id,))
    return discovery


def assert_blocked(discovery, policy, now=NOW):
    from clipintel.discovery.access import assert_read_allowed
    with pytest.raises(ManagementError) as error:
        assert_read_allowed(discovery, policy, now)
    assert error.value.status == 409
    assert error.value.code == 'provider_cache_unavailable'
    assert 'fixture-clip' not in error.value.message


def test_empty_provider_cache_needs_no_authority_or_credentials(store):
    from clipintel.discovery.access import assert_read_allowed
    from clipintel.discovery.store import DiscoveryStore
    access = assert_read_allowed(DiscoveryStore(store), RetentionPolicy(), NOW)
    assert access.has_provider_records is False


def test_valid_current_authority_allows_cache_without_credentials(store):
    from clipintel.discovery.access import assert_read_allowed
    discovery = populated(store)
    access = assert_read_allowed(discovery, allowed_policy(), NOW)
    assert access.has_provider_records is True
    assert access.metrics_permitted is True and access.ranking_permitted is True


@pytest.mark.parametrize('change', [
    {'revoked': True}, {'allowed_uses': frozenset({'metrics', 'ranking'})},
    {'authority_reference': ''}, {'authority_checked_at': NOW+timedelta(seconds=1)},
    {'authority_expires_at': NOW},
])
def test_real_provider_graph_requires_current_discovery_authority(store, change):
    discovery = populated(store)
    assert_blocked(discovery, allowed_policy(**change))


def test_fixture_provenance_bypasses_authority_but_not_expiry(store):
    from clipintel.discovery.access import assert_read_allowed
    discovery = populated(store, fixture=True)
    access = assert_read_allowed(discovery, RetentionPolicy(), NOW)
    assert access.has_provider_records is False
    assert_blocked(discovery, RetentionPolicy(), NOW+timedelta(hours=24))


@pytest.mark.parametrize('table,column', [
    ('provider_accounts', 'checked_at'), ('source_bindings', 'valid_from'),
    ('processing_jobs', 'created_at'), ('monitoring_runs', 'started_at'),
    ('content_items', 'acquired_at'), ('content_source_observations', 'observed_at'),
    ('metric_snapshots', 'observed_at'), ('ranking_results', 'evaluated_at'),
])
def test_expired_original_timestamp_anywhere_blocks_the_retained_graph(store, table, column):
    discovery = populated(store)
    store.conn.execute(f'UPDATE {table} SET {column}=?', (stamp(NOW-timedelta(hours=24)),))
    assert_blocked(discovery, allowed_policy())


def test_explicit_item_expiry_can_shorten_cache_lifetime(store):
    discovery = populated(store)
    store.conn.execute('UPDATE content_items SET expires_at=?', (stamp(NOW),))
    assert_blocked(discovery, allowed_policy())


def test_exact_expiry_boundary_preserves_the_last_valid_microsecond(store):
    from clipintel.discovery.access import assert_read_allowed
    discovery = populated(store)
    assert_read_allowed(discovery, allowed_policy(), NOW+timedelta(hours=24, microseconds=-1))
    assert_blocked(discovery, allowed_policy(), NOW+timedelta(hours=24))


@pytest.mark.parametrize('timestamp', ['invalid', '2026-11-29T16:00:00', stamp(NOW+timedelta(seconds=1))])
def test_invalid_naive_or_future_provider_timestamp_fails_closed(store, timestamp):
    discovery = populated(store)
    store.conn.execute('UPDATE monitoring_runs SET started_at=?', (timestamp,))
    assert_blocked(discovery, allowed_policy())


def test_owner_isolation_ignores_another_owners_expired_graph(store):
    from clipintel.discovery.access import assert_read_allowed
    from clipintel.management.store import open_store
    discovery = populated(store)
    other = open_store(store.path, str(uuid4()))
    try:
        populated(other)
        other.conn.execute('UPDATE provider_accounts SET checked_at=? WHERE owner_id=?',
                           (stamp(NOW-timedelta(days=2)), other.owner_id))
        assert_read_allowed(discovery, allowed_policy(), NOW)
    finally:
        other.close()


@pytest.mark.parametrize('uses,metrics,ranking', [
    ({'discovery'}, False, False), ({'discovery', 'metrics'}, True, False),
    ({'discovery', 'ranking'}, False, False), ({'discovery', 'metrics', 'ranking'}, True, True),
])
def test_metrics_and_derived_rank_permission_redaction_preserves_input(store, uses, metrics, ranking):
    from clipintel.discovery.access import assert_read_allowed
    discovery = populated(store)
    access = assert_read_allowed(discovery, allowed_policy(allowed_uses=frozenset(uses)), NOW)
    original = {'items': [{'provenance': 'provider', 'view_count': 1234, 'score': 88.0,
        'coverage': .45, 'ranking': {'factors': {'velocity': {'value': 100}}}}], 'total': 1}
    result = access.redact(original)
    row = result['items'][0]
    assert row['view_count'] == (1234 if metrics else None)
    assert row['score'] == (88.0 if ranking else None)
    assert row['coverage'] == (.45 if ranking else 0)
    assert (row['ranking'] is not None) == ranking
    assert original['items'][0]['score'] == 88 and original['items'][0]['view_count'] == 1234


def test_persisted_fixture_label_preserves_synthetic_metrics_only_for_fixture_rows(store):
    from clipintel.discovery.access import assert_read_allowed
    discovery = populated(store, fixture=True)
    access = assert_read_allowed(discovery, RetentionPolicy(), NOW)
    result = access.redact({'items': [
        {'provenance': 'fixture', 'view_count': 500, 'score': 70, 'ranking': {'fixture': True}},
        {'provenance': 'provider', 'fixture': True, 'view_count': 500, 'score': 70, 'ranking': {}},
    ]})
    assert result['items'][0]['view_count'] == 500 and result['items'][0]['score'] == 70
    assert result['items'][1]['view_count'] is None and result['items'][1]['score'] is None
