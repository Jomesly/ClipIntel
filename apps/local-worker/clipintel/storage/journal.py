"""Small protected SQLite authority OUTSIDE app-DB restores, local files only.

This journal authorizes no deletion or restoration. It remembers externally
observed deletions/protection and fences publication against stale databases.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

from clipintel.security import protect_directory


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
        self.path = self.directory/'media-recovery.sqlite3'
        if type(budget_bytes) is not int or budget_bytes < 65_536:
            raise ValueError('Invalid media journal budget')
        self.budget = budget_bytes

    def _connect(self):
        if not self.path.is_file() or self.path.is_symlink() or self.path.is_junction():
            raise ValueError('Media journal is missing or linked; explicit recovery required')
        if self.path.stat().st_size > self.budget:
            raise ValueError('Media journal budget exhausted')
        db = sqlite3.connect(self.path.as_uri()+'?mode=rw',uri=True,isolation_level=None,timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def _meta(self, db):
        self.root.revalidate()
        row = db.execute('SELECT * FROM journal_identity WHERE singleton=1').fetchone()
        if row is None or row['version'] != 1 or row['owner_id'] != self.owner or row['root_identity'] != self.root.identity or row['journal_id'] != self.journal_id:
            raise ValueError('Invalid media journal identity')
        if db.execute('SELECT COALESCE(max(generation),0) FROM media_state').fetchone()[0] != row['generation']:
            raise ValueError('Incomplete media journal history')
        if row['state_digest'] != self._state_digest(db):
            raise ValueError('Media journal state integrity failed')
        return row

    @staticmethod
    def _state_digest(db):
        state = [tuple(r) for r in db.execute('SELECT kind,key,deleted,protected,generation FROM media_state ORDER BY kind,key')]
        return hashlib.sha256(json.dumps(state,separators=(',',':')).encode()).hexdigest()

    def initialize_new(self, *, confirmed_new=False):
        if confirmed_new is not True:
            raise ValueError('Explicit new-root confirmation required')
        self.root.revalidate()
        try:
            with self.path.open('xb'):pass
        except FileExistsError:
            raise ValueError('Existing media history cannot be reset') from None
        with closing(self._connect()) as db:
            db.executescript('BEGIN IMMEDIATE; CREATE TABLE journal_identity(singleton INTEGER PRIMARY KEY CHECK(singleton=1),version INTEGER NOT NULL,owner_id TEXT NOT NULL,root_identity TEXT NOT NULL,journal_id TEXT NOT NULL,generation INTEGER NOT NULL CHECK(generation>=0),state_digest TEXT NOT NULL); CREATE TABLE media_state(kind TEXT NOT NULL,key TEXT NOT NULL,deleted INTEGER NOT NULL CHECK(deleted IN (0,1)),protected INTEGER NOT NULL CHECK(protected IN (0,1)),generation INTEGER NOT NULL CHECK(generation>0),PRIMARY KEY(kind,key));')
            db.execute('INSERT INTO journal_identity VALUES(1,1,?,?,?,0,?)',(self.owner,self.root.identity,self.journal_id,self._state_digest(db)))
            db.commit()

    def reconcile(self, database_generation, root_identity) -> RecoveryDecision:
        try:
            with closing(self._connect()) as db:
                row = self._meta(db)
                if type(database_generation) is not int or database_generation < 0 or root_identity != self.root.identity:
                    return RecoveryDecision(False,'root_or_generation_invalid')
                if database_generation != row['generation']:
                    return RecoveryDecision(False,'database_or_journal_restore_requires_reconciliation',row['generation'])
                return RecoveryDecision(True,'current',row['generation'])
        except (OSError,ValueError,sqlite3.Error):
            return RecoveryDecision(False,'history_or_root_unavailable')

    @staticmethod
    def _key(kind,key):
        if kind=='asset':
            return str(UUID(key))
        elif kind=='date':
            from datetime import date
            parts=key.split('/')
            if len(parts)!=2:raise ValueError('Invalid date identity')
            if date.fromisoformat(parts[1]).isoformat()!=parts[1]:raise ValueError('Invalid date identity')
            return str(UUID(parts[0]))+'/'+parts[1]
        else:raise ValueError('Invalid media state kind')

    @contextmanager
    def _fence(self, generation, root_identity):
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                row=self._meta(db)
                if type(generation) is not int or generation != row['generation'] or root_identity != row['root_identity']:
                    raise ValueError('Media history changed; reconcile before writing')
                yield db,row['generation']
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def _record(self,kind,key,generation,*,delete=False,protect=None):
        key=self._key(kind,key)
        with self._fence(generation,self.root.identity) as (db,current):
            row=db.execute('SELECT * FROM media_state WHERE kind=? AND key=?',(kind,key)).fetchone()
            used=db.execute('PRAGMA page_count').fetchone()[0]*db.execute('PRAGMA page_size').fetchone()[0]
            if used+65_536 > self.budget:
                raise ValueError('Media history budget exhausted; writes paused')
            deleted=int(delete or bool(row and row['deleted']))
            protected=int(protect if protect is not None else bool(row and row['protected']))
            next_generation=current+1
            db.execute('INSERT INTO media_state VALUES(?,?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET deleted=excluded.deleted,protected=excluded.protected,generation=excluded.generation',(kind,key,deleted,protected,next_generation))
            db.execute('UPDATE journal_identity SET generation=?,state_digest=? WHERE singleton=1',(next_generation,self._state_digest(db)))
            return next_generation

    def record_tombstone(self,kind,key,expected_generation):
        return self._record(kind,key,expected_generation,delete=True)

    def record_protection(self,asset_key,protected,expected_generation):
        if type(protected) is not bool:raise ValueError('Invalid protection state')
        return self._record('asset',asset_key,expected_generation,protect=protected)

    def _state(self,kind,key,field):
        key=self._key(kind,key)
        with closing(self._connect()) as db:
            self._meta(db)
            row=db.execute('SELECT * FROM media_state WHERE kind=? AND key=?',(kind,key)).fetchone()
            return bool(row and row[field])

    def is_deleted(self,kind,key):
        return self._state(kind,key,'deleted')

    def is_protected(self,asset_key):
        return self._state('asset',asset_key,'protected')

    @contextmanager
    def publication_fence(self,database_generation,root_identity,*,asset_key,date_key):
        asset_key=self._key('asset',asset_key);date_key=self._key('date',date_key)
        with self._fence(database_generation,root_identity) as (db,current):
            if db.execute("SELECT 1 FROM media_state WHERE deleted=1 AND ((kind='asset' AND key=?) OR (kind='date' AND key=?))",(asset_key,date_key)).fetchone():
                raise ValueError('Media/date was deleted; explicit restoration is required')
            yield current
