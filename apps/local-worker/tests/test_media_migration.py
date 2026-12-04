"""Additive media inventory cannot rewrite legacy management/discovery records."""
import hashlib
import sqlite3
from uuid import uuid4

import pytest

from clipintel.management.store import MIGRATIONS, open_store


TABLES = {'media_roots', 'media_jobs', 'media_reservations', 'media_assets',
          'media_clips', 'media_clip_files', 'media_tombstones', 'media_decisions'}


def test_media_schema_is_nested_and_empty_with_owner_constraints(store):
    present = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= present, 'durable media inventory is missing'
    assert (MIGRATIONS/'phase5'/'0006_media.sql').is_file()
    assert not (MIGRATIONS/'0006_media.sql').exists()
    assert all(store.conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0] == 0 for t in TABLES)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)',
                           (str(uuid4()), str(uuid4()), 'fixture', 'fixture-root', str(uuid4())))


@pytest.mark.parametrize('version', [4, 5])
def test_v4_v5_upgrade_preserves_rows_and_original_backup(artifact_dir, version):
    path, owner, creator = artifact_dir/f'v{version}.sqlite3', str(uuid4()), str(uuid4())
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,checksum TEXT NOT NULL)')
        files = sorted([*MIGRATIONS.glob('*.sql'), *(MIGRATIONS/'phase4').glob('*.sql')], key=lambda p:int(p.name.split('_')[0]))
        for p in files:
            v = int(p.name.split('_')[0])
            if v <= version:
                db.executescript(p.read_text(encoding='utf-8'))
                db.execute('INSERT INTO schema_migrations VALUES(?,?)', (v, hashlib.sha256(p.read_bytes()).hexdigest()))
                db.commit()
        db.execute('INSERT INTO users VALUES(?)', (owner,))
        db.execute('INSERT INTO storage_labels VALUES(?,?,?,?,?)', (owner,'creator',creator,'Fixture','fixture'))
        db.execute('INSERT INTO creators(id,owner_id,display_name,storage_label) VALUES(?,?,?,?)', (creator,owner,'Fixture','Fixture'))
    db = open_store(path, owner)
    try:
        assert db.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 6
        assert tuple(db.conn.execute('SELECT id,display_name,revision FROM creators').fetchone()) == (creator,'Fixture',1)
        assert db.conn.execute('PRAGMA foreign_key_check').fetchall() == []
        backup = next((artifact_dir/'migration-backups').glob('*.sqlite3'))
        with sqlite3.connect(backup) as original:
            assert original.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == version
            assert original.execute('SELECT id FROM creators').fetchone()[0] == creator
        restored_path = artifact_dir/'roundtrip.sqlite3'
        db.backup(restored_path)
    finally:
        db.close()
    restored = open_store(restored_path, owner)
    assert restored.conn.execute('SELECT count(*) FROM media_assets').fetchone()[0] == 0
    restored.close()


def test_media_constraints_reject_duplicate_physical_hash_and_cross_owner_root(store):
    present = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert 'media_assets' in present, 'physical-media deduplication schema is missing'
    owner, root, asset = store.owner_id, str(uuid4()), str(uuid4())
    store.conn.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)', (root,owner,'fixture','root',str(uuid4())))
    values = (asset,owner,root,'a'*64,30,'fixture.mp4')
    store.conn.execute('INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path) VALUES(?,?,?,?,?,?)',values)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path) VALUES(?,?,?,?,?,?)',(str(uuid4()),owner,root,'a'*64,30,'other.mp4'))
    other = str(uuid4())
    store.conn.execute('INSERT INTO users VALUES(?)',(other,))
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path) VALUES(?,?,?,?,?,?)',(str(uuid4()),other,root,'b'*64,30,'other.mp4'))


def test_upgrade_reserves_logical_database_bytes_while_main_file_is_small(artifact_dir,monkeypatch):
    import clipintel.management.store as module
    original=module.MIGRATIONS
    old=artifact_dir/'v5-migrations';old.mkdir()
    (old/'phase4').mkdir()
    for p in original.glob('*.sql'):(old/p.name).write_bytes(p.read_bytes())
    for p in (original/'phase4').glob('*.sql'):(old/'phase4'/p.name).write_bytes(p.read_bytes())
    monkeypatch.setattr(module,'MIGRATIONS',old)
    path=artifact_dir/'wal-upgrade.sqlite3';owner=str(uuid4())
    previous=open_store(path,owner)
    upgraded=None
    try:
        previous.conn.execute('PRAGMA wal_autocheckpoint=0')
        previous.conn.execute("INSERT INTO settings VALUES(?,'synthetic-large-row',?)",(owner,'x'*12_000_000))
        assert path.stat().st_size < 10_000_000
        monkeypatch.setattr(module,'MIGRATIONS',original)
        from collections import namedtuple
        Usage=namedtuple('Usage','total used free')
        monkeypatch.setattr(module.shutil,'disk_usage',lambda p:Usage(100_000_000,79_999_999,20_000_001))
        with pytest.raises(RuntimeError,match='disk reserve'):
            upgraded=open_store(path,owner)
        assert previous.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 5
    finally:
        if upgraded:upgraded.close()
        previous.close()
