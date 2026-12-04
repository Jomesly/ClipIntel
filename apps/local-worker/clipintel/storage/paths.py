"""Pure destination plans and passive root identity checks, never filesystem grants."""
from dataclasses import dataclass
from pathlib import Path
import stat
from uuid import UUID
from zoneinfo import ZoneInfo

from clipintel.discovery.models import utc
from clipintel.management.labels import safe_label


def _component(value):
    if not isinstance(value,str) or not value or safe_label(value,max_length=102) != value:
        raise ValueError('Unsafe storage label')
    return value


def media_relative_path(storage_label, creator_labels, discovered_at, clip_id, *, final=False, status='Verify'):
    if status not in ('Approved','Verify') or type(final) is not bool:
        raise ValueError('Invalid media role or status')
    if not creator_labels:
        raise ValueError('Verified attribution labels are required')
    creator = '_'.join(_component(label) for label in creator_labels)
    local = utc(discovered_at).astimezone(ZoneInfo('Asia/Manila'))
    # Full UUID hex avoids collision-prone truncated prefixes; still a stable ID.
    short_id = UUID(str(clip_id)).hex
    name = f'{creator}_{local:%H%M%S}_{short_id}' + ('_FINAL' if final else '') + '.mp4'
    if len(name.encode('utf-16-le'))//2 > 240:
        raise ValueError('Attribution filename is too long')
    return Path(_component(storage_label))/local.date().isoformat()/status/name


def _identity(path):
    path = Path(path).absolute()
    try:
        for part in (path,*path.parents):
            info = part.lstat()
            if part.is_symlink() or part.is_junction() or getattr(info,'st_file_attributes',0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise ValueError('Linked/reparse storage paths are unavailable')
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError('Media root must be an existing directory')
        return f'{info.st_dev}:{info.st_ino}'
    except OSError:
        raise ValueError('Media root is unavailable') from None


@dataclass(frozen=True)
class InspectedRoot:
    path: Path
    identity: str

    def revalidate(self):
        if _identity(self.path) != self.identity:
            raise ValueError('Media root identity changed')


def inspect_root(path, *, repository):
    root = Path(path).absolute()
    identity = _identity(root)
    repo = Path(repository).absolute().resolve()
    if root.resolve().is_relative_to(repo) or repo.is_relative_to(root.resolve()):
        raise ValueError('Media root must be outside and separate from the repository')
    return InspectedRoot(root,identity)
