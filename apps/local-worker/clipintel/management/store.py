"""Checksummed, atomic migrations and explicit SQLite transactions."""
from contextlib import closing, contextmanager
import hashlib
import sqlite3
import shutil
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

MIGRATIONS = Path(__file__).resolve().parents[4] / "database" / "migrations" / "local"


class ManagementStore:
    def __init__(self, path: Path, owner_id: str):
        self.path, self.owner_id = Path(path), str(UUID(owner_id))
        self.conn = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        try:
            self._migrate()
            self.sync_schema = self.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] >= 5
            self.conn.execute("INSERT OR IGNORE INTO users(id) VALUES(?)", (self.owner_id,))
            self.conn.execute("INSERT OR IGNORE INTO settings VALUES(?, 'timezone', 'Asia/Manila')", (self.owner_id,))
        except Exception:
            self.close()
            raise

    def _migrate(self):
        self.conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, checksum TEXT NOT NULL)")
        # The already-running v4 process only scans the flat directory. Keep
        # new-version migrations nested so it cannot upgrade its live DB with
        # code it has not loaded. New processes explicitly include this batch.
        files = sorted([*MIGRATIONS.glob("*.sql"), *(MIGRATIONS / 'phase4').glob('*.sql'), *(MIGRATIONS / 'phase5').glob('*.sql')], key=lambda p:int(p.name.split('_')[0]))
        known = {int(path.name.split('_')[0]): path for path in files}
        applied = dict(self.conn.execute("SELECT version,checksum FROM schema_migrations"))
        if set(applied) - set(known):
            raise RuntimeError("Database schema is newer than this application")
        # Validate every existing checksum before making a backup or any upgrade.
        for version, checksum in applied.items():
            if hashlib.sha256(known[version].read_bytes()).hexdigest() != checksum:
                raise RuntimeError("Migration checksum mismatch; restore a matching application/backup")
        if applied and set(known) - set(applied):
            if self.conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RuntimeError('Database integrity check failed; upgrade refused')
            from clipintel.security import protect_directory
            backup_dir = protect_directory(self.path.parent / 'migration-backups')
            # WAL pages are part of the logical DB even when the main file is
            # almost empty. A backup includes those pages; stat(main) alone
            # can admit an upgrade without enough space for its safe copy.
            logical_size = self.conn.execute('PRAGMA page_count').fetchone()[0] * self.conn.execute('PRAGMA page_size').fetchone()[0]
            size = max(self.path.stat().st_size, logical_size)
            if shutil.disk_usage(self.path.parent).free < max(20_000_000, size * 2):
                raise RuntimeError('Insufficient disk reserve for a safe database upgrade')
            from uuid import uuid4
            name = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex
            self.backup(backup_dir / (name + '.sqlite3'))
        for version, path in known.items():
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            if version in applied:
                if applied[version] != checksum:
                    raise RuntimeError("Migration checksum mismatch; restore a matching application/backup")
                continue
            try:
                self.conn.executescript("BEGIN IMMEDIATE;\n" + path.read_text(encoding="utf-8"))
                self.conn.execute("INSERT INTO schema_migrations VALUES(?,?)", (version, checksum))
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    @contextmanager
    def transaction(self):
        # Services can be composed inside one import transaction.
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def backup(self, destination: Path):
        # CLI-only; never accepts a remotely supplied path. Refuse overwriting.
        destination = Path(destination).absolute()
        for part in (destination, *destination.parents):
            if part.is_symlink() or part.is_junction():
                raise RuntimeError('Backup cannot use linked paths')
        with Path(destination).open("xb"):
            pass
        with closing(sqlite3.connect(destination)) as backup:
            self.conn.backup(backup)

    def close(self):
        self.conn.close()


def open_store(path: Path, owner_id: str):
    return ManagementStore(path, owner_id)
