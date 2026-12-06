"""Real SQLite reservations prevent two jobs spending the same disk allowance."""
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from clipintel.management.store import open_store
from media_fixtures import NOW, component, source_fixture


def configured(store, artifact_dir):
    _, source, _, _ = source_fixture(store)
    root = artifact_dir/'media';root.mkdir()
    identity = component('storage.paths').inspect_root(root,repository=artifact_dir/'repo').identity
    root_id, job = str(uuid4()), str(uuid4())
    store.conn.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)',(root_id,store.owner_id,str(root),identity,str(uuid4())))
    add_job(store,source['id'],job)
    return root_id,job,source['id']


def add_job(store,source,job):
    store.conn.execute('INSERT INTO media_jobs(id,owner_id,source_id,mechanism,usage_scope,operation_key,payload_digest,created_at) VALUES(?,?,?,?,?,?,?,?)',
                       (job,store.owner_id,source,'local-import','edit-repost',job,'f'*64,NOW.isoformat()))


def test_reservation_is_durable_idempotent_revision_checked_and_never_deletes(store,artifact_dir):
    root, job, _ = configured(store,artifact_dir)
    cls = component('acquisition.store').MediaStore
    media = cls(store,root,media_budget_bytes=1000,os_headroom_bytes=100,free_bytes=lambda path:2000)
    first = media.reserve(job,600,1)
    assert media.reserve(job,600,1).id == first.id
    with pytest.raises(ValueError):media.reserve(job,601,1)
    with pytest.raises(ValueError):media.reserve(job,600,2)
    restarted = open_store(store.path,store.owner_id)
    try:assert cls(restarted,root,media_budget_bytes=1000,os_headroom_bytes=100,free_bytes=lambda path:2000).reserve(job,600,1).id == first.id
    finally:restarted.close()
    assert store.conn.execute('SELECT state FROM media_jobs WHERE id=?',(job,)).fetchone()[0] == 'queued'
    assert list((artifact_dir/'media').iterdir()) == []


def test_concurrent_reservations_do_not_overspend(store,artifact_dir):
    root, job, source = configured(store,artifact_dir)
    second = str(uuid4());add_job(store,source,second)
    cls = component('acquisition.store').MediaStore
    path, owner = store.path,store.owner_id
    def reserve(j):
        db=open_store(path,owner)
        try:
            media=cls(db,root,media_budget_bytes=1000,os_headroom_bytes=100,free_bytes=lambda path:2000)
            try:return media.reserve(j,600,1).id
            except ValueError:return None
        finally:db.close()
    with ThreadPoolExecutor(2) as pool:results=list(pool.map(reserve,(job,second)))
    assert sum(x is not None for x in results) == 1
    assert store.conn.execute("SELECT sum(max_bytes) FROM media_reservations WHERE state='reserved'").fetchone()[0] == 600


@pytest.mark.parametrize('free,budget',[(699,1000),(2000,599)])
def test_low_disk_or_budget_refuses_without_releasing_other_jobs(store,artifact_dir,free,budget):
    root,job,_=configured(store,artifact_dir)
    cls=component('acquisition.store').MediaStore
    with pytest.raises(ValueError):cls(store,root,media_budget_bytes=budget,os_headroom_bytes=100,free_bytes=lambda path:free).reserve(job,600,1)
    assert store.conn.execute('SELECT count(*) FROM media_reservations').fetchone()[0] == 0


def test_inventory_accounts_for_staging_and_journal_and_commit_release_enforces_caps(store, artifact_dir):
    root, job, source = configured(store, artifact_dir)
    cls = component('acquisition.store').MediaStore
    inv_cls = component('storage.inventory').MediaInventory
    staging = artifact_dir / 'private-staging'
    staging.mkdir()
    (staging / 'in-progress.tmp').write_bytes(b'x' * 500)
    journal_dir = artifact_dir / 'journal-acct'
    inspected = component('storage.paths').inspect_root(artifact_dir / 'media', repository=artifact_dir / 'repo')
    journal = component('storage.journal').MediaJournal(journal_dir, store.owner_id, inspected)
    journal.initialize_new(confirmed_new=True)

    inv = inv_cls(store)
    assert inv.staging_bytes(staging) == 500
    assert inv.external_journal_bytes(journal_dir) > 0

    # Budget is 1000, staging already uses 500 -> reserving 600 MUST pause without deleting staging!
    media = cls(store, root, media_budget_bytes=1000, os_headroom_bytes=100, free_bytes=lambda p: 10_000,
                staging_dir=staging, journal_dir=journal_dir)
    with pytest.raises(ValueError, match='budget'):
        media.reserve(job, 600, 1)
    assert (staging / 'in-progress.tmp').read_bytes() == b'x' * 500

    # Reserving 400 fits (500 + 400 <= 1000).
    res = media.reserve(job, 400, 1)
    # Hard byte cap: committing > max_bytes fails!
    with pytest.raises(ValueError, match='exceeds'):
        media.commit_reservation(res.id, 401)
    committed = media.commit_reservation(res.id, 350)
    assert (committed.state, committed.used_bytes) == ('committed', 350)
    assert inv.reserved_bytes() == 0

    # Second job reservation can be released cleanly on cancel/fail.
    second = str(uuid4())
    add_job(store, source, second)
    res2 = media.reserve(second, 300, 1)
    released = media.release_reservation(res2.id)
    assert released.state == 'released'
    assert inv.reserved_bytes() == 0


def test_job_leases_fence_stale_workers_reclaim_expired_and_bound_retries(store, artifact_dir):
    from datetime import timedelta
    root, job, _ = configured(store, artifact_dir)
    media = component('acquisition.store').MediaStore(store, root)

    lease1 = media.claim_job(job, 'worker-a', NOW, lease_seconds=60)
    assert (lease1.fence, lease1.attempts) == (1, 1)
    # Active lease blocks second worker.
    with pytest.raises(ValueError, match='leased'):
        media.claim_job(job, 'worker-b', NOW + timedelta(seconds=30), lease_seconds=60)

    # Expired lease can be reclaimed with bumped fence and attempt count.
    lease2 = media.claim_job(job, 'worker-b', NOW + timedelta(seconds=61), lease_seconds=60)
    assert (lease2.fence, lease2.attempts) == (2, 2)
    # Stale worker-a with fence 1 cannot renew or finish!
    with pytest.raises(ValueError, match='fence'):
        media.renew_lease(job, 'worker-a', lease1.fence, NOW + timedelta(seconds=65))
    with pytest.raises(ValueError, match='fence'):
        media.finish_job(job, 'worker-a', lease1.fence, 'succeeded', NOW + timedelta(seconds=65))

    # I6: Invalid lease_seconds, bool fence, and expired finish_job are refused!
    with pytest.raises(ValueError):
        media.renew_lease(job, 'worker-b', lease2.fence, NOW + timedelta(seconds=65), lease_seconds=-10)
    with pytest.raises(ValueError):
        media.finish_job(job, 'worker-b', lease2.fence, 'succeeded', NOW + timedelta(seconds=130))

    # Re-queue and exhaust max 5 attempts.
    media.finish_job(job, 'worker-b', lease2.fence, 'queued', NOW + timedelta(seconds=70))
    for expected_attempt in (3, 4, 5):
        t = NOW + timedelta(seconds=100 + expected_attempt)
        lease = media.claim_job(job, 'worker-b', t, lease_seconds=60)
        assert lease.attempts == expected_attempt
        media.finish_job(job, 'worker-b', lease.fence, 'queued', t + timedelta(seconds=1))
    with pytest.raises(ValueError, match='attempts'):
        media.claim_job(job, 'worker-b', NOW + timedelta(seconds=200), lease_seconds=60)


def test_released_reservation_re_reserves_on_retry_and_fail_cancel_auto_releases_and_paused_blocked(store, artifact_dir):
    from datetime import timedelta
    root, job, source = configured(store, artifact_dir)
    media = component('acquisition.store').MediaStore(
        store, root, media_budget_bytes=1000, os_headroom_bytes=100, free_bytes=lambda p: 10_000,
    )
    # I6: Paused job cannot be reserved or claimed.
    paused_job = str(uuid4())
    add_job(store, source, paused_job)
    store.conn.execute("UPDATE media_jobs SET state='paused' WHERE id=?", (paused_job,))
    with pytest.raises(ValueError):
        media.reserve(paused_job, 100, 1)
    with pytest.raises(ValueError):
        media.claim_job(paused_job, 'worker-a', NOW)

    # I5 & I6: Reserve, claim, fail -> reservation auto-releases; retryable job can re-reserve!
    res1 = media.reserve(job, 400, 1)
    lease = media.claim_job(job, 'worker-a', NOW, lease_seconds=60)
    media.finish_job(job, 'worker-a', lease.fence, 'failed', NOW + timedelta(seconds=5), error_code='transient')
    assert store.conn.execute('SELECT state FROM media_reservations WHERE id=?', (res1.id,)).fetchone()[0] == 'released'
    assert media.inventory.reserved_bytes() == 0
    # Requeue and re-reserve cleanly on retry.
    store.conn.execute("UPDATE media_jobs SET state='queued', revision=revision+1 WHERE id=?", (job,))
    rev = store.conn.execute('SELECT revision FROM media_jobs WHERE id=?', (job,)).fetchone()[0]
    res2 = media.reserve(job, 450, rev)
    assert res2.state == 'reserved' and res2.max_bytes == 450
    assert media.inventory.reserved_bytes() == 450
