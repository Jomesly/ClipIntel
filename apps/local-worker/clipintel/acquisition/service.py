"""Authorized local file import via server-side opaque tokens, streaming dedup and safe promotion."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from clipintel.acquisition.models import AcquisitionRequest
from clipintel.acquisition.policy import AcquisitionPolicy, StorageOwnerResolver
from clipintel.acquisition.store import MediaStore
from clipintel.discovery.models import stamp, utc
from clipintel.media.probe import MediaCancelledError, MediaProbe, ProbeLimits
from clipintel.media.segments import (
    DraftResult,
    SegmentLimits,
    SegmentRenderer,
    assert_pairwise_disjoint,
    deterministic_clip_id,
)
from clipintel.storage.journal import MediaJournal
from clipintel.storage.paths import (
    InspectedRoot,
    atomic_promote_file,
    inspect_root,
    media_relative_path,
    probe_regular_file_handle,
    safe_open_read,
    split_safe_relative,
    verify_regular_file_handle,
)
from clipintel.storage.reconcile import MediaReconciler

_MANILA = ZoneInfo('Asia/Manila')


@dataclass(frozen=True)
class ImportToken:
    token: str
    owner_id: str
    import_root: InspectedRoot
    relative_path: str
    file_identity: str
    byte_size: int
    mtime_ns: int
    expires_at: datetime


class ImportTokenRegistry:
    """Server-side opaque file tokens bound to authorized import roots; prevents arbitrary path reads."""

    def __init__(self, *, max_tokens: int = 256):
        self._lock = threading.Lock()
        self._tokens: dict[str, ImportToken] = {}
        self._max_tokens = max_tokens

    def mint_token(
        self,
        owner_id: str,
        import_root: InspectedRoot,
        relative_path,
        *,
        ttl_seconds: int = 900,
        now: datetime | None = None,
    ) -> ImportToken:
        owner = str(UUID(str(owner_id)))
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 3600:
            raise ValueError('Invalid token TTL')
        current = utc(now or datetime.now(timezone.utc))
        import_root.revalidate()
        parts = split_safe_relative(relative_path)
        canonical_rel = '/'.join(parts)
        probe = probe_regular_file_handle(import_root, canonical_rel)
        if probe.status != 'present' or probe.identity is None or probe.byte_size is None or probe.mtime_ns is None:
            raise ValueError(f'Import candidate file is not readable ({probe.status})')
        tok = ImportToken(
            token=secrets.token_urlsafe(24),
            owner_id=owner,
            import_root=import_root,
            relative_path=canonical_rel,
            file_identity=probe.identity,
            byte_size=probe.byte_size,
            mtime_ns=probe.mtime_ns,
            expires_at=current + timedelta(seconds=ttl_seconds),
        )
        with self._lock:
            expired = [k for k, v in self._tokens.items() if v.expires_at <= current]
            for k in expired:
                self._tokens.pop(k, None)
            if len(self._tokens) >= self._max_tokens:
                raise ValueError('Import token capacity reached')
            self._tokens[tok.token] = tok
        return tok

    def resolve_token(self, token_str: str, owner_id: str, now: datetime) -> ImportToken:
        if not isinstance(token_str, str) or not token_str:
            raise ValueError('Import file token is required')
        owner = str(UUID(str(owner_id)))
        current = utc(now)
        with self._lock:
            tok = self._tokens.get(token_str)
        if tok is None or tok.owner_id != owner or tok.expires_at <= current:
            raise ValueError('Import file token is invalid or expired')
        tok.import_root.revalidate()
        probe = probe_regular_file_handle(tok.import_root, tok.relative_path)
        if probe.status != 'present':
            raise ValueError(f'Import file is unavailable ({probe.status})')
        if probe.identity != tok.file_identity or probe.byte_size != tok.byte_size or probe.mtime_ns != tok.mtime_ns:
            raise ValueError('Input file was replaced or modified after token selection')
        return tok


@dataclass(frozen=True)
class JobRef:
    job_id: str
    state: str
    input_asset_id: str
    storage_scope: str
    sha256: str
    byte_size: int
    reused_existing: bool
    drafts: tuple[DraftResult, ...]
    origin: str = 'user'
    warnings: tuple[str, ...] = ()


class AcquisitionService:
    """Authorized local import, streaming hash/cap enforcement, dedup and segmentation."""

    def __init__(
        self,
        store,
        root_id: str,
        journal: MediaJournal,
        *,
        staging_dir: Path,
        private_backing_dir: Path,
        token_registry: ImportTokenRegistry,
        authorized_import_roots: tuple[InspectedRoot, ...] = (),
        repository_root: Path | None = None,
        ffmpeg_path=None,
        ffprobe_path=None,
        media_budget_bytes: int = 50_000_000_000,
        os_headroom_bytes: int = 20_000_000_000,
        free_bytes=None,
        max_clip_bytes: int = 150_000_000,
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
        self.tokens = token_registry
        self.authorized_import_roots = tuple(authorized_import_roots)
        self.max_clip_bytes = max_clip_bytes
        self.origin = origin
        self.allow_staging_cleanup = bool(allow_staging_cleanup)

        row = self.db.execute('SELECT root_path FROM media_roots WHERE owner_id=? AND id=?', (self.owner, self.root_id)).fetchone()
        if row is None:
            raise ValueError('Media root is not registered')
        self._visible_root_path = Path(row['root_path']).absolute()
        assert_pairwise_disjoint({
            'visible_root': self._visible_root_path,
            'staging_dir': self.staging_dir,
            'private_backing_dir': self.private_backing_dir,
            'journal_dir': self.journal.directory,
            'repository_root': self.repository_root,
        })

        self.probe = MediaProbe(ffprobe_path=ffprobe_path, ffmpeg_path=ffmpeg_path)
        self.media_store = MediaStore(
            store, self.root_id,
            media_budget_bytes=media_budget_bytes,
            os_headroom_bytes=os_headroom_bytes,
            free_bytes=free_bytes,
            staging_dir=self.staging_dir,
            journal_dir=self.journal.directory,
        )
        self.renderer = SegmentRenderer(
            store, self.root_id, journal,
            staging_dir=self.staging_dir,
            private_backing_dir=self.private_backing_dir,
            repository_root=self.repository_root,
            probe=self.probe,
            media_store=self.media_store,
            limits=SegmentLimits(max_output_bytes=max_clip_bytes),
            origin=origin,
            allow_staging_cleanup=allow_staging_cleanup,
        )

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

    def _validate_import_root_authorized(self, request: AcquisitionRequest, tok: ImportToken):
        """Enforce pairwise disjointness and owner-scoped import root authorization for ALL requests (C2)."""
        imp_res = tok.import_root.path.resolve()
        for protected_name, protected_path in (
            ('visible_root', self._visible_root_path),
            ('staging_dir', self.staging_dir),
            ('private_backing_dir', self.private_backing_dir),
            ('journal_dir', self.journal.directory),
            ('repository_root', self.repository_root),
        ):
            p_res = protected_path.resolve()
            if imp_res.is_relative_to(p_res) or p_res.is_relative_to(imp_res):
                raise ValueError(f'Import root cannot overlap {protected_name}')

        if request.local_profile_id is not None:
            prof = self.db.execute(
                'SELECT import_root_identity FROM local_import_profiles WHERE owner_id=? AND id=? AND active=1 AND deactivated_at IS NULL',
                (self.owner, str(request.local_profile_id)),
            ).fetchone()
            if prof is None or prof['import_root_identity'] != tok.import_root.identity:
                raise ValueError('Import token root does not match the authorized local profile')
            return

        # Source-bound local imports MUST also come from an explicitly authorized active import root!
        allowed_identities = {r.identity for r in self.authorized_import_roots}
        for row in self.db.execute(
            'SELECT import_root_identity FROM local_import_profiles WHERE owner_id=? AND active=1 AND deactivated_at IS NULL',
            (self.owner,),
        ):
            allowed_identities.add(row['import_root_identity'])
        if tok.import_root.identity not in allowed_identities:
            raise ValueError('Import root is not in the owner authorized import roots')

    def _move_to_private_backing(self, staged_path: Path, asset_id: str) -> Path:
        """Revalidate private_backing_root and atomically move staged file without overwriting."""
        self.private_backing_root.revalidate()
        dst = self.private_backing_dir / f'{asset_id}.bin'
        if dst.exists() or dst.is_symlink() or dst.is_junction():
            raise FileExistsError('Private backing asset already exists')
        verify_regular_file_handle(staged_path)
        if os.name == 'nt':
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
            kernel.MoveFileExW.restype = wintypes.BOOL
            if not kernel.MoveFileExW(str(staged_path), str(dst), 0):
                err = ctypes.get_last_error()
                if err in (80, 183):
                    raise FileExistsError('Private backing asset already exists')
                raise OSError(err, f'Private backing move failed (winerr={err})')
        else:
            os.link(staged_path, dst)
            os.unlink(staged_path)
        verify_regular_file_handle(dst)
        self.private_backing_root.revalidate()
        return dst

    def _stream_verified_copy(
        self,
        tok: ImportToken,
        staged_path: Path,
        *,
        hard_byte_cap: int,
        cancellation: threading.Event | None = None,
    ) -> tuple[str, int]:
        self.staging_root.revalidate()
        hasher = hashlib.sha256()
        written = 0
        with safe_open_read(tok.import_root, tok.relative_path) as src_stream:
            # Verify opened handle identity/size/mtime BEFORE reading to stop A-B-A & same-size swaps (I2).
            before_st = os.fstat(src_stream.fileno())
            if (
                f'{before_st.st_dev}:{before_st.st_ino}' != tok.file_identity
                or before_st.st_size != tok.byte_size
                or before_st.st_mtime_ns != tok.mtime_ns
            ):
                raise ValueError('Input file was replaced or modified before stream read')
            with staged_path.open('xb') as dst_stream:
                while True:
                    if cancellation is not None and cancellation.is_set():
                        raise MediaCancelledError('Import operation cancelled during copy')
                    chunk = src_stream.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > hard_byte_cap:
                        raise ValueError(f'Input stream exceeded hard byte cap ({hard_byte_cap} bytes)')
                    hasher.update(chunk)
                    dst_stream.write(chunk)
                dst_stream.flush()
                os.fsync(dst_stream.fileno())
            after_st = os.fstat(src_stream.fileno())
            if (
                f'{after_st.st_dev}:{after_st.st_ino}' != tok.file_identity
                or after_st.st_size != tok.byte_size
                or after_st.st_mtime_ns != tok.mtime_ns
                or written != tok.byte_size
            ):
                raise ValueError('Input file was replaced or modified during stream read')
        if written <= 0:
            raise ValueError('Input media file is empty')
        return hasher.hexdigest(), written

    def _abort_pending_safely(self, promo_id: str, expected_gen: int, inspected_vis: InspectedRoot):
        gen_aborted = self.journal.abort_promotion(promo_id, expected_gen, inspected_vis.identity)
        with self.store.transaction():
            self.db.execute(
                'UPDATE media_roots SET journal_generation=?, revision=revision+1 '
                'WHERE owner_id=? AND id=? AND journal_generation<=?',
                (gen_aborted, self.owner, self.root_id, expected_gen),
            )

    @staticmethod
    def _child_cut_op_id(parent_operation_id: str, index: int) -> str:
        # Always 68 ASCII chars; never exceeds 200-char operation_id ceiling (M3).
        return 'cut:' + hashlib.sha256(f'{parent_operation_id}:{index}'.encode('utf-8')).hexdigest()

    def _replay_existing_job(self, job_row, inspected_vis: InspectedRoot) -> JobRef:
        if not job_row['result_json']:
            raise ValueError('Saved import job result is unavailable for replay')
        data = json.loads(job_row['result_json'])
        inp = self.db.execute(
            'SELECT id, sha256, byte_size, storage_scope, state FROM media_assets WHERE owner_id=? AND root_id=? AND id=?',
            (self.owner, self.root_id, data['input_asset_id']),
        ).fetchone()
        if inp is None or inp['state'] != 'present' or self.journal.is_deleted('asset', inp['id']):
            raise ValueError('Imported asset is missing or deleted; explicit restoration required')
        drafts = []
        for item in data.get('drafts', []):
            a_row = self.db.execute(
                'SELECT id, relative_path, sha256, byte_size, state FROM media_assets WHERE owner_id=? AND root_id=? AND id=?',
                (self.owner, self.root_id, item['asset_id']),
            ).fetchone()
            if a_row is None or a_row['state'] != 'present' or self.journal.is_deleted('asset', a_row['id']):
                raise ValueError('Imported draft asset is missing or deleted; explicit restoration required')
            probe_res = self.probe.inspect(
                inspected_vis.path / a_row['relative_path'],
                ProbeLimits(max_bytes=self.max_clip_bytes),
                verify_decode=False,
            )
            drafts.append(DraftResult(
                clip_id=item['clip_id'], input_asset_id=inp['id'], asset_id=a_row['id'],
                role=item['role'], relative_path=a_row['relative_path'], sha256=a_row['sha256'],
                byte_size=a_row['byte_size'], start_ms=item['start_ms'], end_ms=item['end_ms'],
                preset_version=item['preset_version'], probe=probe_res, reused_existing=True,
                warnings=probe_res.warnings,
            ))
        return JobRef(
            job_id=job_row['id'], state=job_row['state'], input_asset_id=inp['id'],
            storage_scope=inp['storage_scope'], sha256=inp['sha256'], byte_size=inp['byte_size'],
            reused_existing=True, drafts=tuple(drafts), origin=job_row['origin'],
            warnings=tuple(data.get('warnings', ())),
        )

    @staticmethod
    def _serialize_job_result(input_asset_id: str, drafts: tuple[DraftResult, ...], warnings: tuple[str, ...]) -> str:
        return json.dumps({
            'input_asset_id': input_asset_id,
            'drafts': [
                {
                    'clip_id': d.clip_id, 'asset_id': d.asset_id, 'role': d.role,
                    'start_ms': d.start_ms, 'end_ms': d.end_ms, 'preset_version': d.preset_version,
                }
                for d in drafts
            ],
            'warnings': list(warnings),
        }, separators=(',', ':'))

    def import_local(
        self,
        request: AcquisitionRequest,
        file_token: str,
        operation_id: str,
        *,
        now,
        discovered_at=None,
        primary_kind=None,
        primary_id=None,
        selections: tuple[tuple[int, int], ...] = (),
        preset_version: str = 'deterministic-cut-v1',
        campaign_keys: tuple[str, ...] = (),
        cancellation: threading.Event | None = None,
        before_promote_hook=None,
        inject_crash: str | None = None,
    ) -> JobRef:
        if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 200 or any(not 33 <= ord(c) <= 126 for c in operation_id):
            raise ValueError('Invalid operation_id')
        for pair in selections:
            if not (isinstance(pair, tuple) and len(pair) == 2 and type(pair[0]) is int and type(pair[1]) is int and 0 <= pair[0] < pair[1]):
                raise ValueError('Selections must be finite (start_ms, end_ms) integer pairs')

        # 1. Fail closed BEFORE touching any file: policy check first!
        gate = AcquisitionPolicy(self.store).evaluate(request, now)
        if gate.status != 'PASS':
            raise ValueError(f'Acquisition/usage rights not PASS: {gate.reasons}')

        # 2. Check reconciliation readiness & visible root identity before any disk/DB work (I3).
        reconciler = MediaReconciler(self.store, self.root_id, self.journal, repository_root=self.repository_root)
        ready = reconciler.check_ready()
        if not ready.ready:
            raise ValueError(f'Media history is not ready for import ({ready.reason})')
        root_row = self.db.execute('SELECT * FROM media_roots WHERE owner_id=? AND id=?', (self.owner, self.root_id)).fetchone()
        if root_row is None:
            raise ValueError('Media root is not registered')
        inspected_vis = inspect_root(Path(root_row['root_path']), repository=self.repository_root)
        if inspected_vis.identity != root_row['root_identity']:
            raise ValueError('Media root identity changed')

        # 3. Resolve server-side opaque token & validate authorized import root (C2, I2).
        tok = self.tokens.resolve_token(file_token, self.owner, now)
        self._validate_import_root_authorized(request, tok)

        # 4. Enforce hard size cap BEFORE inserting/claiming media_jobs (I3).
        hard_cap = self.max_clip_bytes if not selections else max(self.max_clip_bytes * 4, self.max_clip_bytes)
        if tok.byte_size > hard_cap:
            raise ValueError(f'Input file size ({tok.byte_size} bytes) exceeds configured cap ({hard_cap} bytes)')

        # 5. Resolve storage owner and immutable original discovery anchor.
        resolver = StorageOwnerResolver(self.store)
        if request.source_id is not None:
            storage_owner = resolver.resolve(request.source_id, primary_kind=primary_kind, primary_id=primary_id)
        else:
            storage_owner = resolver.resolve_local_profile(request.local_profile_id)

        if discovered_at is not None:
            anchor_utc = utc(discovered_at)
        elif request.candidate_id is not None:
            link_row = self.db.execute(
                'SELECT discovered_at FROM manual_links WHERE owner_id=? AND id=?',
                (self.owner, str(request.candidate_id)),
            ).fetchone()
            anchor_utc = utc(link_row['discovered_at']) if link_row is not None else utc(now)
        else:
            anchor_utc = utc(now)

        # 6. Complete durable idempotency payload digest (hash explicit caller discovered_at, never wall-clock fallback).
        payload_digest = hashlib.sha256(
            json.dumps({
                'op': 'import_local',
                'source_id': str(request.source_id) if request.source_id else None,
                'local_profile_id': str(request.local_profile_id) if request.local_profile_id else None,
                'candidate_id': str(request.candidate_id) if request.candidate_id else None,
                'selection_id': str(request.selection_id) if request.selection_id else None,
                'discovered_at': stamp(utc(discovered_at)) if discovered_at is not None else None,
                'primary_kind': primary_kind,
                'primary_id': str(primary_id) if primary_id is not None else None,
                'file_identity': tok.file_identity,
                'byte_size': tok.byte_size,
                'selections': [list(p) for p in selections],
                'preset': preset_version,
                'campaigns': sorted(set(campaign_keys)),
            }, sort_keys=True, separators=(',', ':')).encode()
        ).hexdigest()

        existing_job = self.db.execute(
            'SELECT * FROM media_jobs WHERE owner_id=? AND operation_key=?',
            (self.owner, operation_id),
        ).fetchone()
        if existing_job is not None:
            if existing_job['payload_digest'] != payload_digest:
                raise ValueError('Operation key conflict with different import payload')
            if existing_job['state'] == 'succeeded':
                return self._replay_existing_job(existing_job, inspected_vis)
            job_id = existing_job['id']
        else:
            job_id = str(uuid4())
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

        # Claim lease and IMMEDIATELY enter try: so reserve() failures never leak leases (I3).
        lease = self.media_store.claim_job(job_id, 'local-importer', now, lease_seconds=600)
        staged_copy: Path | None = None
        hard_crash = False
        try:
            safe_ext = '.mp4' if Path(tok.relative_path).suffix.lower() == '.mp4' else '.bin'
            existing_res = self.db.execute(
                'SELECT id, state FROM media_reservations WHERE owner_id=? AND job_id=?',
                (self.owner, job_id),
            ).fetchone()
            if existing_res is not None and existing_res['state'] == 'committed':
                # Retrying a parent job whose private_backing input was already durably committed on an earlier attempt.
                reservation = None
            else:
                reserve_bytes = tok.byte_size + (self.max_clip_bytes if (selections or safe_ext != '.mp4') else 0)
                reservation = self.media_store.reserve(job_id, max(reserve_bytes, 1), lease.revision)

            if cancellation is not None and cancellation.is_set():
                raise MediaCancelledError('Import operation cancelled')

            staged_copy = self.staging_dir / f'import-{job_id}-{uuid4().hex}{safe_ext}'

            # 7. Stream verified copy from authorized import root into private staging with hard byte cap.
            sha256, copied_bytes = self._stream_verified_copy(
                tok, staged_copy, hard_byte_cap=hard_cap, cancellation=cancellation,
            )

            # 8. Probe & full-decode staged file with strict -format_whitelist before admitting!
            probe_res = self.probe.inspect(
                staged_copy,
                ProbeLimits(max_bytes=hard_cap),
                verify_decode=True,
                cancellation=cancellation,
            )

            # 9. Exact-byte deduplication & explicit-restoration handling (I4).
            existing_asset = self.db.execute(
                'SELECT * FROM media_assets WHERE owner_id=? AND sha256=?',
                (self.owner, sha256),
            ).fetchone()
            restoring_asset_row = None
            if existing_asset is not None:
                if existing_asset['root_id'] != self.root_id:
                    raise ValueError('Identical asset hash exists in a different media root')
                if self.journal.is_deleted('asset', existing_asset['id']):
                    raise ValueError('Media was deleted; explicit restoration is required')
                if existing_asset['state'] == 'present':
                    # Re-check current rights and active lease before dedup attachment!
                    dedup_gate = AcquisitionPolicy(self.store).evaluate(request, now)
                    if dedup_gate.status != 'PASS':
                        raise ValueError(f'Rights changed before dedup attachment: {dedup_gate.reasons}')
                    self.media_store.assert_lease_active(job_id, 'local-importer', lease.fence, now)
                    self._safe_cleanup_staging(staged_copy)
                    staged_copy = None
                    # Release parent reservation (when active) BEFORE any child renderer.cut to avoid double-reserving (I4).
                    if reservation is not None:
                        self.media_store.release_reservation(reservation.id)
                    drafts = self._produce_drafts_for_existing(
                        existing_asset, selections=selections, preset_version=preset_version,
                        request=request, now=now, operation_id=operation_id,
                        discovered_at=anchor_utc, primary_kind=primary_kind, primary_id=primary_id,
                        campaign_keys=campaign_keys, cancellation=cancellation,
                        before_promote_hook=before_promote_hook, inject_crash=inject_crash,
                        inspected_vis=inspected_vis, probe_res=probe_res,
                    )
                    result_payload = self._serialize_job_result(existing_asset['id'], drafts, probe_res.warnings)
                    with self.store.transaction():
                        self._attach_associations_in_tx(
                            asset_id=existing_asset['id'], clip_id=drafts[0].clip_id if len(drafts) == 1 else None,
                            candidate_id=request.candidate_id, campaign_keys=campaign_keys, now=now,
                        )
                        self.media_store.finish_job(job_id, 'local-importer', lease.fence, 'succeeded', now, result_json=result_payload)
                    return JobRef(
                        job_id=job_id, state='succeeded', input_asset_id=existing_asset['id'],
                        storage_scope=existing_asset['storage_scope'], sha256=sha256,
                        byte_size=existing_asset['byte_size'], reused_existing=True,
                        drafts=drafts, origin=self.origin, warnings=probe_res.warnings,
                    )
                elif existing_asset['state'] == 'missing':
                    # Explicitly restored asset (tombstone cleared): allow re-promotion into existing asset row!
                    restoring_asset_row = existing_asset
                else:
                    raise ValueError('Existing asset is quarantined and cannot be imported automatically')

            # 10. Decide storage scope: non-MP4 or multi-selection inputs stay in private backing storage!
            needs_private_backing = bool(selections) or (not probe_res.is_mp4)
            if needs_private_backing:
                if reservation is None:
                    raise ValueError('Active reservation is required before writing new private backing media')
                # Re-check rights BEFORE committing to private_backing (I4).
                backing_gate = AcquisitionPolicy(self.store).evaluate(request, now)
                if backing_gate.status != 'PASS':
                    raise ValueError(f'Rights changed before backing commit: {backing_gate.reasons}')
                self.media_store.assert_lease_active(job_id, 'local-importer', lease.fence, now)

                input_asset_id = restoring_asset_row['id'] if restoring_asset_row is not None else str(uuid4())
                backing_path = self._move_to_private_backing(staged_copy, input_asset_id)
                staged_copy = None
                with self.store.transaction():
                    if restoring_asset_row is not None:
                        self.db.execute(
                            "UPDATE media_assets SET state='present', relative_path=?, byte_size=?, storage_scope='private_backing', revision=revision+1 "
                            "WHERE owner_id=? AND root_id=? AND id=?",
                            (f'private-backing/{backing_path.name}', copied_bytes, self.owner, self.root_id, input_asset_id),
                        )
                    else:
                        self.db.execute(
                            "INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path,state,protected,storage_scope,origin) "
                            "VALUES(?,?,?,?,?,?,'present',0,'private_backing',?)",
                            (input_asset_id, self.owner, self.root_id, sha256, copied_bytes, f'private-backing/{backing_path.name}', self.origin),
                        )
                    self._attach_associations_in_tx(
                        asset_id=input_asset_id, clip_id=None,
                        candidate_id=request.candidate_id, campaign_keys=campaign_keys, now=now,
                    )
                    # Commit ONLY backing bytes while keeping parent job 'running' until ALL cuts succeed (C4)!
                    self.media_store.commit_reservation(reservation.id, copied_bytes)

                target_selections = selections if selections else ((0, probe_res.duration_ms),)
                drafts_list: list[DraftResult] = []
                for idx, (s_ms, e_ms) in enumerate(target_selections):
                    draft = self.renderer.cut(
                        input_asset_id, s_ms, e_ms, preset_version,
                        request=request, now=now, operation_id=self._child_cut_op_id(operation_id, idx),
                        discovered_at=anchor_utc, primary_kind=primary_kind, primary_id=primary_id,
                        final=False, campaign_keys=campaign_keys, cancellation=cancellation,
                        before_promote_hook=before_promote_hook, inject_crash=inject_crash,
                    )
                    drafts_list.append(draft)
                drafts_tuple = tuple(drafts_list)
                result_payload = self._serialize_job_result(input_asset_id, drafts_tuple, probe_res.warnings)
                self.media_store.finish_job(job_id, 'local-importer', lease.fence, 'succeeded', now, result_json=result_payload)
                return JobRef(
                    job_id=job_id, state='succeeded', input_asset_id=input_asset_id,
                    storage_scope='private_backing', sha256=sha256, byte_size=copied_bytes,
                    reused_existing=False, drafts=drafts_tuple, origin=self.origin, warnings=probe_res.warnings,
                )

            # 11. Ready MP4 without sub-selections -> promote directly to Verify/ under full fences!
            if reservation is None:
                raise ValueError('Active reservation is required before promoting visible media')
            if before_promote_hook is not None:
                before_promote_hook()
            if cancellation is not None and cancellation.is_set():
                raise MediaCancelledError('Import operation cancelled before promotion')
            final_gate = AcquisitionPolicy(self.store).evaluate(request, now)
            if final_gate.status != 'PASS':
                raise ValueError(f'Rights changed before final promotion: {final_gate.reasons}')
            self.media_store.assert_lease_active(job_id, 'local-importer', lease.fence, now)

            input_asset_id = restoring_asset_row['id'] if restoring_asset_row is not None else str(uuid4())
            selection_key = f'0:{probe_res.duration_ms}'
            clip_id = deterministic_clip_id(self.owner, input_asset_id, selection_key)
            rel = media_relative_path(storage_owner.label, storage_owner.creator_labels, anchor_utc, clip_id, final=False, status='Verify')
            manila_local = anchor_utc.astimezone(_MANILA)
            date_key = f'{storage_owner.entity_id}/{manila_local.date().isoformat()}'

            # Confirm destination absent BEFORE journal.prepare_promotion (C3).
            if probe_regular_file_handle(inspected_vis, rel.as_posix()).status != 'missing':
                raise FileExistsError(f'Destination media file already exists: {rel.name}')

            promo_id = str(uuid4())
            prior_gen = self.db.execute(
                'SELECT journal_generation FROM media_roots WHERE owner_id=? AND id=?',
                (self.owner, self.root_id),
            ).fetchone()[0]

            # Step 1: Prepare pending promotion in external MediaJournal.
            gen1 = self.journal.prepare_promotion(
                promo_id, prior_gen, inspected_vis.identity,
                asset_key=input_asset_id, date_key=date_key,
                relative_path=rel.as_posix(), sha256=sha256, byte_size=copied_bytes,
            )
            if inject_crash == 'after_prepare':
                hard_crash = True
                raise RuntimeError('injected crash: after_prepare')

            # Step 2: Atomic handle-pinned non-overwriting promotion into Verify/.
            try:
                atomic_promote_file(staged_copy, inspected_vis, rel)
            except BaseException:
                if staged_copy is not None and staged_copy.exists():
                    self._abort_pending_safely(promo_id, gen1, inspected_vis)
                raise
            staged_copy = None
            if inject_crash == 'after_promote':
                hard_crash = True
                raise RuntimeError('injected crash: after_promote')

            draft = DraftResult(
                clip_id=clip_id, input_asset_id=input_asset_id, asset_id=input_asset_id,
                role='source', relative_path=rel.as_posix(), sha256=sha256, byte_size=copied_bytes,
                start_ms=0, end_ms=probe_res.duration_ms, preset_version=preset_version,
                probe=probe_res, reused_existing=False, warnings=probe_res.warnings,
            )
            result_payload = self._serialize_job_result(input_asset_id, (draft,), probe_res.warnings)

            # Step 3: Commit appDB state atomically with CAS generation fence.
            with self.store.transaction():
                if restoring_asset_row is not None:
                    self.db.execute(
                        "UPDATE media_assets SET state='present', relative_path=?, byte_size=?, storage_scope='visible', revision=revision+1 "
                        "WHERE owner_id=? AND root_id=? AND id=?",
                        (rel.as_posix(), copied_bytes, self.owner, self.root_id, input_asset_id),
                    )
                else:
                    self.db.execute(
                        "INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path,state,protected,storage_scope,origin) "
                        "VALUES(?,?,?,?,?,?,'present',0,'visible',?)",
                        (input_asset_id, self.owner, self.root_id, sha256, copied_bytes, rel.as_posix(), self.origin),
                    )
                existing_clip = self.db.execute('SELECT 1 FROM media_clips WHERE owner_id=? AND id=?', (self.owner, clip_id)).fetchone()
                if existing_clip is None:
                    self.db.execute(
                        'INSERT INTO media_clips(id,owner_id,job_id,input_asset_id,selection_key,start_ms,end_ms,'
                        ' creator_label,creator_labels_json,storage_label,discovered_at,discovery_date,discovery_time) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (
                            clip_id, self.owner, job_id, input_asset_id, selection_key, 0, probe_res.duration_ms,
                            '_'.join(storage_owner.creator_labels), json.dumps(list(storage_owner.creator_labels)),
                            storage_owner.label, stamp(anchor_utc), manila_local.date().isoformat(), manila_local.strftime('%H%M%S'),
                        ),
                    )
                self.db.execute(
                    "INSERT INTO media_clip_files(owner_id,clip_id,asset_id,role) VALUES(?,?,?,'source') "
                    "ON CONFLICT(owner_id,clip_id,role) DO UPDATE SET asset_id=excluded.asset_id, revision=revision+1",
                    (self.owner, clip_id, input_asset_id),
                )
                self._attach_associations_in_tx(
                    asset_id=input_asset_id, clip_id=clip_id,
                    candidate_id=request.candidate_id, campaign_keys=campaign_keys, now=now,
                )
                cur = self.db.execute(
                    'UPDATE media_roots SET journal_generation=?, revision=revision+1 '
                    'WHERE owner_id=? AND id=? AND journal_generation=?',
                    (gen1, self.owner, self.root_id, prior_gen),
                )
                if cur.rowcount != 1:
                    raise ValueError('Media root generation changed concurrently during promotion commit')
                self.media_store.commit_reservation(reservation.id, copied_bytes)
                self.media_store.finish_job(job_id, 'local-importer', lease.fence, 'succeeded', now, result_json=result_payload)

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

            return JobRef(
                job_id=job_id, state='succeeded', input_asset_id=input_asset_id,
                storage_scope='visible', sha256=sha256, byte_size=copied_bytes,
                reused_existing=False, drafts=(draft,), origin=self.origin, warnings=probe_res.warnings,
            )
        except BaseException as exc:
            self._safe_cleanup_staging(staged_copy)
            if not hard_crash:
                target_state = 'cancelled' if (isinstance(exc, MediaCancelledError) or (cancellation is not None and cancellation.is_set())) else 'failed'
                try:
                    self.media_store.finish_job(job_id, 'local-importer', lease.fence, target_state, now, error_code=type(exc).__name__)
                except ValueError:
                    pass
            raise

    def _attach_associations_in_tx(self, *, asset_id, clip_id, candidate_id, campaign_keys, now):
        keys = tuple(sorted(set(campaign_keys))) or ('',)
        cand = str(candidate_id) if candidate_id is not None else None
        for ck in keys:
            self.db.execute(
                'INSERT OR IGNORE INTO media_candidate_assets(id,owner_id,asset_id,clip_id,manual_link_id,campaign_key,created_at) '
                'VALUES(?,?,?,?,?,?,?)',
                (str(uuid4()), self.owner, asset_id, clip_id, cand, ck, stamp(now)),
            )

    def _produce_drafts_for_existing(
        self, existing_asset, *, selections, preset_version, request, now, operation_id,
        discovered_at, primary_kind, primary_id, campaign_keys, cancellation,
        before_promote_hook, inject_crash, inspected_vis, probe_res,
    ) -> tuple[DraftResult, ...]:
        if selections:
            out = []
            for idx, (s_ms, e_ms) in enumerate(selections):
                out.append(self.renderer.cut(
                    existing_asset['id'], s_ms, e_ms, preset_version,
                    request=request, now=now, operation_id=self._child_cut_op_id(operation_id, idx),
                    discovered_at=discovered_at, primary_kind=primary_kind, primary_id=primary_id,
                    final=False, campaign_keys=campaign_keys, cancellation=cancellation,
                    before_promote_hook=before_promote_hook, inject_crash=inject_crash,
                ))
            return tuple(out)
        # Return existing present, non-deleted, on-disk source clip if already promoted in Verify/ (I4).
        existing_clip = self.db.execute(
            "SELECT c.id, c.start_ms, c.end_ms, a.id AS asset_id, a.relative_path, a.sha256, a.byte_size, a.state "
            "FROM media_clips c JOIN media_clip_files f ON f.owner_id=c.owner_id AND f.clip_id=c.id "
            "JOIN media_assets a ON a.owner_id=f.owner_id AND a.id=f.asset_id "
            "WHERE c.owner_id=? AND (c.input_asset_id=? OR f.asset_id=?) AND f.role='source' ORDER BY c.id LIMIT 1",
            (self.owner, existing_asset['id'], existing_asset['id']),
        ).fetchone()
        if existing_clip is not None:
            if self.journal.is_deleted('asset', existing_clip['asset_id']):
                raise ValueError('Existing derived draft was deleted; explicit restoration is required')
            if existing_clip['state'] == 'missing':
                # Explicitly restored derived draft (tombstone cleared): re-cut cleanly!
                draft = self.renderer.cut(
                    existing_asset['id'], existing_clip['start_ms'], existing_clip['end_ms'], preset_version,
                    request=request, now=now, operation_id=self._child_cut_op_id(operation_id, 0),
                    discovered_at=discovered_at, primary_kind=primary_kind, primary_id=primary_id,
                    final=False, campaign_keys=campaign_keys, cancellation=cancellation,
                    before_promote_hook=before_promote_hook, inject_crash=inject_crash,
                )
                return (draft,)
            if existing_clip['state'] != 'present':
                raise ValueError('Existing derived draft is quarantined')
            if probe_regular_file_handle(inspected_vis, existing_clip['relative_path']).status != 'present':
                raise ValueError('Existing derived draft is missing on disk; run reconciliation first')
            return (DraftResult(
                clip_id=existing_clip['id'], input_asset_id=existing_asset['id'],
                asset_id=existing_clip['asset_id'], role='source',
                relative_path=existing_clip['relative_path'], sha256=existing_clip['sha256'],
                byte_size=existing_clip['byte_size'], start_ms=existing_clip['start_ms'],
                end_ms=existing_clip['end_ms'], preset_version=preset_version,
                probe=probe_res, reused_existing=True, warnings=probe_res.warnings,
            ),)
        if existing_asset['storage_scope'] == 'visible':
            if probe_regular_file_handle(inspected_vis, existing_asset['relative_path']).status != 'present':
                raise ValueError('Existing visible asset is missing on disk; run reconciliation first')
        if existing_asset['storage_scope'] == 'private_backing':
            draft = self.renderer.cut(
                existing_asset['id'], 0, probe_res.duration_ms, preset_version,
                request=request, now=now, operation_id=self._child_cut_op_id(operation_id, 0),
                discovered_at=discovered_at, primary_kind=primary_kind, primary_id=primary_id,
                final=False, campaign_keys=campaign_keys, cancellation=cancellation,
                before_promote_hook=before_promote_hook, inject_crash=inject_crash,
            )
            return (draft,)
        return ()
