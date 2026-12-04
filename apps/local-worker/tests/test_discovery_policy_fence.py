"""Synthetic authorized-policy races exercise real runtime and SQLite; no live calls."""
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from clipintel.discovery.service import DiscoveryRuntime
from test_discovery_migration import NOW
from test_discovery_scheduler import setup, item, page


@pytest.fixture
def policy_runtime(store, artifact_dir, monkeypatch):
    discovery, _, _, _ = setup(store)
    state = SimpleNamespace(now=NOW, generation='synthetic-credentials-v1')
    evidence = {
        'policy': {
            'version': 'synthetic-authority-v1',
            'allowed_uses': ['discovery', 'metrics', 'ranking'],
            'authority_reference': 'Synthetic test evidence; no provider permission asserted',
            'authority_checked_at': (NOW-timedelta(hours=1)).isoformat(),
            'authority_expires_at': (NOW+timedelta(days=1)).isoformat(),
        },
        'readiness': dict.fromkeys((
            'use_authorized', 'storage_authorized', 'erasure_approved',
            'privacy_notice_published', 'secure_session_verified',
            'shutdown_lifecycle_verified'), True),
    }
    path = artifact_dir/'twitch-policy.json'

    def save():
        path.write_text(json.dumps(evidence), encoding='utf-8')

    save()
    runtime = DiscoveryRuntime({'data_dir': artifact_dir, 'secure_cookies': True,
                                'discovery_clock': lambda: state.now},
                               store.path, store.owner_id)
    monkeypatch.setattr(runtime.secret_store, 'status', lambda: {
        'configured': True, 'generation': state.generation})
    # Existing policy-race tests inject known-new recovery in their isolated
    # installation; absence/restored enrollment is tested separately in Phase4.
    from clipintel.synchronization.recovery import RecoveryFence
    RecoveryFence(artifact_dir/'sync-recovery',store.owner_id,clock=lambda:state.now).initialize_new(confirmed_new=True)
    assert runtime.fixture_mode is False
    assert runtime.gate().allowed
    yield runtime, discovery, evidence, save, state
    runtime.close()


@pytest.mark.parametrize('revoked_use', ['metrics', 'ranking'])
def test_discovery_discards_page_after_nondiscovery_permission_revoked(policy_runtime, revoked_use):
    runtime, discovery, evidence, save, _ = policy_runtime

    class Adapter:
        def discover(self, account, start, end, cursor=None):
            evidence['policy']['allowed_uses'].remove(revoked_use)
            save()
            assert runtime.gate().allowed  # General discovery permission still exists.
            return {'items': [item()], 'next_cursor': None,
                    'window_start': start, 'window_end': end}

    runtime.adapters = {'twitch': Adapter()}
    result = runtime.tick()
    assert result.status == 'cancelled'
    assert discovery.candidates()['total'] == 0
    assert discovery.db.execute('SELECT count(*) FROM metric_snapshots').fetchone()[0] == 0


@pytest.mark.parametrize('revoked_use', ['metrics', 'ranking'])
def test_refresh_discards_results_after_nondiscovery_permission_revoked(policy_runtime, revoked_use):
    runtime, discovery, evidence, save, state = policy_runtime
    lease = discovery.claim_due(NOW, 'seed')
    discovery.upsert_page(lease, page(lease, discovery.next_window(lease), [item()]),
                          NOW, metrics_permitted=True, ranking_permitted=True)
    discovery.release(lease, NOW)
    original = discovery.candidates()['items'][0]
    before = discovery.db.execute('SELECT count(*) FROM metric_snapshots').fetchone()[0]
    state.now += timedelta(minutes=16)

    class Adapter:
        def discover(self, account, start, end, cursor=None):
            return {'items': [], 'next_cursor': None,
                    'window_start': start, 'window_end': end}

        def refresh(self, ids):
            evidence['policy']['allowed_uses'].remove(revoked_use)
            save()
            assert runtime.gate().allowed
            return [item(view_count=9999, title='Must not persist after revocation')]

    runtime.adapters = {'twitch': Adapter()}
    result = runtime.tick()
    assert result.status == 'cancelled'
    after = discovery.candidates()['items'][0]
    assert after['view_count'] == original['view_count']
    assert after['title'] == original['title']
    assert discovery.db.execute('SELECT count(*) FROM metric_snapshots').fetchone()[0] == before


def test_unchanged_policy_still_persists_authorized_page(policy_runtime):
    runtime, discovery, _, _, _ = policy_runtime

    class Adapter:
        def discover(self, account, start, end, cursor=None):
            return {'items': [item()], 'next_cursor': None,
                    'window_start': start, 'window_end': end}

    runtime.adapters = {'twitch': Adapter()}
    assert runtime.tick().status == 'complete'
    assert discovery.candidates()['items'][0]['view_count'] == 20


def test_authorization_generation_tracks_permissions_evidence_and_credentials(policy_runtime):
    runtime, _, evidence, save, state = policy_runtime
    initial = runtime.authorization_generation()
    assert runtime.authorization_generation() == initial
    evidence['policy']['allowed_uses'].reverse()
    save()
    assert runtime.authorization_generation() == initial
    evidence['policy']['authority_reference'] += ' revised'
    save()
    revised = runtime.authorization_generation()
    assert revised != initial
    state.generation = 'synthetic-credentials-v2'
    assert runtime.authorization_generation() != revised


@pytest.mark.parametrize('field,value', [
    ('version', 'synthetic-authority-v2'),
    ('expire_after_hours', 12),
    ('authority_reference', 'Changed synthetic authority evidence'),
])
def test_evidence_revision_discards_page_even_when_allowed_uses_unchanged(policy_runtime, field, value):
    runtime, discovery, evidence, save, _ = policy_runtime

    class Adapter:
        def discover(self, account, start, end, cursor=None):
            evidence['policy'][field] = value
            save()
            assert runtime.gate().allowed
            return {'items': [item()], 'next_cursor': None,
                    'window_start': start, 'window_end': end}

    runtime.adapters = {'twitch': Adapter()}
    assert runtime.tick().status == 'cancelled'
    assert discovery.candidates()['total'] == 0
