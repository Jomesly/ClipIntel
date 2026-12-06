"""Synthetic codec fixture tests for authorized local import, dedup and deterministic cuts.

All generated clips below are synthetic FFmpeg test patterns/tones inside unique
approved .local/test-artifacts roots; they are NOT real creator speech/highlight acceptance.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest

from clipintel.management.service import ManagementService
from clipintel.management.store import open_store
from media_fixtures import NOW, component, grant, source_fixture


def make_synthetic_video(path: Path, *, duration_s: float = 3.0, with_audio: bool = True, color: str = 'blue'):
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        pytest.skip('ffmpeg binary unavailable')
    cmd = [
        ffmpeg, '-hide_banner', '-nostdin', '-y',
        '-f', 'lavfi', '-i', f'color=c={color}:s=320x180:r=15:d={duration_s}',
    ]
    if with_audio:
        cmd += ['-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={duration_s}']
    cmd += ['-map', '0:v:0']
    if with_audio:
        cmd += ['-map', '1:a:0', '-c:a', 'aac', '-b:a', '96k', '-ar', '48000']
    cmd += ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '28', '-pix_fmt', 'yuv420p', str(path)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return path


def setup_pipeline(store, artifact_dir):
    paths = component('storage.paths')
    journal_cls = component('storage.journal').MediaJournal
    service_mod = component('acquisition.service')
    store_mod = component('acquisition.store')

    repo = artifact_dir / 'separate-repo'
    visible_root = artifact_dir / 'visible-library'
    import_root = artifact_dir / 'authorized-imports'
    staging_dir = artifact_dir / 'private-staging'
    backing_dir = artifact_dir / 'private-backing'
    journal_dir = artifact_dir / 'protected-journal'
    for d in (visible_root, import_root, staging_dir, backing_dir):
        d.mkdir(parents=True, exist_ok=True)

    inspected_vis = paths.inspect_root(visible_root, repository=repo)
    inspected_imp = paths.inspect_root(import_root, repository=repo)
    journal = journal_cls(journal_dir, store.owner_id, inspected_vis)
    journal.initialize_new(confirmed_new=True)
    root_id = str(uuid4())
    store.conn.execute(
        'INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id,journal_generation) VALUES(?,?,?,?,?,0)',
        (root_id, store.owner_id, str(inspected_vis.path), inspected_vis.identity, journal.journal_id),
    )

    manager = ManagementService(store)
    group = manager.create_group({'display_name': 'Fixture Group'})
    creator = manager.create_creator({'display_name': 'Fixture Creator', 'group_ids': [group['id']], 'primary_storage_group_id': group['id']})
    profiles = store_mod.LocalProfileStore(store, repository=repo, visible_root=visible_root)
    profile = profiles.create(
        label='Fixture Local Pack', import_root_path=import_root,
        entity_kind='group', entity_id=group['id'], creator_ids=[creator['id']], now=NOW,
    )
    profile, acq_id = profiles.add_evidence(
        profile['id'],
        {'kind': 'acquisition', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'local-copy',
         'evidence_reference': 'synthetic-acq-1', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    profile, use_id = profiles.add_evidence(
        profile['id'],
        {'kind': 'usage', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'edit-repost',
         'evidence_reference': 'synthetic-use-1', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    req = component('acquisition.models').AcquisitionRequest(
        local_profile_id=profile['id'], expected_revision=profile['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )
    tokens = service_mod.ImportTokenRegistry()
    svc = service_mod.AcquisitionService(
        store, root_id, journal,
        staging_dir=staging_dir, private_backing_dir=backing_dir,
        token_registry=tokens, repository_root=repo,
        media_budget_bytes=500_000_000, os_headroom_bytes=100_000, free_bytes=lambda p: 10_000_000_000,
        origin='fixture', allow_staging_cleanup=True,
    )
    return {
        'svc': svc, 'tokens': tokens, 'req': req, 'profile': profile, 'profiles': profiles,
        'group': group, 'creator': creator, 'root_id': root_id, 'journal': journal,
        'visible_root': visible_root, 'import_root': import_root, 'staging_dir': staging_dir,
        'backing_dir': backing_dir, 'inspected_vis': inspected_vis, 'inspected_imp': inspected_imp, 'repo': repo,
    }


def test_authorized_mp4_import_original_manila_date_dedup_perspectives_and_restart(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    sample = make_synthetic_video(env['import_root'] / 'clip_a.mp4', duration_s=2.0, color='blue')
    orig_sha = hashlib.sha256(sample.read_bytes()).hexdigest()

    # Delayed sync: discovered_at is 2026-12-04 23:59:59 PHT (NOW), while import happens on 2026-12-05 PHT!
    delayed_now = NOW + timedelta(hours=10)
    tok1 = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'clip_a.mp4', now=delayed_now)
    job1 = env['svc'].import_local(
        env['req'], tok1.token, 'op-import-1',
        now=delayed_now, discovered_at=NOW, campaign_keys=('camp-alpha',),
    )
    assert job1.state == 'succeeded'
    assert job1.origin == 'fixture'
    assert job1.reused_existing is False
    assert len(job1.drafts) == 1
    draft1 = job1.drafts[0]
    assert draft1.relative_path.startswith('Fixture Group/2026-12-04/Verify/Fixture Creator_235959_')
    assert draft1.relative_path.endswith('.mp4')
    assert draft1.probe.full_decode_ok is True and draft1.probe.has_audio is True
    # Original input file MUST remain completely untouched.
    assert hashlib.sha256(sample.read_bytes()).hexdigest() == orig_sha
    # Visible directory contains ONLY the promoted MP4 (no temp/partials/extra folders).
    verify_dir = env['visible_root'] / 'Fixture Group' / '2026-12-04' / 'Verify'
    assert [p.name for p in verify_dir.iterdir()] == [Path(draft1.relative_path).name]

    # Idempotent replay with same operation_id returns identical result without duplicating.
    replay = env['svc'].import_local(
        env['req'], tok1.token, 'op-import-1',
        now=delayed_now, discovered_at=NOW, campaign_keys=('camp-alpha',),
    )
    assert replay.job_id == job1.job_id
    assert store.conn.execute('SELECT count(*) FROM media_assets').fetchone()[0] == 1

    # Exact-byte duplicate import for a SECOND campaign stores physical asset ONCE!
    copy_same = env['import_root'] / 'clip_a_copy.mp4'
    shutil.copy2(sample, copy_same)
    tok_dup = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'clip_a_copy.mp4', now=delayed_now)
    job_dup = env['svc'].import_local(
        env['req'], tok_dup.token, 'op-import-dup',
        now=delayed_now, discovered_at=NOW, campaign_keys=('camp-beta',),
    )
    assert job_dup.reused_existing is True
    assert job_dup.input_asset_id == job1.input_asset_id
    assert store.conn.execute('SELECT count(*) FROM media_assets').fetchone()[0] == 1
    camps = {r[0] for r in store.conn.execute('SELECT campaign_key FROM media_candidate_assets WHERE asset_id=?', (job1.input_asset_id,))}
    assert {'camp-alpha', 'camp-beta'} <= camps

    # Distinct alternate perspective (different video bytes) is retained separately!
    sample_b = make_synthetic_video(env['import_root'] / 'clip_b_alt_angle.mp4', duration_s=2.0, color='red')
    tok_b = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'clip_b_alt_angle.mp4', now=delayed_now)
    job_b = env['svc'].import_local(
        env['req'], tok_b.token, 'op-import-alt',
        now=delayed_now, discovered_at=NOW, campaign_keys=('camp-alpha',),
    )
    assert job_b.reused_existing is False
    assert job_b.input_asset_id != job1.input_asset_id
    assert store.conn.execute('SELECT count(*) FROM media_assets').fetchone()[0] == 2

    # Real SQLite reopen/restart retains all inventory, fixture provenance and journal readiness!
    reopened = open_store(store.path, store.owner_id)
    try:
        assert reopened.conn.execute("SELECT count(*) FROM media_assets WHERE origin='fixture'").fetchone()[0] == 2
        reconciler = component('storage.reconcile').MediaReconciler(reopened, env['root_id'], env['journal'], repository_root=env['repo'])
        assert reconciler.check_ready().ready is True
    finally:
        reopened.close()


def test_two_selections_stable_source_final_pairs_non_mp4_private_backing_and_no_overwrite(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    # Non-MP4 Matroska container MUST stay in private backing storage, never visible library!
    mkv = make_synthetic_video(env['import_root'] / 'long_source.mkv', duration_s=4.0, color='green')
    orig_sha = hashlib.sha256(mkv.read_bytes()).hexdigest()
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'long_source.mkv', now=NOW)

    job = env['svc'].import_local(
        env['req'], tok.token, 'op-two-cuts',
        now=NOW, discovered_at=NOW,
        selections=((0, 1500), (2000, 3500)),
    )
    assert job.state == 'succeeded'
    assert job.storage_scope == 'private_backing'
    assert len(job.drafts) == 2
    d1, d2 = job.drafts
    assert d1.clip_id != d2.clip_id
    assert d1.relative_path != d2.relative_path
    assert d1.relative_path.endswith('.mp4') and d2.relative_path.endswith('.mp4')
    assert d1.probe.full_decode_ok and d2.probe.full_decode_ok
    # Non-MP4 original MUST NOT appear anywhere inside the visible library!
    visible_files = [p for p in env['visible_root'].rglob('*') if p.is_file()]
    assert all(p.suffix == '.mp4' for p in visible_files)
    assert len(visible_files) == 2
    assert hashlib.sha256(mkv.read_bytes()).hexdigest() == orig_sha

    # Render matching _FINAL for selection 1 -> exact same ShortID + _FINAL.mp4 beside source!
    final1 = env['svc'].renderer.cut(
        job.input_asset_id, 0, 1500, 'deterministic-cut-v1',
        request=env['req'], now=NOW, operation_id='op-final-1',
        discovered_at=NOW, final=True,
    )
    assert final1.clip_id == d1.clip_id
    assert final1.role == 'final'
    assert final1.relative_path == d1.relative_path.removesuffix('.mp4') + '_FINAL.mp4'
    assert final1.probe.full_decode_ok is True

    # Retrying source cut for selection 1 reuses existing clip_id & asset without overwriting!
    retry_d1 = env['svc'].renderer.cut(
        job.input_asset_id, 0, 1500, 'deterministic-cut-v1',
        request=env['req'], now=NOW, operation_id='op-retry-cut-1',
        discovered_at=NOW, final=False,
    )
    assert retry_d1.clip_id == d1.clip_id
    assert retry_d1.reused_existing is True
    assert retry_d1.relative_path == d1.relative_path

    # Attempting to overwrite an existing _FINAL with a DIFFERENT preset/bytes MUST fail closed!
    with pytest.raises((FileExistsError, ValueError)):
        env['svc'].renderer.cut(
            job.input_asset_id, 0, 1500, 'deterministic-cut-v1',
            request=env['req'], now=NOW, operation_id='op-final-overwrite',
            discovered_at=NOW, final=True, force_rerender=True,
        )


def test_unauthorized_malformed_huge_no_audio_and_url_injection_controls(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    probe_mod = component('media.probe')
    seg_mod = component('media.segments')

    # 1. URL / lavfi / pipe arguments MUST be rejected by MediaProbe and SegmentRenderer!
    probe = probe_mod.MediaProbe()
    for bad in ('https://example.com/v.mp4', 'file:///C:/a.mp4', 'lavfi:testsrc', '-'):
        with pytest.raises(ValueError):
            probe.inspect(bad)

    # 2. Unauthorized (UNKNOWN) request fails BEFORE reading or staging any file!
    valid = make_synthetic_video(env['import_root'] / 'auth_check.mp4', duration_s=1.5)
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'auth_check.mp4', now=NOW)
    bad_req = env['req'].model_copy(update={'acquisition_evidence_id': None})
    with pytest.raises(ValueError, match='authorized|rights|PASS'):
        env['svc'].import_local(bad_req, tok.token, 'op-unauth', now=NOW)
    assert list(env['visible_root'].rglob('*')) == []

    # 3. Malformed/corrupt bytes are rejected by MediaProbe; zero visible files!
    bad_file = env['import_root'] / 'corrupt.mp4'
    bad_file.write_bytes(b'not-a-valid-mp4-stream' * 200)
    tok_bad = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'corrupt.mp4', now=NOW)
    with pytest.raises(ValueError):
        env['svc'].import_local(env['req'], tok_bad.token, 'op-corrupt', now=NOW)
    assert list(env['visible_root'].rglob('*.mp4')) == []

    # 4. Huge/cap-exceeding input rejected cleanly!
    env['svc'].max_clip_bytes = 1024  # tiny cap for test
    tok_huge = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'auth_check.mp4', now=NOW)
    with pytest.raises(ValueError, match='cap|size|bytes|limit'):
        env['svc'].import_local(env['req'], tok_huge.token, 'op-huge', now=NOW)
    env['svc'].max_clip_bytes = 150_000_000

    # 5. No-audio video imports honestly with has_audio=False and warning (no synthetic audio!).
    silent = make_synthetic_video(env['import_root'] / 'silent.mp4', duration_s=1.5, with_audio=False)
    tok_silent = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'silent.mp4', now=NOW)
    job_silent = env['svc'].import_local(env['req'], tok_silent.token, 'op-silent', now=NOW, discovered_at=NOW)
    assert job_silent.state == 'succeeded'
    assert job_silent.drafts[0].probe.has_audio is False
    assert 'no_audio_stream' in job_silent.warnings


def test_input_replacement_locked_file_and_tombstone_prevent_resurrection(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    sample = make_synthetic_video(env['import_root'] / 'replaceable.mp4', duration_s=1.5, color='yellow')
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'replaceable.mp4', now=NOW)

    # Modify file AFTER token minting -> input replacement MUST be rejected!
    make_synthetic_video(sample, duration_s=2.0, color='purple')
    with pytest.raises(ValueError, match='replaced|modified'):
        env['svc'].import_local(env['req'], tok.token, 'op-replaced', now=NOW)

    # Fresh token + exclusive Windows lock during import -> fails cleanly!
    tok_fresh = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'replaceable.mp4', now=NOW)
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL('kernel32', use_last_error=True)
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.CreateFileW.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.CreateFileW(str(sample), 0xC0000000, 0, None, 3, 0x80, None)
        assert h not in (None, wintypes.HANDLE(-1).value)
        try:
            with pytest.raises(ValueError):
                env['svc'].import_local(env['req'], tok_fresh.token, 'op-locked', now=NOW)
        finally:
            k.CloseHandle(h)

    # Import cleanly, then simulate Explorer deletion + scan -> re-importing identical bytes MUST NOT resurrect!
    job = env['svc'].import_local(env['req'], tok_fresh.token, 'op-valid-before-del', now=NOW, discovered_at=NOW)
    promoted = env['visible_root'] / job.drafts[0].relative_path
    promoted.unlink()  # Unique generated artifact_dir only.
    reconciler = component('storage.reconcile').MediaReconciler(store, env['root_id'], env['journal'], repository_root=env['repo'])
    scan = reconciler.scan_filesystem()
    assert job.drafts[0].asset_id in scan.newly_missing_assets

    tok_again = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'replaceable.mp4', now=NOW)
    with pytest.raises(ValueError, match='deleted'):
        env['svc'].import_local(env['req'], tok_again.token, 'op-resurrect-attempt', now=NOW, discovered_at=NOW)
    assert not promoted.exists()


def test_source_bound_manual_link_import_and_non_mp4_single_transcode_and_bounds_checks(store, artifact_dir):
    from clipintel.discovery.manual import ManualDiscoveryService
    env = setup_pipeline(store, artifact_dir)

    # 1. Source-bound import inherits immutable manual_links.discovered_at (even when now is days later).
    mgr, src, creator, grp = source_fixture(store, group=True)
    src, acq_id = grant(mgr, src, kind='acquisition')
    src, use_id = grant(mgr, src, kind='usage')
    original_anchor = NOW - timedelta(days=3)
    link = ManualDiscoveryService(store).create(
        {'url': 'https://example.com/watch-' + uuid4().hex, 'source_id': src['id']},
        'op-manual-link-' + uuid4().hex, original_anchor,
    )
    req_src = component('acquisition.models').AcquisitionRequest(
        source_id=src['id'], expected_revision=src['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
        candidate_id=link['id'],
    )
    mkv_single = make_synthetic_video(env['import_root'] / 'single_source.mkv', duration_s=1.5, color='navy')
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'single_source.mkv', now=NOW)
    job = env['svc'].import_local(req_src, tok.token, 'op-src-mkv', now=NOW)
    assert job.state == 'succeeded'
    assert job.storage_scope == 'private_backing'
    assert len(job.drafts) == 1
    # Must use original_anchor Asia/Manila date (2026-12-01), NOT now (2026-12-04)!
    assert '/2026-12-01/Verify/' in job.drafts[0].relative_path
    assert job.drafts[0].probe.is_mp4 and job.drafts[0].probe.full_decode_ok

    # 2. Out-of-bounds segment and unknown preset MUST be rejected!
    with pytest.raises(ValueError):
        env['svc'].renderer.cut(
            job.input_asset_id, 0, 99999, 'deterministic-cut-v1',
            request=req_src, now=NOW, operation_id='op-oob',
        )
    with pytest.raises(ValueError):
        env['svc'].renderer.cut(
            job.input_asset_id, 0, 1000, 'unapproved-preset-v9',
            request=req_src, now=NOW, operation_id='op-bad-preset',
        )


def test_format_whitelist_blocks_hls_playlist_file_read_and_unc_ads_paths(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    # Create a secret valid .ts segment OUTSIDE the authorized import root!
    secret_dir = artifact_dir / 'outside-secret-media'
    secret_dir.mkdir()
    secret_ts = make_synthetic_video(secret_dir / 'secret.ts', duration_s=1.5, color='red')
    # C1: Plant an HLS playlist (.m3u8) pointing to secret_ts via local POSIX path (probed by HLS demuxer without -format_whitelist!).
    playlist = env['import_root'] / 'disguised_hls.m3u8'
    playlist.write_text(
        '#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXTINF:1.5,\n'
        + secret_ts.as_posix()
        + '\n#EXT-X-ENDLIST\n',
        encoding='utf-8',
    )
    probe = component('media.probe').MediaProbe()
    with pytest.raises(ValueError):
        probe.inspect(playlist)
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'disguised_hls.m3u8', now=NOW)
    with pytest.raises(ValueError):
        env['svc'].import_local(env['req'], tok.token, 'op-hls-escape', now=NOW, discovered_at=NOW)
    assert list(env['visible_root'].rglob('*.mp4')) == []

    # C1: Also reject an ffconcat file pointing to a sibling file in the same directory!
    sibling = make_synthetic_video(env['import_root'] / 'sibling_target.mp4', duration_s=1.5, color='green')
    concat_file = env['import_root'] / 'disguised.ffconcat'
    concat_file.write_text("ffconcat version 1.0\nfile 'sibling_target.mp4'\n", encoding='utf-8')
    with pytest.raises(ValueError):
        probe.inspect(concat_file)
    tok_c = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'disguised.ffconcat', now=NOW)
    with pytest.raises(ValueError):
        env['svc'].import_local(env['req'], tok_c.token, 'op-concat-escape', now=NOW, discovered_at=NOW)

    # M1: UNC, device and NTFS ADS paths must be rejected by MediaProbe before CreateFileW.
    for bad in (r'\\server\share\clip.mp4', '//server/share/clip.mp4', r'\\?\C:\a.mp4', r'C:\a.mp4:stream'):
        with pytest.raises(ValueError):
            probe.inspect(bad)


def test_source_bound_import_requires_authorized_import_root_and_rejects_visible_overlap(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    mgr, src, _, _ = source_fixture(store, group=True)
    src, acq_id = grant(mgr, src, kind='acquisition')
    src, use_id = grant(mgr, src, kind='usage')
    req_src = component('acquisition.models').AcquisitionRequest(
        source_id=src['id'], expected_revision=src['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )
    # C2: A directory NOT registered as an authorized import root MUST be rejected for source_id imports!
    unregistered = artifact_dir / 'random-unregistered-dir'
    unregistered.mkdir()
    make_synthetic_video(unregistered / 'rogue.mp4', duration_s=1.5)
    inspected_rogue = component('storage.paths').inspect_root(unregistered, repository=env['repo'])
    tok_rogue = env['tokens'].mint_token(store.owner_id, inspected_rogue, 'rogue.mp4', now=NOW)
    with pytest.raises(ValueError, match='authorized|import root'):
        env['svc'].import_local(req_src, tok_rogue.token, 'op-unreg-root', now=NOW, discovered_at=NOW)


def test_replay_non_mp4_multi_cut_and_underscore_creator_label_final_and_idempotent_final_retry(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    # I5: Creator whose safe_label contains '_' (e.g. 'CON' -> '_CON', 'Foo: Bar' -> 'Foo_ Bar').
    manager = ManagementService(store)
    grp = manager.create_group({'display_name': 'Underscore Group'})
    crt = manager.create_creator({'display_name': 'CON', 'group_ids': [grp['id']], 'primary_storage_group_id': grp['id']})
    assert '_' in crt['storage_label']
    profile = env['profiles'].create(
        label='Underscore Pack', import_root_path=env['import_root'],
        entity_kind='group', entity_id=grp['id'], creator_ids=[crt['id']], now=NOW,
    )
    profile, acq_id = env['profiles'].add_evidence(
        profile['id'],
        {'kind': 'acquisition', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'local-copy',
         'evidence_reference': 'us-acq', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    profile, use_id = env['profiles'].add_evidence(
        profile['id'],
        {'kind': 'usage', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'edit-repost',
         'evidence_reference': 'us-use', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    req = component('acquisition.models').AcquisitionRequest(
        local_profile_id=profile['id'], expected_revision=profile['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )

    mkv = make_synthetic_video(env['import_root'] / 'replay_mkv.mkv', duration_s=3.0, color='olive')
    tok = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'replay_mkv.mkv', now=NOW)
    # M3: Also exercise max-length (198-char) operation_id with multi-selection cuts!
    long_op = 'op-' + ('x' * 195)
    job = env['svc'].import_local(req, tok.token, long_op, now=NOW, discovered_at=NOW, selections=((0, 1000), (1500, 2500)))
    assert len(job.drafts) == 2

    # C4: Replaying a succeeded private_backing multi-selection import MUST return true input_asset_id & drafts!
    replayed = env['svc'].import_local(req, tok.token, long_op, now=NOW, discovered_at=NOW, selections=((0, 1000), (1500, 2500)))
    assert replayed.job_id == job.job_id
    assert replayed.input_asset_id == job.input_asset_id
    assert replayed.storage_scope == 'private_backing'
    assert len(replayed.drafts) == 2
    assert {d.clip_id for d in replayed.drafts} == {d.clip_id for d in job.drafts}

    # I5 & I7: Rendering _FINAL for creator label '_CON' succeeds AND retrying same operation_id replays!
    fin = env['svc'].renderer.cut(
        job.input_asset_id, 0, 1000, 'deterministic-cut-v1',
        request=req, now=NOW, operation_id='op-us-final', discovered_at=NOW, final=True,
    )
    assert fin.relative_path.endswith('_FINAL.mp4')
    fin_replay = env['svc'].renderer.cut(
        job.input_asset_id, 0, 1000, 'deterministic-cut-v1',
        request=req, now=NOW, operation_id='op-us-final', discovered_at=NOW, final=True,
    )
    assert fin_replay.asset_id == fin.asset_id and fin_replay.reused_existing is True
    # I7: Conflicting payload on same operation_id must fail even when source clip already exists!
    with pytest.raises(ValueError, match='conflict'):
        env['svc'].renderer.cut(
            job.input_asset_id, 0, 1000, 'deterministic-cut-v1',
            request=req, now=NOW, operation_id='op-us-final', discovered_at=NOW, final=False,
        )


def test_explicit_tombstone_restoration_allows_reimport_while_default_cleanup_retains_staging(store, artifact_dir):
    env = setup_pipeline(store, artifact_dir)
    # Verify default allow_staging_cleanup=False retains staging on failure without deleting files!
    env['svc'].allow_staging_cleanup = False
    bad = env['import_root'] / 'bad_keep_staging.mp4'
    bad.write_bytes(b'corrupt-bytes' * 100)
    tok_bad = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'bad_keep_staging.mp4', now=NOW)
    before_staging = set(env['staging_dir'].iterdir())
    with pytest.raises(ValueError):
        env['svc'].import_local(env['req'], tok_bad.token, 'op-keep-staging', now=NOW, discovered_at=NOW)
    assert len(set(env['staging_dir'].iterdir()) - before_staging) == 1
    env['svc'].allow_staging_cleanup = True

    # I4: Import -> delete -> scan -> explicitly restore_tombstone -> re-import MUST succeed!
    clip = make_synthetic_video(env['import_root'] / 'restorable.mp4', duration_s=1.5, color='teal')
    tok1 = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'restorable.mp4', now=NOW)
    job1 = env['svc'].import_local(env['req'], tok1.token, 'op-rest-1', now=NOW, discovered_at=NOW)
    promoted = env['visible_root'] / job1.drafts[0].relative_path
    promoted.unlink()  # Unique generated artifact_dir only.
    reconciler = component('storage.reconcile').MediaReconciler(store, env['root_id'], env['journal'], repository_root=env['repo'])
    reconciler.scan_filesystem()
    reconciler.restore_tombstone(
        'asset', job1.drafts[0].asset_id,
        request=env['req'], now=NOW, approved=True, approval_reference='user-approved-reimport',
    )
    tok2 = env['tokens'].mint_token(store.owner_id, env['inspected_imp'], 'restorable.mp4', now=NOW)
    job2 = env['svc'].import_local(env['req'], tok2.token, 'op-rest-2', now=NOW, discovered_at=NOW)
    assert job2.state == 'succeeded'
    assert promoted.is_file()
    assert store.conn.execute('SELECT state FROM media_assets WHERE id=?', (job1.drafts[0].asset_id,)).fetchone()[0] == 'present'
