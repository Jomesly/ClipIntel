"""Strict validation for private local render drafts before any later promotion."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import threading

from clipintel.media.probe import MediaProbe, ProbeLimits, SAFE_DEMUXERS, run_bounded_process
from clipintel.storage.paths import inspect_root, safe_open_read


@dataclass(frozen=True)
class ValidatedMediaOutput:
    path: Path
    sha256: str
    actual_bytes: int
    duration_ms: int
    video_codec: str
    width: int
    height: int
    has_audio: bool
    full_decode_ok: bool


class MediaOutputValidator:
    """Accept a playable H.264 MP4 only from a caller-designated private output root."""

    def __init__(
        self,
        *,
        repository_root: Path,
        probe: MediaProbe | None = None,
        max_bytes: int = 150_000_000,
        probe_timeout_seconds: float = 20.0,
        decode_timeout_seconds: float = 60.0,
    ):
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError('Invalid output byte limit')
        if probe_timeout_seconds <= 0 or decode_timeout_seconds <= 0:
            raise ValueError('Invalid output validation timeout')
        self.repository_root = Path(repository_root).absolute()
        self.probe = probe or MediaProbe()
        self.max_bytes = max_bytes
        self.probe_timeout_seconds = probe_timeout_seconds
        self.decode_timeout_seconds = decode_timeout_seconds

    def validate(
        self,
        path: Path,
        *,
        output_root: Path,
        expected_duration_ms: int,
        source_has_audio: bool,
        crop_preset_id: str,
        source_dimensions: tuple[int, int] | None = None,
        cancellation: threading.Event | None = None,
    ) -> ValidatedMediaOutput:
        if type(expected_duration_ms) is not int or expected_duration_ms <= 0:
            raise ValueError('Invalid expected output duration')
        if type(source_has_audio) is not bool:
            raise ValueError('Invalid source audio expectation')
        if crop_preset_id not in {'preserve_source', 'center_9_16'}:
            raise ValueError('Unapproved crop preset')
        if source_dimensions is not None and (
            not isinstance(source_dimensions, tuple) or len(source_dimensions) != 2
            or any(type(dimension) is not int or dimension <= 0 for dimension in source_dimensions)
        ):
            raise ValueError('Invalid source dimensions')

        root = inspect_root(output_root, repository=self.repository_root)
        target = Path(path).absolute()
        if not target.is_relative_to(root.path):
            raise ValueError('Render output must remain inside its private output root')
        relative = target.relative_to(root.path)
        if len(relative.parts) != 1 or target.suffix.lower() != '.mp4':
            raise ValueError('Only a direct MP4 draft is accepted')

        file_identity, actual_bytes, digest = self._hash_verified_file(root, relative)
        if actual_bytes <= 0:
            raise ValueError('Rendered output exceeds the configured byte limit')

        probe_result = self.probe.inspect(
            target,
            ProbeLimits(
                max_bytes=self.max_bytes,
                probe_timeout_seconds=self.probe_timeout_seconds,
                decode_timeout_seconds=self.decode_timeout_seconds,
            ),
            verify_decode=True,
            cancellation=cancellation,
        )
        if not probe_result.is_mp4 or not probe_result.full_decode_ok or probe_result.video_codec.lower() != 'h264':
            raise ValueError('Output must be a fully decodable H.264 MP4')
        if probe_result.byte_size != actual_bytes:
            raise ValueError('Output changed during probing')
        if probe_result.has_audio != source_has_audio:
            raise ValueError('Rendered output audio presence does not match the source')

        tolerance_ms = max(150, round(expected_duration_ms * 0.05))
        if abs(probe_result.duration_ms - expected_duration_ms) > tolerance_ms:
            raise ValueError('Rendered output duration differs from the selected bounds')
        if crop_preset_id == 'preserve_source' and source_dimensions is not None:
            if (probe_result.width, probe_result.height) != source_dimensions:
                raise ValueError('Preserve-source output dimensions changed')
        elif crop_preset_id == 'center_9_16':
            if abs((probe_result.width / probe_result.height) - (9 / 16)) > 0.01:
                raise ValueError('Portrait output does not match the approved 9:16 crop preset')

        self._validate_stream_layout(target, cancellation)
        self._decode_all_streams(target, cancellation)
        root.revalidate()
        after_identity, after_size, after_digest = self._hash_verified_file(root, relative)
        if (file_identity, actual_bytes, digest) != (after_identity, after_size, after_digest):
            raise ValueError('Output changed during validation')

        return ValidatedMediaOutput(
            path=target,
            sha256=digest,
            actual_bytes=actual_bytes,
            duration_ms=probe_result.duration_ms,
            video_codec=probe_result.video_codec,
            width=probe_result.width,
            height=probe_result.height,
            has_audio=probe_result.has_audio,
            full_decode_ok=True,
        )

    def _hash_verified_file(self, root, relative: Path) -> tuple[str, int, str]:
        with safe_open_read(root, relative) as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ValueError('Expected a regular render output file')
            if st.st_size <= 0 or st.st_size > self.max_bytes:
                raise ValueError('Rendered output exceeds the configured byte limit')
            hasher = hashlib.sha256()
            size = 0
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > self.max_bytes:
                    raise ValueError('Rendered output exceeds the configured byte limit')
                hasher.update(chunk)
            if size != st.st_size:
                raise ValueError('Output changed while hashing')
            digest = hasher.hexdigest()
            identity = f'{st.st_dev}:{st.st_ino}'
        return identity, size, digest

    def _validate_stream_layout(self, path: Path, cancellation):
        rc, stdout, _ = run_bounded_process(
            [
                str(self.probe.ffprobe), '-v', 'error',
                '-protocol_whitelist', 'file', '-format_whitelist', SAFE_DEMUXERS,
                '-show_entries', 'stream=codec_type', '-of', 'json', str(path),
            ],
            timeout_seconds=self.probe_timeout_seconds,
            max_output_bytes=256_000,
            cancellation=cancellation,
        )
        if rc != 0:
            raise ValueError('FFprobe could not validate output stream layout')
        try:
            streams = json.loads(stdout.decode('utf-8')).get('streams')
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            raise ValueError('FFprobe returned invalid output stream layout') from None
        if not isinstance(streams, list):
            raise ValueError('FFprobe returned invalid output stream layout')
        kinds = [row.get('codec_type') for row in streams if isinstance(row, dict)]
        if len(kinds) != len(streams) or kinds.count('video') != 1 or kinds.count('audio') > 1 or any(kind not in {'video', 'audio'} for kind in kinds):
            raise ValueError('Output contains unsupported or unexpected media streams')

    def _decode_all_streams(self, path: Path, cancellation):
        rc, _, _ = run_bounded_process(
            [
                str(self.probe.ffmpeg), '-v', 'error', '-nostats', '-nostdin',
                '-protocol_whitelist', 'file', '-format_whitelist', SAFE_DEMUXERS,
                '-i', str(path), '-map', '0', '-f', 'null', '-',
            ],
            timeout_seconds=self.decode_timeout_seconds,
            max_output_bytes=128_000,
            cancellation=cancellation,
        )
        if rc != 0:
            raise ValueError('Complete output stream decode failed')
