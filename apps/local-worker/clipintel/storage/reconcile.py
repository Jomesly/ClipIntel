"""Authoritative reconciliation between appDB, external MediaJournal and verified filesystem."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from clipintel.acquisition.models import AcquisitionRequest
from clipintel.acquisition.policy import AcquisitionPolicy, StorageOwnerResolver
from clipintel.discovery.models import utc
from .journal import MediaJournal, RecoveryDecision
from .paths import (
    InspectedRoot,
    ensure_safe_subdirectories,
    inspect_root,
    probe_directory_handle,
    probe_regular_file_handle,
    safe_open_read,
    split_safe_relative,
    verify_directory_handle,
)

_MANILA = ZoneInfo('Asia/Manila')


@dataclass(frozen=True)
class ReconcileReport:
    ready: bool
    reason: str
    generation: int | None
    tombstoned_assets: tuple[str, ...] = ()
    tombstoned_dates: tuple[str, ...] = ()
    aborted_promotions: tuple[str, ...] = ()
    completed_promotions: tuple[str, ...] = ()
    unresolved_promotions: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanReport:
    generation: int
    newly_missing_assets: tuple[str, ...] = ()
    missing_protected_assets: tuple[str, ...] = ()
    newly_tombstoned_dates: tuple[str, ...] = ()
    locked_assets: tuple[str, ...] = ()


class MediaReconciler:
    def __init__(self, store, root_id, journal: MediaJournal, *, repository_root=None):
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.root_id = str(UUID(str(root_id)))
        self.journal = journal
        self.repository_root = Path(repository_root) if repository_root is not None else Path(__file__).resolve().parents[4]

    def _audit_local(self, entity_kind, entity_id, revision, action, changed_fields):
        # Local-only media actions never bump cloud sync_config_state or enqueue sync_outbox.
        self.db.execute(
            'INSERT INTO audit_logs(id,owner_id,entity_kind,entity_id,revision,action,changed_fields) VALUES(?,?,?,?,?,?,?)',
            (str(uuid4()), self.owner, entity_kind, entity_id, revision, action, json.dumps(changed_fields)),
        )

    def _root_row(self):
        row = self.db.execute('SELECT * FROM media_roots WHERE owner_id=? AND id=?', (self.owner, self.root_id)).fetchone()
        if row is None:
            raise ValueError('Media root not registered for this owner')
        return row

    def _inspected_root(self, row) -> InspectedRoot:
        inspected = inspect_root(Path(row['root_path']), repository=self.repository_root)
        if inspected.identity != row['root_identity']:
            raise ValueError('Media root identity mismatch')
        return inspected

    def check_ready(self) -> RecoveryDecision:
        try:
            row = self._root_row()
            inspected = self._inspected_root(row)
            if row['journal_id'] != self.journal.journal_id:
                return RecoveryDecision(False, 'journal_identity_mismatch')
            return self.journal.reconcile(row['journal_generation'], inspected.identity)
        except (OSError, ValueError):
            return RecoveryDecision(False, 'history_or_root_unavailable')

    @staticmethod
    def _file_sha256(inspected: InspectedRoot, relative_path: str) -> str | None:
        probe = probe_regular_file_handle(inspected, relative_path)
        if probe.status != 'present':
            return None
        with safe_open_read(inspected, relative_path) as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest()

    def _advance_root_generation_cas(self, expected_prior_gen: int, next_gen: int):
        cur = self.db.execute(
            'UPDATE media_roots SET journal_generation=?, revision=revision+1 '
            'WHERE owner_id=? AND id=? AND journal_generation=?',
            (next_gen, self.owner, self.root_id, expected_prior_gen),
        )
        if cur.rowcount != 1:
            raise ValueError('Media root generation changed concurrently; reconcile required')

    def reconcile_database(self) -> ReconcileReport:
        """Pull authoritative journal tombstones/protection into appDB and resolve pending promotions."""
        try:
            row = self._root_row()
            inspected = self._inspected_root(row)
            if row['journal_id'] != self.journal.journal_id:
                return ReconcileReport(False, 'journal_identity_mismatch', None)
            snap = self.journal.snapshot()
        except Exception:
            return ReconcileReport(False, 'history_or_root_unavailable', None)

        db_gen = row['journal_generation']
        journal_gen = snap['generation']
        if db_gen > journal_gen:
            return ReconcileReport(False, 'journal_older_than_database', journal_gen)

        aborted, completed, unresolved = [], [], []
        current_gen = journal_gen

        for promo in snap['pending_promotions']:
            promo_id = promo['promotion_id']
            rel = promo['relative_path']
            expected_sha = promo['sha256']
            expected_size = promo['byte_size']
            asset_key = promo['asset_key']
            try:
                probe = probe_regular_file_handle(inspected, rel)
            except ValueError:
                unresolved.append(promo_id)
                continue
            disk_sha = None
            if probe.status == 'present':
                try:
                    with safe_open_read(inspected, rel) as stream:
                        disk_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
                except (OSError, ValueError):
                    unresolved.append(promo_id)
                    continue
            elif probe.status == 'locked':
                unresolved.append(promo_id)
                continue

            db_asset = self.db.execute(
                'SELECT id,sha256,byte_size,relative_path,state,storage_scope '
                'FROM media_assets WHERE owner_id=? AND root_id=? AND id=?',
                (self.owner, self.root_id, asset_key),
            ).fetchone()

            if (db_asset is None or db_asset['state'] == 'missing') and probe.status == 'missing':
                # Crash Window A (new or explicit-restoration promotion): failed before physical placement.
                current_gen = self.journal.abort_promotion(promo_id, current_gen, inspected.identity)
                aborted.append(promo_id)
            elif (
                db_asset is not None
                and probe.status == 'present'
                and probe.byte_size == expected_size
                and disk_sha == expected_sha
                and db_asset['state'] == 'present'
                and db_asset['storage_scope'] == 'visible'
                and db_asset['byte_size'] == expected_size
                and db_asset['sha256'] == expected_sha
                and db_asset['relative_path'] == rel
            ):
                # Crash Window C: appDB committed present visible asset AND disk file matches SHA-256 & size.
                current_gen = self.journal.complete_promotion(promo_id, current_gen, inspected.identity)
                completed.append(promo_id)
            else:
                # Crash Window B (file placed on disk, DB missing) or mismatch -> fail closed!
                unresolved.append(promo_id)

        if unresolved:
            return ReconcileReport(
                False,
                'pending_promotion_file_present',
                current_gen,
                aborted_promotions=tuple(aborted),
                completed_promotions=tuple(completed),
                unresolved_promotions=tuple(unresolved),
            )

        snap = self.journal.snapshot()
        current_gen = snap['generation']
        tombstoned_assets, tombstoned_dates = [], []

        with self.store.transaction():
            latest_row = self._root_row()
            if latest_row['journal_generation'] > current_gen:
                return ReconcileReport(False, 'journal_older_than_database', current_gen)
            for entry in snap['media_state']:
                kind, key, deleted, protected, entry_gen = (
                    entry['kind'], entry['key'], bool(entry['deleted']), bool(entry['protected']), entry['generation']
                )
                if deleted:
                    self.db.execute(
                        'INSERT INTO media_tombstones(owner_id,root_id,kind,target_key,generation) VALUES(?,?,?,?,?) '
                        'ON CONFLICT(owner_id,root_id,kind,target_key) DO UPDATE SET generation=excluded.generation',
                        (self.owner, self.root_id, kind, key, entry_gen),
                    )
                    if kind == 'asset':
                        tombstoned_assets.append(key)
                        self.db.execute(
                            "UPDATE media_assets SET state='missing', protected=max(protected, ?), revision=revision+1 "
                            "WHERE owner_id=? AND root_id=? AND id=? AND (state!='missing' OR protected<?)",
                            (int(protected), self.owner, self.root_id, key, int(protected)),
                        )
                    elif kind == 'date':
                        tombstoned_dates.append(key)
                else:
                    self.db.execute(
                        'DELETE FROM media_tombstones WHERE owner_id=? AND root_id=? AND kind=? AND target_key=?',
                        (self.owner, self.root_id, kind, key),
                    )
                    if kind == 'asset' and protected:
                        self.db.execute(
                            'UPDATE media_assets SET protected=1, revision=revision+1 '
                            'WHERE owner_id=? AND root_id=? AND id=? AND protected=0',
                            (self.owner, self.root_id, key),
                        )
            self._advance_root_generation_cas(latest_row['journal_generation'], current_gen)

        return ReconcileReport(
            True,
            'reconciled',
            current_gen,
            tombstoned_assets=tuple(tombstoned_assets),
            tombstoned_dates=tuple(tombstoned_dates),
            aborted_promotions=tuple(aborted),
            completed_promotions=tuple(completed),
            unresolved_promotions=(),
        )

    def scan_filesystem(self) -> ScanReport:
        """Observe externally removed visible files/date folders; never tombstones locked files or ignores junctions."""
        decision = self.check_ready()
        if not decision.ready:
            raise ValueError(f'Reconcile database and journal before filesystem scan ({decision.reason})')
        row = self._root_row()
        inspected = self._inspected_root(row)
        current_gen = row['journal_generation']

        present_rows = self.db.execute(
            "SELECT id, relative_path, protected FROM media_assets "
            "WHERE owner_id=? AND root_id=? AND state='present' AND storage_scope='visible' ORDER BY id",
            (self.owner, self.root_id),
        ).fetchall()

        newly_missing = []
        missing_protected = []
        locked_assets = []
        observed_date_dirs = set()

        for asset in present_rows:
            rel = asset['relative_path']
            parts = split_safe_relative(rel)
            if len(parts) >= 2:
                observed_date_dirs.add((parts[0], parts[1]))
            # Raises ValueError immediately on reparse/junction/root-loss (never masked as deletion!).
            probe = probe_regular_file_handle(inspected, rel)
            if probe.status == 'locked':
                locked_assets.append(asset['id'])
                continue
            if probe.status == 'missing':
                prior_gen = current_gen
                if asset['protected'] and not self.journal.is_protected(asset['id']):
                    current_gen = self.journal.record_protection(asset['id'], True, current_gen)
                current_gen = self.journal.record_tombstone('asset', asset['id'], current_gen)
                with self.store.transaction():
                    self.db.execute(
                        "UPDATE media_assets SET state='missing', revision=revision+1 WHERE owner_id=? AND root_id=? AND id=?",
                        (self.owner, self.root_id, asset['id']),
                    )
                    self.db.execute(
                        "INSERT INTO media_tombstones(owner_id,root_id,kind,target_key,generation) VALUES(?,?,'asset',?,?) "
                        "ON CONFLICT(owner_id,root_id,kind,target_key) DO UPDATE SET generation=excluded.generation",
                        (self.owner, self.root_id, asset['id'], current_gen),
                    )
                    self._advance_root_generation_cas(prior_gen, current_gen)
                newly_missing.append(asset['id'])
                if asset['protected'] or self.journal.is_protected(asset['id']):
                    missing_protected.append(asset['id'])

        # Also inspect date folders of previously missing visible assets so removing an emptied date folder
        # in Explorer still records its date tombstone (I3).
        for prev in self.db.execute(
            "SELECT relative_path FROM media_assets WHERE owner_id=? AND root_id=? AND storage_scope='visible'",
            (self.owner, self.root_id),
        ):
            parts = split_safe_relative(prev['relative_path'])
            if len(parts) >= 2:
                observed_date_dirs.add((parts[0], parts[1]))

        newly_tombstoned_dates = []
        for (storage_label, iso_date) in sorted(observed_date_dirs):
            label_row = self.db.execute(
                'SELECT entity_id FROM storage_labels WHERE owner_id=? AND label=?',
                (self.owner, storage_label),
            ).fetchone()
            if label_row is None:
                continue
            date_key = f"{label_row['entity_id']}/{iso_date}"
            if self.journal.is_deleted('date', date_key):
                continue
            # Handle-verified directory probe; raises on planted junction!
            dir_status = probe_directory_handle(inspected, (storage_label, iso_date))
            if dir_status == 'missing':
                prior_gen = current_gen
                current_gen = self.journal.record_tombstone('date', date_key, current_gen)
                with self.store.transaction():
                    self.db.execute(
                        "INSERT INTO media_tombstones(owner_id,root_id,kind,target_key,generation) VALUES(?,?,'date',?,?) "
                        "ON CONFLICT(owner_id,root_id,kind,target_key) DO UPDATE SET generation=excluded.generation",
                        (self.owner, self.root_id, date_key, current_gen),
                    )
                    self._advance_root_generation_cas(prior_gen, current_gen)
                newly_tombstoned_dates.append(date_key)

        return ScanReport(
            generation=current_gen,
            newly_missing_assets=tuple(newly_missing),
            missing_protected_assets=tuple(missing_protected),
            newly_tombstoned_dates=tuple(newly_tombstoned_dates),
            locked_assets=tuple(locked_assets),
        )

    def prepare_daily_folders(self, now_utc) -> list[Path]:
        """Prepare <StorageLabel>/<Asia/Manila YYYY-MM-DD>/{Approved,Verify} under generation fence."""
        decision = self.check_ready()
        if not decision.ready:
            raise ValueError(f'Media history is not ready for folder preparation ({decision.reason})')
        row = self._root_row()
        inspected = self._inspected_root(row)
        current_gen = row['journal_generation']
        manila_date = utc(now_utc).astimezone(_MANILA).date().isoformat()

        entities = []
        for grp in self.db.execute(
            'SELECT id, storage_label FROM groups WHERE owner_id=? AND active=1 AND deactivated_at IS NULL ORDER BY id',
            (self.owner,),
        ):
            entities.append((grp['id'], grp['storage_label']))
        for crt in self.db.execute(
            'SELECT id, storage_label FROM creators WHERE owner_id=? AND active=1 AND deactivated_at IS NULL AND primary_storage_group_id IS NULL ORDER BY id',
            (self.owner,),
        ):
            entities.append((crt['id'], crt['storage_label']))

        prepared = []
        for entity_id, storage_label in entities:
            date_key = f'{entity_id}/{manila_date}'
            if self.db.execute(
                "SELECT 1 FROM media_tombstones WHERE owner_id=? AND root_id=? AND kind='date' AND target_key=?",
                (self.owner, self.root_id, date_key),
            ).fetchone():
                continue
            with self.journal.date_preparation_fence(current_gen, inspected.identity, date_key=date_key) as (deleted, _):
                if deleted:
                    continue
                for status_folder in ('Approved', 'Verify'):
                    created = ensure_safe_subdirectories(inspected, (storage_label, manila_date, status_folder))
                    verify_directory_handle(created)
                    prepared.append(created)
        return prepared

    def _verify_restore_subject_binding(self, kind: str, canonical_key: str, request: AcquisitionRequest):
        resolver = StorageOwnerResolver(self.store)
        req_subject = ('source', str(request.source_id)) if request.source_id is not None else ('profile', str(request.local_profile_id))

        def _resolve_for_entity(entity_kind: str, entity_id: str):
            if request.source_id is not None:
                return resolver.resolve(request.source_id, primary_kind=entity_kind, primary_id=entity_id)
            return resolver.resolve_local_profile(request.local_profile_id)

        if kind == 'date':
            entity_id = canonical_key.split('/')[0]
            label_row = self.db.execute(
                'SELECT entity_kind FROM storage_labels WHERE owner_id=? AND entity_id=?',
                (self.owner, entity_id),
            ).fetchone()
            if label_row is None:
                raise ValueError('Tombstoned date entity is unavailable for subject binding')
            req_owner = _resolve_for_entity(label_row['entity_kind'], entity_id)
            if req_owner.entity_id != entity_id:
                raise ValueError('Restoration rights request does not belong to the tombstoned date entity')
            return

        # kind == 'asset': query ALL originating job subjects deterministically first so shared
        # multi-owner sources bind directly without triggering ambiguous owner resolution.
        asset_row = self.db.execute(
            'SELECT id, relative_path FROM media_assets WHERE owner_id=? AND root_id=? AND id=?',
            (self.owner, self.root_id, canonical_key),
        ).fetchone()
        if asset_row is None:
            raise ValueError('Tombstoned asset metadata is unavailable for subject binding')
        job_rows = self.db.execute(
            'SELECT DISTINCT j.source_id, j.local_profile_id FROM media_jobs j '
            'JOIN media_clips c ON c.owner_id=j.owner_id AND c.job_id=j.id '
            'LEFT JOIN media_clip_files f ON f.owner_id=c.owner_id AND f.clip_id=c.id '
            'WHERE j.owner_id=? AND (c.input_asset_id=? OR f.asset_id=?) '
            'ORDER BY j.source_id, j.local_profile_id',
            (self.owner, canonical_key, canonical_key),
        ).fetchall()
        if job_rows:
            subjects = {
                ('source', row['source_id']) if row['source_id'] else ('profile', row['local_profile_id'])
                for row in job_rows
            }
            if req_subject not in subjects:
                raise ValueError('Restoration rights request does not match the asset subject')
            return
        parts = split_safe_relative(asset_row['relative_path'])
        label_row = self.db.execute(
            'SELECT entity_kind, entity_id FROM storage_labels WHERE owner_id=? AND label=?',
            (self.owner, parts[0]),
        ).fetchone()
        if label_row is None:
            raise ValueError('Tombstoned asset storage label is unavailable for subject binding')
        req_owner = _resolve_for_entity(label_row['entity_kind'], label_row['entity_id'])
        if req_owner.label != parts[0]:
            raise ValueError('Restoration rights request does not match the asset storage owner')

    def restore_tombstone(self, kind, target_key, *, request: AcquisitionRequest, now,
                          approved=False, approval_reference='') -> int:
        """Clear a deletion tombstone ONLY with live PASS rights bound to target + explicit approval."""
        if approved is not True or not isinstance(approval_reference, str) or not approval_reference.strip():
            raise ValueError('Explicit user approval and reference are required for restoration')
        if not isinstance(request, AcquisitionRequest):
            raise ValueError('A concrete AcquisitionRequest is required for live rights evaluation')
        decision = self.check_ready()
        if not decision.ready:
            raise ValueError(f'Reconcile before restoration ({decision.reason})')
        row = self._root_row()
        prior_gen = row['journal_generation']
        canonical_key = self.journal._key(kind, target_key)
        if not self.journal.is_deleted(kind, canonical_key):
            raise ValueError('Target is not currently tombstoned')
        self._verify_restore_subject_binding(kind, canonical_key, request)

        gate = AcquisitionPolicy(self.store).evaluate(request, now)
        if gate.status != 'PASS' or not gate.evidence_ids:
            raise ValueError('Current PASS acquisition and usage rights are required before restoration')

        next_gen = self.journal.record_restoration(
            kind, canonical_key, prior_gen,
            approved=True, approval_reference=approval_reference.strip(),
            evidence_ids=gate.evidence_ids,
        )
        with self.store.transaction():
            self.db.execute(
                'DELETE FROM media_tombstones WHERE owner_id=? AND root_id=? AND kind=? AND target_key=?',
                (self.owner, self.root_id, kind, canonical_key),
            )
            self._advance_root_generation_cas(prior_gen, next_gen)
            self._audit_local('media_tombstones', canonical_key, next_gen, 'media_restore', [kind, 'approval_reference', 'evidence_ids'])
        return next_gen
