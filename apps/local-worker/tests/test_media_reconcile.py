"""Authoritative appDB <-> external journal <-> filesystem reconciliation tests."""
from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from clipintel.management.service import ManagementService
from clipintel.management.store import open_store
from media_fixtures import NOW, component, grant, source_fixture


def setup_root(store, artifact_dir, *, name='media'):
    paths = component('storage.paths')
    journal_cls = component('storage.journal').MediaJournal
    root_dir = artifact_dir / name
    root_dir.mkdir(parents=True, exist_ok=True)
    repo = artifact_dir / 'separate-repo'
    inspected = paths.inspect_root(root_dir, repository=repo)
    journal_dir = artifact_dir / (name + '-journal')
    journal = journal_cls(journal_dir, store.owner_id, inspected)
    journal.initialize_new(confirmed_new=True)
    root_id = str(uuid4())
    store.conn.execute(
        'INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id,journal_generation) VALUES(?,?,?,?,?,?)',
        (root_id, store.owner_id, str(inspected.path), inspected.identity, journal.journal_id, 0),
    )
    return root_id, inspected, journal, repo


def seed_visible_asset(store, root_id, inspected, *, creator_label='Fixture Creator', storage_label='Fixture Group',
                       discovered_at=NOW, protected=False, create_file=True):
    paths = component('storage.paths')
    manager, source, creator, group = source_fixture(store, group=True)
    storage_label = group['storage_label']
    creator_label = creator['storage_label']
    clip_id = str(uuid4())
    rel = paths.media_relative_path(storage_label, (creator_label,), discovered_at, clip_id)
    payload = b'synthetic-mp4-fixture-' + clip_id.encode()
    sha = hashlib.sha256(payload).hexdigest()
    asset_id = str(uuid4())
    job_id = str(uuid4())
    if create_file:
        target = inspected.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    store.conn.execute(
        'INSERT INTO media_jobs(id,owner_id,source_id,mechanism,usage_scope,operation_key,payload_digest,created_at) VALUES(?,?,?,?,?,?,?,?)',
        (job_id, store.owner_id, source['id'], 'local-import', 'edit-repost', job_id, sha, discovered_at.isoformat()),
    )
    store.conn.execute(
        'INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path,state,protected) VALUES(?,?,?,?,?,?,?,?)',
        (asset_id, store.owner_id, root_id, sha, len(payload), rel.as_posix(), 'present', int(protected)),
    )
    local_date = rel.parts[1]
    local_time = rel.name.split('_')[-2]
    store.conn.execute(
        'INSERT INTO media_clips(id,owner_id,job_id,input_asset_id,selection_key,start_ms,end_ms,creator_label,storage_label,discovered_at,discovery_date,discovery_time) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        (clip_id, store.owner_id, job_id, asset_id, '0:1000', 0, 1000, creator_label, storage_label, discovered_at.isoformat(), local_date, local_time),
    )
    store.conn.execute(
        "INSERT INTO media_clip_files(owner_id,clip_id,asset_id,role) VALUES(?,?,?,'source')",
        (store.owner_id, clip_id, asset_id),
    )
    return {
        'manager': manager, 'source': source, 'creator': creator, 'group': group,
        'asset_id': asset_id, 'clip_id': clip_id, 'job_id': job_id,
        'rel': rel, 'sha256': sha, 'size': len(payload), 'date_key': f"{group['id']}/{local_date}",
    }


def test_restored_older_db_pulls_journal_tombstones_and_never_resurrects(store, artifact_dir):
    reconcile_mod = component('storage.reconcile')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    seeded = seed_visible_asset(store, root_id, inspected, protected=False)
    backup_path = artifact_dir / 'pre-delete-backup.sqlite3'
    store.backup(backup_path)

    # Simulate external deletion recorded in the surviving journal after backup.
    gen = journal.record_protection(seeded['asset_id'], True, 0)
    gen = journal.record_tombstone('asset', seeded['asset_id'], gen)
    gen = journal.record_tombstone('date', seeded['date_key'], gen)
    (inspected.path / seeded['rel']).unlink()  # Unique generated test root only.

    restored = open_store(backup_path, store.owner_id)
    try:
        reconciler = reconcile_mod.MediaReconciler(restored, root_id, journal, repository_root=repo)
        assert reconciler.check_ready().ready is False
        with pytest.raises(ValueError):
            reconciler.prepare_daily_folders(NOW)

        report = reconciler.reconcile_database()
        assert report.ready is True
        assert report.generation == gen
        assert seeded['asset_id'] in report.tombstoned_assets
        assert seeded['date_key'] in report.tombstoned_dates
        row = restored.conn.execute('SELECT state,protected FROM media_assets WHERE id=?', (seeded['asset_id'],)).fetchone()
        assert (row['state'], row['protected']) == ('missing', 1)
        assert restored.conn.execute('SELECT journal_generation FROM media_roots WHERE id=?', (root_id,)).fetchone()[0] == gen
        tombstones = {(r['kind'], r['target_key']) for r in restored.conn.execute('SELECT kind,target_key FROM media_tombstones WHERE root_id=?', (root_id,))}
        assert ('asset', seeded['asset_id']) in tombstones
        assert ('date', seeded['date_key']) in tombstones
        assert not (inspected.path / seeded['rel']).exists()
    finally:
        restored.close()


def test_stale_rolled_back_journal_fails_closed_without_lowering_db_generation(store, artifact_dir):
    reconcile_mod = component('storage.reconcile')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    store.conn.execute('UPDATE media_roots SET journal_generation=5 WHERE id=?', (root_id,))
    reconciler = reconcile_mod.MediaReconciler(store, root_id, journal, repository_root=repo)
    report = reconciler.reconcile_database()
    assert report.ready is False
    assert report.reason == 'journal_older_than_database'
    assert store.conn.execute('SELECT journal_generation FROM media_roots WHERE id=?', (root_id,)).fetchone()[0] == 5


def test_pending_promotion_crash_windows_reconcile_safely(store, artifact_dir):
    reconcile_mod = component('storage.reconcile')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    seeded = seed_visible_asset(store, root_id, inspected, create_file=False)
    # Remove the seeded asset from DB to test Window A (crash before physical move).
    store.conn.execute('DELETE FROM media_clip_files WHERE asset_id=?', (seeded['asset_id'],))
    store.conn.execute('DELETE FROM media_clips WHERE id=?', (seeded['clip_id'],))
    store.conn.execute('DELETE FROM media_assets WHERE id=?', (seeded['asset_id'],))

    promo_a = str(uuid4())
    gen = journal.prepare_promotion(
        promo_a, 0, inspected.identity,
        asset_key=seeded['asset_id'], date_key=seeded['date_key'],
        relative_path=seeded['rel'].as_posix(), sha256=seeded['sha256'], byte_size=seeded['size'],
    )
    assert journal.reconcile(gen, inspected.identity).ready is False

    reconciler = reconcile_mod.MediaReconciler(store, root_id, journal, repository_root=repo)
    report_a = reconciler.reconcile_database()
    assert report_a.ready is True
    assert promo_a in report_a.aborted_promotions
    assert journal.pending_promotions() == []

    # Window B: crash AFTER atomic move to disk, BEFORE appDB commit -> fail closed, keep file!
    promo_b = str(uuid4())
    target = inspected.path / seeded['rel']
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = b'synthetic-window-b-' + promo_b.encode()
    sha_b = hashlib.sha256(payload).hexdigest()
    target.write_bytes(payload)
    gen_b = journal.prepare_promotion(
        promo_b, report_a.generation, inspected.identity,
        asset_key=seeded['asset_id'], date_key=seeded['date_key'],
        relative_path=seeded['rel'].as_posix(), sha256=sha_b, byte_size=len(payload),
    )
    report_b = reconciler.reconcile_database()
    assert report_b.ready is False
    assert report_b.reason == 'pending_promotion_file_present'
    assert promo_b in report_b.unresolved_promotions
    assert target.is_file() and target.read_bytes() == payload

    # Window C: appDB HAS matching asset AND disk file matches SHA-256 -> completes cleanly!
    store.conn.execute(
        'INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path,state,protected) VALUES(?,?,?,?,?,?,?,?)',
        (seeded['asset_id'], store.owner_id, root_id, sha_b, len(payload), seeded['rel'].as_posix(), 'present', 0),
    )
    store.conn.execute('UPDATE media_roots SET journal_generation=? WHERE id=?', (gen_b, root_id))
    report_c = reconciler.reconcile_database()
    assert report_c.ready is True
    assert promo_b in report_c.completed_promotions
    assert journal.pending_promotions() == []
    assert reconciler.check_ready().ready is True


def test_explorer_deletion_scan_warns_protected_and_suppresses_same_day_folder_prep(store, artifact_dir):
    reconcile_mod = component('storage.reconcile')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    seeded = seed_visible_asset(store, root_id, inspected, protected=True)
    # Record protection in journal to mirror persisted protected state.
    gen = journal.record_protection(seeded['asset_id'], True, 0)
    store.conn.execute('UPDATE media_roots SET journal_generation=? WHERE id=?', (gen, root_id))

    # Simulate Explorer removing the completed date folder (inside unique approved artifact_dir).
    date_dir = inspected.path / seeded['group']['storage_label'] / '2026-12-04'
    (inspected.path / seeded['rel']).unlink()
    (date_dir / 'Verify').rmdir()
    date_dir.rmdir()

    reconciler = reconcile_mod.MediaReconciler(store, root_id, journal, repository_root=repo)
    scan = reconciler.scan_filesystem()
    assert seeded['asset_id'] in scan.newly_missing_assets
    assert seeded['asset_id'] in scan.missing_protected_assets
    assert seeded['date_key'] in scan.newly_tombstoned_dates
    assert journal.is_deleted('asset', seeded['asset_id']) is True
    assert journal.is_protected(seeded['asset_id']) is True
    assert journal.is_deleted('date', seeded['date_key']) is True

    # Same-day automatic folder preparation MUST NOT recreate deleted Fixture Group/2026-12-04!
    created_same_day = reconciler.prepare_daily_folders(NOW)
    assert not date_dir.exists()
    assert all(seeded['group']['storage_label'] not in str(p) for p in created_same_day)

    # Next Philippine day (NOW + 1 second = 2026-12-05 00:00:00 PHT) prepares normally!
    created_next_day = reconciler.prepare_daily_folders(NOW + timedelta(seconds=1))
    next_date_dir = inspected.path / seeded['group']['storage_label'] / '2026-12-05'
    assert (next_date_dir / 'Approved').is_dir()
    assert (next_date_dir / 'Verify').is_dir()
    assert {p.name for p in next_date_dir.iterdir()} == {'Approved', 'Verify'}
    assert len(created_next_day) >= 2


def test_explicit_restoration_requires_live_rights_subject_binding_and_persists_journal_audit(store, artifact_dir):
    reconcile_mod = component('storage.reconcile')
    models_mod = component('acquisition.models')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    seeded = seed_visible_asset(store, root_id, inspected, protected=True)
    gen = journal.record_protection(seeded['asset_id'], True, 0)
    gen = journal.record_tombstone('asset', seeded['asset_id'], gen)
    store.conn.execute('UPDATE media_roots SET journal_generation=? WHERE id=?', (gen, root_id))
    store.conn.execute(
        "INSERT INTO media_tombstones(owner_id,root_id,kind,target_key,generation) VALUES(?,?,'asset',?,?)",
        (store.owner_id, root_id, seeded['asset_id'], gen),
    )

    # Grant real rights on the seeded source AND create an unrelated source with rights.
    source, acq_id = grant(seeded['manager'], seeded['source'], kind='acquisition')
    source, use_id = grant(seeded['manager'], source, kind='usage')
    req_valid = models_mod.AcquisitionRequest(
        source_id=source['id'], expected_revision=source['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )
    req_unverified = models_mod.AcquisitionRequest(
        source_id=source['id'], expected_revision=source['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
    )
    other_mgr, other_src, _, _ = source_fixture(store)
    other_src, o_acq = grant(other_mgr, other_src, kind='acquisition')
    other_src, o_use = grant(other_mgr, other_src, kind='usage')
    req_unrelated = models_mod.AcquisitionRequest(
        source_id=other_src['id'], expected_revision=other_src['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=o_acq, usage_evidence_id=o_use,
    )

    reconciler = reconcile_mod.MediaReconciler(store, root_id, journal, repository_root=repo)
    epoch_before = store.conn.execute('SELECT COALESCE(max(epoch),0) FROM sync_config_state WHERE owner_id=?', (store.owner_id,)).fetchone()[0]

    # Must reject unapproved, blank reference, unverified rights, unrelated source, and non-tombstoned target!
    with pytest.raises(ValueError):
        reconciler.restore_tombstone('asset', seeded['asset_id'], request=req_valid, now=NOW, approved=False, approval_reference='user-ok')
    with pytest.raises(ValueError):
        reconciler.restore_tombstone('asset', seeded['asset_id'], request=req_valid, now=NOW, approved=True, approval_reference='')
    with pytest.raises(ValueError):
        reconciler.restore_tombstone('asset', seeded['asset_id'], request=req_unverified, now=NOW, approved=True, approval_reference='user-ok')
    with pytest.raises(ValueError):
        reconciler.restore_tombstone('asset', seeded['asset_id'], request=req_unrelated, now=NOW, approved=True, approval_reference='user-ok')
    with pytest.raises(ValueError):
        reconciler.restore_tombstone('asset', str(uuid4()), request=req_valid, now=NOW, approved=True, approval_reference='user-ok')

    new_gen = reconciler.restore_tombstone('asset', seeded['asset_id'], request=req_valid, now=NOW, approved=True, approval_reference='explicit-restore-1')
    assert new_gen == gen + 1
    assert journal.is_deleted('asset', seeded['asset_id']) is False
    assert journal.is_protected(seeded['asset_id']) is True
    assert store.conn.execute("SELECT count(*) FROM media_tombstones WHERE target_key=?", (seeded['asset_id'],)).fetchone()[0] == 0
    assert store.conn.execute("SELECT count(*) FROM audit_logs WHERE action='media_restore'").fetchone()[0] == 1
    # M4: local-only restoration must NOT bump cloud sync_config_state epoch.
    epoch_after = store.conn.execute('SELECT COALESCE(max(epoch),0) FROM sync_config_state WHERE owner_id=?', (store.owner_id,)).fetchone()[0]
    assert epoch_after == epoch_before
    # C1: restoration record persisted in journal and covered by state_digest!
    snap = journal.snapshot()
    assert any(r['approval_reference'] == 'explicit-restore-1' and r['key'] == seeded['asset_id'] for r in snap['restorations'])
    with sqlite3.connect(journal.path) as jdb:
        jdb.execute("UPDATE restorations SET approval_reference='tampered'")
    assert journal.reconcile(new_gen, inspected.identity).ready is False


def test_scan_filesystem_preserves_locked_files_fails_on_junction_and_tombstones_emptied_date_folder(store, artifact_dir):
    import os
    import subprocess
    reconcile_mod = component('storage.reconcile')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    seeded = seed_visible_asset(store, root_id, inspected, protected=False)
    reconciler = reconcile_mod.MediaReconciler(store, root_id, journal, repository_root=repo)

    # C2: A live file opened exclusively (no write/read share on Windows) must NOT be tombstoned!
    target = inspected.path / seeded['rel']
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL('kernel32', use_last_error=True)
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.CreateFileW.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        # Exclusive lock (share=0) simulating editor/AV hold.
        h = k.CreateFileW(str(target), 0xC0000000, 0, None, 3, 0x80, None)
        assert h not in (None, wintypes.HANDLE(-1).value)
        try:
            scan_locked = reconciler.scan_filesystem()
            assert scan_locked.newly_missing_assets == ()
            assert journal.is_deleted('asset', seeded['asset_id']) is False
            assert store.conn.execute('SELECT state FROM media_assets WHERE id=?', (seeded['asset_id'],)).fetchone()[0] == 'present'
        finally:
            k.CloseHandle(h)

    # I3: Delete file first -> scan marks asset missing. THEN delete now-empty date folder -> second scan MUST record date tombstone!
    target.unlink()
    scan1 = reconciler.scan_filesystem()
    assert seeded['asset_id'] in scan1.newly_missing_assets
    assert scan1.newly_tombstoned_dates == ()
    date_dir = inspected.path / seeded['group']['storage_label'] / '2026-12-04'
    (date_dir / 'Verify').rmdir()
    date_dir.rmdir()
    scan2 = reconciler.scan_filesystem()
    assert seeded['date_key'] in scan2.newly_tombstoned_dates
    assert journal.is_deleted('date', seeded['date_key']) is True

    # C2: Planted NTFS junction at a tracked visible asset path MUST raise (fail closed), NOT silently tombstone!
    seeded2 = seed_visible_asset(store, root_id, inspected, discovered_at=NOW + timedelta(days=2), protected=False)
    target2 = inspected.path / seeded2['rel']
    target2.unlink()
    outside = artifact_dir / 'outside-junction-target'
    outside.mkdir()
    if os.name == 'nt':
        res = subprocess.run(['cmd', '/c', 'mklink', '/J', str(target2), str(outside)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
    else:
        target2.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        reconciler.scan_filesystem()
    assert journal.is_deleted('asset', seeded2['asset_id']) is False


def test_crash_window_c_requires_present_visible_matching_size(store, artifact_dir):
    reconcile_mod = component('storage.reconcile')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    seeded = seed_visible_asset(store, root_id, inspected, create_file=True)
    # Mark asset as 'missing' in DB -> Crash Window C MUST NOT treat it as completed!
    store.conn.execute("UPDATE media_assets SET state='missing' WHERE id=?", (seeded['asset_id'],))
    promo = str(uuid4())
    gen = journal.prepare_promotion(
        promo, 0, inspected.identity,
        asset_key=seeded['asset_id'], date_key=seeded['date_key'],
        relative_path=seeded['rel'].as_posix(), sha256=seeded['sha256'], byte_size=seeded['size'],
    )
    store.conn.execute('UPDATE media_roots SET journal_generation=? WHERE id=?', (gen, root_id))
    reconciler = reconcile_mod.MediaReconciler(store, root_id, journal, repository_root=repo)
    report = reconciler.reconcile_database()
    assert report.ready is False
    assert promo in report.unresolved_promotions


def test_shared_multi_group_source_can_restore_asset_and_date_tombstones(store, artifact_dir):
    reconcile_mod = component('storage.reconcile')
    models_mod = component('acquisition.models')
    root_id, inspected, journal, repo = setup_root(store, artifact_dir)
    seeded = seed_visible_asset(store, root_id, inspected, protected=False)
    # Associate a second group with the same source so default resolve(source_id) is ambiguous.
    second_group = seeded['manager'].create_group({'display_name': 'Second Shared Group'})
    src = seeded['manager'].set_association(seeded['source']['id'], 'group', second_group['id'], True, seeded['source']['revision'])
    src, acq_id = grant(seeded['manager'], src, kind='acquisition')
    src, use_id = grant(seeded['manager'], src, kind='usage')

    gen = journal.record_tombstone('asset', seeded['asset_id'], 0)
    gen = journal.record_tombstone('date', seeded['date_key'], gen)
    store.conn.execute('UPDATE media_roots SET journal_generation=? WHERE id=?', (gen, root_id))
    store.conn.execute("INSERT INTO media_tombstones(owner_id,root_id,kind,target_key,generation) VALUES(?,?,'asset',?,?)", (store.owner_id, root_id, seeded['asset_id'], 1))
    store.conn.execute("INSERT INTO media_tombstones(owner_id,root_id,kind,target_key,generation) VALUES(?,?,'date',?,?)", (store.owner_id, root_id, seeded['date_key'], 2))

    req = models_mod.AcquisitionRequest(
        source_id=src['id'], expected_revision=src['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )
    reconciler = reconcile_mod.MediaReconciler(store, root_id, journal, repository_root=repo)
    gen = reconciler.restore_tombstone('asset', seeded['asset_id'], request=req, now=NOW, approved=True, approval_reference='shared-asset-restore')
    gen = reconciler.restore_tombstone('date', seeded['date_key'], request=req, now=NOW, approved=True, approval_reference='shared-date-restore')
    assert journal.is_deleted('asset', seeded['asset_id']) is False
    assert journal.is_deleted('date', seeded['date_key']) is False
