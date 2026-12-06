"""Small protected SQLite authority OUTSIDE app-DB restores, local files only.

This journal authorizes no deletion or restoration. It remembers externally
observed deletions/protection, tracks pending promotions and approved
restorations, and fences publication/folder preparation against stale databases.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from uuid import UUID, uuid4

from clipintel.security import protect_directory
from .paths import validate_visible_relative_path


@dataclass(frozen=True)
class RecoveryDecision:
    ready: bool
    reason: str
    generation: int | None = None


class MediaJournal:
    def __init__(self, protected_app_data_path, owner_id, inspected_root, *, journal_id=None, budget_bytes=8_000_000):
        self.directory = protect_directory(Path(protected_app_data_path))
        self.owner = str(UUID(str(owner_id)))
        # Reopening existing history requires the identity pinned in the app DB.
        self.journal_id = str(UUID(str(journal_id))) if journal_id else str(uuid4())
        self.root = inspected_root
        if self.directory.resolve().is_relative_to(self.root.path.resolve()) or self.root.path.resolve().is_relative_to(self.directory.resolve()):
            raise ValueError('Media journal must be separate from the visible library')
        self.path = self.directory / 'media-recovery.sqlite3'
        if type(budget_bytes) is not int or budget_bytes < 65_536:
            raise ValueError('Invalid media journal budget')
        self.budget = budget_bytes
        self._harden_existing_files()

    def _harden_existing_files(self):
        """Strip explicit broad DACLs from any restored media-recovery.sqlite3* files on Windows."""
        for suffix in ('', '-journal', '-wal', '-shm'):
            candidate = self.path if not suffix else self.path.with_name(self.path.name + suffix)
            if candidate.is_symlink() or candidate.is_junction():
                raise ValueError('Linked media journal file is not allowed')
            if candidate.exists() and getattr(candidate.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError('Linked media journal file is not allowed')
        if os.name == 'nt' and self.path.exists():
            import csv
            import subprocess
            from clipintel.security import protect_acl
            result = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True, text=True, check=True)
            sid = next(csv.reader([result.stdout.strip()]))[1]
            for suffix in ('', '-journal', '-wal', '-shm'):
                candidate = self.path if not suffix else self.path.with_name(self.path.name + suffix)
                if candidate.exists():
                    protect_acl(candidate, sid)

    def _check_paths_safe(self):
        for part in (self.path, *self.path.parents):
            try:
                info = part.lstat()
            except OSError:
                raise ValueError('Media journal path is unavailable') from None
            if part.is_symlink() or part.is_junction() or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError('Media journal is missing or linked; explicit recovery required')
        for suffix in ('-journal', '-wal', '-shm'):
            sidecar = self.path.with_name(self.path.name + suffix)
            if sidecar.is_symlink() or sidecar.is_junction():
                raise ValueError('Linked media journal sidecar is not allowed')
            if sidecar.exists() and getattr(sidecar.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError('Linked media journal sidecar is not allowed')

    def _connect(self):
        if not self.path.is_file():
            raise ValueError('Media journal is missing or linked; explicit recovery required')
        self._check_paths_safe()
        if self.byte_usage() > self.budget:
            raise ValueError('Media journal budget exhausted')
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, isolation_level=None, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def byte_usage(self) -> int:
        total = 0
        for suffix in ('', '-journal', '-wal', '-shm'):
            candidate = self.path if not suffix else self.path.with_name(self.path.name + suffix)
            if candidate.is_symlink() or candidate.is_junction():
                raise ValueError('Linked media journal file is not allowed')
            if candidate.exists():
                info = candidate.lstat()
                if getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError('Linked media journal file is not allowed')
                total += info.st_size
        return total

    @staticmethod
    def _has_table(db, name: str) -> bool:
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    @staticmethod
    def _state_digest(db, *, identity: dict) -> str:
        state = [tuple(r) for r in db.execute('SELECT kind,key,deleted,protected,generation FROM media_state ORDER BY kind,key')]
        pending = [
            tuple(r) for r in db.execute(
                'SELECT promotion_id,asset_key,date_key,relative_path,sha256,byte_size,created_generation '
                'FROM pending_promotions ORDER BY promotion_id'
            )
        ] if MediaJournal._has_table(db, 'pending_promotions') else []
        restorations = [
            tuple(r) for r in db.execute(
                'SELECT generation,kind,key,approval_reference,evidence_ids '
                'FROM restorations ORDER BY generation'
            )
        ] if MediaJournal._has_table(db, 'restorations') else []
        payload = {
            'identity': [
                identity['version'], identity['owner_id'], identity['root_identity'],
                identity['journal_id'], identity['generation'], identity['last_promotion_generation'],
            ],
            'state': state,
            'pending': pending,
            'restorations': restorations,
        }
        return hashlib.sha256(json.dumps(payload, separators=(',', ':')).encode()).hexdigest()

    def _meta(self, db):
        self.root.revalidate()
        row = db.execute('SELECT * FROM journal_identity WHERE singleton=1').fetchone()
        if row is None or row['version'] != 1 or row['owner_id'] != self.owner or row['root_identity'] != self.root.identity or row['journal_id'] != self.journal_id:
            raise ValueError('Invalid media journal identity')
        max_state = db.execute('SELECT COALESCE(max(generation),0) FROM media_state').fetchone()[0]
        max_pending = (
            db.execute('SELECT COALESCE(max(created_generation),0) FROM pending_promotions').fetchone()[0]
            if self._has_table(db, 'pending_promotions') else 0
        )
        max_restore = (
            db.execute('SELECT COALESCE(max(generation),0) FROM restorations').fetchone()[0]
            if self._has_table(db, 'restorations') else 0
        )
        last_promo = row['last_promotion_generation'] if 'last_promotion_generation' in row.keys() else 0
        if max(max_state, max_pending, max_restore, last_promo) != row['generation']:
            raise ValueError('Incomplete media journal history')
        ident = {
            'version': row['version'], 'owner_id': row['owner_id'], 'root_identity': row['root_identity'],
            'journal_id': row['journal_id'], 'generation': row['generation'], 'last_promotion_generation': last_promo,
        }
        if row['state_digest'] != self._state_digest(db, identity=ident):
            raise ValueError('Media journal state integrity failed')
        return row

    def initialize_new(self, *, confirmed_new=False):
        if confirmed_new is not True:
            raise ValueError('Explicit new-root confirmation required')
        self.root.revalidate()
        try:
            with self.path.open('xb'):
                pass
        except FileExistsError:
            raise ValueError('Existing media history cannot be reset') from None
        with closing(self._connect()) as db:
            db.executescript(
                'BEGIN IMMEDIATE;'
                'CREATE TABLE journal_identity('
                ' singleton INTEGER PRIMARY KEY CHECK(singleton=1),'
                ' version INTEGER NOT NULL,'
                ' owner_id TEXT NOT NULL,'
                ' root_identity TEXT NOT NULL,'
                ' journal_id TEXT NOT NULL,'
                ' generation INTEGER NOT NULL CHECK(generation>=0),'
                ' last_promotion_generation INTEGER NOT NULL DEFAULT 0 CHECK(last_promotion_generation>=0),'
                ' state_digest TEXT NOT NULL'
                ');'
                'CREATE TABLE media_state('
                ' kind TEXT NOT NULL,'
                ' key TEXT NOT NULL,'
                ' deleted INTEGER NOT NULL CHECK(deleted IN (0,1)),'
                ' protected INTEGER NOT NULL CHECK(protected IN (0,1)),'
                ' generation INTEGER NOT NULL CHECK(generation>0),'
                ' PRIMARY KEY(kind,key)'
                ');'
                'CREATE TABLE pending_promotions('
                ' promotion_id TEXT PRIMARY KEY,'
                ' asset_key TEXT NOT NULL,'
                ' date_key TEXT NOT NULL,'
                ' relative_path TEXT NOT NULL,'
                ' sha256 TEXT NOT NULL,'
                ' byte_size INTEGER NOT NULL CHECK(byte_size>0),'
                ' created_generation INTEGER NOT NULL CHECK(created_generation>0)'
                ');'
                'CREATE TABLE restorations('
                ' generation INTEGER PRIMARY KEY CHECK(generation>0),'
                ' kind TEXT NOT NULL CHECK(kind IN (\'asset\',\'date\')),'
                ' key TEXT NOT NULL,'
                ' approval_reference TEXT NOT NULL,'
                ' evidence_ids TEXT NOT NULL'
                ');'
            )
            ident = {
                'version': 1, 'owner_id': self.owner, 'root_identity': self.root.identity,
                'journal_id': self.journal_id, 'generation': 0, 'last_promotion_generation': 0,
            }
            db.execute(
                'INSERT INTO journal_identity VALUES(1,1,?,?,?,0,0,?)',
                (self.owner, self.root.identity, self.journal_id, self._state_digest(db, identity=ident)),
            )
            db.commit()

    def _check_budget(self, db):
        used = db.execute('PRAGMA page_count').fetchone()[0] * db.execute('PRAGMA page_size').fetchone()[0]
        if used + 65_536 > self.budget:
            raise ValueError('Media history budget exhausted; writes paused')

    def _update_identity(self, db, row, *, next_generation: int, next_last_promo: int | None = None):
        last_promo = row['last_promotion_generation'] if next_last_promo is None else next_last_promo
        ident = {
            'version': row['version'], 'owner_id': row['owner_id'], 'root_identity': row['root_identity'],
            'journal_id': row['journal_id'], 'generation': next_generation, 'last_promotion_generation': last_promo,
        }
        digest = self._state_digest(db, identity=ident)
        db.execute(
            'UPDATE journal_identity SET generation=?, last_promotion_generation=?, state_digest=? WHERE singleton=1',
            (next_generation, last_promo, digest),
        )

    def reconcile(self, database_generation, root_identity) -> RecoveryDecision:
        try:
            with closing(self._connect()) as db:
                row = self._meta(db)
                if type(database_generation) is not int or database_generation < 0 or root_identity != self.root.identity:
                    return RecoveryDecision(False, 'root_or_generation_invalid')
                if self._has_table(db, 'pending_promotions') and db.execute('SELECT 1 FROM pending_promotions LIMIT 1').fetchone():
                    return RecoveryDecision(False, 'pending_promotion_requires_reconciliation', row['generation'])
                if database_generation != row['generation']:
                    return RecoveryDecision(False, 'database_or_journal_restore_requires_reconciliation', row['generation'])
                return RecoveryDecision(True, 'current', row['generation'])
        except (OSError, ValueError, sqlite3.Error):
            return RecoveryDecision(False, 'history_or_root_unavailable')

    def snapshot(self) -> dict:
        with closing(self._connect()) as db:
            row = self._meta(db)
            states = [dict(r) for r in db.execute('SELECT kind,key,deleted,protected,generation FROM media_state ORDER BY kind,key')]
            pending = (
                [dict(r) for r in db.execute('SELECT * FROM pending_promotions ORDER BY created_generation,promotion_id')]
                if self._has_table(db, 'pending_promotions') else []
            )
            restorations = (
                [dict(r) for r in db.execute('SELECT * FROM restorations ORDER BY generation')]
                if self._has_table(db, 'restorations') else []
            )
            return {
                'generation': row['generation'],
                'root_identity': row['root_identity'],
                'journal_id': row['journal_id'],
                'media_state': states,
                'pending_promotions': pending,
                'restorations': restorations,
            }

    def pending_promotions(self) -> list[dict]:
        return self.snapshot()['pending_promotions']

    @staticmethod
    def _key(kind, key):
        if kind == 'asset':
            return str(UUID(key))
        elif kind == 'date':
            parts = key.split('/')
            if len(parts) != 2:
                raise ValueError('Invalid date identity')
            if date.fromisoformat(parts[1]).isoformat() != parts[1]:
                raise ValueError('Invalid date identity')
            return str(UUID(parts[0])) + '/' + parts[1]
        else:
            raise ValueError('Invalid media state kind')

    @contextmanager
    def _fence(self, generation, root_identity):
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                row = self._meta(db)
                if type(generation) is not int or generation != row['generation'] or root_identity != row['root_identity']:
                    raise ValueError('Media history changed; reconcile before writing')
                yield db, row
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def _record(self, kind, key, generation, *, delete=False, protect=None):
        key = self._key(kind, key)
        with self._fence(generation, self.root.identity) as (db, meta):
            row = db.execute('SELECT * FROM media_state WHERE kind=? AND key=?', (kind, key)).fetchone()
            self._check_budget(db)
            deleted = int(delete or bool(row and row['deleted']))
            protected = int(protect if protect is not None else bool(row and row['protected']))
            next_generation = meta['generation'] + 1
            db.execute(
                'INSERT INTO media_state VALUES(?,?,?,?,?) '
                'ON CONFLICT(kind,key) DO UPDATE SET deleted=excluded.deleted,protected=excluded.protected,generation=excluded.generation',
                (kind, key, deleted, protected, next_generation),
            )
            self._update_identity(db, meta, next_generation=next_generation)
            return next_generation

    def record_tombstone(self, kind, key, expected_generation):
        return self._record(kind, key, expected_generation, delete=True)

    def record_protection(self, asset_key, protected, expected_generation):
        if type(protected) is not bool:
            raise ValueError('Invalid protection state')
        return self._record('asset', asset_key, expected_generation, protect=protected)

    def record_restoration(self, kind, key, expected_generation, *, approved=False, approval_reference='', evidence_ids=()):
        if approved is not True or not isinstance(approval_reference, str) or not approval_reference.strip():
            raise ValueError('Explicit user approval and reference are required for restoration')
        ref = approval_reference.strip()
        if len(ref) > 500 or any(ord(ch) < 32 for ch in ref):
            raise ValueError('Invalid restoration approval reference')
        if not evidence_ids:
            raise ValueError('Current verified evidence IDs are required for restoration')
        clean_evidence = tuple(str(UUID(str(eid))) for eid in evidence_ids)
        key = self._key(kind, key)
        with self._fence(expected_generation, self.root.identity) as (db, meta):
            self._check_budget(db)
            row = db.execute('SELECT * FROM media_state WHERE kind=? AND key=?', (kind, key)).fetchone()
            if row is None or not row['deleted']:
                raise ValueError('Target is not currently tombstoned')
            next_generation = meta['generation'] + 1
            db.execute(
                'UPDATE media_state SET deleted=0, generation=? WHERE kind=? AND key=?',
                (next_generation, kind, key),
            )
            db.execute(
                'INSERT INTO restorations(generation,kind,key,approval_reference,evidence_ids) VALUES(?,?,?,?,?)',
                (next_generation, kind, key, ref, json.dumps(clean_evidence)),
            )
            self._update_identity(db, meta, next_generation=next_generation)
            return next_generation

    def prepare_promotion(self, promotion_id, database_generation, root_identity, *,
                          asset_key, date_key, relative_path, sha256, byte_size) -> int:
        promotion_id = str(UUID(str(promotion_id)))
        asset_key = self._key('asset', asset_key)
        date_key = self._key('date', date_key)
        parts = validate_visible_relative_path(relative_path)
        if parts[1] != date_key.split('/')[1]:
            raise ValueError('Promotion date_key must match destination date folder')
        canonical_rel = '/'.join(parts)
        if not isinstance(sha256, str) or len(sha256) != 64 or any(c not in '0123456789abcdef' for c in sha256):
            raise ValueError('Invalid promotion sha256')
        if type(byte_size) is not int or byte_size <= 0:
            raise ValueError('Invalid promotion byte_size')
        with self._fence(database_generation, root_identity) as (db, meta):
            self._check_budget(db)
            if db.execute('SELECT 1 FROM pending_promotions LIMIT 1').fetchone():
                raise ValueError('Media journal already has a pending promotion; reconcile first')
            if db.execute(
                "SELECT 1 FROM media_state WHERE deleted=1 AND ((kind='asset' AND key=?) OR (kind='date' AND key=?))",
                (asset_key, date_key),
            ).fetchone():
                raise ValueError('Media/date was deleted; explicit restoration is required')
            next_generation = meta['generation'] + 1
            db.execute(
                'INSERT INTO pending_promotions(promotion_id,asset_key,date_key,relative_path,sha256,byte_size,created_generation) '
                'VALUES(?,?,?,?,?,?,?)',
                (promotion_id, asset_key, date_key, canonical_rel, sha256, byte_size, next_generation),
            )
            self._update_identity(db, meta, next_generation=next_generation, next_last_promo=next_generation)
            return next_generation

    def _finish_promotion(self, promotion_id, expected_generation, root_identity) -> int:
        promotion_id = str(UUID(str(promotion_id)))
        with self._fence(expected_generation, root_identity) as (db, meta):
            row = db.execute('SELECT 1 FROM pending_promotions WHERE promotion_id=?', (promotion_id,)).fetchone()
            if row is None:
                raise ValueError('Pending promotion not found')
            next_generation = meta['generation'] + 1
            db.execute('DELETE FROM pending_promotions WHERE promotion_id=?', (promotion_id,))
            self._update_identity(db, meta, next_generation=next_generation, next_last_promo=next_generation)
            return next_generation

    def complete_promotion(self, promotion_id, expected_generation, root_identity) -> int:
        return self._finish_promotion(promotion_id, expected_generation, root_identity)

    def abort_promotion(self, promotion_id, expected_generation, root_identity) -> int:
        return self._finish_promotion(promotion_id, expected_generation, root_identity)

    def _state(self, kind, key, field):
        key = self._key(kind, key)
        with closing(self._connect()) as db:
            self._meta(db)
            row = db.execute('SELECT * FROM media_state WHERE kind=? AND key=?', (kind, key)).fetchone()
            return bool(row and row[field])

    def is_deleted(self, kind, key):
        return self._state(kind, key, 'deleted')

    def is_protected(self, asset_key):
        return self._state('asset', asset_key, 'protected')

    @contextmanager
    def publication_fence(self, database_generation, root_identity, *, asset_key, date_key):
        asset_key = self._key('asset', asset_key)
        date_key = self._key('date', date_key)
        with self._fence(database_generation, root_identity) as (db, meta):
            if self._has_table(db, 'pending_promotions') and db.execute('SELECT 1 FROM pending_promotions LIMIT 1').fetchone():
                raise ValueError('Media journal has pending promotion; reconcile before writing')
            if db.execute(
                "SELECT 1 FROM media_state WHERE deleted=1 AND ((kind='asset' AND key=?) OR (kind='date' AND key=?))",
                (asset_key, date_key),
            ).fetchone():
                raise ValueError('Media/date was deleted; explicit restoration is required')
            yield meta['generation']

    @contextmanager
    def date_preparation_fence(self, database_generation, root_identity, *, date_key):
        """Serialize daily folder preparation against concurrent date tombstones."""
        date_key = self._key('date', date_key)
        with self._fence(database_generation, root_identity) as (db, meta):
            if self._has_table(db, 'pending_promotions') and db.execute('SELECT 1 FROM pending_promotions LIMIT 1').fetchone():
                raise ValueError('Media journal has pending promotion; reconcile before writing')
            row = db.execute("SELECT deleted FROM media_state WHERE kind='date' AND key=?", (date_key,)).fetchone()
            yield bool(row and row['deleted']), meta['generation']
