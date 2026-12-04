"""External deletion/protection authority survives app-DB rollback."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from uuid import uuid4

import pytest

from media_fixtures import component


def new_journal(artifact_dir):
    cls=component('storage.journal').MediaJournal
    root=artifact_dir/'media';root.mkdir()
    identity=component('storage.paths').inspect_root(root,repository=artifact_dir/'repo')
    journal=cls(artifact_dir/'protected-journal',str(uuid4()),identity)
    journal.initialize_new(confirmed_new=True)
    return journal,identity


def test_missing_history_never_becomes_a_new_installation_implicitly(artifact_dir):
    cls=component('storage.journal').MediaJournal
    root=artifact_dir/'media';root.mkdir()
    identity=component('storage.paths').inspect_root(root,repository=artifact_dir/'repo')
    journal=cls(artifact_dir/'protected-journal',str(uuid4()),identity)
    assert journal.reconcile(0,identity.identity).ready is False
    assert not journal.path.exists()
    with pytest.raises(ValueError):journal.initialize_new()
    journal.initialize_new(confirmed_new=True)
    with pytest.raises(ValueError):journal.initialize_new(confirmed_new=True)
    assert journal.reconcile(0,identity.identity).ready


def test_tombstone_prevents_stale_database_and_republication_after_restore(artifact_dir):
    journal,root=new_journal(artifact_dir)
    key=str(uuid4())+'/2026-12-04'
    assert journal.record_tombstone('date',key,0) == 1
    assert not journal.reconcile(0,root.identity).ready
    assert journal.reconcile(1,root.identity).ready
    with pytest.raises(ValueError,match='deleted'):
        with journal.publication_fence(1,root.identity,asset_key=str(uuid4()),date_key=key):pass
    assert not journal.reconcile(2,root.identity).ready
    assert not journal.reconcile(1,'foreign-root').ready


def test_corrupt_history_and_detached_root_block_writes(artifact_dir):
    journal,root=new_journal(artifact_dir)
    root.path.rmdir()  # Unique generated fixture only.
    assert not journal.reconcile(0,root.identity).ready
    with pytest.raises(ValueError):journal.record_tombstone('asset',str(uuid4()),0)
    journal.path.write_bytes(b'corrupt fixture')
    assert not journal.reconcile(0,root.identity).ready


def test_concurrent_delete_and_publication_share_generation_fence(artifact_dir):
    journal,root=new_journal(artifact_dir)
    key=str(uuid4())
    with journal.publication_fence(0,root.identity,asset_key=key,date_key=str(uuid4())+'/2026-12-04'):
        assert journal.reconcile(0,root.identity).ready
    assert journal.record_tombstone('asset',key,0) == 1
    with pytest.raises(ValueError):
        with journal.publication_fence(0,root.identity,asset_key=key,date_key=str(uuid4())+'/2026-12-04'):pass
    assert journal.is_deleted('asset',key)


def test_protected_media_state_survives_restart_and_older_database(artifact_dir):
    journal,root=new_journal(artifact_dir)
    key=str(uuid4())
    assert journal.record_protection(key,True,0) == 1
    cls=type(journal)
    restarted=cls(journal.directory,journal.owner,root,journal_id=journal.journal_id)
    assert restarted.is_protected(key)
    assert not restarted.reconcile(0,root.identity).ready
    # Explorer deletion is an observation even for protected media. Keep both
    # flags; the journal does not delete any file or authorize recovery.
    assert restarted.record_tombstone('asset',key,1) == 2
    assert restarted.is_protected(key) and restarted.is_deleted('asset',key)


def test_replaced_journal_identity_or_missing_state_blocks_recovery(artifact_dir):
    journal,root=new_journal(artifact_dir)
    with sqlite3.connect(journal.path) as db:
        db.execute('UPDATE journal_identity SET journal_id=?',(str(uuid4()),))
    assert not journal.reconcile(0,root.identity).ready


def test_missing_tombstones_cannot_pass_matching_generation(artifact_dir):
    journal,root=new_journal(artifact_dir)
    journal.record_tombstone('asset',str(uuid4()),0)
    with sqlite3.connect(journal.path) as db:db.execute('DELETE FROM media_state')
    assert not journal.reconcile(1,root.identity).ready


def test_partial_history_loss_blocks_even_when_latest_generation_survives(artifact_dir):
    journal,root=new_journal(artifact_dir)
    older,latest=str(uuid4()),str(uuid4())
    journal.record_tombstone('asset',older,0)
    journal.record_tombstone('asset',latest,1)
    with sqlite3.connect(journal.path) as db:db.execute('DELETE FROM media_state WHERE key=?',(older,))
    assert not journal.reconcile(2,root.identity).ready
    with pytest.raises(ValueError):
        with journal.publication_fence(2,root.identity,asset_key=older,date_key=str(uuid4())+'/2026-12-04'):pass


def test_concurrent_journal_mutations_cannot_share_an_old_generation(artifact_dir):
    journal,root=new_journal(artifact_dir)
    def record(_):
        try:return journal.record_tombstone('asset',str(uuid4()),0)
        except ValueError:return None
    with ThreadPoolExecutor(2) as pool:result=list(pool.map(record,range(2)))
    assert result.count(1) == 1 and result.count(None) == 1


@pytest.mark.parametrize('variant',['uppercase','hex'])
def test_equivalent_uuid_spellings_cannot_bypass_asset_or_date_tombstones(artifact_dir,variant):
    journal,root=new_journal(artifact_dir)
    asset,entity=uuid4(),uuid4()
    journal.record_tombstone('asset',str(asset),0)
    journal.record_tombstone('date',str(entity)+'/2026-12-04',1)
    format_id=lambda value:str(value).upper() if variant=='uppercase' else value.hex
    with pytest.raises(ValueError,match='deleted'):
        with journal.publication_fence(2,root.identity,asset_key=format_id(asset),date_key=str(uuid4())+'/2026-12-04'):pass
    with pytest.raises(ValueError,match='deleted'):
        with journal.publication_fence(2,root.identity,asset_key=str(uuid4()),date_key=format_id(entity)+'/2026-12-04'):pass
