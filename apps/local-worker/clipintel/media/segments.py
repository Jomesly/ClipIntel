"""Deterministic local FFmpeg segment cutting, stable clip lineage and atomic promotion."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import threading
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from clipintel.acquisition.models import AcquisitionRequest
from clipintel.acquisition.policy import AcquisitionPolicy, StorageOwnerResolver
from clipintel.acquisition.store import MediaStore
from clipintel.discovery.models import stamp, utc
from clipintel.storage.journal import MediaJournal
from clipintel.storage.paths import (
    InspectedRoot,
    _check_ancestors_no_reparse,
    atomic_promote_file,
    inspect_root,
    media_relative_path,
    probe_regular_file_handle,
    verify_regular_file_handle,
)
from clipintel.storage.reconcile import MediaReconciler
from .probe import (
    MediaCancelledError,
    MediaProbe,
    ProbeLimits,
    ProbeResult,
    SAFE_DEMUXERS,
    run_bounded_process,
    validate_local_media_path,
)

_MANILA = ZoneInfo('Asia/Manila')
ALLOWED_PRESETS = frozenset({'deterministic-cut-v1'})


@dataclass(frozen=True)
class SegmentLimits:
    max_output_bytes: int = 150_000_000
    min_duration_ms: int = 100
    max_duration_ms: int = 3600 * 1000
    render_timeout_seconds: float = 180.0
    threads: int = 4
    encoder_preset: str = 'veryfast'
    crf: int = 22


@dataclass(frozen=True)
class DraftResult:
    clip_id: str
    input_asset_id: str
    asset_id: str
    role: str  # 'source' | 'final'
    relative_path: str
    sha256: str
    byte_size: int
    start_ms: int
    end_ms: int
    preset_version: str
    probe: ProbeResult
    reused_existing: bool = False
    warnings: tuple[str, ...] = ()


def deterministic_clip_id(owner_id: str, input_asset_id: str, selection_key: str) -> str:
    """Stable clip UUID so retries/restarts and source/final pairs share one ShortID."""
    return str(uuid5(NAMESPACE_URL, f'clipintel:clip:{owner_id}:{input_asset_id}:{selection_key}'))


def assert_pairwise_disjoint(named_paths: dict[str, Path]):
    resolved = [(name, Path(path).absolute().resolve()) for name, path in named_paths.items()]
    for i in range(len(resolved)):
        n1, p1 = resolved[i]
        for j in range(i + 1, len(resolved)):
            n2, p2 = resolved[j]
            if p1.is_relative_to(p2) or p2.is_relative_to(p1):
                raise ValueError(f'Storage directories must be pairwise disjoint: {n1} overlaps {n2}')


class SegmentRenderer:
    """Cut authorized local assets into validated MP4 drafts in Verify/ without altering originals."""

    def __init__(
        self,
        store,
        root_id: str,
        journal: MediaJournal,
        *,
        staging_dir: Path,
        private_backing_dir: Path,
        repository_root: Path | None = None,
        probe: MediaProbe | None = None,
        media_store: MediaStore | None = None,
        limits: SegmentLimits | None = None,
        origin: str = 'user',
        allow_staging_cleanup: bool = False,
    ):
        if origin not in ('user', 'fixture'):
            raise ValueError('Invalid media origin')
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.root_id = str(UUID(str(root_id)))
        self.journal = journal
        self.repository_root = Path(repository_root) if repository_root is not None else Path(__file__).resolve().parents[4]
        self.staging_root = inspect_root(staging_dir, repository=self.repository_root)
        self.private_backing_root = inspect_root(private_backing_dir, repository=self.repository_root)
        self.staging_dir = self.staging_root.path
        self.private_backing_dir = self.private_backing_root.path

        row = self.db.execute('SELECT root_path FROM media_roots WHERE owner_id=? AND id=?', (self.owner, self.root_id)).fetchone()
        if row is None:
            raise ValueError('Media root is not registered')
        assert_pairwise_disjoint({
            'visible_root': Path(row['root_path']),
            'staging_dir': self.staging_dir,
            'private_backing_dir': self.private_backing_dir,
            'journal_dir': self.journal.directory,
            'repository_root': self.repository_root,
        })

        self.probe = probe or MediaProbe()
        self.media_store = media_store or MediaStore(store, self.root_id, staging_dir=self.staging_dir, journal_dir=self.journal.directory)
        self.limits = limits or SegmentLimits()
        self.origin = origin
        self.allow_staging_cleanup = bool(allow_staging_cleanup)

    def _inspected_visible_root(self) -> tuple[dict, InspectedRoot]:
        row = self.db.execute('SELECT * FROM media_roots WHERE owner_id=? AND id=?', (self.owner, self.root_id)).fetchone()
        if row is None:
            raise ValueError('Media root is not registered')
        inspected = inspect_root(Path(row['root_path']), repository=self.repository_root)
        if inspected.identity != row['root_identity']:
            raise ValueError('Media root identity changed')
        return dict(row), inspected

    def _resolve_input_path(self, asset_row, inspected_vis: InspectedRoot) -> Path:
        if asset_row['storage_scope'] == 'private_backing':
            self.private_backing_root.revalidate()
            name = Path(asset_row['relative_path']).name
            candidate = self.private_backing_dir / name
            validate_local_media_path(candidate)
            return candidate
        rel = asset_row['relative_path']
        probe_res = probe_regular_file_handle(inspected_vis, rel)
        if probe_res.status != 'present':
            raise ValueError('Input visible media asset is unavailable on disk')
        return inspected_vis.path / rel

    def render_to_staging(
        self,
        input_path: Path,
        staging_output_path: Path,
        start_ms: int,
        end_ms: int,
        preset_version: str,
        *,
        final: bool = False,
        limits: SegmentLimits | None = None,
        cancellation: threading.Event | None = None,
    ) -> tuple[ProbeResult, str, int]:
        cfg = limits or self.limits
        if preset_version not in ALLOWED_PRESETS:
            raise ValueError('Unsupported editing preset version')
        if type(start_ms) is not int or type(end_ms) is not int or start_ms < 0 or end_ms <= start_ms:
            raise ValueError('Invalid finite clip bounds')
        duration_ms = end_ms - start_ms
        if not (cfg.min_duration_ms <= duration_ms <= cfg.max_duration_ms):
            raise ValueError('Clip segment duration is outside safe limits')

        self.staging_root.revalidate()
        local_in = validate_local_media_path(input_path)
        in_probe = self.probe.inspect(
            local_in,
            ProbeLimits(max_bytes=max(cfg.max_output_bytes * 4, 2_000_000_000)),
            verify_decode=False,
            cancellation=cancellation,
        )
        if end_ms > in_probe.duration_ms + 50:
            raise ValueError('Segment end_ms exceeds input media duration')

        out_path = Path(staging_output_path).absolute()
        if out_path.suffix.lower() != '.mp4' or out_path.exists() or out_path.is_symlink() or out_path.is_junction():
            raise ValueError('Staging output must be a fresh non-linked .mp4 path')
        _check_ancestors_no_reparse(out_path)
        if not out_path.parent.resolve().is_relative_to(self.staging_dir.resolve()):
            raise ValueError('Staging output must reside inside the private staging directory')

        start_s = f'{start_ms / 1000:.3f}'
        dur_s = f'{duration_ms / 1000:.3f}'
        cmd = [
            str(self.probe.ffmpeg),
            '-v', 'error', '-nostats',
            '-hide_banner', '-nostdin', '-n',
            '-protocol_whitelist', 'file',
            '-format_whitelist', SAFE_DEMUXERS,
            '-ss', start_s,
            '-i', str(local_in),
            '-t', dur_s,
            '-map', '0:v:0',
        ]
        if in_probe.has_audio:
            cmd += ['-map', '0:a:0']
        else:
            cmd += ['-an']
        cmd += [
            '-c:v', 'libx264',
            '-threads', str(cfg.threads),
            '-preset', cfg.encoder_preset,
            '-crf', str(cfg.crf),
            '-pix_fmt', 'yuv420p',
        ]
        if in_probe.has_audio:
            cmd += ['-c:a', 'aac', '-b:a', '160k', '-ar', '48000']
        if final:
            cmd += ['-metadata', 'comment=clipintel:role=final']
        cmd += ['-movflags', '+faststart', str(out_path)]

        rc, _, _ = run_bounded_process(
            cmd,
            timeout_seconds=cfg.render_timeout_seconds,
            cancellation=cancellation,
        )
        if rc != 0:
            raise ValueError('FFmpeg segment render failed')

        _, out_size, _ = verify_regular_file_handle(out_path)
        if out_size <= 0 or out_size > cfg.max_output_bytes:
            raise ValueError('Rendered segment exceeds output byte cap')

        out_probe = self.probe.inspect(
            out_path,
            ProbeLimits(max_bytes=cfg.max_output_bytes, min_duration_ms=cfg.min_duration_ms, max_duration_ms=cfg.max_duration_ms),
            verify_decode=True,
            cancellation=cancellation,
        )
        if not out_probe.is_mp4 or out_probe.video_codec != 'h264' or out_probe.pix_fmt != 'yuv420p':
            raise ValueError('Rendered output failed MP4/H.264/yuv420p validation')
        if in_probe.has_audio and (not out_probe.has_audio or out_probe.audio_codec != 'aac' or out_probe.audio_sample_rate != 48000):
            raise ValueError('Rendered output failed AAC 48kHz audio validation')
        if not in_probe.has_audio and out_probe.has_audio:
            raise ValueError('Unexpected synthetic audio appeared in silent source render')

        with out_path.open('rb') as fh:
            out_sha = hashlib.file_digest(fh, 'sha256').hexdigest()
        return out_probe, out_sha, out_size

    def _safe_cleanup_staging(self, path: Path | None):
        if not self.allow_staging_cleanup or path is None:
            return
        try:
            target = Path(path).absolute()
            if target.exists() and not target.is_symlink() and not target.is_junction():
                if target.resolve().is_relative_to(self.staging_dir.resolve()):
                    target.unlink()
        except OSError:
            pass

    def _date_entity_id_for_label(self, storage_label: str, fallback_entity_id: str) -> str:
        row = self.db.execute(
            'SELECT entity_id FROM storage_labels WHERE owner_id=? AND label=?',
            (self.owner, storage_label),
        ).fetchone()
        return row['entity_id'] if row is not None else fallback_entity_id

    def _replay_cut_job(self, existing_job, inspected_vis: InspectedRoot, cancellation) -> DraftResult:
        if not existing_job['result_json']:
            raise ValueError('Saved cut job result is unavailable for replay')
        data = json.loads(existing_job['result_json'])
        asset = self.db.execute(
            'SELECT id, relative_path, sha256, byte_size, state FROM media_assets WHERE owner_id=? AND root_id=? AND id=?',
            (self.owner, self.root_id, data['asset_id']),
        ).fetchone()
        if asset is None or asset['state'] != 'present' or self.journal.is_deleted('asset', asset['id']):
            raise ValueError('Previously cut asset was deleted or is unavailable; explicit restoration required')
        probe_res = self.probe.inspect(
            inspected_vis.path / asset['relative_path'],
            ProbeLimits(max_bytes=self.limits.max_output_bytes),
            verify_decode=False,
            cancellation=cancellation,
        )
        return DraftResult(
            clip_id=data['clip_id'], input_asset_id=data['input_asset_id'], asset_id=asset['id'],
            role=data['role'], relative_path=asset['relative_path'], sha256=asset['sha256'],
            byte_size=asset['byte_size'], start_ms=data['start_ms'], end_ms=data['end_ms'],
            preset_version=data['preset_version'], probe=probe_res, reused_existing=True,
            warnings=probe_res.warnings,
        )

    def _resolve_anchor_utc(self, existing_clip, input_asset_id: str, request: AcquisitionRequest, discovered_at, now):
        if existing_clip is not None:
            return utc(existing_clip['discovered_at'])
        if discovered_at is not None:
            return utc(discovered_at)
        if request.candidate_id is not None:
            link = self.db.execute(
                'SELECT discovered_at FROM manual_links WHERE owner_id=? AND id=?',
                (self.owner, str(request.candidate_id)),
            ).fetchone()
            if link is not None:
                return utc(link['discovered_at'])
        prior_clip = self.db.execute(
            'SELECT discovered_at FROM media_clips WHERE owner_id=? AND input_asset_id=? ORDER BY discovered_at, id LIMIT 1',
            (self.owner, input_asset_id),
        ).fetchone()
        if prior_clip is not None:
            return utc(prior_clip['discovered_at'])
        return utc(now)

    @staticmethod
    def _clip_creator_labels(existing_clip, fallback_labels: tuple[str, ...]) -> tuple[str, ...]:
        if existing_clip is None:
            return fallback_labels
        raw_json = existing_clip['creator_labels_json'] if 'creator_labels_json' in existing_clip.keys() else '[]'
        parsed = json.loads(raw_json or '[]')
        if isinstance(parsed, list) and parsed and all(isinstance(x, str) and x for x in parsed):
            return tuple(parsed)
        return (existing_clip['creator_label'],)

    def _abort_pending_safely(self, promo_id: str, expected_gen: int, inspected_vis: InspectedRoot):
        gen_aborted = self.journal.abort_promotion(promo_id, expected_gen, inspected_vis.identity)
        with self.store.transaction():
            self.db.execute(
                'UPDATE media_roots SET journal_generation=?, revision=revision+1 '
                'WHERE owner_id=? AND id=? AND journal_generation<=?',
                (gen_aborted, self.owner, self.root_id, expected_gen),
            )

    def cut(
        self,
        asset_id: str,
        start_ms: int,
        end_ms: int,
        preset_version: str,
        *,
        request: AcquisitionRequest,
        now,
        operation_id: str,
        discovered_at=None,
        primary_kind=None,
        primary_id=None,
        final: bool = False,
        force_rerender: bool = False,
        campaign_keys: tuple[str, ...] = (),
        cancellation: threading.Event | None = None,
        before_promote_hook=None,
        inject_crash: str | None = None,
    ) -> DraftResult:
        """Render and atomically promote a validated segment draft into Verify/ under full fences."""
        input_asset_id = str(UUID(str(asset_id)))
        role = 'final' if final else 'source'
        if type(final) is not bool or type(force_rerender) is not bool:
            raise ValueError('Invalid boolean cut flags')
        if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 200 or any(not 33 <= ord(c) <= 126 for c in operation_id):
            raise ValueError('Invalid operation_id')

        # 1. Policy & journal preflight BEFORE any media read/render.
        gate = AcquisitionPolicy(self.store).evaluate(request, now)
        if gate.status != 'PASS':
            raise ValueError(f'Acquisition/usage rights not PASS: {gate.reasons}')
        reconciler = MediaReconciler(self.store, self.root_id, self.journal, repository_root=self.repository_root)
        ready = reconciler.check_ready()
        if not ready.ready:
            raise ValueError(f'Media history not ready for render: {ready.reason}')

        _, inspected_vis = self._inspected_visible_root()
        asset_row = self.db.execute(
            "SELECT * FROM media_assets WHERE owner_id=? AND root_id=? AND id=? AND state='present'",
            (self.owner, self.root_id, input_asset_id),
        ).fetchone()
        if asset_row is None:
            raise ValueError('Authorized input media asset is unavailable')

        resolver = StorageOwnerResolver(self.store)
        if request.source_id is not None:
            storage_owner = resolver.resolve(request.source_id, primary_kind=primary_kind, primary_id=primary_id)
        else:
            storage_owner = resolver.resolve_local_profile(request.local_profile_id)

        selection_key = f'{start_ms}:{end_ms}'
        clip_id = deterministic_clip_id(self.owner, input_asset_id, selection_key)
        existing_clip = self.db.execute('SELECT * FROM media_clips WHERE owner_id=? AND id=?', (self.owner, clip_id)).fetchone()
        anchor_utc = self._resolve_anchor_utc(existing_clip, input_asset_id, request, discovered_at, now)
        storage_label = existing_clip['storage_label'] if existing_clip is not None else storage_owner.label
        creator_labels = self._clip_creator_labels(existing_clip, storage_owner.creator_labels)

        # 2. Evaluate operation_id conflict/replay BEFORE existing_role short-circuiting (I7).
        payload_digest = hashlib.sha256(
            json.dumps({
                'op': 'cut', 'asset_id': input_asset_id, 'start_ms': start_ms, 'end_ms': end_ms,
                'preset': preset_version, 'final': final, 'force_rerender': force_rerender,
                'candidate_id': str(request.candidate_id) if request.candidate_id else None,
                'campaigns': sorted(set(campaign_keys)),
            }, sort_keys=True, separators=(',', ':')).encode()
        ).hexdigest()

        existing_job = self.db.execute(
            'SELECT * FROM media_jobs WHERE owner_id=? AND operation_key=?',
            (self.owner, operation_id),
        ).fetchone()
        if existing_job is not None:
            if existing_job['payload_digest'] != payload_digest:
                raise ValueError('Operation key conflict with different cut payload')
            if existing_job['state'] == 'succeeded':
                return self._replay_cut_job(existing_job, inspected_vis, cancellation)

        # 3. Check existing source/final file role for this clip_id.
        existing_role = self.db.execute(
            'SELECT f.asset_id, a.relative_path, a.sha256, a.byte_size, a.state '
            'FROM media_clip_files f JOIN media_assets a ON a.owner_id=f.owner_id AND a.id=f.asset_id '
            'WHERE f.owner_id=? AND f.clip_id=? AND f.role=?',
            (self.owner, clip_id, role),
        ).fetchone()
        restored_role_asset_id: str | None = None
        if existing_role is not None:
            if self.journal.is_deleted('asset', existing_role['asset_id']):
                raise ValueError('Previously deleted clip segment requires explicit restoration')
            if existing_role['state'] == 'missing':
                # Tombstone was explicitly restored via restore_tombstone(): allow re-rendering in place!
                restored_role_asset_id = existing_role['asset_id']
            elif existing_role['state'] != 'present':
                raise ValueError('Existing clip segment is quarantined and cannot be overwritten')
            else:
                if final or force_rerender:
                    # Never overwrite an existing present _FINAL or existing visible path without versioned naming (C3).
                    raise FileExistsError(f'Existing {role} clip file cannot be overwritten without explicit versioned handling')
                existing_probe = probe_regular_file_handle(inspected_vis, existing_role['relative_path'])
                if existing_probe.status != 'present':
                    raise ValueError('Existing clip segment is missing on disk; run reconciliation first')
                probe_res = self.probe.inspect(
                    inspected_vis.path / existing_role['relative_path'],
                    ProbeLimits(max_bytes=self.limits.max_output_bytes),
                    verify_decode=True,
                    cancellation=cancellation,
                )
                # Attach any newly requested campaign/candidate associations when reusing an existing source clip (I7).
                with self.store.transaction():
                    self._attach_associations(
                        asset_id=existing_role['asset_id'], clip_id=clip_id,
                        candidate_id=request.candidate_id, campaign_keys=campaign_keys, now=now,
                    )
                return DraftResult(
                    clip_id=clip_id, input_asset_id=input_asset_id, asset_id=existing_role['asset_id'],
                    role=role, relative_path=existing_role['relative_path'],
                    sha256=existing_role['sha256'], byte_size=existing_role['byte_size'],
                    start_ms=start_ms, end_ms=end_ms, preset_version=preset_version,
                    probe=probe_res, reused_existing=True, warnings=probe_res.warnings,
                )

        # 4. Create/claim durable render job; begin try immediately after claim_job to prevent lease leaks (I3).
        job_id = existing_job['id'] if existing_job is not None else str(uuid4())
        if existing_job is None:
            with self.store.transaction():
                self.db.execute(
                    'INSERT INTO media_jobs(id,owner_id,source_id,local_profile_id,manual_link_id,selection_id,'
                    ' mechanism,usage_scope,operation_key,payload_digest,created_at,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (
                        job_id, self.owner,
                        str(request.source_id) if request.source_id else None,
                        str(request.local_profile_id) if request.local_profile_id else None,
                        str(request.candidate_id) if request.candidate_id else None,
                        str(request.selection_id) if request.selection_id else None,
                        request.mechanism, request.usage_scope, operation_id, payload_digest, stamp(now), self.origin,
                    ),
                )

        lease = self.media_store.claim_job(job_id, 'segment-renderer', now, lease_seconds=600)
        staged_out: Path | None = None
        hard_crash = False
        try:
            reservation = self.media_store.reserve(job_id, self.limits.max_output_bytes, lease.revision)
            if cancellation is not None and cancellation.is_set():
                raise MediaCancelledError('Render operation cancelled')

            staged_out = self.staging_dir / f'cut-{job_id}-{uuid4().hex}.mp4'
            input_path = self._resolve_input_path(asset_row, inspected_vis)
            out_probe, out_sha, out_size = self.render_to_staging(
                input_path, staged_out, start_ms, end_ms, preset_version,
                final=final, limits=self.limits, cancellation=cancellation,
            )

            # 5. Re-verify cancellation, current rights and active lease before dedup or promotion!
            if before_promote_hook is not None:
                before_promote_hook()
            if cancellation is not None and cancellation.is_set():
                raise MediaCancelledError('Render operation cancelled before promotion')
            final_gate = AcquisitionPolicy(self.store).evaluate(request, now)
            if final_gate.status != 'PASS':
                raise ValueError(f'Rights changed before final promotion: {final_gate.reasons}')
            self.media_store.assert_lease_active(job_id, 'segment-renderer', lease.fence, now)

            rel = media_relative_path(storage_label, creator_labels, anchor_utc, clip_id, final=final, status='Verify')
            manila_local = anchor_utc.astimezone(_MANILA)
            date_entity_id = self._date_entity_id_for_label(storage_label, storage_owner.entity_id)
            date_key = f'{date_entity_id}/{manila_local.date().isoformat()}'
            if self.journal.is_deleted('date', date_key):
                raise ValueError('Media/date was deleted; explicit restoration is required')

            # 6. Exact-byte deduplication & explicit-restoration handling (I4).
            dup = self.db.execute(
                'SELECT id, root_id, relative_path, byte_size, state, storage_scope FROM media_assets WHERE owner_id=? AND sha256=?',
                (self.owner, out_sha),
            ).fetchone()
            restoring_asset_id: str | None = restored_role_asset_id
            if dup is not None:
                if dup['root_id'] != self.root_id:
                    raise ValueError('Identical asset hash exists in a different media root')
                if self.journal.is_deleted('asset', dup['id']):
                    raise ValueError('Rendered bytes match a deleted asset; explicit restoration is required')
                if dup['state'] == 'present' and dup['storage_scope'] == 'visible':
                    disk_probe = probe_regular_file_handle(inspected_vis, dup['relative_path'])
                    if disk_probe.status != 'present':
                        raise ValueError('Deduplicated visible asset is missing on disk; run reconciliation first')
                    self._safe_cleanup_staging(staged_out)
                    staged_out = None
                    result_payload = json.dumps({
                        'clip_id': clip_id, 'input_asset_id': input_asset_id, 'asset_id': dup['id'],
                        'role': role, 'start_ms': start_ms, 'end_ms': end_ms, 'preset_version': preset_version,
                    }, separators=(',', ':'))
                    with self.store.transaction():
                        self._record_clip_and_associations(
                            clip_id=clip_id, job_id=job_id, input_asset_id=input_asset_id,
                            output_asset_id=dup['id'], role=role, selection_key=selection_key,
                            start_ms=start_ms, end_ms=end_ms, creator_labels=creator_labels,
                            storage_label=storage_label, anchor_utc=anchor_utc,
                            candidate_id=request.candidate_id, campaign_keys=campaign_keys, now=now,
                        )
                        self.media_store.release_reservation(reservation.id)
                        self.media_store.finish_job(job_id, 'segment-renderer', lease.fence, 'succeeded', now, result_json=result_payload)
                    return DraftResult(
                        clip_id=clip_id, input_asset_id=input_asset_id, asset_id=dup['id'],
                        role=role, relative_path=dup['relative_path'], sha256=out_sha,
                        byte_size=dup['byte_size'], start_ms=start_ms, end_ms=end_ms,
                        preset_version=preset_version, probe=out_probe, reused_existing=True,
                        warnings=out_probe.warnings,
                    )
                elif dup['state'] == 'missing' and dup['storage_scope'] == 'visible':
                    if restored_role_asset_id is not None and dup['id'] != restored_role_asset_id:
                        raise ValueError('Rendered output hash collides with a different missing media asset')
                    restoring_asset_id = dup['id']
                else:
                    raise ValueError('Rendered output hash collides with non-visible or quarantined media asset')

            # Confirm destination does not already exist BEFORE preparing journal promotion (C3).
            dest_probe = probe_regular_file_handle(inspected_vis, rel.as_posix())
            if dest_probe.status != 'missing':
                raise FileExistsError(f'Destination media file already exists: {rel.name}')

            output_asset_id = restoring_asset_id or str(uuid4())
            promo_id = str(uuid4())
            prior_gen = self.db.execute(
                'SELECT journal_generation FROM media_roots WHERE owner_id=? AND id=?',
                (self.owner, self.root_id),
            ).fetchone()[0]

            # Step 1: Prepare pending promotion in external MediaJournal.
            gen1 = self.journal.prepare_promotion(
                promo_id, prior_gen, inspected_vis.identity,
                asset_key=output_asset_id, date_key=date_key,
                relative_path=rel.as_posix(), sha256=out_sha, byte_size=out_size,
            )
            if inject_crash == 'after_prepare':
                hard_crash = True
                raise RuntimeError('injected crash: after_prepare')

            # Step 2: Atomic handle-pinned non-overwriting promotion into Verify/.
            try:
                atomic_promote_file(staged_out, inspected_vis, rel)
            except BaseException:
                # If staged_out is still in staging (move failed cleanly before placing file), abort pending promotion (C3)!
                if staged_out is not None and staged_out.exists():
                    self._abort_pending_safely(promo_id, gen1, inspected_vis)
                raise
            staged_out = None
            if inject_crash == 'after_promote':
                hard_crash = True
                raise RuntimeError('injected crash: after_promote')

            # Step 3: Commit appDB state + reservation + generation=gen1 atomically.
            result_payload = json.dumps({
                'clip_id': clip_id, 'input_asset_id': input_asset_id, 'asset_id': output_asset_id,
                'role': role, 'start_ms': start_ms, 'end_ms': end_ms, 'preset_version': preset_version,
            }, separators=(',', ':'))
            with self.store.transaction():
                if restoring_asset_id is not None:
                    self.db.execute(
                        "UPDATE media_assets SET state='present', sha256=?, relative_path=?, byte_size=?, revision=revision+1 "
                        "WHERE owner_id=? AND root_id=? AND id=?",
                        (out_sha, rel.as_posix(), out_size, self.owner, self.root_id, output_asset_id),
                    )
                else:
                    self.db.execute(
                        "INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path,state,protected,storage_scope,origin) "
                        "VALUES(?,?,?,?,?,?,'present',0,'visible',?)",
                        (output_asset_id, self.owner, self.root_id, out_sha, out_size, rel.as_posix(), self.origin),
                    )
                self._record_clip_and_associations(
                    clip_id=clip_id, job_id=job_id, input_asset_id=input_asset_id,
                    output_asset_id=output_asset_id, role=role, selection_key=selection_key,
                    start_ms=start_ms, end_ms=end_ms, creator_labels=creator_labels,
                    storage_label=storage_label, anchor_utc=anchor_utc,
                    candidate_id=request.candidate_id, campaign_keys=campaign_keys, now=now,
                )
                cur = self.db.execute(
                    'UPDATE media_roots SET journal_generation=?, revision=revision+1 '
                    'WHERE owner_id=? AND id=? AND journal_generation=?',
                    (gen1, self.owner, self.root_id, prior_gen),
                )
                if cur.rowcount != 1:
                    raise ValueError('Media root generation changed concurrently during promotion commit')
                self.media_store.commit_reservation(reservation.id, out_size)
                self.media_store.finish_job(job_id, 'segment-renderer', lease.fence, 'succeeded', now, result_json=result_payload)

            if inject_crash == 'after_db_commit':
                hard_crash = True
                raise RuntimeError('injected crash: after_db_commit')

            # Step 4: Complete pending promotion in journal & sync generation.
            gen2 = self.journal.complete_promotion(promo_id, gen1, inspected_vis.identity)
            if inject_crash == 'after_complete':
                hard_crash = True
                raise RuntimeError('injected crash: after_complete')

            with self.store.transaction():
                cur = self.db.execute(
                    'UPDATE media_roots SET journal_generation=?, revision=revision+1 '
                    'WHERE owner_id=? AND id=? AND journal_generation=?',
                    (gen2, self.owner, self.root_id, gen1),
                )
                if cur.rowcount != 1:
                    raise ValueError('Media root generation changed concurrently after promotion completion')

            return DraftResult(
                clip_id=clip_id, input_asset_id=input_asset_id, asset_id=output_asset_id,
                role=role, relative_path=rel.as_posix(), sha256=out_sha, byte_size=out_size,
                start_ms=start_ms, end_ms=end_ms, preset_version=preset_version,
                probe=out_probe, reused_existing=False, warnings=out_probe.warnings,
            )
        except BaseException as exc:
            self._safe_cleanup_staging(staged_out)
            if not hard_crash:
                target_state = 'cancelled' if (isinstance(exc, MediaCancelledError) or (cancellation is not None and cancellation.is_set())) else 'failed'
                try:
                    self.media_store.finish_job(job_id, 'segment-renderer', lease.fence, target_state, now, error_code=type(exc).__name__)
                except ValueError:
                    pass
            raise

    def _attach_associations(self, *, asset_id, clip_id, candidate_id, campaign_keys, now):
        keys = tuple(sorted(set(campaign_keys))) or ('',)
        cand = str(candidate_id) if candidate_id is not None else None
        for ck in keys:
            self.db.execute(
                'INSERT OR IGNORE INTO media_candidate_assets(id,owner_id,asset_id,clip_id,manual_link_id,campaign_key,created_at) '
                'VALUES(?,?,?,?,?,?,?)',
                (str(uuid4()), self.owner, asset_id, clip_id, cand, ck, stamp(now)),
            )

    def _record_clip_and_associations(
        self, *, clip_id, job_id, input_asset_id, output_asset_id, role, selection_key,
        start_ms, end_ms, creator_labels, storage_label, anchor_utc, candidate_id, campaign_keys, now,
    ):
        local = anchor_utc.astimezone(_MANILA)
        creator_str = '_'.join(creator_labels)
        creator_json = json.dumps(list(creator_labels))
        existing = self.db.execute('SELECT 1 FROM media_clips WHERE owner_id=? AND id=?', (self.owner, clip_id)).fetchone()
        if existing is None:
            self.db.execute(
                'INSERT INTO media_clips(id,owner_id,job_id,input_asset_id,selection_key,start_ms,end_ms,'
                ' creator_label,creator_labels_json,storage_label,discovered_at,discovery_date,discovery_time) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    clip_id, self.owner, job_id, input_asset_id, selection_key, start_ms, end_ms,
                    creator_str, creator_json, storage_label, stamp(anchor_utc), local.date().isoformat(), local.strftime('%H%M%S'),
                ),
            )
        self.db.execute(
            'INSERT INTO media_clip_files(owner_id,clip_id,asset_id,role) VALUES(?,?,?,?) '
            'ON CONFLICT(owner_id,clip_id,role) DO UPDATE SET asset_id=excluded.asset_id, revision=revision+1',
            (self.owner, clip_id, output_asset_id, role),
        )
        self._attach_associations(
            asset_id=output_asset_id, clip_id=clip_id,
            candidate_id=candidate_id, campaign_keys=campaign_keys, now=now,
        )
