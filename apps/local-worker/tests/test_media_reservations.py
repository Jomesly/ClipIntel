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
