"""Synthetic scoped guards must bound work without skipping invalid copies."""
from datetime import timedelta
from uuid import uuid4

import pytest

from clipintel.discovery.access import assert_read_allowed
from clipintel.discovery.models import stamp
from clipintel.discovery.youtube_policy import YouTubeCachePolicy
from clipintel.management.errors import ManagementError
from test_discovery_migration import NOW
from test_youtube_scheduler import setup_youtube


def large_graph(store, count=2000):
    youtube, _, _, binding = setup_youtube(store)
    acquired, expiry = stamp(NOW), stamp(NOW+timedelta(days=30))
    job, run = str(uuid4()), str(uuid4())
    with store.transaction():
        store.conn.execute('INSERT INTO processing_jobs(id,owner_id,account_id,idempotency_key,retry_at,created_at,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?)',
            (job, store.owner_id, binding['account_id'], job, acquired, acquired, acquired, expiry))
        store.conn.execute('INSERT INTO monitoring_runs(id,owner_id,account_id,job_id,started_at,outcome,provenance,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
            (run, store.owner_id, binding['account_id'], job, acquired, 'complete', 'fixture', acquired, expiry))
        for index in range(count):
            ident = str(uuid4())
            store.conn.execute('INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,discovered_at,discovery_date,discovery_time,acquired_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (ident, store.owner_id, binding['account_id'], 'youtube', 'Synthetic'+str(index), 'https://www.youtube.com/watch?v=Synthetic'+str(index),
                 'Synthetic', acquired, '2026-11-30', '000000', acquired, expiry, 'fixture'))
            store.conn.execute('INSERT INTO youtube_video_details(owner_id,content_id,account_id,observed_at,expires_at,provenance) VALUES(?,?,?,?,?,?)',
                (store.owner_id, ident, binding['account_id'], acquired, expiry, 'fixture'))
            store.conn.execute('INSERT INTO content_source_observations(owner_id,content_id,binding_id,observed_at,run_id) VALUES(?,?,?,?,?)',
                (store.owner_id, ident, binding['id'], acquired, run))
    return youtube.discovery


def test_valid_scoped_guard_uses_bounded_sql_work_for_large_graph_and_backup(store):
    discovery = large_graph(store)
    directory = store.path.parent/'migration-backups'
    directory.mkdir()
    store.backup(directory/'synthetic-current.sqlite3')
    steps = [0]

    def progress():
        steps[0] += 100
        return 0

    store.conn.set_progress_handler(progress, 100)
    try:
        assert_read_allowed(discovery, YouTubeCachePolicy(), NOW, namespace='youtube')
    finally:
        store.conn.set_progress_handler(None, 0)
    # Deterministic VM work catches a row-by-row retained-graph scan without a
    # flaky wall-clock assertion. The full 100k benchmark owns the <2s target.
    assert steps[0] < 50_000, f'Valid current graph required {steps[0]} SQLite VM steps'


@pytest.mark.parametrize('table,column', [
    ('content_items', 'acquired_at'), ('content_items', 'refreshed_at'), ('content_items', 'expires_at'),
    ('content_source_observations', 'observed_at'), ('youtube_video_details', 'observed_at'),
    ('youtube_video_details', 'expires_at'),
])
@pytest.mark.parametrize('value', ['invalid', stamp(NOW-timedelta(days=30)), stamp(NOW+timedelta(seconds=1))])
def test_indexed_probes_still_reject_one_invalid_or_expired_copy(store, table, column, value):
    discovery = large_graph(store, count=3)
    if column == 'expires_at' and value == stamp(NOW+timedelta(seconds=1)):
        value = stamp(NOW)  # Future expiry is valid; exact expiry is not.
    store.conn.execute(f'UPDATE {table} SET {column}=? WHERE rowid=(SELECT max(rowid) FROM {table})', (value,))
    with pytest.raises(ManagementError, match='Provider cache'):
        assert_read_allowed(discovery, YouTubeCachePolicy(), NOW, namespace='youtube')
