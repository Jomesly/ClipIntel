"""Bounded FFprobe/FFmpeg inspection with owned child-tree termination and local-only inputs."""
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time

from clipintel.storage.paths import verify_regular_file_handle

# Strict allowlist of self-contained single-file container demuxers (blocks hls, dash, concat, avisynth, image2, sdp).
SAFE_DEMUXERS = 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,ogg,flv,asf'
ALLOWED_FORMATS = frozenset(SAFE_DEMUXERS.split(','))

_DISALLOWED_PREFIXES = (
    'http://', 'https://', 'rtmp://', 'rtsp://', 'ftp://', 'tcp://', 'udp://',
    'file:', 'lavfi:', 'pipe:', 'concat:', 'subfile:', 'crypto:', 'data:', 'fd:',
)


class MediaCancelledError(ValueError):
    """Explicit cancellation signal (subclasses ValueError for consistent caller contracts)."""


@dataclass(frozen=True)
class ProbeLimits:
    max_bytes: int = 150_000_000
    min_duration_ms: int = 100
    max_duration_ms: int = 6 * 3600 * 1000
    max_width: int = 4096
    max_height: int = 4096
    max_streams: int = 16
    probe_timeout_seconds: float = 20.0
    decode_timeout_seconds: float = 60.0
    max_output_bytes: int = 2_000_000


@dataclass(frozen=True)
class ProbeResult:
    byte_size: int
    container_format: str
    is_mp4: bool
    duration_ms: int
    video_codec: str
    width: int
    height: int
    pix_fmt: str
    fps: float | None
    has_audio: bool
    audio_codec: str | None
    audio_sample_rate: int | None
    full_decode_ok: bool
    warnings: tuple[str, ...] = ()


def validate_local_media_path(raw_path) -> Path:
    """Refuse URLs, UNC/device paths, NTFS ADS, FFmpeg pseudo-protocols, stdin '-' and links."""
    if isinstance(raw_path, Path):
        text = str(raw_path)
    elif isinstance(raw_path, str):
        text = raw_path
    else:
        raise ValueError('Local media path must be a Path or string')
    stripped = text.strip()
    if not stripped or stripped == '-' or stripped.startswith('-'):
        raise ValueError('Unsafe or non-file media input is not allowed')
    lowered = stripped.lower()
    if '://' in lowered or any(lowered.startswith(prefix) for prefix in _DISALLOWED_PREFIXES):
        raise ValueError('URLs and pseudo-protocols are not allowed in local media tools')
    # Reject UNC paths (\\server\share, //server/share), Win32 device paths (\\?\, \\.\) and NTFS ADS colons.
    if stripped.startswith(('\\\\', '//')):
        raise ValueError('UNC and device paths are not allowed in local media tools')
    if os.name == 'nt':
        # Allow only a single Windows drive letter prefix like C:\...; reject any other colon (ADS).
        colon_tail = stripped[2:] if len(stripped) >= 2 and stripped[0].isalpha() and stripped[1] == ':' else stripped
        if ':' in colon_tail:
            raise ValueError('Alternate data stream or colon-bearing paths are not allowed')
    elif ':' in stripped:
        raise ValueError('Colon-bearing paths are not allowed in local media tools')

    path = Path(stripped).absolute()
    if path.drive.startswith('\\\\'):
        raise ValueError('UNC and device paths are not allowed in local media tools')
    verify_regular_file_handle(path)
    return path


def _clean_env(executable: Path) -> dict[str, str]:
    env = {'PATH': str(executable.parent)}
    if os.name == 'nt':
        for key in ('SYSTEMROOT', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP'):
            val = os.environ.get(key)
            if val:
                env[key] = val
    return env


def _create_win32_job():
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetInformationJobObject.restype = wintypes.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateJobObject.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    class _BasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ('PerProcessUserTimeLimit', ctypes.c_int64),
            ('PerJobUserTimeLimit', ctypes.c_int64),
            ('LimitFlags', wintypes.DWORD),
            ('MinimumWorkingSetSize', ctypes.c_size_t),
            ('MaximumWorkingSetSize', ctypes.c_size_t),
            ('ActiveProcessLimit', wintypes.DWORD),
            ('Affinity', ctypes.c_size_t),
            ('PriorityClass', wintypes.DWORD),
            ('SchedulingClass', wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ('ReadOperationCount', ctypes.c_uint64),
            ('WriteOperationCount', ctypes.c_uint64),
            ('OtherOperationCount', ctypes.c_uint64),
            ('ReadTransferCount', ctypes.c_uint64),
            ('WriteTransferCount', ctypes.c_uint64),
            ('OtherTransferCount', ctypes.c_uint64),
        ]

    class _ExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ('BasicLimitInformation', _BasicLimitInfo),
            ('IoInfo', _IoCounters),
            ('ProcessMemoryLimit', ctypes.c_size_t),
            ('JobMemoryLimit', ctypes.c_size_t),
            ('PeakProcessMemoryUsed', ctypes.c_size_t),
            ('PeakJobMemoryUsed', ctypes.c_size_t),
        ]

    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), 'CreateJobObjectW failed')
    info = _ExtendedLimitInfo()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
        err = ctypes.get_last_error()
        kernel.CloseHandle(job)
        raise OSError(err, 'SetInformationJobObject failed')
    return kernel, job


def _drain_stream(stream, sink: list[bytes], limit: int, overflow_flag: list[bool]):
    total = 0
    try:
        while True:
            chunk = stream.read(16384)
            if not chunk:
                break
            if total < limit:
                take = min(len(chunk), limit - total)
                sink.append(chunk[:take])
            if total + len(chunk) > limit:
                overflow_flag[0] = True
            total += len(chunk)
    finally:
        try:
            stream.close()
        except OSError:
            pass


def run_bounded_process(
    cmd: list[str],
    *,
    timeout_seconds: float,
    max_output_bytes: int = 2_000_000,
    cancellation: threading.Event | None = None,
) -> tuple[int, bytes, bytes]:
    """Execute a pinned binary via argument array with owned child-tree termination and cancellation."""
    if not cmd or not isinstance(cmd, list) or not all(isinstance(arg, str) for arg in cmd):
        raise ValueError('Process command must be a non-empty string argument array')
    if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError('timeout_seconds must be a finite positive number')
    if type(max_output_bytes) is not int or max_output_bytes <= 0:
        raise ValueError('max_output_bytes must be a positive integer')
    if cancellation is not None and cancellation.is_set():
        raise MediaCancelledError('Media operation cancelled before execution')
    executable = Path(cmd[0]).absolute()
    if not executable.is_file():
        raise ValueError(f'Required local media binary is unavailable: {executable.name}')

    env = _clean_env(executable)
    kwargs: dict = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'env': env,
        'shell': False,
    }
    job = None
    kernel = None
    if os.name == 'nt':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
        kernel, job = _create_win32_job()
    else:
        kwargs['start_new_session'] = True

    proc = None
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    out_over = [False]
    err_over = [False]
    try:
        proc = subprocess.Popen(cmd, **kwargs)
        if os.name == 'nt' and job is not None and kernel is not None:
            assigned = kernel.AssignProcessToJobObject(job, int(proc._handle))
            if not assigned and proc.poll() is None:
                import ctypes
                err = ctypes.get_last_error()
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise OSError(err, f'AssignProcessToJobObject failed (winerr={err})')
        t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_chunks, max_output_bytes, out_over), daemon=True)
        t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_chunks, max_output_bytes, err_over), daemon=True)
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + max(0.5, float(timeout_seconds))
        while proc.poll() is None:
            if cancellation is not None and cancellation.is_set():
                raise MediaCancelledError('Media operation cancelled')
            if time.monotonic() >= deadline:
                raise TimeoutError(f'Media subprocess timed out after {timeout_seconds}s')
            if out_over[0] or err_over[0]:
                raise ValueError('Media subprocess exceeded bounded output ceiling')
            time.sleep(0.025)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if out_over[0] or err_over[0]:
            raise ValueError('Media subprocess exceeded bounded output ceiling')
        return proc.returncode, b''.join(out_chunks), b''.join(err_chunks)
    except BaseException:
        if os.name == 'nt' and job is not None and kernel is not None:
            kernel.TerminateJobObject(job, 1)
        if proc is not None and proc.poll() is None:
            if os.name != 'nt':
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
        if proc is not None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        raise
    finally:
        if os.name == 'nt' and job is not None and kernel is not None:
            kernel.TerminateJobObject(job, 1)
            kernel.CloseHandle(job)
        if proc is not None and proc.poll() is None:
            if os.name != 'nt':
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
            else:
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def _parse_fps(raw: str | None) -> float | None:
    if not raw or raw in ('0/0', 'N/A'):
        return None
    if '/' in raw:
        num_s, den_s = raw.split('/', 1)
        try:
            num, den = float(num_s), float(den_s)
        except ValueError:
            return None
        if den <= 0 or not math.isfinite(num) or not math.isfinite(den):
            return None
        val = num / den
        return round(val, 4) if math.isfinite(val) and val > 0 else None
    try:
        val = float(raw)
        return round(val, 4) if math.isfinite(val) and val > 0 else None
    except ValueError:
        return None


class MediaProbe:
    """Validate local media streams and playability via installed FFprobe/FFmpeg."""

    def __init__(self, *, ffprobe_path=None, ffmpeg_path=None):
        self.ffprobe = Path(ffprobe_path) if ffprobe_path else self._resolve_bin('ffprobe')
        self.ffmpeg = Path(ffmpeg_path) if ffmpeg_path else self._resolve_bin('ffmpeg')

    @staticmethod
    def _resolve_bin(name: str) -> Path:
        found = shutil.which(name)
        if not found:
            raise ValueError(f'Installed {name} binary is unavailable; nothing installed automatically')
        return Path(found).absolute()

    def inspect(
        self,
        path,
        limits: ProbeLimits | None = None,
        *,
        verify_decode: bool = True,
        cancellation: threading.Event | None = None,
    ) -> ProbeResult:
        cfg = limits or ProbeLimits()
        local_path = validate_local_media_path(path)
        _, byte_size, _ = verify_regular_file_handle(local_path)
        if byte_size <= 0:
            raise ValueError('Media file is empty')
        if byte_size > cfg.max_bytes:
            raise ValueError(f'Media file size ({byte_size} bytes) exceeds configured cap ({cfg.max_bytes} bytes)')

        rc, stdout, _ = run_bounded_process(
            [
                str(self.ffprobe),
                '-v', 'error',
                '-protocol_whitelist', 'file',
                '-format_whitelist', SAFE_DEMUXERS,
                '-show_streams',
                '-show_format',
                '-of', 'json',
                str(local_path),
            ],
            timeout_seconds=cfg.probe_timeout_seconds,
            max_output_bytes=cfg.max_output_bytes,
            cancellation=cancellation,
        )
        if rc != 0:
            raise ValueError('FFprobe rejected malformed, disallowed-demuxer or unreadable media file')
        try:
            payload = json.loads(stdout.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError('FFprobe produced unreadable metadata') from None

        streams = payload.get('streams')
        fmt = payload.get('format')
        if not isinstance(streams, list) or not isinstance(fmt, dict):
            raise ValueError('Media metadata missing streams or format')
        if not streams or len(streams) > cfg.max_streams:
            raise ValueError('Media stream count outside safe bounds')

        container_format = str(fmt.get('format_name') or '').strip().lower()
        formats = {part.strip() for part in container_format.split(',') if part.strip()}
        if not formats or not formats.issubset(ALLOWED_FORMATS):
            raise ValueError('Container demuxer format is outside the safe local single-file allowlist')

        video_streams = [s for s in streams if s.get('codec_type') == 'video']
        audio_streams = [s for s in streams if s.get('codec_type') == 'audio']
        if not video_streams:
            raise ValueError('Media file contains no valid video stream')
        video = video_streams[0]
        width = video.get('width')
        height = video.get('height')
        if type(width) is not int or type(height) is not int or not (16 <= width <= cfg.max_width and 16 <= height <= cfg.max_height):
            raise ValueError('Video dimensions outside safe bounds')
        video_codec = str(video.get('codec_name') or '').strip()
        pix_fmt = str(video.get('pix_fmt') or '').strip()
        if not video_codec:
            raise ValueError('Video codec could not be determined')

        raw_duration = fmt.get('duration') or video.get('duration')
        try:
            dur_s = float(raw_duration)
        except (TypeError, ValueError):
            raise ValueError('Media duration is missing or non-numeric') from None
        if not math.isfinite(dur_s) or dur_s <= 0:
            raise ValueError('Media duration is non-finite or non-positive')
        duration_ms = int(round(dur_s * 1000))
        if not (cfg.min_duration_ms <= duration_ms <= cfg.max_duration_ms):
            raise ValueError('Media duration outside configured safe bounds')

        is_mp4 = local_path.suffix.lower() == '.mp4' and 'mp4' in formats

        warnings: list[str] = []
        has_audio = bool(audio_streams)
        audio_codec = None
        audio_sr = None
        if has_audio:
            audio = audio_streams[0]
            audio_codec = str(audio.get('codec_name') or '').strip() or None
            try:
                audio_sr = int(audio.get('sample_rate')) if audio.get('sample_rate') is not None else None
            except (TypeError, ValueError):
                audio_sr = None
        else:
            warnings.append('no_audio_stream')

        full_decode_ok = False
        if verify_decode:
            decode_cmd = [
                str(self.ffmpeg),
                '-v', 'error', '-nostats',
                '-nostdin',
                '-protocol_whitelist', 'file',
                '-format_whitelist', SAFE_DEMUXERS,
                '-i', str(local_path),
                '-map', '0:v:0',
            ]
            if has_audio:
                decode_cmd += ['-map', '0:a:0']
            decode_cmd += ['-f', 'null', '-']
            d_rc, _, d_err = run_bounded_process(
                decode_cmd,
                timeout_seconds=cfg.decode_timeout_seconds,
                max_output_bytes=cfg.max_output_bytes,
                cancellation=cancellation,
            )
            if d_rc != 0 or d_err.strip():
                raise ValueError('Full media decode check failed on corrupt or unplayable stream')
            full_decode_ok = True

        return ProbeResult(
            byte_size=byte_size,
            container_format=container_format,
            is_mp4=is_mp4,
            duration_ms=duration_ms,
            video_codec=video_codec,
            width=width,
            height=height,
            pix_fmt=pix_fmt,
            fps=_parse_fps(video.get('avg_frame_rate') or video.get('r_frame_rate')),
            has_audio=has_audio,
            audio_codec=audio_codec,
            audio_sample_rate=audio_sr,
            full_decode_ok=full_decode_ok,
            warnings=tuple(warnings),
        )
