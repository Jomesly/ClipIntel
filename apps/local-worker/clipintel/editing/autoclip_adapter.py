"""Strict local-plan contract for the optional, currently disabled AutoClip worker."""

from dataclasses import dataclass
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import threading
from uuid import uuid4

from clipintel.media.probe import MediaProbe, ProbeLimits, validate_local_media_path
from clipintel.media.output_validation import MediaOutputValidator
from clipintel.storage.paths import ensure_safe_subdirectories, inspect_root, safe_open_read


_PROJECT_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_CROP_PRESETS = frozenset({'preserve_source', 'center_9_16'})
_CAPTION_PRESETS = frozenset({'none', 'provided_srt'})
_OUTPUT_TARGETS = frozenset({'verify'})
_MAX_CLIPS_PER_PLAN = 20


@dataclass(frozen=True)
class PlannedClip:
    clip_id: str
    start_ms: int
    end_ms: int
    crop_preset_id: str
    caption_preset_id: str
    output_target: str


@dataclass(frozen=True)
class ClipPlan:
    project_id: str
    clips: tuple[PlannedClip, ...]

    @classmethod
    def from_mapping(
        cls,
        payload,
        *,
        project_id: str,
        duration_ms: int,
        has_subtitles: bool,
    ) -> 'ClipPlan':
        if not isinstance(payload, dict) or set(payload) != {'version', 'clips'}:
            raise ValueError('Clip plan fields are invalid')
        if type(payload['version']) is not int or payload['version'] != 1:
            raise ValueError('Unsupported clip plan version')
        if not isinstance(project_id, str) or not _PROJECT_ID.fullmatch(project_id):
            raise ValueError('Invalid project id')
        if type(duration_ms) is not int or duration_ms <= 0:
            raise ValueError('Invalid source duration')
        if type(has_subtitles) is not bool:
            raise ValueError('Invalid subtitle availability')

        raw_clips = payload['clips']
        if not isinstance(raw_clips, list) or not 1 <= len(raw_clips) <= _MAX_CLIPS_PER_PLAN:
            raise ValueError('Clip plan must contain a bounded non-empty clip list')

        planned = []
        seen_ids = set()
        for raw in raw_clips:
            expected = {'start_ms', 'end_ms', 'crop_preset_id', 'caption_preset_id', 'output_target'}
            if not isinstance(raw, dict) or set(raw) != expected:
                raise ValueError('Clip selection fields are invalid')
            start, end = raw['start_ms'], raw['end_ms']
            if type(start) is not int or type(end) is not int or start < 0 or end <= start or end > duration_ms:
                raise ValueError('Clip bounds must be finite integer milliseconds within the source')
            crop = raw['crop_preset_id']
            caption = raw['caption_preset_id']
            target = raw['output_target']
            if not isinstance(crop, str) or not isinstance(caption, str) or not isinstance(target, str):
                raise ValueError('Clip plan preset and output identifiers must be strings')
            if crop not in _CROP_PRESETS or caption not in _CAPTION_PRESETS or target not in _OUTPUT_TARGETS:
                raise ValueError('Clip plan references a non-approved preset or destination')
            if caption == 'provided_srt' and not has_subtitles:
                raise ValueError('Provided subtitles are unavailable for this project')
            identity = json.dumps(
                [project_id, start, end, crop, caption, target],
                separators=(',', ':'),
                ensure_ascii=True,
            ).encode('ascii')
            clip_id = hashlib.sha256(identity).hexdigest()[:32]
            if clip_id in seen_ids:
                raise ValueError('Duplicate clip selection in plan')
            seen_ids.add(clip_id)
            planned.append(PlannedClip(clip_id, start, end, crop, caption, target))
        return cls(project_id=project_id, clips=tuple(planned))


@dataclass(frozen=True)
class PreparedProject:
    project_id: str
    source_path: Path
    source_sha256: str
    source_identity: str
    source_size: int
    source_duration_ms: int
    source_has_audio: bool
    source_dimensions: tuple[int, int]
    subtitle_path: Path | None
    subtitle_identity: str | None
    subtitle_size: int | None
    subtitle_sha256: str | None
    workspace_path: Path
    output_root: Path

    @property
    def has_subtitles(self) -> bool:
        return self.subtitle_path is not None and self.subtitle_sha256 is not None


@dataclass(frozen=True)
class DraftFailure:
    clip_id: str
    code: str


@dataclass(frozen=True)
class ValidatedDraft:
    clip_id: str
    output: object


@dataclass(frozen=True)
class DraftBatch:
    validated: tuple[ValidatedDraft, ...]
    failed: tuple[DraftFailure, ...]
    cancelled: tuple[str, ...]
    fixture_mode: bool


@dataclass(frozen=True)
class OutputTarget:
    clip_id: str
    path: Path


@dataclass(frozen=True)
class AutoClipInvocation:
    project: PreparedProject
    plan: ClipPlan
    targets: tuple[OutputTarget, ...]


_SRT_TIMESTAMP = re.compile(r'^(\d{2,}):([0-5]\d):([0-5]\d)[,.](\d{3})$')


def _parse_srt_timestamp(value: str) -> int:
    match = _SRT_TIMESTAMP.fullmatch(value)
    if not match:
        raise ValueError('Invalid SRT timestamp')
    hours, minutes, seconds, millis = (int(part) for part in match.groups())
    return (((hours * 60 + minutes) * 60 + seconds) * 1000) + millis


def _validate_srt(data: bytes, duration_ms: int) -> str:
    if not data or len(data) > 5_000_000:
        raise ValueError('Subtitle file is empty or exceeds its size limit')
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        raise ValueError('Subtitle file must be valid UTF-8 SRT') from None
    text = text.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not text or '\x00' in text:
        raise ValueError('Subtitle file is not a valid SRT document')
    blocks = re.split(r'\n[ \t]*\n+', text)
    if not 1 <= len(blocks) <= 10_000:
        raise ValueError('Subtitle cue count is outside safe bounds')
    for block in blocks:
        lines = block.split('\n')
        if len(lines) < 3 or not lines[0].strip().isdecimal():
            raise ValueError('Subtitle file contains an invalid SRT cue')
        timing = lines[1].split('-->')
        if len(timing) != 2:
            raise ValueError('Subtitle file contains an invalid SRT timing line')
        end_tokens = timing[1].strip().split(maxsplit=1)
        if not end_tokens:
            raise ValueError('Subtitle file contains an invalid SRT end timestamp')
        start_ms = _parse_srt_timestamp(timing[0].strip())
        end_ms = _parse_srt_timestamp(end_tokens[0])
        if start_ms < 0 or end_ms <= start_ms or end_ms > duration_ms:
            raise ValueError('Subtitle cue timing exceeds source duration')
        if not any(line.strip() for line in lines[2:]):
            raise ValueError('Subtitle cue has no caption text')
    return hashlib.sha256(data).hexdigest()


class AutoClipWorker:
    """Prepare local plans; only an explicit test fake can execute while runtime gating is closed."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        repository_root: Path,
        probe: MediaProbe | None = None,
        fixture_executor=None,
        fixture_mode: bool = False,
        max_source_bytes: int = 150_000_000,
    ):
        if type(fixture_mode) is not bool or type(max_source_bytes) is not int or max_source_bytes <= 0:
            raise ValueError('Invalid AutoClip worker configuration')
        if fixture_executor is not None and not fixture_mode:
            raise ValueError('An injected executor is accepted only in fixture mode')
        self.repository_root = Path(repository_root).absolute()
        self.workspace_root = inspect_root(workspace_root, repository=self.repository_root)
        self.probe = probe or MediaProbe()
        self.output_validator = MediaOutputValidator(
            repository_root=self.repository_root,
            probe=self.probe,
            max_bytes=max_source_bytes,
        )
        self.fixture_executor = fixture_executor
        self.fixture_mode = fixture_mode
        self.max_source_bytes = max_source_bytes
        self._projects: dict[str, PreparedProject] = {}

    def prepare(self, local_asset: Path, local_srt_or_none: Path | None = None) -> PreparedProject:
        source = validate_local_media_path(local_asset)
        source_root = inspect_root(source.parent, repository=self.repository_root)
        if self._roots_overlap(source_root.path, self.workspace_root.path):
            raise ValueError('Source and private worker workspace must be disjoint')
        before_identity, before_size, before_hash = self._hash_local(source_root, source.name, self.max_source_bytes)
        probed = self.probe.inspect(source, ProbeLimits(max_bytes=self.max_source_bytes), verify_decode=True)
        after_identity, after_size, after_hash = self._hash_local(source_root, source.name, self.max_source_bytes)
        if (before_identity, before_size, before_hash) != (after_identity, after_size, after_hash):
            raise ValueError('Source changed while preparing the local project')

        subtitle_path = None
        subtitle_identity = None
        subtitle_size = None
        subtitle_hash = None
        if local_srt_or_none is not None:
            subtitle_path = validate_local_media_path(local_srt_or_none)
            subtitle_root = inspect_root(subtitle_path.parent, repository=self.repository_root)
            if self._roots_overlap(subtitle_root.path, self.workspace_root.path):
                raise ValueError('Subtitle and private worker workspace must be disjoint')
            subtitle_identity, subtitle_size, subtitle_hash = self._hash_local(
                subtitle_root, subtitle_path.name, 5_000_000, read_all=True, duration_ms=probed.duration_ms,
            )

        project_id = uuid4().hex
        workspace_path = ensure_safe_subdirectories(self.workspace_root, (project_id,))
        output_root = ensure_safe_subdirectories(self.workspace_root, (project_id, 'outputs'))
        project = PreparedProject(
            project_id=project_id,
            source_path=source,
            source_sha256=before_hash,
            source_identity=before_identity,
            source_size=before_size,
            source_duration_ms=probed.duration_ms,
            source_has_audio=probed.has_audio,
            source_dimensions=(probed.width, probed.height),
            subtitle_path=subtitle_path,
            subtitle_identity=subtitle_identity,
            subtitle_size=subtitle_size,
            subtitle_sha256=subtitle_hash,
            workspace_path=workspace_path,
            output_root=output_root,
        )
        self._projects[project_id] = project
        return project

    @staticmethod
    def _roots_overlap(first: Path, second: Path) -> bool:
        return first.is_relative_to(second) or second.is_relative_to(first)

    def _hash_local(self, inspected_root, relative_name: str, max_bytes: int, *, read_all: bool = False, duration_ms: int = 0):
        with safe_open_read(inspected_root, relative_name) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size <= 0 or info.st_size > max_bytes:
                raise ValueError('Local source file is outside its regular-file or byte limits')
            hasher = hashlib.sha256()
            total = 0
            chunks = [] if read_all else None
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError('Local source file exceeds its byte limit')
                hasher.update(chunk)
                if chunks is not None:
                    chunks.append(chunk)
            if total != info.st_size:
                raise ValueError('Local source changed while hashing')
            digest = hasher.hexdigest()
            identity = f'{info.st_dev}:{info.st_ino}'
            data = b''.join(chunks) if chunks is not None else None
        if data is not None:
            _validate_srt(data, duration_ms)
        return identity, total, digest

    def render(
        self,
        project_id: str,
        plan: ClipPlan,
        cancellation: threading.Event | None = None,
    ) -> DraftBatch:
        project = self._projects.get(project_id)
        if project is None:
            raise ValueError('Prepared local project is unavailable in this worker session')
        if not isinstance(plan, ClipPlan) or plan.project_id != project.project_id:
            raise ValueError('Clip plan does not belong to the prepared project')
        normalized = ClipPlan.from_mapping(
            {
                'version': 1,
                'clips': [
                    {
                        'start_ms': clip.start_ms,
                        'end_ms': clip.end_ms,
                        'crop_preset_id': clip.crop_preset_id,
                        'caption_preset_id': clip.caption_preset_id,
                        'output_target': clip.output_target,
                    }
                    for clip in plan.clips
                ],
            },
            project_id=project.project_id,
            duration_ms=project.source_duration_ms,
            has_subtitles=project.has_subtitles,
        )
        if normalized != plan:
            raise ValueError('Clip plan identity or values are invalid')

        clip_ids = tuple(clip.clip_id for clip in plan.clips)
        if cancellation is not None and cancellation.is_set():
            return DraftBatch((), (), clip_ids, self.fixture_mode)
        if not self.fixture_mode or self.fixture_executor is None:
            return DraftBatch((), tuple(DraftFailure(cid, 'external_worker_disabled') for cid in clip_ids), (), False)
        changed_input = self._changed_input(project)
        if changed_input:
            return DraftBatch((), tuple(DraftFailure(cid, changed_input) for cid in clip_ids), (), True)

        self.workspace_root.revalidate()
        targets = tuple(OutputTarget(clip.clip_id, project.output_root / f'{clip.clip_id}.mp4') for clip in plan.clips)
        for target in targets:
            if target.path.exists() or target.path.is_symlink() or target.path.is_junction():
                return DraftBatch((), tuple(DraftFailure(cid, 'output_exists') for cid in clip_ids), (), True)

        invocation = AutoClipInvocation(project=project, plan=plan, targets=targets)
        try:
            manifest_text = self.fixture_executor(invocation, cancellation)
        except TimeoutError:
            return DraftBatch((), tuple(DraftFailure(cid, 'worker_timeout') for cid in clip_ids), (), True)
        except Exception:
            if cancellation is not None and cancellation.is_set():
                return DraftBatch((), (), clip_ids, True)
            return DraftBatch((), tuple(DraftFailure(cid, 'worker_error') for cid in clip_ids), (), True)
        if cancellation is not None and cancellation.is_set():
            return DraftBatch((), (), clip_ids, True)

        rows = self._parse_manifest(manifest_text, clip_ids)
        if rows is None:
            return DraftBatch((), tuple(DraftFailure(cid, 'manifest_invalid') for cid in clip_ids), (), True)

        changed_input = self._changed_input(project)
        if changed_input:
            return DraftBatch((), tuple(DraftFailure(cid, changed_input) for cid in clip_ids), (), True)

        validated = []
        failed = []
        cancelled = []
        by_clip = {clip.clip_id: clip for clip in plan.clips}
        target_by_id = {target.clip_id: target for target in targets}
        for clip_id, status, code in rows:
            if status == 'cancelled':
                cancelled.append(clip_id)
                continue
            if status == 'failed':
                failed.append(DraftFailure(clip_id, code))
                continue
            clip = by_clip[clip_id]
            target = target_by_id[clip_id]
            try:
                output = self.output_validator.validate(
                    target.path,
                    output_root=project.output_root,
                    expected_duration_ms=clip.end_ms - clip.start_ms,
                    source_has_audio=project.source_has_audio,
                    crop_preset_id=clip.crop_preset_id,
                    source_dimensions=project.source_dimensions,
                    cancellation=cancellation,
                )
            except (OSError, ValueError):
                if cancellation is not None and cancellation.is_set():
                    cancelled.append(clip_id)
                else:
                    failed.append(DraftFailure(clip_id, 'output_invalid'))
                continue
            validated.append(ValidatedDraft(clip_id, output))
        return DraftBatch(tuple(validated), tuple(failed), tuple(cancelled), True)

    def _changed_input(self, project: PreparedProject) -> str | None:
        try:
            source_root = inspect_root(project.source_path.parent, repository=self.repository_root)
            source_identity, source_size, source_hash = self._hash_local(
                source_root, project.source_path.name, self.max_source_bytes,
            )
        except (OSError, ValueError):
            return 'source_changed'
        if (source_identity, source_size, source_hash) != (
            project.source_identity, project.source_size, project.source_sha256,
        ):
            return 'source_changed'
        if project.subtitle_path is not None:
            try:
                subtitle_root = inspect_root(project.subtitle_path.parent, repository=self.repository_root)
                subtitle_identity, subtitle_size, subtitle_hash = self._hash_local(
                    subtitle_root,
                    project.subtitle_path.name,
                    5_000_000,
                    read_all=True,
                    duration_ms=project.source_duration_ms,
                )
            except (OSError, ValueError):
                return 'subtitles_changed'
            if (subtitle_identity, subtitle_size, subtitle_hash) != (
                project.subtitle_identity, project.subtitle_size, project.subtitle_sha256,
            ):
                return 'subtitles_changed'
        return None

    @staticmethod
    def _parse_manifest(payload, expected_clip_ids: tuple[str, ...]):
        if isinstance(payload, bytes):
            if len(payload) > 250_000:
                return None
            try:
                payload = payload.decode('utf-8')
            except UnicodeDecodeError:
                return None
        if not isinstance(payload, str) or not payload or len(payload) > 250_000:
            return None

        def unique_object(pairs):
            output = {}
            for key, value in pairs:
                if key in output:
                    raise ValueError('Duplicate manifest field')
                output[key] = value
            return output

        def reject_constant(value):
            raise ValueError(f'Invalid JSON constant {value}')

        try:
            data = json.loads(payload, object_pairs_hook=unique_object, parse_constant=reject_constant)
        except (json.JSONDecodeError, ValueError):
            return None
        if not isinstance(data, dict) or set(data) != {'version', 'drafts'} or type(data['version']) is not int or data['version'] != 1:
            return None
        drafts = data['drafts']
        if not isinstance(drafts, list) or len(drafts) != len(expected_clip_ids):
            return None
        expected = set(expected_clip_ids)
        parsed = []
        seen = set()
        for row in drafts:
            if not isinstance(row, dict) or not isinstance(row.get('clip_id'), str) or row['clip_id'] not in expected or row['clip_id'] in seen:
                return None
            clip_id = row['clip_id']
            status = row.get('status')
            if not isinstance(status, str):
                return None
            if status == 'complete' and set(row) == {'clip_id', 'status'}:
                code = ''
            elif status in {'failed', 'cancelled'} and set(row) == {'clip_id', 'status', 'code'}:
                code = row['code']
                if not isinstance(code, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,47}', code):
                    return None
            else:
                return None
            seen.add(clip_id)
            parsed.append((clip_id, status, code))
        if seen != expected:
            return None
        return tuple(parsed)
