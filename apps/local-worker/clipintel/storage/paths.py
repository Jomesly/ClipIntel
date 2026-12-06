"""Destination plans, handle-level root/file verification and atomic non-overwriting promotion."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
import errno
import os
from pathlib import Path
import stat
from uuid import UUID
from zoneinfo import ZoneInfo

from clipintel.discovery.models import utc
from clipintel.management.labels import safe_label

_WINDOWS_RESERVED = frozenset({
    'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$',
    *(f'COM{i}' for i in range(1, 10)),
    *(f'LPT{i}' for i in range(1, 10)),
    'COM\u00b9', 'COM\u00b2', 'COM\u00b3',
    'LPT\u00b9', 'LPT\u00b2', 'LPT\u00b3',
})


@dataclass(frozen=True)
class FileProbeResult:
    status: str  # 'present' | 'missing' | 'locked'
    identity: str | None = None
    byte_size: int | None = None
    mtime_ns: int | None = None


def _component(value):
    if not isinstance(value, str) or not value or safe_label(value, max_length=102) != value:
        raise ValueError('Unsafe storage label')
    return value


def _safe_filename(name):
    if not isinstance(name, str) or not name or len(name) > 240:
        raise ValueError('Unsafe path component')
    if name in ('.', '..') or any(ch in name for ch in '/\\:*?"<>|\x00') or any(ord(ch) < 32 for ch in name):
        raise ValueError('Unsafe path component')
    if name.endswith((' ', '.')):
        raise ValueError('Unsafe path component')
    stem = name.split('.', 1)[0].rstrip(' ').upper()
    if stem in _WINDOWS_RESERVED:
        raise ValueError('Unsafe path component')
    return name


def split_safe_relative(relative_path) -> tuple[str, ...]:
    if isinstance(relative_path, Path):
        if relative_path.is_absolute() or relative_path.drive or relative_path.anchor:
            raise ValueError('Relative path required')
        raw = relative_path.as_posix()
    elif isinstance(relative_path, str):
        if not relative_path or relative_path.startswith(('/', '\\')) or relative_path.endswith(('/', '\\')) or ':' in relative_path:
            raise ValueError('Relative path required')
        if '\\' in relative_path:
            raise ValueError('Use normalized forward-slash relative paths')
        raw = relative_path
    else:
        raise ValueError('Relative path required')
    segments = raw.split('/')
    if not segments or any(seg in ('', '.', '..') for seg in segments):
        raise ValueError('Non-canonical or traversal relative path is not allowed')
    return tuple(_safe_filename(seg) for seg in segments)


def validate_visible_relative_path(relative_path) -> tuple[str, str, str, str]:
    parts = split_safe_relative(relative_path)
    if len(parts) != 4:
        raise ValueError('Visible media destination must follow <StorageLabel>/<YYYY-MM-DD>/<Approved|Verify>/<name>.mp4')
    _component(parts[0])
    try:
        if date.fromisoformat(parts[1]).isoformat() != parts[1]:
            raise ValueError()
    except ValueError:
        raise ValueError('Visible media date folder must be ISO YYYY-MM-DD') from None
    if parts[2] not in ('Approved', 'Verify'):
        raise ValueError('Visible media status folder must be Approved or Verify')
    if not parts[3].endswith('.mp4') or len(parts[3]) <= 4 or parts[3].startswith('.'):
        raise ValueError('Visible media filename must be a valid .mp4 name')
    return parts  # type: ignore[return-value]


def media_relative_path(storage_label, creator_labels, discovered_at, clip_id, *, final=False, status='Verify'):
    if status not in ('Approved', 'Verify') or type(final) is not bool:
        raise ValueError('Invalid media role or status')
    if not creator_labels:
        raise ValueError('Verified attribution labels are required')
    creator = '_'.join(_component(label) for label in creator_labels)
    local = utc(discovered_at).astimezone(ZoneInfo('Asia/Manila'))
    # Full UUID hex avoids collision-prone truncated prefixes; still a stable ID.
    short_id = UUID(str(clip_id)).hex
    name = f'{creator}_{local:%H%M%S}_{short_id}' + ('_FINAL' if final else '') + '.mp4'
    if len(name.encode('utf-16-le')) // 2 > 240:
        raise ValueError('Attribution filename is too long')
    return Path(_component(storage_label)) / local.date().isoformat() / status / name


def _win32_kernel():
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel.FlushFileBuffers.restype = wintypes.BOOL
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    return kernel


def _win32_by_handle_info_cls():
    import ctypes
    from ctypes import wintypes

    class _ByHandleInfo(ctypes.Structure):
        _fields_ = [
            ('dwFileAttributes', wintypes.DWORD),
            ('ftCreationTime', wintypes.FILETIME),
            ('ftLastAccessTime', wintypes.FILETIME),
            ('ftLastWriteTime', wintypes.FILETIME),
            ('dwVolumeSerialNumber', wintypes.DWORD),
            ('nFileSizeHigh', wintypes.DWORD),
            ('nFileSizeLow', wintypes.DWORD),
            ('nNumberOfLinks', wintypes.DWORD),
            ('nFileIndexHigh', wintypes.DWORD),
            ('nFileIndexLow', wintypes.DWORD),
        ]

    return _ByHandleInfo


def _win32_open_handle(path: Path, *, access: int, share: int, is_dir: bool):
    import ctypes
    from ctypes import wintypes
    kernel = _win32_kernel()
    info_cls = _win32_by_handle_info_cls()
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(info_cls)]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL

    # Always include FILE_FLAG_BACKUP_SEMANTICS so directory junctions planted at a file path
    # still open for attribute inspection and trigger the reparse/directory error instead of winerr=5.
    flags = 0x00200000 | 0x02000000  # FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS
    handle = kernel.CreateFileW(str(path), access, share, None, 3, flags, None)  # OPEN_EXISTING=3
    invalid = wintypes.HANDLE(-1).value
    if handle == invalid or handle is None:
        err = ctypes.get_last_error()
        raise OSError(err, f'Unable to open verified handle for path (winerr={err})', None, err)
    info = info_cls()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        err = ctypes.get_last_error()
        kernel.CloseHandle(handle)
        raise OSError(err, f'Unable to inspect handle (winerr={err})', None, err)
    if info.dwFileAttributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        kernel.CloseHandle(handle)
        raise ValueError('Linked/reparse storage paths are unavailable')
    actual_is_dir = bool(info.dwFileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY)
    if is_dir and not actual_is_dir:
        kernel.CloseHandle(handle)
        raise ValueError('Expected an existing directory')
    if not is_dir and actual_is_dir:
        kernel.CloseHandle(handle)
        raise ValueError('Expected a regular file')
    return handle, info


def _win32_final_path(handle) -> str:
    import ctypes
    kernel = _win32_kernel()
    size = 1024
    while True:
        buf = ctypes.create_unicode_buffer(size)
        # VOLUME_NAME_NT (0x2) | FILE_NAME_NORMALIZED (0x0)
        written = kernel.GetFinalPathNameByHandleW(handle, buf, size, 0x2)
        if written == 0:
            err = ctypes.get_last_error()
            raise OSError(err, f'GetFinalPathNameByHandleW failed (winerr={err})', None, err)
        if written < size:
            return buf.value
        size = written + 1


def _win32_handle_stat(handle):
    """Return os.fstat without consuming or leaking handle (duplicates handle first)."""
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = _win32_kernel()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.DuplicateHandle.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    kernel.DuplicateHandle.restype = wintypes.BOOL
    proc = kernel.GetCurrentProcess()
    dup = wintypes.HANDLE()
    if not kernel.DuplicateHandle(proc, handle, proc, ctypes.byref(dup), 0, False, 0x2):  # DUPLICATE_SAME_ACCESS
        err = ctypes.get_last_error()
        raise OSError(err, f'DuplicateHandle failed (winerr={err})', None, err)
    try:
        fd = msvcrt.open_osfhandle(dup.value, os.O_RDONLY)
    except Exception:
        kernel.CloseHandle(dup.value)
        raise
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def _win32_child_matches(parent_final: str, child_final: str, expected_name: str) -> bool:
    expected = parent_final.rstrip('\\') + '\\' + expected_name
    return child_final.casefold() == expected.casefold()


def _win32_is_subpath(root_final: str, candidate_final: str) -> bool:
    r = root_final.rstrip('\\').casefold()
    c = candidate_final.rstrip('\\').casefold()
    return c == r or c.startswith(r + '\\')


def _check_ancestors_no_reparse(path: Path):
    for part in path.parents:
        try:
            info = part.lstat()
        except OSError:
            raise ValueError('Storage ancestor path is unavailable') from None
        if part.is_symlink() or part.is_junction() or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Linked/reparse storage paths are unavailable')


def verify_directory_handle(path, expected_identity=None) -> str:
    """Open path without following reparse points/symlinks and verify directory identity on the handle."""
    target = Path(path).absolute()
    _check_ancestors_no_reparse(target)
    if os.name == 'nt':
        kernel = _win32_kernel()
        try:
            handle, _ = _win32_open_handle(target, access=0x80, share=7, is_dir=True)
        except OSError:
            raise ValueError('Media directory is unavailable') from None
        try:
            st = _win32_handle_stat(handle)
        finally:
            kernel.CloseHandle(handle)
        ident = f'{st.st_dev}:{st.st_ino}'
    else:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0)
        try:
            fd = os.open(target, flags)
        except OSError:
            raise ValueError('Media directory is unavailable') from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError('Expected an existing directory')
            ident = f'{st.st_dev}:{st.st_ino}'
        finally:
            os.close(fd)
    if expected_identity is not None and ident != expected_identity:
        raise ValueError('Media root identity changed')
    return ident


def verify_regular_file_handle(path) -> tuple[str, int, int]:
    """Open path without following links/reparse points; return (identity, byte_size, st_dev)."""
    target = Path(path).absolute()
    _check_ancestors_no_reparse(target)
    if os.name == 'nt':
        kernel = _win32_kernel()
        try:
            handle, info = _win32_open_handle(target, access=0x80, share=7, is_dir=False)
        except OSError:
            raise ValueError('Media file is unavailable') from None
        try:
            st = _win32_handle_stat(handle)
        finally:
            kernel.CloseHandle(handle)
        size = (info.nFileSizeHigh << 32) | info.nFileSizeLow
        return f'{st.st_dev}:{st.st_ino}', size, st.st_dev
    else:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open(target, flags)
        except OSError:
            raise ValueError('Media file is unavailable') from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError('Expected a regular file')
            return f'{st.st_dev}:{st.st_ino}', st.st_size, st.st_dev
        finally:
            os.close(fd)


def _identity(path):
    return verify_directory_handle(path)


@dataclass(frozen=True)
class InspectedRoot:
    path: Path
    identity: str

    def revalidate(self):
        verify_directory_handle(self.path, expected_identity=self.identity)


def inspect_root(path, *, repository):
    root = Path(path).absolute()
    identity = verify_directory_handle(root)
    repo = Path(repository).absolute().resolve()
    if root.resolve().is_relative_to(repo) or repo.is_relative_to(root.resolve()):
        raise ValueError('Media root must be outside and separate from the repository')
    return InspectedRoot(root, identity)


@contextmanager
def _pin_win32_directory_chain(inspected_root: InspectedRoot, parts: tuple[str, ...]):
    """Pin root and intermediate directories WITHOUT FILE_SHARE_DELETE to block path swaps."""
    kernel = _win32_kernel()
    _check_ancestors_no_reparse(inspected_root.path)
    handles = []
    try:
        # share = FILE_SHARE_READ (1) | FILE_SHARE_WRITE (2): omits FILE_SHARE_DELETE (4)!
        root_h, root_info = _win32_open_handle(inspected_root.path, access=0x80, share=3, is_dir=True)
        handles.append(root_h)
        st = _win32_handle_stat(root_h)
        if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
            raise ValueError('Media root identity changed')
        root_final = _win32_final_path(root_h)
        prev_final = root_final
        current_path = inspected_root.path
        last_info = root_info
        for part in parts:
            current_path = current_path / part
            h, info = _win32_open_handle(current_path, access=0x80, share=3, is_dir=True)
            handles.append(h)
            cur_final = _win32_final_path(h)
            if not _win32_child_matches(prev_final, cur_final, part):
                raise ValueError('Directory path swap detected')
            prev_final = cur_final
            last_info = info
        yield root_final, prev_final, last_info, current_path
    finally:
        for h in reversed(handles):
            kernel.CloseHandle(h)


def ensure_safe_subdirectories(inspected_root: InspectedRoot, parts) -> Path:
    """Walk and create subdirectories one component at a time with handle verification at every step."""
    inspected_root.revalidate()
    clean_parts = tuple(_safe_filename(raw) for raw in parts)
    current = inspected_root.path
    if os.name == 'nt':
        kernel = _win32_kernel()
        root_h, _ = _win32_open_handle(inspected_root.path, access=0x80, share=3, is_dir=True)
        handles = [root_h]
        try:
            st = _win32_handle_stat(root_h)
            if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
                raise ValueError('Media root identity changed')
            prev_final = _win32_final_path(root_h)
            for part in clean_parts:
                current = current / part
                try:
                    os.mkdir(current)
                except FileExistsError:
                    pass
                except OSError:
                    raise ValueError('Unable to prepare verified media subdirectory') from None
                h, _ = _win32_open_handle(current, access=0x80, share=3, is_dir=True)
                handles.append(h)
                cur_final = _win32_final_path(h)
                if not _win32_child_matches(prev_final, cur_final, part):
                    raise ValueError('Directory path swap detected')
                prev_final = cur_final
            return current
        finally:
            for h in reversed(handles):
                kernel.CloseHandle(h)
    else:
        dfd = os.open(inspected_root.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0))
        try:
            st = os.fstat(dfd)
            if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
                raise ValueError('Media root identity changed')
            for part in clean_parts:
                current = current / part
                try:
                    os.mkdir(part, dir_fd=dfd)
                except FileExistsError:
                    pass
                except OSError:
                    raise ValueError('Unable to prepare verified media subdirectory') from None
                try:
                    nxt = os.open(part, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0), dir_fd=dfd)
                except OSError:
                    raise ValueError('Linked/reparse storage paths are unavailable') from None
                os.close(dfd)
                dfd = nxt
            return current
        finally:
            os.close(dfd)


def probe_directory_handle(inspected_root: InspectedRoot, parts) -> str:
    """Return 'present', 'missing', or 'locked'; raise ValueError on reparse/junction/root-loss."""
    inspected_root.revalidate()
    clean_parts = tuple(_safe_filename(raw) for raw in parts)
    if os.name == 'nt':
        kernel = _win32_kernel()
        root_h, _ = _win32_open_handle(inspected_root.path, access=0x80, share=7, is_dir=True)
        handles = [root_h]
        try:
            st = _win32_handle_stat(root_h)
            if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
                raise ValueError('Media root identity changed')
            prev_final = _win32_final_path(root_h)
            current = inspected_root.path
            for part in clean_parts:
                current = current / part
                try:
                    h, _ = _win32_open_handle(current, access=0x80, share=7, is_dir=True)
                except OSError as exc:
                    winerr = getattr(exc, 'winerror', exc.errno)
                    if winerr in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
                        inspected_root.revalidate()
                        return 'missing'
                    if winerr in (5, 32, 33):  # ACCESS_DENIED, SHARING_VIOLATION, LOCK_VIOLATION
                        return 'locked'
                    raise ValueError('Directory probe unavailable') from None
                handles.append(h)
                cur_final = _win32_final_path(h)
                if not _win32_child_matches(prev_final, cur_final, part):
                    raise ValueError('Directory path swap detected')
                prev_final = cur_final
            return 'present'
        finally:
            for h in reversed(handles):
                kernel.CloseHandle(h)
    else:
        dfd = os.open(inspected_root.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0))
        try:
            st = os.fstat(dfd)
            if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
                raise ValueError('Media root identity changed')
            for part in clean_parts:
                try:
                    nxt = os.open(part, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0), dir_fd=dfd)
                except OSError as exc:
                    if exc.errno == errno.ENOENT:
                        inspected_root.revalidate()
                        return 'missing'
                    if exc.errno in (errno.EACCES, errno.EPERM):
                        return 'locked'
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise ValueError('Linked/reparse storage paths are unavailable') from None
                    raise ValueError('Directory probe unavailable') from None
                os.close(dfd)
                dfd = nxt
            return 'present'
        finally:
            os.close(dfd)


def probe_regular_file_handle(inspected_root: InspectedRoot, relative_path) -> FileProbeResult:
    """Probe a visible file with FILE_READ_ATTRIBUTES/share=7; never mistakes locks or junctions for deletion."""
    inspected_root.revalidate()
    parts = split_safe_relative(relative_path)
    if os.name == 'nt':
        kernel = _win32_kernel()
        root_h, _ = _win32_open_handle(inspected_root.path, access=0x80, share=7, is_dir=True)
        handles = [root_h]
        try:
            st = _win32_handle_stat(root_h)
            if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
                raise ValueError('Media root identity changed')
            prev_final = _win32_final_path(root_h)
            current = inspected_root.path
            for part in parts[:-1]:
                current = current / part
                try:
                    h, _ = _win32_open_handle(current, access=0x80, share=7, is_dir=True)
                except OSError as exc:
                    winerr = getattr(exc, 'winerror', exc.errno)
                    if winerr in (2, 3):
                        inspected_root.revalidate()
                        return FileProbeResult('missing')
                    if winerr in (5, 32, 33):
                        return FileProbeResult('locked')
                    raise ValueError('Parent directory probe unavailable') from None
                handles.append(h)
                cur_final = _win32_final_path(h)
                if not _win32_child_matches(prev_final, cur_final, part):
                    raise ValueError('Directory path swap detected')
                prev_final = cur_final
            leaf = current / parts[-1]
            try:
                fh, finfo = _win32_open_handle(leaf, access=0x80, share=7, is_dir=False)
            except OSError as exc:
                winerr = getattr(exc, 'winerror', exc.errno)
                if winerr in (2, 3):
                    inspected_root.revalidate()
                    return FileProbeResult('missing')
                if winerr in (5, 32, 33):
                    return FileProbeResult('locked')
                raise ValueError('File probe unavailable') from None
            handles.append(fh)
            leaf_final = _win32_final_path(fh)
            if not _win32_child_matches(prev_final, leaf_final, parts[-1]):
                raise ValueError('File path swap detected')
            fst = _win32_handle_stat(fh)
            size = (finfo.nFileSizeHigh << 32) | finfo.nFileSizeLow
            return FileProbeResult('present', f'{fst.st_dev}:{fst.st_ino}', size, fst.st_mtime_ns)
        finally:
            for h in reversed(handles):
                kernel.CloseHandle(h)
    else:
        dfd = os.open(inspected_root.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0))
        try:
            st = os.fstat(dfd)
            if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
                raise ValueError('Media root identity changed')
            for part in parts[:-1]:
                try:
                    nxt = os.open(part, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0), dir_fd=dfd)
                except OSError as exc:
                    if exc.errno == errno.ENOENT:
                        inspected_root.revalidate()
                        return FileProbeResult('missing')
                    if exc.errno in (errno.EACCES, errno.EPERM):
                        return FileProbeResult('locked')
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise ValueError('Linked/reparse storage paths are unavailable') from None
                    raise ValueError('Parent directory probe unavailable') from None
                os.close(dfd)
                dfd = nxt
            try:
                lst = os.lstat(parts[-1], dir_fd=dfd)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    inspected_root.revalidate()
                    return FileProbeResult('missing')
                if exc.errno in (errno.EACCES, errno.EPERM):
                    return FileProbeResult('locked')
                raise ValueError('File probe unavailable') from None
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                raise ValueError('Linked/reparse storage paths are unavailable')
            return FileProbeResult('present', f'{lst.st_dev}:{lst.st_ino}', lst.st_size, lst.st_mtime_ns)
        finally:
            os.close(dfd)


def safe_open_read(inspected_root: InspectedRoot, relative_path):
    """Open a regular file inside inspected_root with pinned non-reparse directory handles."""
    inspected_root.revalidate()
    parts = split_safe_relative(relative_path)

    @contextmanager
    def _open():
        if os.name == 'nt':
            import msvcrt
            kernel = _win32_kernel()
            with _pin_win32_directory_chain(inspected_root, parts[:-1]) as (_, parent_final, _, parent_path):
                target = parent_path / parts[-1]
                try:
                    # GENERIC_READ=0x80000000, share READ|DELETE (no concurrent writer).
                    handle, _ = _win32_open_handle(target, access=0x80000000, share=1 | 4, is_dir=False)
                except OSError:
                    raise ValueError('Verified media file is unavailable') from None
                try:
                    leaf_final = _win32_final_path(handle)
                    if not _win32_child_matches(parent_final, leaf_final, parts[-1]):
                        raise ValueError('File path swap detected')
                    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
                except BaseException:
                    kernel.CloseHandle(handle)
                    raise
            try:
                stream = os.fdopen(fd, 'rb')
            except BaseException:
                os.close(fd)
                raise
            try:
                yield stream
            finally:
                stream.close()
        else:
            dfd = os.open(inspected_root.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0))
            try:
                st = os.fstat(dfd)
                if f'{st.st_dev}:{st.st_ino}' != inspected_root.identity:
                    raise ValueError('Media root identity changed')
                for part in parts[:-1]:
                    try:
                        nxt = os.open(part, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0), dir_fd=dfd)
                    except OSError:
                        raise ValueError('Verified media directory is unavailable') from None
                    os.close(dfd)
                    dfd = nxt
                try:
                    fd = os.open(parts[-1], os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=dfd)
                except OSError:
                    raise ValueError('Verified media file is unavailable') from None
            finally:
                os.close(dfd)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValueError('Expected a regular file')
                stream = os.fdopen(fd, 'rb')
            except BaseException:
                os.close(fd)
                raise
            try:
                yield stream
            finally:
                stream.close()

    return _open()


def _win32_rename_handle_no_replace(src_handle, dst: Path):
    import ctypes
    from ctypes import wintypes
    kernel = _win32_kernel()
    dst_str = str(dst)
    name_bytes = dst_str.encode('utf-16-le')

    class _FileRenameInfo(ctypes.Structure):
        _fields_ = [
            ('ReplaceIfExists', wintypes.BOOLEAN),
            ('RootDirectory', wintypes.HANDLE),
            ('FileNameLength', wintypes.DWORD),
            ('FileName', ctypes.c_wchar * (len(name_bytes) // 2 + 1)),
        ]

    info = _FileRenameInfo()
    info.ReplaceIfExists = False
    info.RootDirectory = None
    info.FileNameLength = len(name_bytes)
    info.FileName = dst_str
    # FileRenameInfo = 3
    if not kernel.SetFileInformationByHandle(src_handle, 3, ctypes.byref(info), ctypes.sizeof(info)):
        err = ctypes.get_last_error()
        if err in (80, 183):  # ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS
            raise FileExistsError(f'Destination media file already exists: {dst.name}')
        if err == 17:  # ERROR_NOT_SAME_DEVICE
            raise ValueError('Staging file and media root must reside on the same volume for atomic promotion')
        raise OSError(err, f'Atomic handle promotion failed (winerr={err})', None, err)


def atomic_promote_file(src_path, inspected_root: InspectedRoot, relative_path) -> Path:
    """Fsync pinned source handle and atomically move into pinned inspected_root without overwrite."""
    src = Path(src_path).absolute()
    inspected_root.revalidate()
    parts = validate_visible_relative_path(relative_path)
    _check_ancestors_no_reparse(src)

    if os.name == 'nt':
        kernel = _win32_kernel()
        # Open src ONCE with GENERIC_WRITE | DELETE (0x40010000), share=FILE_SHARE_READ (1) —
        # blocks any concurrent writer or rename/swap of src across fsync and promotion!
        try:
            src_h, src_info = _win32_open_handle(src, access=0x40010000, share=1, is_dir=False)
        except OSError:
            raise ValueError('Staged source file is unavailable') from None
        try:
            src_final = _win32_final_path(src_h)
            with _pin_win32_directory_chain(inspected_root, ()) as (root_final, _, _, _):
                if _win32_is_subpath(root_final, src_final):
                    raise ValueError('Staged source must reside outside the visible media library')
            if not kernel.FlushFileBuffers(src_h):
                import ctypes
                err = ctypes.get_last_error()
                raise OSError(err, f'FlushFileBuffers failed (winerr={err})', None, err)
            ensure_safe_subdirectories(inspected_root, parts[:-1])
            with _pin_win32_directory_chain(inspected_root, parts[:-1]) as (root_final, parent_final, parent_info, parent_path):
                if _win32_is_subpath(root_final, src_final):
                    raise ValueError('Staged source must reside outside the visible media library')
                if src_info.dwVolumeSerialNumber != parent_info.dwVolumeSerialNumber:
                    raise ValueError('Staging file and media root must reside on the same volume for atomic promotion')
                dst = parent_path / parts[3]
                _win32_rename_handle_no_replace(src_h, dst)
                moved_final = _win32_final_path(src_h)
                if not _win32_child_matches(parent_final, moved_final, parts[3]):
                    raise ValueError('Destination verification failed after promotion')
            return dst
        finally:
            kernel.CloseHandle(src_h)
    else:
        if src.resolve().is_relative_to(inspected_root.path.resolve()):
            raise ValueError('Staged source must reside outside the visible media library')
        src_dfd = os.open(src.parent, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0))
        try:
            src_fd = os.open(src.name, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0), dir_fd=src_dfd)
            try:
                src_st = os.fstat(src_fd)
                if not stat.S_ISREG(src_st.st_mode):
                    raise ValueError('Expected a regular file')
                src_dev = src_st.st_dev
                os.fsync(src_fd)
            finally:
                os.close(src_fd)
            parent = ensure_safe_subdirectories(inspected_root, parts[:-1])
            dfd = os.open(inspected_root.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0))
            try:
                if f'{os.fstat(dfd).st_dev}:{os.fstat(dfd).st_ino}' != inspected_root.identity:
                    raise ValueError('Media root identity changed')
                for part in parts[:-1]:
                    nxt = os.open(part, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_DIRECTORY', 0), dir_fd=dfd)
                    os.close(dfd)
                    dfd = nxt
                if os.fstat(dfd).st_dev != src_dev:
                    raise ValueError('Staging file and media root must reside on the same volume for atomic promotion')
                os.link(src.name, parts[3], src_dir_fd=src_dfd, dst_dir_fd=dfd, follow_symlinks=False)
                os.unlink(src.name, dir_fd=src_dfd)
            finally:
                os.close(dfd)
        finally:
            os.close(src_dfd)
        dst = parent / parts[3]
        verify_regular_file_handle(dst)
        inspected_root.revalidate()
        return dst
