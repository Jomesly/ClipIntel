"""Owner-scoped local media workspace operations for an explicitly configured root."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
from uuid import UUID, uuid4

from clipintel.acquisition.models import AcquisitionRequest
from clipintel.acquisition.policy import AcquisitionPolicy
from clipintel.discovery.models import stamp
from clipintel.media.output_validation import MediaOutputValidator
from clipintel.management.errors import ManagementError
from clipintel.storage.paths import inspect_root, probe_regular_file_handle, safe_open_read
from clipintel.storage.reconcile import MediaReconciler

_PREVIEW_LIMIT = 1_048_576
_IMPORT_EXTENSIONS = {'.mp4', '.mkv', '.mov', '.webm', '.m4v'}


class MediaWorkspace:
    """Compose DB, token, journal and import services without accepting HTTP paths."""

    def __init__(self, *, owner_id, store_factory, service_factory, root_id, journal,
                 repository_root, tokens, final_output_root=None, output_validator=None,
                 max_workers=1, now=None):
        self.owner_id = str(UUID(str(owner_id)))
        self.store_factory = store_factory
        self.service_factory = service_factory
        self.root_id = str(UUID(str(root_id)))
        self.journal = journal
        self.repository_root = Path(repository_root).absolute()
        self.tokens = tokens
        self.final_output_root = final_output_root
        self.output_validator = output_validator
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='clipintel-media')
        self._lock = threading.Lock()
        self._cancellations = {}
        self._futures = {}

    def close(self):
        self._executor.shutdown(wait=False, cancel_futures=False)

    @contextmanager
    def _store(self):
        store = self.store_factory()
        if store.owner_id != self.owner_id:
            store.close()
            raise ValueError('Media store owner mismatch')
        try:
            yield store
        finally:
            store.close()

    def status(self):
        with self._store() as store:
            root = store.conn.execute('SELECT * FROM media_roots WHERE owner_id=? AND id=?', (self.owner_id, self.root_id)).fetchone()
            if root is None:
                return {'state': 'unknown', 'reason': 'media_root_not_configured', 'fixture_mode': False, 'external_tools': 'disabled'}
            report = MediaReconciler(store, self.root_id, self.journal, repository_root=self.repository_root).check_ready()
            if not report.ready:
                return {'state': 'reentry_required', 'reason': report.reason or 'media_history_unavailable', 'fixture_mode': False, 'external_tools': 'disabled'}
            queued = store.conn.execute("SELECT count(*) FROM media_jobs WHERE owner_id=? AND state IN ('queued','running')", (self.owner_id,)).fetchone()[0]
            failed = store.conn.execute("SELECT count(*) FROM media_jobs WHERE owner_id=? AND state IN ('failed','cancelled')", (self.owner_id,)).fetchone()[0]
            return {'state': 'partial' if queued or failed else 'ready', 'fixture_mode': False, 'external_tools': 'disabled', 'jobs_pending': queued, 'jobs_attention': failed}

    def list_media(self, *, limit, offset, state):
        with self._store() as store:
            clauses = ['c.owner_id=?', 'r.id=?']
            params = [self.owner_id, self.root_id]
            if state in ('Verify', 'Approved'):
                clauses.append("instr('/'||replace(a.relative_path,'\\','/')||'/', '/'||?||'/')>0")
                params.append(state)
            elif state in ('missing', 'quarantined'):
                clauses.append('a.state=?')
                params.append(state)
            where = ' AND '.join(clauses)
            total = store.conn.execute(
                'SELECT count(DISTINCT c.id) FROM media_clips c JOIN media_clip_files f ON f.owner_id=c.owner_id AND f.clip_id=c.id AND f.role=\'source\' '
                'JOIN media_assets a ON a.owner_id=f.owner_id AND a.id=f.asset_id JOIN media_roots r ON r.owner_id=a.owner_id AND r.id=a.root_id WHERE '+where,
                params,
            ).fetchone()[0]
            rows = store.conn.execute(
                'SELECT c.id,c.revision,c.discovered_at,c.start_ms,c.end_ms,c.storage_label,a.id AS asset_id,a.relative_path,a.state AS asset_state,a.origin '
                'FROM media_clips c JOIN media_clip_files f ON f.owner_id=c.owner_id AND f.clip_id=c.id AND f.role=\'source\' '
                'JOIN media_assets a ON a.owner_id=f.owner_id AND a.id=f.asset_id JOIN media_roots r ON r.owner_id=a.owner_id AND r.id=a.root_id WHERE '+where+
                ' ORDER BY c.discovered_at DESC,c.id LIMIT ? OFFSET ?', (*params, limit, offset),
            ).fetchall()
            items = []
            for row in rows:
                relative = Path(row['relative_path'])
                state_label = 'Approved' if 'Approved' in relative.parts else 'Verify'
                latest = store.conn.execute(
                    "SELECT details FROM media_decisions WHERE owner_id=? AND clip_id=? AND kind='review' ORDER BY created_at DESC,id DESC LIMIT 1",
                    (self.owner_id, row['id']),
                ).fetchone()
                try:
                    review = json.loads(latest['details']) if latest else None
                except (TypeError, json.JSONDecodeError):
                    review = None
                final_row = store.conn.execute(
                    "SELECT details FROM media_decisions WHERE owner_id=? AND clip_id=? AND kind='render' ORDER BY created_at DESC,id DESC LIMIT 1",
                    (self.owner_id, row['id']),
                ).fetchone()
                try:
                    final_validation = json.loads(final_row['details']) if final_row else None
                except (TypeError, json.JSONDecodeError):
                    final_validation = None
                if row['asset_state'] != 'present':
                    state_label = row['asset_state']
                items.append({
                    'clip_id': row['id'], 'revision': row['revision'], 'state': state_label,
                    'origin': row['origin'], 'relative_path': row['relative_path'],
                    'preview_asset_id': row['asset_id'], 'discovered_at': row['discovered_at'],
                    'start_ms': row['start_ms'], 'end_ms': row['end_ms'], 'review': review,
                    'final_validation': final_validation,
                })
            return {'items': items, 'total': total, 'limit': limit, 'offset': offset}

    def list_import_files(self, profile_id):
        profile_id = str(UUID(str(profile_id)))
        with self._store() as store:
            profile = store.conn.execute(
                'SELECT import_root_path,import_root_identity,active,deactivated_at FROM local_import_profiles WHERE owner_id=? AND id=?',
                (self.owner_id, profile_id),
            ).fetchone()
            if profile is None:
                raise ValueError('Local import profile not found')
            if not profile['active'] or profile['deactivated_at'] is not None:
                return {'items': [], 'state': 'paused'}
            root = inspect_root(Path(profile['import_root_path']), repository=self.repository_root)
            if root.identity != profile['import_root_identity']:
                raise ValueError('Local import root identity changed')
            files = []
            with os.scandir(root.path) as entries:
                for entry in entries:
                    if len(files) >= 200:
                        break
                    if not entry.is_file(follow_symlinks=False) or Path(entry.name).suffix.lower() not in _IMPORT_EXTENSIONS:
                        continue
                    token = self.tokens.mint_token(self.owner_id, root, entry.name, now=self.now())
                    files.append({'file_token': token.token, 'name': entry.name, 'byte_size': token.byte_size, 'origin': 'user'})
            return {'items': files, 'state': 'ready'}

    def list_profiles(self):
        with self._store() as store:
            rows = store.conn.execute(
                'SELECT id,label,revision,active,deactivated_at FROM local_import_profiles WHERE owner_id=? ORDER BY label,id',
                (self.owner_id,),
            ).fetchall()
            profiles = []
            for row in rows:
                evidence = {}
                for kind in ('acquisition', 'usage'):
                    evidence[kind] = store.conn.execute(
                        'SELECT id,status,mechanism,scope,evidence_reference,checked_at,expires_at,revoked_at FROM local_profile_evidence '
                        'WHERE owner_id=? AND profile_id=? AND kind=? ORDER BY revision DESC,id DESC LIMIT 1',
                        (self.owner_id, row['id'], kind),
                    ).fetchone()
                request_payload = None
                if evidence['acquisition'] is not None and evidence['usage'] is not None:
                    request = AcquisitionRequest(
                        local_profile_id=row['id'], expected_revision=row['revision'], mechanism=evidence['acquisition']['mechanism'],
                        acquisition_scope=evidence['acquisition']['scope'], usage_scope=evidence['usage']['scope'],
                        acquisition_evidence_id=evidence['acquisition']['id'], usage_evidence_id=evidence['usage']['id'],
                    )
                    gate = AcquisitionPolicy(store).evaluate(request, self.now())
                    if gate.status == 'PASS':
                        request_payload = request.model_dump(mode='json')
                profiles.append({'id': row['id'], 'label': row['label'], 'revision': row['revision'],
                                 'active': bool(row['active'] and row['deactivated_at'] is None),
                                 'authorization': request_payload,
                                 'authorization_state': 'ready' if request_payload else ('paused' if not row['active'] or row['deactivated_at'] else 'reentry_required')})
            return {'items': profiles}

    def list_final_files(self, clip_id):
        clip_id = str(UUID(str(clip_id)))
        if self.final_output_root is None:
            return {'items': [], 'state': 'unknown'}
        with self._store() as store:
            source = store.conn.execute(
                'SELECT a.relative_path FROM media_clips c JOIN media_clip_files f ON f.owner_id=c.owner_id AND f.clip_id=c.id AND f.role=\'source\' '
                'JOIN media_assets a ON a.owner_id=f.owner_id AND a.id=f.asset_id WHERE c.owner_id=? AND c.id=?',
                (self.owner_id, clip_id),
            ).fetchone()
            if source is None:
                raise ManagementError(404, 'media_clip', 'Media clip not found.')
            expected_name = Path(source['relative_path']).stem + '_FINAL.mp4'
        self.final_output_root.revalidate()
        items = []
        with os.scandir(self.final_output_root.path) as entries:
            for entry in entries:
                if entry.name.casefold() != expected_name.casefold():
                    continue
                if not entry.is_file(follow_symlinks=False):
                    break
                token = self.tokens.mint_token(self.owner_id, self.final_output_root, entry.name, now=self.now())
                items.append({'file_token': token.token, 'name': entry.name, 'byte_size': token.byte_size, 'clip_id': clip_id})
                break
        return {'items': items, 'state': 'ready'}

    def import_local(self, payload):
        operation_id = payload['operation_id']
        request = AcquisitionRequest.model_validate(payload['authorization'])
        with self._store() as store:
            gate = AcquisitionPolicy(store).evaluate(request, self.now())
            if gate.status != 'PASS':
                raise ManagementError(403, 'rights_denied', 'Current acquisition and usage evidence does not authorize import.')
            token = self.tokens.resolve_token(payload['file_token'], self.owner_id, self.now())
            if request.local_profile_id is not None:
                profile = store.conn.execute('SELECT import_root_identity FROM local_import_profiles WHERE owner_id=? AND id=?', (self.owner_id, str(request.local_profile_id))).fetchone()
                if profile is None or token.import_root.identity != profile['import_root_identity']:
                    raise ManagementError(403, 'import_root', 'The selected file is outside this authorized local profile.')
        with self._lock:
            existing = self._futures.get(operation_id)
            if existing is None or existing.done():
                cancellation = threading.Event()
                self._cancellations[operation_id] = cancellation
                future = self._executor.submit(self._run_import, payload, request, cancellation)
                self._futures[operation_id] = future
        return {'job_id': operation_id, 'state': 'queued', 'origin': 'user'}

    def _run_import(self, payload, request, cancellation):
        with self._store() as store:
            service = self.service_factory(store)
            selections_raw = payload.get('selections', [])
            selections = tuple((row['start_ms'], row['end_ms']) for row in selections_raw)
            discovered_at = payload.get('discovered_at')
            if isinstance(discovered_at, str):
                discovered_at = datetime.fromisoformat(discovered_at.replace('Z', '+00:00'))
            service.import_local(
                request, payload['file_token'], payload['operation_id'], now=self.now(),
                discovered_at=discovered_at, primary_kind=payload.get('primary_kind'),
                primary_id=payload.get('primary_id'), selections=selections,
                campaign_keys=tuple(payload.get('campaign_keys', ())), cancellation=cancellation,
            )

    def job(self, job_id):
        with self._store() as store:
            row = store.conn.execute('SELECT * FROM media_jobs WHERE owner_id=? AND (id=? OR operation_key=?)', (self.owner_id, job_id, job_id)).fetchone()
            if row is None:
                with self._lock:
                    pending = job_id in self._futures and not self._futures[job_id].done()
                if pending:
                    return {'job_id': job_id, 'state': 'queued', 'revision': 1, 'origin': 'user'}
                raise ManagementError(404, 'media_job', 'Media job not found.')
            try:
                result = json.loads(row['result_json']) if row['result_json'] else None
            except (TypeError, json.JSONDecodeError):
                result = None
            return {'job_id': row['id'], 'operation_id': row['operation_key'], 'state': row['state'], 'revision': row['revision'], 'error_code': row['error_code'], 'result': result, 'origin': row['origin']}

    def cancel(self, job_id, expected_revision):
        with self._store() as store:
            row = store.conn.execute('SELECT id,operation_key,revision,state FROM media_jobs WHERE owner_id=? AND (id=? OR operation_key=?)', (self.owner_id, job_id, job_id)).fetchone()
            if row is None:
                raise ManagementError(404, 'media_job', 'Media job not found.')
            if row['revision'] != expected_revision:
                raise ManagementError(409, 'revision_conflict', 'The media job changed. Refresh before cancelling.')
            if row['state'] not in ('queued', 'running'):
                raise ManagementError(409, 'media_job_state', 'Only a queued or running job can be cancelled.')
            with self._lock:
                event = self._cancellations.get(row['operation_key'])
                if event is None:
                    raise ManagementError(409, 'cancel_unavailable', 'No live cancellation handle exists for this job. Restart recovery is required.')
                event.set()
            return {'job_id': row['id'], 'state': 'cancel_requested', 'revision': row['revision'], 'origin': 'user'}

    def review(self, clip_id, payload):
        clip_id = str(UUID(str(clip_id)))
        details = {key: payload[key] for key in ('watched', 'context_checked', 'captions_checked', 'crop_preset', 'quality', 'reasons')}
        with self._store() as store:
            with store.transaction():
                clip = store.conn.execute('SELECT revision FROM media_clips WHERE owner_id=? AND id=?', (self.owner_id, clip_id)).fetchone()
                if clip is None:
                    raise ManagementError(404, 'media_clip', 'Media clip not found.')
                if clip['revision'] != payload['expected_revision']:
                    raise ManagementError(409, 'revision_conflict', 'The clip changed. Refresh before saving your review.')
                revision = clip['revision'] + 1
                store.conn.execute('UPDATE media_clips SET revision=? WHERE owner_id=? AND id=? AND revision=?', (revision, self.owner_id, clip_id, clip['revision']))
                store.conn.execute(
                    'INSERT INTO media_decisions(id,owner_id,clip_id,kind,policy_version,outcome,details,created_at) VALUES(?,?,?,\'review\',?,?,?,?)',
                    (str(uuid4()), self.owner_id, clip_id, 'human-review-v1', details['quality'], json.dumps(details, sort_keys=True, separators=(',', ':')), stamp(self.now())),
                )
                store.conn.execute(
                    'INSERT INTO audit_logs(id,owner_id,entity_kind,entity_id,revision,action,changed_fields) VALUES(?,?,?,?,?,?,?)',
                    (str(uuid4()), self.owner_id, 'media_clips', clip_id, revision, 'review', json.dumps(list(details))),
                )
            return {'clip_id': clip_id, 'revision': revision, 'review_recorded': True, 'organizer_status': 'unknown', 'rights_changed': False}

    def read_preview(self, asset_id, *, offset, length):
        if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= _PREVIEW_LIMIT:
            raise ManagementError(422, 'preview_range', 'Preview ranges must be positive and bounded.')
        with self._store() as store:
            row = store.conn.execute('SELECT root_id,relative_path,byte_size,state FROM media_assets WHERE owner_id=? AND id=?', (self.owner_id, str(UUID(str(asset_id))))).fetchone()
            if row is None:
                raise ManagementError(404, 'media_asset', 'Media asset not found.')
            if row['state'] != 'present':
                raise ManagementError(409, 'media_asset', 'Media asset is unavailable.')
            root_row = store.conn.execute('SELECT root_path,root_identity FROM media_roots WHERE owner_id=? AND id=?', (self.owner_id, row['root_id'])).fetchone()
            if root_row is None:
                raise ManagementError(404, 'media_root', 'Media root not found.')
            root = inspect_root(Path(root_row['root_path']), repository=self.repository_root)
            if root.identity != root_row['root_identity']:
                raise ManagementError(409, 'media_root', 'Media root identity changed.')
            probe = probe_regular_file_handle(root, row['relative_path'])
            if probe.status != 'present' or probe.byte_size != row['byte_size']:
                raise ManagementError(409, 'media_asset', 'Media file is missing or changed.')
            if offset >= probe.byte_size:
                raise ManagementError(416, 'preview_range', 'The requested preview range is unavailable.')
            with safe_open_read(root, Path(row['relative_path'])) as stream:
                stream.seek(offset)
                data = stream.read(min(length, probe.byte_size - offset))
            return data, probe.byte_size, 'video/mp4'

    def validate_final(self, clip_id, payload):
        clip_id = str(UUID(str(clip_id)))
        if self.final_output_root is None or not isinstance(self.output_validator, MediaOutputValidator):
            raise ManagementError(409, 'final_output_unavailable', 'A configured external-editor output folder is required.')
        token = self.tokens.resolve_token(payload['file_token'], self.owner_id, self.now())
        if token.import_root.identity != self.final_output_root.identity or not token.relative_path.lower().endswith('_final.mp4'):
            raise ManagementError(403, 'final_output', 'Choose an identified _FINAL.mp4 file from the configured editor folder.')
        with self._store() as store:
            clip = store.conn.execute('SELECT c.revision,c.start_ms,c.end_ms,f.asset_id,a.relative_path FROM media_clips c JOIN media_clip_files f ON f.owner_id=c.owner_id AND f.clip_id=c.id AND f.role=\'source\' JOIN media_assets a ON a.owner_id=f.owner_id AND a.id=f.asset_id WHERE c.owner_id=? AND c.id=?', (self.owner_id, clip_id)).fetchone()
            if clip is None:
                raise ManagementError(404, 'media_clip', 'Media clip not found.')
            if clip['revision'] != payload['expected_revision']:
                raise ManagementError(409, 'revision_conflict', 'The clip changed. Refresh before validating a final.')
            expected_name = Path(clip['relative_path']).stem + '_FINAL.mp4'
            if Path(token.relative_path).name.casefold() != expected_name.casefold():
                raise ManagementError(403, 'final_output', 'The selected _FINAL.mp4 does not belong to this clip.')
            service = self.service_factory(store)
            source_probe = service.probe.inspect(Path(store.conn.execute('SELECT root_path FROM media_roots WHERE owner_id=? AND id=?', (self.owner_id, self.root_id)).fetchone()['root_path']) / clip['relative_path'])
            validated = self.output_validator.validate(
                token.import_root.path / token.relative_path, output_root=token.import_root.path,
                expected_duration_ms=clip['end_ms'] - clip['start_ms'], source_has_audio=source_probe.has_audio,
                crop_preset_id='preserve_source', source_dimensions=(source_probe.width, source_probe.height),
            )
            details = {'validated': True, 'full_decode_ok': validated.full_decode_ok, 'sha256': validated.sha256,
                       'byte_size': validated.actual_bytes, 'duration_ms': validated.duration_ms,
                       'video_codec': validated.video_codec, 'width': validated.width, 'height': validated.height,
                       'has_audio': validated.has_audio, 'file_name': token.relative_path}
            with store.transaction():
                current = store.conn.execute('SELECT revision FROM media_clips WHERE owner_id=? AND id=?', (self.owner_id, clip_id)).fetchone()
                if current is None or current['revision'] != payload['expected_revision']:
                    raise ManagementError(409, 'revision_conflict', 'The clip changed while the final output was being validated.')
                revision = clip['revision'] + 1
                store.conn.execute('UPDATE media_clips SET revision=? WHERE owner_id=? AND id=? AND revision=?', (revision, self.owner_id, clip_id, clip['revision']))
                store.conn.execute('INSERT INTO media_decisions(id,owner_id,clip_id,kind,policy_version,outcome,details,created_at) VALUES(?,?,?,\'render\',?,?,?,?)',
                                   (str(uuid4()), self.owner_id, clip_id, 'output-validation-v1', 'validated', json.dumps(details, sort_keys=True), stamp(self.now())))
            return {'clip_id': clip_id, 'revision': revision, **details, 'relative_path': token.relative_path, 'organizer_status': 'unknown'}
