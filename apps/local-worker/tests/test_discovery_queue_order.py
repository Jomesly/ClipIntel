"""Queue ordering follows the newest versioned evidence, including ties/rollback."""
from datetime import timedelta
import json
from uuid import uuid4
import pytest
from clipintel.discovery.models import stamp
from test_discovery_scheduler import setup, page, item, NOW


def rank(discovery, candidate, score, velocity, at):
    identifier = str(uuid4())
    discovery.db.execute('INSERT INTO ranking_results VALUES(?,?,?,?,?,?,?,?,1)',
        (identifier, discovery.owner, candidate['id'], 'synthetic-order-v1', stamp(at), score,
         .2, json.dumps({'factors': {'velocity': {'value': velocity}}})))
    return identifier


def test_sorted_pages_and_score_filter_use_latest_rank_not_best_historical_rank(store):
    discovery, _, _, _ = setup(store)
    lease = discovery.claim_due(NOW, 'synthetic-order')
    discovery.upsert_page(lease, page(lease, discovery.next_window(lease),
        [item('one'), item('two'), item('unknown')]), NOW)
    candidates = {r['provider_content_id']: r for r in discovery.candidates()['items']}
    rank(discovery, candidates['one'], 99, 95, NOW + timedelta(seconds=1))
    rank(discovery, candidates['one'], 10, 5, NOW + timedelta(seconds=2))
    rank(discovery, candidates['one'], 100, 100, NOW - timedelta(seconds=1))
    rank(discovery, candidates['two'], 50, 40, NOW + timedelta(seconds=1))
    for order in ('score', 'velocity'):
        first = discovery.candidates(sort=order, limit=1)
        second = discovery.candidates(sort=order, limit=1, cursor=first['next_cursor'])
        third = discovery.candidates(sort=order, limit=1, cursor=second['next_cursor'])
        assert [r['items'][0]['provider_content_id'] for r in (first, second, third)] == ['two', 'one', 'unknown']
    assert [r['provider_content_id'] for r in discovery.candidates(min_score=20)['items']] == ['two']
    assert discovery.candidate(candidates['one']['id'])['score'] == 10
    assert all('queue_score' not in r and 'queue_velocity' not in r for r in discovery.candidates()['items'])


def test_equal_timestamp_latest_insert_and_transaction_rollback(store):
    discovery, _, _, _ = setup(store)
    lease = discovery.claim_due(NOW, 'synthetic-order')
    discovery.upsert_page(lease, page(lease, discovery.next_window(lease), [item('one'), item('two')]), NOW)
    candidates = {r['provider_content_id']: r for r in discovery.candidates()['items']}
    at = NOW + timedelta(seconds=1)
    old = rank(discovery, candidates['one'], 90, 90, at)
    latest = rank(discovery, candidates['one'], 20, 20, at)
    rank(discovery, candidates['two'], 50, 50, at)
    assert discovery.candidates(sort='score')['items'][0]['provider_content_id'] == 'two'
    with pytest.raises(RuntimeError):
        with store.transaction():
            rank(discovery, candidates['one'], 100, 100, at)
            assert discovery.candidates(sort='score')['items'][0]['provider_content_id'] == 'one'
            raise RuntimeError('Synthetic transaction failure')
    assert discovery.candidates(sort='score')['items'][0]['provider_content_id'] == 'two'
    # Lifecycle erasure cannot leave a deleted high score behind in sorted results.
    discovery.db.execute('DELETE FROM ranking_results WHERE id=?', (latest,))
    assert discovery.candidates(sort='score')['items'][0]['provider_content_id'] == 'one'
    discovery.db.execute('DELETE FROM ranking_results WHERE id=?', (old,))
    assert discovery.candidates(sort='score')['items'][0]['provider_content_id'] == 'two'
