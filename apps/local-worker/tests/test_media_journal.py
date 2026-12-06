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


def test_journal_pending_promotions_and_explicit_restoration_fences(artifact_dir):
    journal, root = new_journal(artifact_dir)
    asset_id = str(uuid4())
    date_key = str(uuid4()) + '/2026-12-04'
    promo_id = str(uuid4())
    gen = journal.prepare_promotion(
        promo_id, 0, root.identity,
        asset_key=asset_id, date_key=date_key,
        relative_path='Fixture/2026-12-04/Verify/Fixture_235959_abc.mp4',
        sha256='a' * 64, byte_size=1234,
    )
    assert gen == 1
    assert len(journal.pending_promotions()) == 1
    # Unresolved pending promotion blocks normal reconcile and publication_fence!
    dec = journal.reconcile(1, root.identity)
    assert dec.ready is False
    assert dec.reason == 'pending_promotion_requires_reconciliation'
    with pytest.raises(ValueError, match='pending'):
        with journal.publication_fence(1, root.identity, asset_key=str(uuid4()), date_key=str(uuid4()) + '/2026-12-04'):
            pass
    # Tampering with pending_promotions directly fails state_digest check!
    with sqlite3.connect(journal.path) as db:
        db.execute('UPDATE pending_promotions SET byte_size=9999 WHERE promotion_id=?', (promo_id,))
    assert journal.reconcile(1, root.identity).ready is False
    # Restore valid byte_size and complete promotion.
    with sqlite3.connect(journal.path) as db:
        db.execute('UPDATE pending_promotions SET byte_size=1234 WHERE promotion_id=?', (promo_id,))
    gen2 = journal.complete_promotion(promo_id, 1, root.identity)
    assert gen2 == 2
    assert journal.pending_promotions() == []
    assert journal.reconcile(2, root.identity).ready is True

    # Tombstone blocks prepare_promotion until explicit restoration.
    gen3 = journal.record_tombstone('asset', asset_id, 2)
    with pytest.raises(ValueError, match='deleted'):
        journal.prepare_promotion(
            str(uuid4()), gen3, root.identity,
            asset_key=asset_id, date_key=date_key,
            relative_path='Fixture/2026-12-04/Verify/Fixture_235959_abc.mp4',
            sha256='a' * 64, byte_size=1234,
        )
    with pytest.raises(ValueError):
        journal.record_restoration('asset', asset_id, gen3, approved=False, approval_reference='ref')
    gen4 = journal.record_restoration('asset', asset_id, gen3, approved=True, approval_reference='approved-restore-ref', evidence_ids=(str(uuid4()), str(uuid4())))
    assert gen4 == gen3 + 1
    assert journal.is_deleted('asset', asset_id) is False


def test_journal_promotion_validation_and_generation_rollback_digest_detection(artifact_dir):
    journal, root = new_journal(artifact_dir)
    entity_id = str(uuid4())
    date_key = f'{entity_id}/2026-12-04'
    # I4: Reject traversal, backslash, dot segments, and mismatched date folder!
    for bad_path in (
        '../../outside.mp4',
        'Fixture\\2026-12-04\\Verify\\clip.mp4',
        'Fixture/./2026-12-04/Verify/clip.mp4',
        'Fixture/2026-12-05/Verify/clip.mp4',
    ):
        with pytest.raises(ValueError):
            journal.prepare_promotion(
                str(uuid4()), 0, root.identity,
                asset_key=str(uuid4()), date_key=date_key,
                relative_path=bad_path, sha256='a' * 64, byte_size=100,
            )

    # I4: Reject inserting a second pending promotion while one is active.
    promo1 = str(uuid4())
    gen1 = journal.prepare_promotion(
        promo1, 0, root.identity,
        asset_key=str(uuid4()), date_key=date_key,
        relative_path='Fixture/2026-12-04/Verify/clip1.mp4', sha256='a' * 64, byte_size=100,
    )
    with pytest.raises(ValueError, match='pending'):
        journal.prepare_promotion(
            str(uuid4()), gen1, root.identity,
            asset_key=str(uuid4()), date_key=date_key,
            relative_path='Fixture/2026-12-04/Verify/clip2.mp4', sha256='b' * 64, byte_size=100,
        )
    gen2 = journal.complete_promotion(promo1, gen1, root.identity)
    assert gen2 == 2
    # I4: Rolling back generation + last_promotion_generation together MUST fail state_digest!
    with sqlite3.connect(journal.path) as db:
        db.execute('UPDATE journal_identity SET generation=0, last_promotion_generation=0 WHERE singleton=1')
    assert journal.reconcile(0, root.identity).ready is False
