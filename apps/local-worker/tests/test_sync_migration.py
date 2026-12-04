"""Additive sync schema and durable owner-isolated storage, never user DBs."""
import json
import sqlite3
from pathlib import Path
from uuid import uuid4
import pytest
from clipintel.management.store import open_store
from clipintel.management.service import ManagementService
from clipintel.management.imports import ConfigurationIO


def test_v4_upgrade_preserves_management_discovery_and_defaults_local(artifact_dir,monkeypatch):
    import clipintel.management.store as module
    from clipintel.synchronization.store import SyncStore
    original=module.MIGRATIONS
    old=artifact_dir/'v4';old.mkdir()
    for f in sorted(original.glob('*.sql')):
        if int(f.name.split('_')[0])<=4:(old/f.name).write_bytes(f.read_bytes())
    monkeypatch.setattr(module,'MIGRATIONS',old)
    owner=str(uuid4());path=artifact_dir/'v4.sqlite3'
    db=open_store(path,owner)
    manager=ManagementService(db);creator=manager.create_creator({'display_name':'Synthetic pre-sync'})
    before=ConfigurationIO(manager).export_configuration();db.close()
    monkeypatch.setattr(module,'MIGRATIONS',original)
    db=open_store(path,owner)
    try:
        assert db.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==6
        assert ConfigurationIO(ManagementService(db)).export_configuration()==before
        assert SyncStore(db).authority(str(uuid4()))['authority']=='local'
        assert SyncStore(db).status()['state']=='disabled'
        assert db.conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
        assert not db.conn.execute('PRAGMA foreign_key_check').fetchall()
        backup=next((artifact_dir/'migration-backups').glob('*.sqlite3'))
        with sqlite3.connect(backup) as copy:
            assert copy.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==4
            assert copy.execute('SELECT id FROM creators').fetchone()[0]==creator['id']
    finally:db.close()


def test_failed_upgrade_rolls_back_and_backup_restores(artifact_dir,monkeypatch):
    import clipintel.management.store as module
    old=artifact_dir/'bad';old.mkdir()
    for f in module.MIGRATIONS.glob('*.sql'):
        if int(f.name.split('_')[0])<=4:(old/f.name).write_bytes(f.read_bytes())
    monkeypatch.setattr(module,'MIGRATIONS',old)
    owner=str(uuid4());path=artifact_dir/'bad.sqlite3'
    db=open_store(path,owner);db.close()
    (old/'0005_bad.sql').write_text('CREATE TABLE broken(x); INVALID SQL;',encoding='utf-8')
    with pytest.raises(sqlite3.OperationalError):open_store(path,owner)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]==4
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='broken'").fetchone()


def test_scope_cursors_and_receipts_are_durable_and_owner_isolated(store):
    from clipintel.synchronization.store import SyncStore
    s=SyncStore(store);scope=str(uuid4())
    with store.transaction():
        s.record_page(scope,'epoch',0,7,'a'*64,expires_at='2026-11-30T00:00:00Z',namespace='twitch')
    s.record_page(scope,'epoch',0,7,'a'*64,expires_at='2026-11-30T00:00:00Z',namespace='twitch')
    assert s.cursor(scope)==('epoch',7)
    with pytest.raises(ValueError):s.record_page(scope,'epoch',0,7,'b'*64,expires_at='2026-11-30T00:00:00Z',namespace='twitch')
    other=open_store(store.path,str(uuid4()))
    try:assert SyncStore(other).cursor(scope)==(None,0)
    finally:other.close()
    assert SyncStore(store).cursor(scope)==('epoch',7)
