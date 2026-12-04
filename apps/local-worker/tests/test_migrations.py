"""Catch lost persistence, ineffective owner FKs, duplicate identities and bad restores."""
import sqlite3
from uuid import uuid4
import pytest
from clipintel.management.store import open_store


def seed(db):
    owner = db.owner_id
    ids = {key: str(uuid4()) for key in ("creator", "group", "platform", "source")}
    with db.transaction():
        for kind in ("creator", "group"):
            label = f"Fixture {kind}"
            db.conn.execute("INSERT INTO storage_labels(owner_id,entity_kind,entity_id,label,normalized_key) VALUES(?,?,?,?,?)", (owner, kind, ids[kind], label, label.casefold()))
        db.conn.execute("INSERT INTO creators(id,owner_id,display_name,storage_label) VALUES(?,?,?,?)", (ids["creator"], owner, "Independent fixture", "Fixture creator"))
        db.conn.execute("INSERT INTO groups(id,owner_id,display_name,storage_label) VALUES(?,?,?,?)", (ids["group"], owner, "Group fixture", "Fixture group"))
        db.conn.execute("INSERT INTO platforms(id,owner_id,display_name) VALUES(?,?,?)", (ids["platform"], owner, "Example platform"))
        db.conn.execute("INSERT INTO sources(id,owner_id,platform_id,label,url,canonical_id) VALUES(?,?,?,?,?,?)", (ids["source"], owner, ids["platform"], "Group account", "https://example.com/channel/A", "A"))
        db.conn.execute("INSERT INTO source_groups(id,owner_id,source_id,group_id) VALUES(?,?,?,?)", (str(uuid4()), owner, ids["source"], ids["group"]))
    return ids


def test_independent_creator_and_group_owned_source_persist(artifact_dir):
    path, owner = artifact_dir / "restart.sqlite3", str(uuid4())
    db = open_store(path, owner)
    ids = seed(db)
    assert db.conn.execute("SELECT count(*) FROM group_memberships").fetchone()[0] == 0
    assert db.conn.execute("SELECT count(*) FROM source_creators").fetchone()[0] == 0
    db.close()
    db = open_store(path, owner)
    assert tuple(db.conn.execute("SELECT id,revision FROM creators").fetchone()) == (ids["creator"], 1)
    assert db.conn.execute("SELECT source_id FROM source_groups").fetchone()[0] == ids["source"]
    assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    db.close()


def test_shared_source_unique_identity_and_owner_fk(store):
    ids = seed(store)
    for name in ("One", "Two"):
        cid = str(uuid4())
        store.conn.execute("INSERT INTO storage_labels VALUES(?,?,?,?,?)", (store.owner_id,"creator",cid,name,name.casefold()))
        store.conn.execute("INSERT INTO creators(id,owner_id,display_name,storage_label) VALUES(?,?,?,?)", (cid,store.owner_id,name,name))
        store.conn.execute("INSERT INTO source_creators(id,owner_id,source_id,creator_id) VALUES(?,?,?,?)", (str(uuid4()),store.owner_id,ids["source"],cid))
    assert store.conn.execute("SELECT count(*) FROM sources").fetchone()[0] == 1
    assert store.conn.execute("SELECT count(*) FROM source_creators").fetchone()[0] == 2
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("INSERT INTO sources(id,owner_id,platform_id,label,url,canonical_id) VALUES(?,?,?,?,?,?)", (str(uuid4()),store.owner_id,ids["platform"],"Duplicate","https://example.com/another","A"))
    other = str(uuid4())
    store.conn.execute("INSERT INTO users(id) VALUES(?)", (other,))
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("INSERT INTO group_memberships(id,owner_id,group_id,creator_id) VALUES(?,?,?,?)", (str(uuid4()),other,ids["group"],ids["creator"]))


def test_backup_restore_and_transaction_rollback(store, artifact_dir):
    seed(store)
    before = list(store.conn.iterdump())
    with pytest.raises(RuntimeError):
        with store.transaction():
            store.conn.execute("UPDATE creators SET display_name='Should roll back'")
            raise RuntimeError("fixture crash")
    assert list(store.conn.iterdump()) == before
    backup = artifact_dir / "backup.sqlite3"
    store.backup(backup)
    restored = open_store(backup, store.owner_id)
    assert list(restored.conn.iterdump()) == before
    restored.close()


def test_migration_checksum_change_refused(store):
    store.conn.execute("UPDATE schema_migrations SET checksum='tampered'")
    with pytest.raises(RuntimeError, match="checksum"):
        open_store(store.path, store.owner_id)
