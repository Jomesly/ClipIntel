"""Media resource admission, durable job leases and source-free local import profiles."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
from uuid import UUID, uuid4

from clipintel.discovery.models import stamp, utc
from clipintel.discovery.store import DiscoveryStore
from clipintel.management.models import PermissionEvidenceInput
from clipintel.storage.inventory import MediaInventory
from clipintel.storage.paths import InspectedRoot, inspect_root
from clipintel.storage.reservations import JobLease, Reservation


def _audit_local(db, owner_id, entity_kind, entity_id, revision, action, changed_fields):
    # Purely local media actions must not bump cloud sync_config_state or enqueue sync_outbox.
    db.execute(
        'INSERT INTO audit_logs(id,owner_id,entity_kind,entity_id,revision,action,changed_fields) VALUES(?,?,?,?,?,?,?)',
        (str(uuid4()), owner_id, entity_kind, entity_id, revision, action, json.dumps(changed_fields)),
    )


class LocalProfileStore:
    """Owner-scoped local import profiles bound to verified roots and entities, without fake URLs."""

    def __init__(self, store, *, repository, visible_root=None):
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.repository = Path(repository).absolute()
        self.visible_root = Path(visible_root).absolute() if visible_root is not None else None

    def get(self, profile_id) -> dict:
        row = self.db.execute(
            'SELECT * FROM local_import_profiles WHERE owner_id=? AND id=?',
            (self.owner, str(UUID(str(profile_id)))),
        ).fetchone()
        if row is None:
            raise ValueError('Local import profile not found')
        result = dict(row)
        result['creator_ids'] = json.loads(result['creator_ids'] or '[]')
        result['active'] = bool(result['active'])
        return result

    def _check_not_overlapping_visible(self, import_resolved: Path):
        candidates = []
        if self.visible_root is not None:
            candidates.append(self.visible_root.resolve())
        for row in self.db.execute('SELECT root_path FROM media_roots WHERE owner_id=?', (self.owner,)):
            candidates.append(Path(row['root_path']).absolute().resolve())
        for vis in candidates:
            if import_resolved.is_relative_to(vis) or vis.is_relative_to(import_resolved):
                raise ValueError('Import root must be separate from any visible media library')

    def create(self, *, label, import_root_path, entity_kind, entity_id,
               creator_ids=(), attribution_kind=None, now=None) -> dict:
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 120:
            raise ValueError('Invalid local profile label')
        if entity_kind not in ('creator', 'group'):
            raise ValueError('Invalid storage owner kind')
        entity_id = str(UUID(str(entity_id)))
        inspected = inspect_root(import_root_path, repository=self.repository)
        self._check_not_overlapping_visible(inspected.path.resolve())
        clean_creators = sorted({str(UUID(str(cid))) for cid in creator_ids})
        if attribution_kind is None:
            attribution_kind = 'group' if (entity_kind == 'group' and not clean_creators) else 'creator'
        if attribution_kind not in ('creator', 'group'):
            raise ValueError('Invalid attribution kind')
        if attribution_kind == 'group' and entity_kind != 'group':
            raise ValueError('Group attribution requires a group storage owner')
        if attribution_kind == 'creator' and entity_kind == 'group' and not clean_creators:
            raise ValueError('Provide verified creator_ids or use group attribution')
        created_at = stamp(now or datetime.now(timezone.utc))
        profile_id = str(uuid4())
        with self.store.transaction():
            self._check_not_overlapping_visible(inspected.path.resolve())
            if entity_kind == 'group':
                if not self.db.execute(
                    'SELECT 1 FROM groups WHERE owner_id=? AND id=? AND active=1 AND deactivated_at IS NULL',
                    (self.owner, entity_id),
                ).fetchone():
                    raise ValueError('Storage owner group is unavailable')
            else:
                crow = self.db.execute(
                    'SELECT primary_storage_group_id FROM creators WHERE owner_id=? AND id=? AND active=1 AND deactivated_at IS NULL',
                    (self.owner, entity_id),
                ).fetchone()
                if crow is None:
                    raise ValueError('Storage owner creator is unavailable')
                if crow['primary_storage_group_id'] is not None:
                    raise ValueError('Grouped creator must use its primary storage group as storage owner')
            for cid in clean_creators:
                if not self.db.execute(
                    'SELECT 1 FROM creators WHERE owner_id=? AND id=? AND active=1 AND deactivated_at IS NULL',
                    (self.owner, cid),
                ).fetchone():
                    raise ValueError('Attributed creator is unavailable')
            self.db.execute(
                'INSERT INTO local_import_profiles('
                ' id,owner_id,label,import_root_path,import_root_identity,entity_kind,entity_id,'
                ' attribution_kind,creator_ids,active,revision,created_at'
                ') VALUES(?,?,?,?,?,?,?,?,?,1,1,?)',
                (
                    profile_id, self.owner, label.strip(), str(inspected.path), inspected.identity,
                    entity_kind, entity_id, attribution_kind, json.dumps(clean_creators), created_at,
                ),
            )
            _audit_local(self.db, self.owner, 'local_import_profiles', profile_id, 1, 'create', ['label', 'import_root_path', 'entity_id'])
        return self.get(profile_id)

    def add_evidence(self, profile_id, data, expected_revision) -> tuple[dict, str]:
        clean = PermissionEvidenceInput.model_validate(data).model_dump(mode='json')
        profile_id = str(UUID(str(profile_id)))
        evidence_id = str(uuid4())
        with self.store.transaction():
            current = self.get(profile_id)
            if type(expected_revision) is not int or current['revision'] != expected_revision:
                raise ValueError('Local profile revision conflict')
            next_revision = current['revision'] + 1
            self.db.execute(
                'UPDATE local_import_profiles SET revision=? WHERE owner_id=? AND id=?',
                (next_revision, self.owner, profile_id),
            )
            self.db.execute(
                'INSERT INTO local_profile_evidence('
                ' id,owner_id,profile_id,kind,status,mechanism,scope,evidence_reference,checked_at,expires_at,revoked_at,revision'
                ') VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    evidence_id, self.owner, profile_id, clean['kind'], clean['status'],
                    clean['mechanism'], clean['scope'], clean['evidence_reference'],
                    clean['checked_at'], clean['expires_at'], clean['revoked_at'], next_revision,
                ),
            )
            _audit_local(self.db, self.owner, 'local_import_profiles', profile_id, next_revision, 'permission', [clean['kind'], clean['status']])
        return self.get(profile_id), evidence_id

    def set_active(self, profile_id, active: bool, expected_revision: int, *, deactivate=False, now=None) -> dict:
        if type(active) is not bool or type(deactivate) is not bool:
            raise ValueError('Invalid profile state flag')
        profile_id = str(UUID(str(profile_id)))
        with self.store.transaction():
            current = self.get(profile_id)
            if type(expected_revision) is not int or current['revision'] != expected_revision:
                raise ValueError('Local profile revision conflict')
            next_revision = current['revision'] + 1
            deactivated_at = stamp(now or datetime.now(timezone.utc)) if deactivate else (None if active else current['deactivated_at'])
            self.db.execute(
                'UPDATE local_import_profiles SET active=?, deactivated_at=?, revision=? WHERE owner_id=? AND id=?',
                (int(active and not deactivate), deactivated_at, next_revision, self.owner, profile_id),
            )
            _audit_local(self.db, self.owner, 'local_import_profiles', profile_id, next_revision, 'state', ['active'])
        return self.get(profile_id)


class MediaStore:
    def __init__(self, store, root_id, *, media_budget_bytes=50_000_000_000,
                 os_headroom_bytes=20_000_000_000, free_bytes=None,
                 staging_dir=None, journal_dir=None, journal_budget_bytes=8_000_000):
        if (
            type(media_budget_bytes) is not int or media_budget_bytes <= 0
            or type(os_headroom_bytes) is not int or os_headroom_bytes < 0
            or type(journal_budget_bytes) is not int or journal_budget_bytes < 65_536
        ):
            raise ValueError('Invalid media budget')
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.root_id = str(UUID(str(root_id)))
        self.budget, self.headroom = media_budget_bytes, os_headroom_bytes
        self.free = free_bytes or (lambda path: shutil.disk_usage(path).free)
        self.staging_dir = Path(staging_dir).absolute() if staging_dir is not None else None
        self.journal_dir = Path(journal_dir).absolute() if journal_dir is not None else None
        self.journal_budget = journal_budget_bytes
        self.inventory = MediaInventory(store)

    def reserve(self, job_id, max_bytes, expected_revision) -> Reservation:
        job_id = str(UUID(str(job_id)))
        if type(max_bytes) is not int or not 0 < max_bytes < 2**63 or type(expected_revision) is not int:
            raise ValueError('Invalid reservation')
        with self.store.transaction():
            job = self.db.execute('SELECT * FROM media_jobs WHERE owner_id=? AND id=?', (self.owner, job_id)).fetchone()
            root = self.db.execute('SELECT * FROM media_roots WHERE owner_id=? AND id=?', (self.owner, self.root_id)).fetchone()
            if job is None or root is None or job['revision'] != expected_revision or job['state'] not in ('queued', 'running'):
                raise ValueError('Media job/root revision is unavailable')
            inspected = InspectedRoot(Path(root['root_path']), root['root_identity'])
            inspected.revalidate()
            row = self.db.execute('SELECT * FROM media_reservations WHERE owner_id=? AND job_id=?', (self.owner, job_id)).fetchone()
            if row and row['state'] == 'reserved':
                if row['max_bytes'] != max_bytes or row['root_id'] != self.root_id:
                    raise ValueError('Reservation input/state conflict')
                return Reservation(row['id'], job_id, self.root_id, max_bytes, row['state'], row['used_bytes'])
            if row and row['state'] == 'committed':
                raise ValueError('Reservation already committed')
            staging = self.inventory.staging_bytes(self.staging_dir)
            journal_bytes = self.inventory.external_journal_bytes(self.journal_dir)
            if journal_bytes > self.journal_budget:
                raise ValueError('External media journal budget exhausted; intake paused')
            if self.inventory.stored_bytes() + self.inventory.reserved_bytes() + staging + max_bytes > self.budget:
                raise ValueError('Media budget exhausted; intake paused')
            volume = inspected.path.stat().st_dev
            volume_reserved = 0
            for other in self.db.execute(
                "SELECT r.root_path,r.root_identity,COALESCE(sum(x.max_bytes),0) AS reserved "
                "FROM media_roots r JOIN media_reservations x ON x.owner_id=r.owner_id AND x.root_id=r.id "
                "WHERE r.owner_id=? AND x.state='reserved' GROUP BY r.id",
                (self.owner,),
            ):
                other_root = InspectedRoot(Path(other['root_path']), other['root_identity'])
                other_root.revalidate()
                if other_root.path.stat().st_dev == volume:
                    volume_reserved += other['reserved']
            free = self.free(inspected.path)
            if type(free) is not int or free < self.headroom + volume_reserved + max_bytes:
                raise ValueError('Disk headroom exhausted; intake paused')
            # Charge external journal bytes against metadata/WAL/backup reserve so metadata growth stays bounded.
            DiscoveryStore(self.store).capacity(reservation=65_536 + journal_bytes)
            reservation = str(uuid4())
            if row and row['state'] == 'released':
                self.db.execute(
                    "UPDATE media_reservations SET id=?, root_id=?, max_bytes=?, used_bytes=0, state='reserved' "
                    "WHERE owner_id=? AND job_id=?",
                    (reservation, self.root_id, max_bytes, self.owner, job_id),
                )
            else:
                self.db.execute(
                    'INSERT INTO media_reservations(id,owner_id,job_id,root_id,max_bytes) VALUES(?,?,?,?,?)',
                    (reservation, self.owner, job_id, self.root_id, max_bytes),
                )
            return Reservation(reservation, job_id, self.root_id, max_bytes, 'reserved', 0)

    def commit_reservation(self, reservation_id, actual_bytes) -> Reservation:
        reservation_id = str(UUID(str(reservation_id)))
        if type(actual_bytes) is not int or actual_bytes <= 0:
            raise ValueError('Invalid actual bytes for reservation commit')
        with self.store.transaction():
            row = self.db.execute(
                'SELECT * FROM media_reservations WHERE owner_id=? AND id=?',
                (self.owner, reservation_id),
            ).fetchone()
            if row is None or row['state'] != 'reserved':
                raise ValueError('Reservation is not active')
            if actual_bytes > row['max_bytes']:
                raise ValueError('Actual bytes exceeds reserved ceiling')
            self.db.execute(
                "UPDATE media_reservations SET state='committed', used_bytes=? WHERE owner_id=? AND id=?",
                (actual_bytes, self.owner, reservation_id),
            )
            return Reservation(row['id'], row['job_id'], row['root_id'], row['max_bytes'], 'committed', actual_bytes)

    def release_reservation(self, reservation_id) -> Reservation:
        reservation_id = str(UUID(str(reservation_id)))
        with self.store.transaction():
            row = self.db.execute(
                'SELECT * FROM media_reservations WHERE owner_id=? AND id=?',
                (self.owner, reservation_id),
            ).fetchone()
            if row is None:
                raise ValueError('Reservation not found')
            if row['state'] == 'committed':
                raise ValueError('Committed reservation cannot be released')
            if row['state'] != 'released':
                self.db.execute(
                    "UPDATE media_reservations SET state='released' WHERE owner_id=? AND id=?",
                    (self.owner, reservation_id),
                )
            return Reservation(row['id'], row['job_id'], row['root_id'], row['max_bytes'], 'released', row['used_bytes'])

    def claim_job(self, job_id, lease_owner, now, *, lease_seconds=300) -> JobLease:
        job_id = str(UUID(str(job_id)))
        if not isinstance(lease_owner, str) or not 1 <= len(lease_owner.strip()) <= 120:
            raise ValueError('Invalid lease owner')
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError('Invalid lease duration')
        current = utc(now)
        until = stamp(current + timedelta(seconds=lease_seconds))
        with self.store.transaction():
            job = self.db.execute('SELECT * FROM media_jobs WHERE owner_id=? AND id=?', (self.owner, job_id)).fetchone()
            if job is None or job['state'] not in ('queued', 'running', 'failed', 'cancelled'):
                raise ValueError('Media job is not claimable')
            if job['state'] == 'running' and job['lease_until'] and utc(job['lease_until']) > current:
                raise ValueError('Media job is actively leased')
            if job['attempts'] >= 5:
                raise ValueError('Media job reached maximum retry attempts')
            next_attempts = job['attempts'] + 1
            next_fence = job['fence'] + 1
            next_revision = job['revision'] + 1
            self.db.execute(
                "UPDATE media_jobs SET state='running', attempts=?, fence=?, lease_owner=?, lease_until=?, error_code=NULL, revision=? "
                "WHERE owner_id=? AND id=?",
                (next_attempts, next_fence, lease_owner.strip(), until, next_revision, self.owner, job_id),
            )
            return JobLease(job_id, lease_owner.strip(), next_fence, next_attempts, until, next_revision)

    def assert_lease_active(self, job_id, lease_owner, fence, now):
        job_id = str(UUID(str(job_id)))
        if not isinstance(lease_owner, str) or not 1 <= len(lease_owner.strip()) <= 120:
            raise ValueError('Invalid lease owner')
        if type(fence) is not int or fence < 1:
            raise ValueError('Invalid job lease fence')
        current = utc(now)
        job = self.db.execute('SELECT state,lease_owner,fence,lease_until FROM media_jobs WHERE owner_id=? AND id=?', (self.owner, job_id)).fetchone()
        if job is None or job['state'] != 'running' or job['lease_owner'] != lease_owner.strip() or job['fence'] != fence:
            raise ValueError('Job lease fence mismatch')
        if not job['lease_until'] or utc(job['lease_until']) <= current:
            raise ValueError('Job lease expired')

    def reclaim_expired_leases(self, now) -> int:
        """Fail expired running leases and release their abandoned byte reservations without touching files."""
        current = utc(now)
        reclaimed = 0
        with self.store.transaction():
            rows = self.db.execute(
                "SELECT id, lease_until FROM media_jobs WHERE owner_id=? AND state='running'",
                (self.owner,),
            ).fetchall()
            for row in rows:
                if row['lease_until'] is None or utc(row['lease_until']) <= current:
                    self.db.execute(
                        "UPDATE media_jobs SET state='failed', lease_owner=NULL, lease_until=NULL, "
                        "error_code='lease_expired', revision=revision+1 WHERE owner_id=? AND id=?",
                        (self.owner, row['id']),
                    )
                    self.db.execute(
                        "UPDATE media_reservations SET state='released' WHERE owner_id=? AND job_id=? AND state='reserved'",
                        (self.owner, row['id']),
                    )
                    reclaimed += 1
        return reclaimed

    def renew_lease(self, job_id, lease_owner, fence, now, *, lease_seconds=300) -> JobLease:
        job_id = str(UUID(str(job_id)))
        if not isinstance(lease_owner, str) or not 1 <= len(lease_owner.strip()) <= 120:
            raise ValueError('Invalid lease owner')
        if type(fence) is not int or fence < 1:
            raise ValueError('Invalid job lease fence')
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError('Invalid lease duration')
        current = utc(now)
        until = stamp(current + timedelta(seconds=lease_seconds))
        clean_owner = lease_owner.strip()
        with self.store.transaction():
            job = self.db.execute('SELECT * FROM media_jobs WHERE owner_id=? AND id=?', (self.owner, job_id)).fetchone()
            if job is None or job['state'] != 'running' or job['lease_owner'] != clean_owner or job['fence'] != fence:
                raise ValueError('Job lease fence mismatch')
            if not job['lease_until'] or utc(job['lease_until']) <= current:
                raise ValueError('Job lease expired')
            next_revision = job['revision'] + 1
            self.db.execute(
                'UPDATE media_jobs SET lease_until=?, revision=? WHERE owner_id=? AND id=?',
                (until, next_revision, self.owner, job_id),
            )
            return JobLease(job_id, clean_owner, fence, job['attempts'], until, next_revision)

    def finish_job(self, job_id, lease_owner, fence, state, now, *, error_code=None, result_json=None) -> dict:
        job_id = str(UUID(str(job_id)))
        if not isinstance(lease_owner, str) or not 1 <= len(lease_owner.strip()) <= 120:
            raise ValueError('Invalid lease owner')
        if type(fence) is not int or fence < 1:
            raise ValueError('Invalid job lease fence')
        if state not in ('queued', 'paused', 'succeeded', 'failed', 'cancelled'):
            raise ValueError('Invalid target job state')
        current = utc(now)
        clean_owner = lease_owner.strip()
        with self.store.transaction():
            job = self.db.execute('SELECT * FROM media_jobs WHERE owner_id=? AND id=?', (self.owner, job_id)).fetchone()
            if job is None or job['state'] != 'running' or job['lease_owner'] != clean_owner or job['fence'] != fence:
                raise ValueError('Job lease fence mismatch')
            if not job['lease_until'] or utc(job['lease_until']) <= current:
                raise ValueError('Job lease expired')
            next_revision = job['revision'] + 1
            self.db.execute(
                'UPDATE media_jobs SET state=?, lease_owner=NULL, lease_until=NULL, error_code=?, '
                'result_json=COALESCE(?, result_json), revision=? WHERE owner_id=? AND id=?',
                (state, error_code, result_json, next_revision, self.owner, job_id),
            )
            if state in ('failed', 'cancelled'):
                self.db.execute(
                    "UPDATE media_reservations SET state='released' WHERE owner_id=? AND job_id=? AND state='reserved'",
                    (self.owner, job_id),
                )
            return dict(self.db.execute('SELECT * FROM media_jobs WHERE owner_id=? AND id=?', (self.owner, job_id)).fetchone())
