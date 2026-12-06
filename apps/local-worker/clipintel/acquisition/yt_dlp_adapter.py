"""Optional restricted yt-dlp acquisition adapter — fail-closed by default, zero untrusted passthrough."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
import hashlib
import math
import os
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from clipintel.acquisition.models import AcquisitionRequest
from clipintel.acquisition.policy import AcquisitionPolicy
from clipintel.acquisition.transport import (
    AcquisitionTransportError,
    BoundedAcquisitionClient,
    NetworkPolicy,
    validate_url,
)
from clipintel.media.probe import MediaCancelledError
from clipintel.storage.paths import inspect_root, verify_regular_file_handle
from clipintel.storage.reservations import Reservation

# YouTube audiovisual download and Twitch unofficial download bypass remain blocked by default.
_YOUTUBE_BLOCKED_DOMAINS = frozenset({
    'youtube.com', 'youtu.be', 'googlevideo.com', 'ytimg.com', 'youtube-nocookie.com',
})
_TWITCH_BLOCKED_DOMAINS = frozenset({
    'twitch.tv', 'jtvnw.net', 'ttvnw.net',
})
_PLAYLIST_PATH_MARKERS = ('/playlist', '/playlists', '/channel/', '/@', '/c/', '/user/')


@dataclass(frozen=True)
class AcquiredFile:
    """Validated staged acquisition output — NEVER carries a trusted visible destination path."""
    staging_path: Path
    sha256: str
    actual_bytes: int
    mechanism: str
    provenance: str  # 'fixture' | 'direct_https' | 'yt_dlp'
    source_url: str
    canonical_host: str
    extractor: str | None = None
    duration_seconds: float | None = None
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class YtDlpPolicy:
    # Disabled by default; live execution additionally requires proven transport containment!
    enabled: bool = False
    transport_containment_proven: bool = False
    allowed_mechanisms: frozenset[str] = frozenset({'authorized-direct-download'})
    allowed_extractors: frozenset[str] = frozenset({'generic'})
    allowed_hosts: frozenset[str] = frozenset()
    max_bytes: int = 150_000_000
    timeout_seconds: float = 180.0
    socket_timeout_seconds: int = 15
    # Exact reviewed wheel pin from docs/phase-5/DEPENDENCIES.md (installation remains separately gated).
    expected_version: str = '2026.11.23'
    expected_wheel_sha256: str = 'e9188e0c559905f7ee05acc1ba0b6fb3f310e7565bf6dea5f62b5300e0775e35'

    def __post_init__(self):
        if type(self.enabled) is not bool or type(self.transport_containment_proven) is not bool:
            raise ValueError('Invalid boolean yt-dlp policy flag')
        if type(self.max_bytes) is not int or self.max_bytes <= 0:
            raise ValueError('Invalid yt-dlp max_bytes')
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(self.timeout_seconds, bool) or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError('Invalid yt-dlp timeout_seconds')
        if type(self.socket_timeout_seconds) is not int or not 1 <= self.socket_timeout_seconds <= 60:
            raise ValueError('Invalid socket_timeout_seconds')
        if not isinstance(self.allowed_hosts, (set, frozenset)) or not isinstance(self.allowed_extractors, (set, frozenset)):
            raise ValueError('Host and extractor allowlists must be sets')
        if not isinstance(self.allowed_mechanisms, (set, frozenset)) or any(not isinstance(item, str) or not item.strip() for item in self.allowed_mechanisms):
            raise ValueError('Invalid mechanism allowlist')
        try:
            normalized_hosts = NetworkPolicy(network_enabled=True, allowed_hosts=self.allowed_hosts).allowed_hosts
        except ValueError:
            raise ValueError('Invalid yt-dlp host allowlist') from None
        if any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_]{1,80}', name) for name in self.allowed_extractors):
            raise ValueError('Extractor allowlist must contain exact extractor names')
        object.__setattr__(self, 'allowed_hosts', normalized_hosts)
        object.__setattr__(self, 'allowed_extractors', frozenset(self.allowed_extractors))
        object.__setattr__(self, 'allowed_mechanisms', frozenset(self.allowed_mechanisms))


class AcquisitionAdapter(ABC):
    @abstractmethod
    def acquire(
        self,
        request: AcquisitionRequest,
        reservation: Reservation,
        cancellation: threading.Event | None = None,
        *,
        source_url: str,
        now: datetime,
        session_validator=None,
    ) -> AcquiredFile:
        """Acquire authorized media into private staging under reservation and cancellation fences."""


def _matches_domain(host: str, blocked_domains: frozenset[str]) -> bool:
    h = host.rstrip('.').lower()
    return any(h == d or h.endswith('.' + d) for d in blocked_domains)


def _reject_disallowed_url_patterns(url: str, host: str):
    if _matches_domain(host, _YOUTUBE_BLOCKED_DOMAINS):
        raise ValueError('YouTube audiovisual downloading is disabled by default policy')
    if _matches_domain(host, _TWITCH_BLOCKED_DOMAINS):
        raise ValueError('Twitch downloads via yt-dlp are blocked; official scopes/live gates apply')
    parsed = urlsplit(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    if 'list' in {k.lower() for k in qs} or any(marker in parsed.path.lower() for marker in _PLAYLIST_PATH_MARKERS):
        raise ValueError('Playlist, channel, and multi-item URLs are rejected')


def build_restricted_ytdlp_command(
    *,
    python_exe: Path,
    ffmpeg_dir: Path,
    staging_dir: Path,
    staged_filename: str,
    validated_url: str,
    policy: YtDlpPolicy,
    max_bytes: int,
) -> list[str]:
    """Build an immutable allowlisted yt-dlp argument array; zero arbitrary option passthrough."""
    if not policy.allowed_extractors:
        raise ValueError('At least one reviewed extractor allowlist entry is required')
    if type(max_bytes) is not int or not 0 < max_bytes <= policy.max_bytes:
        raise ValueError('Invalid yt-dlp byte ceiling')
    if not isinstance(staged_filename, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}', staged_filename) or '..' in staged_filename:
        raise ValueError('Staged output filename must be a plain opaque name without template syntax')
    normalized_url, _ = validate_url(
        validated_url,
        NetworkPolicy(network_enabled=True, allowed_hosts=policy.allowed_hosts),
    )
    extractors = ','.join(sorted(policy.allowed_extractors))
    return [
        str(Path(python_exe).absolute()),
        '-I', '-m', 'yt_dlp',
        '--ignore-config',
        '--no-config-locations',
        '--no-plugin-dirs',
        '--no-js-runtimes',
        '--no-remote-components',
        '--no-cookies',
        '--no-cookies-from-browser',
        '--no-update',
        '--no-playlist',
        '--playlist-items', '1',
        '--no-write-subs',
        '--no-write-auto-subs',
        '--no-write-thumbnail',
        '--no-write-info-json',
        '--no-write-comments',
        '--no-write-description',
        '--no-write-playlist-metafiles',
        '--no-write-annotations',
        '--no-exec',
        '--no-overwrites',
        '--no-part',
        '--no-continue',
        '--match-filters', '!is_live & !was_live',
        '--max-filesize', str(max_bytes),
        '--max-downloads', '1',
        '--socket-timeout', str(policy.socket_timeout_seconds),
        '--retries', '0',
        '--fragment-retries', '0',
        '--no-live-from-start',
        '--no-wait-for-video',
        '--ffmpeg-location', str(Path(ffmpeg_dir).absolute()),
        '--use-extractors', extractors,
        '--paths', f'home:{Path(staging_dir).absolute()}',
        '--paths', f'temp:{Path(staging_dir).absolute()}',
        '-o', staged_filename,
        '--', normalized_url,
    ]


def build_clean_ytdlp_env(*, python_exe: Path, ffmpeg_dir: Path, staging_dir: Path) -> dict[str, str]:
    """Construct minimal sanitized env stripping proxies, user config, site packages and secrets."""
    staging = str(Path(staging_dir).absolute())
    env = {
        'PATH': os.pathsep.join((str(Path(python_exe).absolute().parent), str(Path(ffmpeg_dir).absolute()))),
        'HOME': staging,
        'TEMP': staging,
        'TMP': staging,
        'PYTHONNOUSERSITE': '1',
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONUTF8': '1',
        'FFMPEG_PROTOCOL_WHITELIST': 'file',
    }
    if os.name == 'nt':
        for key in ('SYSTEMROOT', 'WINDIR', 'COMSPEC'):
            val = os.environ.get(key)
            if val:
                env[key] = val
    return env


class RestrictedYtDlpAdapter(AcquisitionAdapter):
    """Restricted yt-dlp adapter: fixture-injectable, fail-closed without proven transport containment."""

    def __init__(
        self,
        store,
        policy: YtDlpPolicy,
        *,
        staging_dir: Path,
        repository_root: Path | None = None,
        transport: BoundedAcquisitionClient | None = None,
        executor=None,
        fixture_mode: bool = False,
        pinned_python: Path | None = None,
        pinned_ffmpeg_dir: Path | None = None,
    ):
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.policy = policy
        self.repository_root = Path(repository_root) if repository_root is not None else Path(__file__).resolve().parents[4]
        self.staging_root = inspect_root(staging_dir, repository=self.repository_root)
        self.staging_dir = self.staging_root.path
        self.transport = transport or BoundedAcquisitionClient(NetworkPolicy(network_enabled=False))
        if not self.transport.policy.allowed_hosts.issubset(self.policy.allowed_hosts):
            raise ValueError('Transport host allowlist must be a subset of the yt-dlp host allowlist')
        self.executor = executor
        self.fixture_mode = bool(fixture_mode)
        self.pinned_python = Path(pinned_python).absolute() if pinned_python else Path(r'C:\invalid\uninstalled-ytdlp-python.exe')
        self.pinned_ffmpeg_dir = Path(pinned_ffmpeg_dir).absolute() if pinned_ffmpeg_dir else Path(r'C:\invalid\unpinned-ffmpeg')

    def acquire(
        self,
        request: AcquisitionRequest,
        reservation: Reservation,
        cancellation: threading.Event | None = None,
        *,
        source_url: str,
        now: datetime,
        session_validator=None,
    ) -> AcquiredFile:
        # 1. Fail closed on disabled policy or unproven live transport containment!
        if not self.policy.enabled:
            raise ValueError('yt-dlp acquisition adapter is disabled by default policy')
        if not self.fixture_mode and not self.policy.transport_containment_proven:
            raise ValueError('Live yt-dlp execution is blocked until full transport containment is proven')
        if self.fixture_mode and self.executor is None:
            raise ValueError('Fixture mode requires an explicitly injected fake executor')
        if not self.fixture_mode:
            raise ValueError('Live yt-dlp subprocess execution is not installed or enabled')

        # 2. Pre-cancellation and session validation before touching rights/network/process.
        if cancellation is not None and cancellation.is_set():
            raise MediaCancelledError('Acquisition cancelled before launch')
        if session_validator is not None:
            session_validator()

        # 3. Live dual acquisition + usage rights check BEFORE any DNS or subprocess call!
        gate = AcquisitionPolicy(self.store).evaluate(request, now)
        if gate.status != 'PASS':
            raise ValueError(f'Acquisition/usage rights not PASS: {gate.reasons}')
        if request.mechanism not in self.policy.allowed_mechanisms:
            raise ValueError('Requested acquisition mechanism is not permitted by yt-dlp policy')

        # 4. Reservation check.
        if reservation.state != 'reserved' or reservation.max_bytes <= 0:
            raise ValueError('Active positive byte reservation is required before acquisition')
        effective_max = min(reservation.max_bytes, self.policy.max_bytes)

        # 5. Initial URL policy + YouTube/Twitch/playlist block + DNS validation!
        parsed_initial = urlsplit(source_url) if isinstance(source_url, str) else None
        if parsed_initial and parsed_initial.hostname:
            _reject_disallowed_url_patterns(source_url, parsed_initial.hostname.rstrip('.').lower())
        clean_url, canonical_host = validate_url(source_url, self.transport.policy)
        if canonical_host not in {h.rstrip('.').lower() for h in self.policy.allowed_hosts}:
            raise AcquisitionTransportError('host_not_allowed')
        _reject_disallowed_url_patterns(clean_url, canonical_host)
        self.transport.validate_url_and_dns(clean_url)

        # 6. Revalidate staging directory and build immutable command & clean env.
        self.staging_root.revalidate()
        staged_name = f'ytdlp-{uuid4().hex}.bin'
        staging_path = self.staging_dir / staged_name
        if staging_path.exists() or staging_path.is_symlink() or staging_path.is_junction():
            raise ValueError('Staged output path collision or link detected')

        cmd = build_restricted_ytdlp_command(
            python_exe=self.pinned_python,
            ffmpeg_dir=self.pinned_ffmpeg_dir,
            staging_dir=self.staging_dir,
            staged_filename=staged_name,
            validated_url=clean_url,
            policy=self.policy,
            max_bytes=effective_max,
        )
        clean_env = build_clean_ytdlp_env(
            python_exe=self.pinned_python,
            ffmpeg_dir=self.pinned_ffmpeg_dir,
            staging_dir=self.staging_dir,
        )

        # 7. Invoke injected fixture executor (live path remains fail-closed above).
        meta = self.executor(cmd, clean_env, staging_path, cancellation)
        if not isinstance(meta, dict):
            raise ValueError('Invalid executor metadata response')

        # 8. Post-execution cancellation, session, mid-job rights withdrawal, live-stream & secondary-URL SSRF checks!
        if cancellation is not None and cancellation.is_set():
            raise MediaCancelledError('Acquisition cancelled during execution')
        if session_validator is not None:
            session_validator()
        final_gate = AcquisitionPolicy(self.store).evaluate(request, now)
        if final_gate.status != 'PASS':
            raise ValueError(f'Source rights withdrawn or changed mid-job: {final_gate.reasons}')

        extractor = str(meta.get('extractor') or '').strip().lower()
        if extractor not in {e.lower() for e in self.policy.allowed_extractors}:
            raise ValueError('Disallowed yt-dlp extractor reported')
        if meta.get('is_live') or meta.get('was_live'):
            raise ValueError('Live streams and full livestream recordings are rejected')

        secondary_urls = meta.get('secondary_urls') or ()
        if secondary_urls:
            self.transport.validate_secondary_urls(clean_url, secondary_urls)

        # 9. Handle-verify staged file inside staging_dir ONLY, enforce hard actual-byte ceiling, compute SHA-256!
        self.staging_root.revalidate()
        if not staging_path.resolve().is_relative_to(self.staging_dir.resolve()):
            raise ValueError('Acquired file escaped private staging directory')
        _, actual_bytes, _ = verify_regular_file_handle(staging_path)
        if actual_bytes <= 0 or actual_bytes > effective_max:
            raise ValueError(f'Acquired file size ({actual_bytes} bytes) exceeds reserved cap ({effective_max} bytes)')

        with staging_path.open('rb') as stream:
            file_sha = hashlib.file_digest(stream, 'sha256').hexdigest()

        raw_duration = meta.get('duration')
        duration_s = None
        if isinstance(raw_duration, (int, float)) and not isinstance(raw_duration, bool) and math.isfinite(raw_duration) and raw_duration > 0:
            duration_s = float(raw_duration)

        return AcquiredFile(
            staging_path=staging_path,
            sha256=file_sha,
            actual_bytes=actual_bytes,
            mechanism=request.mechanism,
            provenance='fixture' if self.fixture_mode else 'yt_dlp',
            source_url=clean_url,
            canonical_host=canonical_host,
            extractor=extractor,
            duration_seconds=duration_s,
            warnings=tuple(str(w) for w in meta.get('warnings', ())),
        )
