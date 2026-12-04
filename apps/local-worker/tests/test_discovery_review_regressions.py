"""Independent-review regressions using isolated SQLite and synthetic provider data.

These tests perform no live traffic, credential setup or user-data deletion.
"""
from datetime import timedelta
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from clipintel.api import create_app
from clipintel.discovery.models import stamp, utc
from clipintel.discovery.retention import LiveReadiness, RetentionPolicy
from clipintel.discovery.scheduler import DiscoveryScheduler
from clipintel.discovery.service import DiscoveryRuntime
from clipintel.integrations.http import ProviderError
from clipintel.management.errors import ManagementError
from clipintel.management.store import open_store
from test_discovery_api import FixtureAdapter
from test_discovery_migration import NOW
from test_discovery_scheduler import item, page, setup


def allowed_policy(*, revoked=False, uses=('discovery', 'metrics', 'ranking')):
    """Synthetic authority supplied only to injected local test runtimes."""
    return RetentionPolicy(
        allowed_uses=frozenset(uses),
        authority_reference='Labeled synthetic review authority; not a real grant',
        authority_checked_at=NOW-timedelta(minutes=1),
        revoked=revoked,
    )


def readiness():
    return LiveReadiness(True, True, True, True, True, True)


def authenticated_client(app, directory):
    client = TestClient(app, base_url='http://127.0.0.1:8765')
    client.headers['Origin'] = 'http://127.0.0.1:3000'
    token = json.loads((directory/'bootstrap.json').read_text())['token']
    result = client.post('/api/v1/session/bootstrap', json={'token': token})
    assert result.status_code == 200
    client.headers['X-CSRF-Token'] = result.json()['csrf_token']
    return client


def app_config(directory, clock, *, fixture=False):
    config = {
        'data_dir': directory,
        'web_origin': 'http://127.0.0.1:3000',
        'api_origin': 'http://127.0.0.1:8765',
        'discovery_clock': clock,
    }
    if fixture:
        config.update(discovery_fixture_mode=True,
                      discovery_adapters={'twitch': FixtureAdapter()})
    return config


@pytest.mark.parametrize('cause', ['expired', 'revoked'])
def test_cached_provider_reads_fail_closed_after_expiry_or_revocation(artifact_dir, monkeypatch, cause):
    clock = [NOW]
    policy = [allowed_policy()]
    app = create_app(app_config(artifact_dir, lambda: clock[0]))
    runtime = app.state.discovery
    monkeypatch.setattr(runtime, 'policy', lambda: (policy[0], readiness()))
    with runtime.store() as discovery:
        setup(discovery.store)
        lease = discovery.claim_due(NOW, 'synthetic-review-worker')
        discovery.upsert_page(lease, page(lease, discovery.next_window(lease),
            [item('SensitiveReviewClip')]), NOW, metrics_permitted=True, ranking_permitted=True)
        discovery.release(lease, NOW)
        candidate_id = discovery.candidates()['items'][0]['id']
    client = authenticated_client(app, artifact_dir)
    try:
        # Cached reads need current use authority, not functioning API credentials.
        before = client.get('/api/v1/discovery/candidates')
        assert before.status_code == 200 and before.json()['total'] == 1
        if cause == 'expired':
            clock[0] = NOW+timedelta(days=2)
        else:
            policy[0] = allowed_policy(revoked=True)
        for route in ('/discovery/candidates', '/discovery/candidates/'+candidate_id,
                      '/discovery/runs', '/integrations'):
            response = client.get('/api/v1'+route)
            assert response.status_code in (200, 404, 409, 410), response.text
            if response.status_code != 200:
                continue
            payload = response.json()
            if route == '/discovery/candidates':
                assert payload['items'] == [] and payload['total'] == 0, 'Expired/revoked candidate leaked'
            elif route.startswith('/discovery/candidates/'):
                pytest.fail('Expired/revoked candidate detail must not be exposed')
            elif route == '/discovery/runs':
                assert payload['items'] == [] and payload.get('schedules', []) == [], 'Provider run metadata leaked'
            else:
                assert all(not row.get('source_bindings') for row in payload['items']), 'Provider bindings leaked'
        assert client.get('/api/v1/creators').status_code == 200
        assert client.get('/api/v1/exports/configuration').status_code == 200
    finally:
        client.close()
        runtime.close()


def test_policy_permission_revocation_during_request_fences_metric_and_rank_writes(artifact_dir, monkeypatch):
    owner = str(uuid4())
    database = artifact_dir/'policy-race.sqlite3'
    store = open_store(database, owner)
    setup(store)
    store.close()
    runtime = DiscoveryRuntime({'data_dir': artifact_dir, 'secure_cookies': True,
        'discovery_clock': lambda: NOW}, database, owner)
    from clipintel.synchronization.recovery import RecoveryFence
    RecoveryFence(artifact_dir/'sync-recovery',owner,clock=lambda:NOW).initialize_new(confirmed_new=True)
    policy = [allowed_policy()]
    monkeypatch.setattr(runtime, 'policy', lambda: (policy[0], readiness()))
    monkeypatch.setattr(runtime.secret_store, 'status',
        lambda: {'configured': True, 'generation': 'synthetic-review-generation'})

    class Adapter:
        def discover(self, account, start, end, cursor=None):
            policy[0] = allowed_policy(uses=('discovery',))
            return {'items': [item()], 'next_cursor': None, 'window_start': start, 'window_end': end}

    runtime.adapters = {'twitch': Adapter()}
    try:
        assert runtime.gate().allowed
        runtime.tick()
        assert runtime.gate().allowed, 'Discovery itself remains authorized in this race'
        with runtime.store() as discovery:
            assert discovery.db.execute('SELECT count(*) FROM metric_snapshots').fetchone()[0] == 0
            assert discovery.db.execute('SELECT count(*) FROM ranking_results WHERE score IS NOT NULL').fetchone()[0] == 0
    finally:
        runtime.close()


@pytest.mark.parametrize('timing', ['already-expired', 'expires-during-request'])
def test_expired_cache_cannot_start_or_commit_provider_reuse(artifact_dir, monkeypatch, timing):
    owner = str(uuid4())
    database = artifact_dir/'expired-runtime.sqlite3'
    store = open_store(database, owner)
    discovery, _, _, _ = setup(store)
    seeded = discovery.claim_due(NOW, 'seed-before-expiry')
    discovery.upsert_page(seeded, page(seeded, discovery.next_window(seeded), [item()]), NOW,
                          metrics_permitted=True, ranking_permitted=True)
    discovery.release(seeded, NOW)
    store.close()
    expiry = NOW+timedelta(hours=24)
    clock = [expiry if timing == 'already-expired' else expiry-timedelta(microseconds=1)]
    runtime = DiscoveryRuntime({'data_dir': artifact_dir, 'secure_cookies': True,
        'discovery_clock': lambda: clock[0]}, database, owner)
    from clipintel.synchronization.recovery import RecoveryFence
    RecoveryFence(artifact_dir/'sync-recovery',owner,clock=lambda:clock[0]).initialize_new(confirmed_new=True)
    monkeypatch.setattr(runtime, 'policy', lambda: (allowed_policy(), readiness()))
    monkeypatch.setattr(runtime.secret_store, 'status',
        lambda: {'configured': True, 'generation': 'synthetic-expiry-generation'})

    class Adapter:
        calls = 0

        def discover(self, account, start, end, cursor=None):
            self.calls += 1
            clock[0] = expiry
            return {'items': [item()], 'next_cursor': None, 'window_start': start, 'window_end': end}

    adapter = Adapter()
    runtime.adapters = {'twitch': adapter}
    try:
        result = runtime.tick()
        if timing == 'already-expired':
            assert result.status == 'blocked'
            assert adapter.calls == 0, 'Expired retained data must be resolved before provider activity'
        else:
            assert adapter.calls == 1
        with runtime.store() as discovery:
            assert discovery.db.execute('SELECT count(*) FROM metric_snapshots').fetchone()[0] == 1
            assert discovery.db.execute('SELECT count(*) FROM ranking_results').fetchone()[0] == 1
            assert discovery.db.execute('SELECT count(*) FROM content_items').fetchone()[0] == 1
    finally:
        runtime.close()


def test_global_pause_then_resume_rejects_pre_pause_page(store):
    discovery, _, _, _ = setup(store)
    lease = discovery.claim_due(NOW, 'before-pause')
    window = discovery.next_window(lease)
    discovery.update_settings({'paused': True}, 2)
    discovery.update_settings({'paused': False}, 3)
    with pytest.raises(ManagementError):
        discovery.upsert_page(lease, page(lease, window, [item()]), NOW)
    assert discovery.candidates()['total'] == 0


def test_outage_beyond_backfill_horizon_keeps_visible_gap_and_contiguous_watermark(store):
    discovery, _, _, _ = setup(store)
    first = discovery.claim_due(NOW, 'before-outage')
    discovery.upsert_page(first, page(first, discovery.next_window(first)), NOW)
    discovery.release(first, NOW)
    previous_success = utc(discovery.runs()['schedules'][0]['last_success'])
    resumed_at = NOW+timedelta(days=3)
    resumed = discovery.claim_due(resumed_at, 'after-outage')
    while (window := discovery.next_window(resumed)) is not None:
        discovery.upsert_page(resumed, page(resumed, window), resumed_at)
    discovery.release(resumed, resumed_at)
    gaps = store.conn.execute("SELECT * FROM discovery_windows WHERE state='coverage_gap'").fetchall()
    assert gaps, 'The omitted two days must remain a visible coverage gap'
    assert any(utc(row['started_at']) <= previous_success and
               utc(row['ended_at']) >= resumed_at-timedelta(hours=24) for row in gaps)
    assert utc(discovery.runs()['schedules'][0]['last_success']) <= previous_success


def test_refresh_selection_reaches_eligible_clip_after_hundred_ineligible_rows(store):
    discovery, _, _, _ = setup(store)
    lease = discovery.claim_due(NOW, 'refresh-selection')
    old = [item('unknown-created-'+str(index), created_at=None) for index in range(100)]
    discovery.upsert_page(lease, page(lease, discovery.next_window(lease), old, 'next-page'), NOW)
    discovery.upsert_page(lease, page(lease, discovery.next_window(lease), [item('eligible-101st')]), NOW)
    # Distinct discovery times make the candidate ordering intentional and deterministic.
    store.conn.execute("UPDATE content_items SET discovered_at=? WHERE provider_content_id LIKE 'unknown-created-%'",
                       (stamp(NOW-timedelta(seconds=1)),))
    discovery.release(lease, NOW)
    assert 'eligible-101st' in discovery.refresh_due(lease.account_id, NOW+timedelta(minutes=16))


def test_fixture_provenance_survives_reopening_with_production_factory(artifact_dir, monkeypatch):
    fixture_app = create_app(app_config(artifact_dir, lambda: NOW, fixture=True))
    with fixture_app.state.discovery.store() as discovery:
        setup(discovery.store)
        lease = discovery.claim_due(NOW, 'fixture-review-worker')
        discovery.upsert_page(lease, page(lease, discovery.next_window(lease), [item()]), NOW)
        discovery.release(lease, NOW)
    fixture_app.state.discovery.close()
    app = create_app(app_config(artifact_dir, lambda: NOW))
    monkeypatch.setattr(app.state.discovery, 'policy', lambda: (allowed_policy(), readiness()))
    client = authenticated_client(app, artifact_dir)
    try:
        response = client.get('/api/v1/discovery/candidates')
        assert response.status_code == 200, response.text
        candidate = response.json()['items'][0]
        assert candidate['fixture'] is True and candidate.get('provenance') == 'fixture'
        detail = client.get('/api/v1/discovery/candidates/'+candidate['id']).json()
        assert detail['fixture'] is True and detail.get('provenance') == 'fixture'
        assert client.get('/api/v1/discovery/runs').json()['items'][0]['fixture'] is True
    finally:
        client.close()
        app.state.discovery.close()


@pytest.mark.parametrize('method', ['rediscovery', 'refresh'])
def test_late_creation_timestamp_is_persisted_before_ranking(store, method):
    discovery, _, _, _ = setup(store)
    lease = discovery.claim_due(NOW, 'late-metadata')
    discovery.upsert_page(lease, page(lease, discovery.next_window(lease),
        [item(created_at=None)], 'another-page' if method == 'rediscovery' else None), NOW)
    known = item()
    if method == 'rediscovery':
        discovery.upsert_page(lease, page(lease, discovery.next_window(lease), [known]), NOW,
                              ranking_permitted=True)
    else:
        discovery.apply_refresh(lease, [known], NOW, ranking_permitted=True)
    candidate = discovery.candidates()['items'][0]
    assert candidate['created_at'] == stamp(known['created_at'])
    assert candidate['discovered_at'] == stamp(NOW)
    assert candidate['ranking']['factors']['freshness']['value'] == 100


@pytest.mark.parametrize('cause', ['identity-change', 'lease-reclaimed'])
def test_superseded_monitoring_run_is_finalized(store, cause):
    discovery, manager, source, _ = setup(store)
    old = discovery.claim_due(NOW, 'old-worker')
    if cause == 'identity-change':
        manager.update_entity('sources', source['id'],
            {'url': 'https://www.twitch.tv/changed_fixture'}, source['revision'])
        discovery.release(old, NOW)
    else:
        recovered = discovery.claim_due(NOW+timedelta(seconds=121), 'replacement-worker')
        assert recovered.fence > old.fence and recovered.job_id == old.job_id
    run = store.conn.execute('SELECT * FROM monitoring_runs WHERE id=?', (old.run_id,)).fetchone()
    assert run['outcome'] != 'running' and run['ended_at'] is not None


def test_forbidden_provider_capability_stays_blocked_on_later_schedule(store):
    discovery, _, _, _ = setup(store)
    clock = [NOW]

    class DeniedAdapter:
        calls = 0

        def discover(self, *args, **kwargs):
            self.calls += 1
            raise ProviderError('forbidden', 403)

    adapter = DeniedAdapter()
    scheduler = DiscoveryScheduler(discovery, {'twitch': adapter}, clock=lambda: clock[0])
    scheduler.tick()
    assert adapter.calls == 1
    clock[0] = NOW+timedelta(minutes=16)
    scheduler.tick()
    assert adapter.calls == 1, 'A permanent 403 needs a corrective configuration action before another provider call'
