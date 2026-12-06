"""One owner-scoped accounting view for visible, private-backing, staging and journal bytes."""
from pathlib import Path
import stat

# Local user-owned media tables (NEVER provider-derived cache; preserved across provider erasure).
USER_MEDIA_TABLES = frozenset((
    'media_roots', 'media_jobs', 'media_reservations', 'media_assets',
    'media_clips', 'media_clip_files', 'media_tombstones', 'media_decisions',
    'local_import_profiles', 'local_profile_evidence', 'media_candidate_assets',
))


def _directory_regular_bytes(directory: Path) -> int:
    root = Path(directory).absolute()
    if not root.exists():
        return 0
    for part in (root, *root.parents):
        info = part.lstat()
        if part.is_symlink() or part.is_junction() or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Linked/reparse staging or journal directory is not allowed')
    if not root.is_dir():
        raise ValueError('Accounting target must be a directory')
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        for child in current.iterdir():
            info = child.lstat()
            if child.is_symlink() or child.is_junction() or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError('Linked/reparse entry inside staging or journal directory is not allowed')
            if stat.S_ISDIR(info.st_mode):
                stack.append(child)
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


class MediaInventory:
    def __init__(self, store):
        self.db, self.owner = store.conn, store.owner_id

    def stored_bytes(self) -> int:
        return self.db.execute(
            "SELECT COALESCE(sum(byte_size),0) FROM media_assets WHERE owner_id=? AND state IN ('present','quarantined')",
            (self.owner,),
        ).fetchone()[0]

    def reserved_bytes(self) -> int:
        return self.db.execute(
            "SELECT COALESCE(sum(max_bytes),0) FROM media_reservations WHERE owner_id=? AND state='reserved'",
            (self.owner,),
        ).fetchone()[0]

    def staging_bytes(self, staging_dir) -> int:
        if staging_dir is None:
            return 0
        return _directory_regular_bytes(Path(staging_dir))

    def external_journal_bytes(self, journal_dir) -> int:
        if journal_dir is None:
            return 0
        return _directory_regular_bytes(Path(journal_dir))
