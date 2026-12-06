"""Crash-window recovery, date-deletion race and cancellation tests for Task 2."""
import threading
from uuid import uuid4

import pytest

from media_fixtures import NOW, component
from test_media_import import make_synthetic_video, setup_pipeline


def test_promotion_crash_windows_a_b_c_recover_safely_with_no_visible_partials(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    reconciler = component('storage.reconcile').MediaReconciler(store, env['root_id'], env['journal'], repository_root=env['repo'])
    sample_a = make_synthetic_video(env['import_root'] / 'crash_a.mp4', duration_s=1.5, color='cyan')
    tok_a = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'crash_a.mp4', now=NOW)

    # Window A: crash right after journal.prepare_promotion, BEFORE physical move -> zero visible files!
    with pytest.raises(RuntimeError, match='injected crash: after_prepare'):
        env['svc'].import_local(env['req'], tok_a.token, 'op-crash-a', now=NOW, discovered_at=NOW, inject_crash='after_prepare')
    assert list(env['visible_root'].rglob('*.mp4')) == []
    assert reconciler.check_ready().ready is False
    rep_a = reconciler.reconcile_database()
    assert rep_a.ready is True and len(rep_a.aborted_promotions) == 1
    assert reconciler.check_ready().ready is True

    # Retry with fresh op key now succeeds cleanly!
    tok_a2 = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'crash_a.mp4', now=NOW)
    ok = env['svc'].import_local(env['req'], tok_a2.token, 'op-crash-a-retry', now=NOW, discovered_at=NOW)
    assert ok.state == 'succeeded'
    assert len(list(env['visible_root'].rglob('*.mp4'))) == 1

    # Window C: crash AFTER appDB commit, BEFORE journal.complete_promotion -> reconciler completes cleanly!
    sample_c = make_synthetic_video(env['import_root'] / 'crash_c.mp4', duration_s=1.5, color='magenta')
    tok_c = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'crash_c.mp4', now=NOW)
    with pytest.raises(RuntimeError, match='injected crash: after_db_commit'):
        env['svc'].import_local(env['req'], tok_c.token, 'op-crash-c', now=NOW, discovered_at=NOW, inject_crash='after_db_commit')
    assert reconciler.check_ready().ready is False
    rep_c = reconciler.reconcile_database()
    assert rep_c.ready is True and len(rep_c.completed_promotions) == 1
    assert reconciler.check_ready().ready is True
    assert len(list(env['visible_root'].rglob('*.mp4'))) == 2

    # Window B: crash AFTER physical move, BEFORE appDB commit -> fails closed, keeps promoted file intact!
    sample_b = make_synthetic_video(env['import_root'] / 'crash_b.mp4', duration_s=1.5, color='orange')
    tok_b = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'crash_b.mp4', now=NOW)
    with pytest.raises(RuntimeError, match='injected crash: after_promote'):
        env['svc'].import_local(env['req'], tok_b.token, 'op-crash-b', now=NOW, discovered_at=NOW, inject_crash='after_promote')
    rep_b = reconciler.reconcile_database()
    assert rep_b.ready is False
    assert rep_b.reason == 'pending_promotion_file_present'
    assert len(rep_b.unresolved_promotions) == 1
    assert len(list(env['visible_root'].rglob('*.mp4'))) == 3


def test_date_deletion_before_promotion_and_cancellation_leave_zero_visible_files(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    sample = make_synthetic_video(env['import_root'] / 'cancel_or_del.mp4', duration_s=2.0, color='white')
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'cancel_or_del.mp4', now=NOW)

    # 1. Pre-cancelled event aborts cleanly, releases reservation, marks job cancelled, zero visible MP4s.
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(ValueError, match='cancel'):
        env['svc'].import_local(env['req'], tok.token, 'op-cancelled', now=NOW, discovered_at=NOW, cancellation=cancel)
    assert list(env['visible_root'].rglob('*.mp4')) == []
    assert store.conn.execute("SELECT state FROM media_jobs WHERE operation_key='op-cancelled'").fetchone()[0] == 'cancelled'
    assert store.conn.execute("SELECT count(*) FROM media_reservations WHERE state='reserved'").fetchone()[0] == 0

    # 2. Tombstone the date folder right before promotion (via hook simulating concurrent Explorer delete) -> blocks!
    date_key = f"{env['group']['id']}/2026-12-04"

    def delete_date_mid_job():
        gen = env['journal'].record_tombstone('date', date_key, 0)
        store.conn.execute('UPDATE media_roots SET journal_generation=? WHERE id=?', (gen, env['root_id']))

    tok2 = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'cancel_or_del.mp4', now=NOW)
    with pytest.raises(ValueError, match='deleted'):
        env['svc'].import_local(
            env['req'], tok2.token, 'op-date-race',
            now=NOW, discovered_at=NOW, before_promote_hook=delete_date_mid_job,
        )
    assert list(env['visible_root'].rglob('*.mp4')) == []
    assert store.conn.execute("SELECT count(*) FROM media_reservations WHERE state='reserved'").fetchone()[0] == 0


def test_mid_render_cancellation_terminates_owned_ffmpeg_tree_cleanly(store, artifact_dir):
    import time
    env = setup_pipeline(store, artifact_dir)
    # 12-second clip gives enough encode duration to trigger cancellation mid-FFmpeg-process.
    long_clip = make_synthetic_video(env['import_root'] / 'long_cancel.mkv', duration_s=12.0, color='teal')
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'long_cancel.mkv', now=NOW)
    cancel = threading.Event()

    def trigger_cancel():
        time.sleep(0.15)
        cancel.set()

    # Import into private backing first, then cancel active FFmpeg segment render!
    job = env['svc'].import_local(
        env['req'], tok.token, 'op-seed-backing',
        now=NOW, discovered_at=NOW, selections=((0, 1000),),
    )
    t = threading.Thread(target=trigger_cancel, daemon=True)
    t.start()
    try:
        with pytest.raises(ValueError, match='cancel'):
            env['svc'].renderer.cut(
                job.input_asset_id, 0, 11500, 'deterministic-cut-v1',
                request=env['req'], now=NOW, operation_id='op-mid-cancel',
                discovered_at=NOW, cancellation=cancel,
            )
    finally:
        t.join(timeout=2.0)
    assert store.conn.execute("SELECT state FROM media_jobs WHERE operation_key='op-mid-cancel'").fetchone()[0] == 'cancelled'
    assert store.conn.execute("SELECT count(*) FROM media_reservations WHERE state='reserved'").fetchone()[0] == 0
    # Only the initial 1-second draft exists; zero partial MP4 from the cancelled cut entered Verify/!
    assert len(list(env['visible_root'].rglob('*.mp4'))) == 1


def test_failed_cut_does_not_mark_parent_succeeded_and_force_rerender_does_not_wedge_root(store, artifact_dir):
    from datetime import timedelta
    env = setup_pipeline(store, artifact_dir)
    reconciler = component('storage.reconcile').MediaReconciler(store, env['root_id'], env['journal'], repository_root=env['repo'])
    mkv = make_synthetic_video(env['import_root'] / 'partial_cut.mkv', duration_s=3.0, color='brown')
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'partial_cut.mkv', now=NOW)

    # C4: Second selection is out-of-bounds (fails) -> parent job MUST NOT be marked 'succeeded'!
    with pytest.raises(ValueError):
        env['svc'].import_local(env['req'], tok.token, 'op-fail-second-cut', now=NOW, discovered_at=NOW, selections=((0, 1000), (0, 99999)))
    parent_state = store.conn.execute("SELECT state FROM media_jobs WHERE operation_key='op-fail-second-cut'").fetchone()[0]
    assert parent_state == 'failed'
    assert reconciler.check_ready().ready is True

    # C3: Attempting force_rerender=True on an already existing source clip MUST fail without wedging the media root!
    input_asset_id = store.conn.execute("SELECT id FROM media_assets WHERE storage_scope='private_backing'").fetchone()[0]
    with pytest.raises(FileExistsError):
        env['svc'].renderer.cut(
            input_asset_id, 0, 1000, 'deterministic-cut-v1',
            request=env['req'], now=NOW, operation_id='op-force-rerender',
            discovered_at=NOW, final=False, force_rerender=True,
        )
    # Root and journal MUST still be completely ready (no wedged pending promotion)!
    assert env['journal'].pending_promotions() == []
    assert reconciler.check_ready().ready is True

    # I3: Expired-lease reclamation releases reservations leaked by a hard crash!
    clip = make_synthetic_video(env['import_root'] / 'crash_leak.mp4', duration_s=1.5, color='silver')
    tok2 = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'crash_leak.mp4', now=NOW)
    with pytest.raises(RuntimeError, match='injected crash: after_prepare'):
        env['svc'].import_local(env['req'], tok2.token, 'op-crash-leak', now=NOW, discovered_at=NOW, inject_crash='after_prepare')
    reconciler.reconcile_database()
    reclaimed = env['svc'].media_store.reclaim_expired_leases(NOW + timedelta(minutes=20))
    assert reclaimed >= 1
    assert store.conn.execute("SELECT count(*) FROM media_reservations WHERE state='reserved'").fetchone()[0] == 0


def test_crash_window_d_and_mid_job_rights_revocation_preserve_safety(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    reconciler = component('storage.reconcile').MediaReconciler(store, env['root_id'], env['journal'], repository_root=env['repo'])
    sample = make_synthetic_video(env['import_root'] / 'revoke_mid.mp4', duration_s=1.5, color='gold')
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'revoke_mid.mp4', now=NOW)

    # M4: Rights revoked mid-job (before final promotion) -> blocks promotion cleanly, zero visible MP4!
    def revoke_mid_job():
        env['profiles'].add_evidence(
            env['profile']['id'],
            {'kind': 'usage', 'status': 'DENIED', 'checked_at': NOW.isoformat()},
            env['profile']['revision'],
        )

    with pytest.raises(ValueError, match='Rights'):
        env['svc'].import_local(env['req'], tok.token, 'op-mid-revoke', now=NOW, discovered_at=NOW, before_promote_hook=revoke_mid_job)
    assert list(env['visible_root'].rglob('*.mp4')) == []
    assert reconciler.check_ready().ready is True

    # Grant fresh verified usage evidence and test Crash Window D (crash AFTER journal.complete_promotion, BEFORE DB sync).
    prof_restored, new_use = env['profiles'].add_evidence(
        env['profile']['id'],
        {'kind': 'usage', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'edit-repost',
         'evidence_reference': 'restored-use-ok', 'checked_at': NOW.isoformat()},
        env['profile']['revision'] + 1,
    )
    req_d = env['req'].model_copy(update={'expected_revision': prof_restored['revision'], 'usage_evidence_id': new_use})
    sample_d = make_synthetic_video(env['import_root'] / 'crash_d.mp4', duration_s=1.5, color='lime')
    tok_d = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'crash_d.mp4', now=NOW)
    with pytest.raises(RuntimeError, match='injected crash: after_complete'):
        env['svc'].import_local(req_d, tok_d.token, 'op-crash-d', now=NOW, discovered_at=NOW, inject_crash='after_complete')
    assert reconciler.check_ready().ready is False
    rep_d = reconciler.reconcile_database()
    assert rep_d.ready is True
    assert reconciler.check_ready().ready is True


def test_retry_failed_private_backing_same_op_and_later_now_replay_and_restored_cut_crash_a(store, artifact_dir):
    from datetime import timedelta
    env = setup_pipeline(store, artifact_dir)
    reconciler = component('storage.reconcile').MediaReconciler(store, env['root_id'], env['journal'], repository_root=env['repo'])

    # Important #4: Replay with discovered_at=None at a LATER wall-clock `now` MUST match payload_digest!
    clip = make_synthetic_video(env['import_root'] / 'later_replay.mp4', duration_s=1.5, color='violet')
    tok_r = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'later_replay.mp4', now=NOW)
    j1 = env['svc'].import_local(env['req'], tok_r.token, 'op-no-anchor-replay', now=NOW)
    j2 = env['svc'].import_local(env['req'], tok_r.token, 'op-no-anchor-replay', now=NOW + timedelta(seconds=30))
    assert j2.job_id == j1.job_id and j2.reused_existing is True

    # Important #1: Failed private_backing parent job (cut cancelled) MUST succeed when retried with SAME operation_id!
    mkv = make_synthetic_video(env['import_root'] / 'retry_backing.mkv', duration_s=3.0, color='pink')
    tok_b = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'retry_backing.mkv', now=NOW)
    cancel_once = threading.Event()
    def cancel_before_cut_promote():
        cancel_once.set()
    with pytest.raises(ValueError, match='cancel'):
        env['svc'].import_local(
            env['req'], tok_b.token, 'op-retry-backing-same-key',
            now=NOW, discovered_at=NOW, selections=((0, 1000), (1200, 2200)),
            cancellation=cancel_once, before_promote_hook=cancel_before_cut_promote,
        )
    # Parent job failed/cancelled after backing was committed; retry with exact same operation_id MUST succeed!
    retried = env['svc'].import_local(
        env['req'], tok_b.token, 'op-retry-backing-same-key',
        now=NOW + timedelta(seconds=10), discovered_at=NOW, selections=((0, 1000), (1200, 2200)),
    )
    assert retried.state == 'succeeded'
    assert len(retried.drafts) == 2

    # Important #2 & #3: Delete cut draft, scan, explicitly restore tombstone -> Crash Window A MUST reconcile, then re-cut MUST succeed!
    cut_draft = retried.drafts[0]
    (env['visible_root'] / cut_draft.relative_path).unlink()
    reconciler.scan_filesystem()
    reconciler.restore_tombstone(
        'asset', cut_draft.asset_id,
        request=env['req'], now=NOW, approved=True, approval_reference='restore-cut-1',
    )
    with pytest.raises(RuntimeError, match='injected crash: after_prepare'):
        env['svc'].renderer.cut(
            retried.input_asset_id, 0, 1000, 'deterministic-cut-v1',
            request=env['req'], now=NOW, operation_id='op-restore-cut-crash-a',
            discovered_at=NOW, final=False, inject_crash='after_prepare',
        )
    rep_a = reconciler.reconcile_database()
    assert rep_a.ready is True and len(rep_a.aborted_promotions) == 1
    restored_cut = env['svc'].renderer.cut(
        retried.input_asset_id, 0, 1000, 'deterministic-cut-v1',
        request=env['req'], now=NOW, operation_id='op-restore-cut-ok',
        discovered_at=NOW, final=False,
    )
    assert restored_cut.asset_id == cut_draft.asset_id
    assert (env['visible_root'] / restored_cut.relative_path).is_file()

    # Also verify explicit restoration of a deleted _FINAL allows re-rendering _FINAL!
    fin1 = env['svc'].renderer.cut(
        retried.input_asset_id, 0, 1000, 'deterministic-cut-v1',
        request=env['req'], now=NOW, operation_id='op-fin-before-del',
        discovered_at=NOW, final=True,
    )
    (env['visible_root'] / fin1.relative_path).unlink()
    reconciler.scan_filesystem()
    reconciler.restore_tombstone(
        'asset', fin1.asset_id,
        request=env['req'], now=NOW, approved=True, approval_reference='restore-final-1',
    )
    fin2 = env['svc'].renderer.cut(
        retried.input_asset_id, 0, 1000, 'deterministic-cut-v1',
        request=env['req'], now=NOW, operation_id='op-fin-after-restore',
        discovered_at=NOW, final=True,
    )
    assert fin2.asset_id == fin1.asset_id
    assert (env['visible_root'] / fin2.relative_path).is_file()
