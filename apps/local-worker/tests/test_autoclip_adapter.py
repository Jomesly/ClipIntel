"""Fixture-only AutoClip plan contract tests; no upstream worker is launched."""

import json
import importlib.util
from pathlib import Path
import pytest

from media_fixtures import component
from test_media_import import make_synthetic_video


def _clip(start=1000, end=3500, **overrides):
    return {
        'start_ms': start,
        'end_ms': end,
        'crop_preset_id': 'preserve_source',
        'caption_preset_id': 'provided_srt',
        'output_target': 'verify',
        **overrides,
    }


def test_clip_plan_accepts_bounded_local_preset_selection():
    mod = component('editing.autoclip_adapter')
    plan = mod.ClipPlan.from_mapping(
        {'version': 1, 'clips': [_clip()]},
        project_id='fixture-project',
        duration_ms=5000,
        has_subtitles=True,
    )

    assert plan.project_id == 'fixture-project'
    assert len(plan.clips) == 1
    clip = plan.clips[0]
    assert (clip.start_ms, clip.end_ms) == (1000, 3500)
    assert clip.crop_preset_id == 'preserve_source'
    assert clip.caption_preset_id == 'provided_srt'
    assert clip.output_target == 'verify'
    assert len(clip.clip_id) == 32


@pytest.mark.parametrize('payload,duration_ms,has_subtitles', [
    ({'version': 1, 'clips': [_clip(output_path='C:/outside.mp4')]}, 5000, True),
    ({'version': 1, 'extra': 'ignored fields are forbidden', 'clips': [_clip()]}, 5000, True),
    ({'version': 1, 'clips': [_clip(start=True)]}, 5000, True),
    ({'version': 1, 'clips': [_clip(end=5001)]}, 5000, True),
    ({'version': 1, 'clips': [_clip(output_target='Approved')]}, 5000, True),
    ({'version': 1, 'clips': [_clip(caption_preset_id='provided_srt')]}, 5000, False),
    ({'version': 1, 'clips': [_clip(crop_preset_id='../../template.html')]}, 5000, True),
    ({'version': 1, 'clips': [_clip(crop_preset_id=[])]}, 5000, True),
    ({'version': 1, 'clips': [_clip(output_target=[])]}, 5000, True),
    ({'version': 1, 'clips': []}, 5000, True),
])
def test_clip_plan_rejects_paths_unknown_fields_invalid_bounds_and_unavailable_presets(payload, duration_ms, has_subtitles):
    mod = component('editing.autoclip_adapter')
    with pytest.raises(ValueError):
        mod.ClipPlan.from_mapping(
            payload,
            project_id='fixture-project',
            duration_ms=duration_ms,
            has_subtitles=has_subtitles,
        )


def test_prepare_hashes_and_probes_local_asset_and_accepts_bounded_srt(artifact_dir):
    mod = component('editing.autoclip_adapter')
    repository = artifact_dir / 'repository'
    workspace_root = artifact_dir / 'private-worker'
    inputs = artifact_dir / 'inputs'
    for directory in (repository, workspace_root, inputs):
        directory.mkdir(parents=True)
    source = make_synthetic_video(inputs / 'source.mp4', duration_s=2.0, with_audio=True)
    source_before = source.read_bytes()
    subtitles = inputs / 'captions.srt'
    subtitles.write_text('1\n00:00:00,000 --> 00:00:01,000\nFixture caption\n', encoding='utf-8')
    worker = mod.AutoClipWorker(
        workspace_root=workspace_root,
        repository_root=repository,
        fixture_mode=True,
        fixture_executor=lambda invocation, cancellation: '{}',
    )

    project = worker.prepare(source, subtitles)

    assert project.has_subtitles is True
    assert project.source_sha256
    assert project.subtitle_sha256
    assert project.source_duration_ms == 2000
    assert project.workspace_path.is_relative_to(workspace_root)
    assert project.output_root.is_dir()
    assert source.read_bytes() == source_before


@pytest.mark.parametrize('subtitle_text', [
    'not an SRT document',
    '1\n00:00:00,000 --> \nMissing end timestamp\n',
    '1\n00:00:00,000 --> 00:00:03,000\nBeyond source duration\n',
    '1\n00:00:02,000 --> 00:00:01,000\nReversed timing\n',
])
def test_prepare_rejects_invalid_srt_instead_of_claiming_captions_success(artifact_dir, subtitle_text):
    mod = component('editing.autoclip_adapter')
    repository = artifact_dir / 'repository'
    workspace_root = artifact_dir / 'private-worker'
    inputs = artifact_dir / 'inputs'
    for directory in (repository, workspace_root, inputs):
        directory.mkdir()
    source = make_synthetic_video(inputs / 'source.mp4', duration_s=2.0, with_audio=True)
    subtitles = inputs / 'captions.srt'
    subtitles.write_text(subtitle_text, encoding='utf-8')
    worker = mod.AutoClipWorker(
        workspace_root=workspace_root,
        repository_root=repository,
        fixture_mode=True,
        fixture_executor=lambda invocation, cancellation: '{}',
    )

    with pytest.raises(ValueError, match='(?i)subtitle|SRT|caption'):
        worker.prepare(source, subtitles)


def _render_fixture(artifact_dir, *, fixture_mode=True, executor=None, with_subtitles=True):
    mod = component('editing.autoclip_adapter')
    repository = artifact_dir / 'repository'
    workspace_root = artifact_dir / 'private-worker'
    inputs = artifact_dir / 'inputs'
    for directory in (repository, workspace_root, inputs):
        directory.mkdir(parents=True)
    source = make_synthetic_video(inputs / 'source.mp4', duration_s=2.0, with_audio=True)
    subtitles = inputs / 'captions.srt' if with_subtitles else None
    if subtitles:
        subtitles.write_text('1\n00:00:00,000 --> 00:00:01,500\nFixture caption\n', encoding='utf-8')
    worker = mod.AutoClipWorker(
        workspace_root=workspace_root,
        repository_root=repository,
        fixture_mode=fixture_mode,
        fixture_executor=executor,
    )
    project = worker.prepare(source, subtitles)
    plan = mod.ClipPlan.from_mapping(
        {'version': 1, 'clips': [_clip(start=250, end=1750, caption_preset_id='provided_srt' if subtitles else 'none')]},
        project_id=project.project_id,
        duration_ms=project.source_duration_ms,
        has_subtitles=project.has_subtitles,
    )
    return mod, worker, project, plan


def test_fixture_render_validates_output_while_default_worker_never_launches_external_runtime(artifact_dir):
    payload = {'output': None}

    def fake_executor(invocation, cancellation):
        target = invocation.targets[0]
        payload['output'] = target.path
        make_synthetic_video(target.path, duration_s=1.5, with_audio=True)
        return json.dumps({'version': 1, 'drafts': [{'clip_id': target.clip_id, 'status': 'complete'}]})

    mod, worker, project, plan = _render_fixture(artifact_dir / 'fixture', executor=fake_executor)
    batch = worker.render(project.project_id, plan)
    assert len(batch.validated) == 1
    assert not batch.failed and not batch.cancelled
    assert batch.fixture_mode is True
    assert batch.validated[0].output.path == payload['output']
    assert batch.validated[0].output.full_decode_ok is True

    disabled_mod, disabled_worker, disabled_project, disabled_plan = _render_fixture(
        artifact_dir / 'disabled', fixture_mode=False, with_subtitles=False,
    )
    disabled = disabled_worker.render(disabled_project.project_id, disabled_plan)
    assert disabled.validated == ()
    assert [failure.code for failure in disabled.failed] == ['external_worker_disabled']
    assert disabled.fixture_mode is False


@pytest.mark.parametrize('manifest_factory', [
    lambda clip_id: '{',
    lambda clip_id: json.dumps({'version': 1, 'drafts': [{'clip_id': clip_id, 'status': 'complete', 'path': '../../outside.mp4'}]}),
    lambda clip_id: json.dumps({'version': 1, 'drafts': [{'clip_id': clip_id, 'status': [], 'code': 'bad'}]}),
    lambda clip_id: '{"version":1,"version":1,"drafts":[]}',
])
def test_render_rejects_partial_duplicate_and_path_poisoned_manifests(artifact_dir, manifest_factory):
    def fake_executor(invocation, cancellation):
        return manifest_factory(invocation.targets[0].clip_id)

    mod, worker, project, plan = _render_fixture(artifact_dir, executor=fake_executor)
    batch = worker.render(project.project_id, plan)
    assert batch.validated == ()
    assert [failure.code for failure in batch.failed] == ['manifest_invalid']


@pytest.mark.parametrize('changed_input', ['source', 'subtitles'])
def test_render_rechecks_prepared_source_and_subtitles_before_external_execution(artifact_dir, changed_input):
    launched = []

    def fake_executor(invocation, cancellation):
        launched.append(True)
        return '{}'

    mod, worker, project, plan = _render_fixture(artifact_dir, executor=fake_executor)
    changed_path = project.source_path if changed_input == 'source' else project.subtitle_path
    changed_path.write_bytes(changed_path.read_bytes() + b'changed')

    batch = worker.render(project.project_id, plan)
    assert launched == []
    assert batch.validated == ()
    assert [failure.code for failure in batch.failed] == [f'{changed_input}_changed']


def test_render_reports_timeout_and_mid_fixture_cancellation_as_distinct_drafts(artifact_dir):
    def timed_out(invocation, cancellation):
        raise TimeoutError('fixture timeout')

    _, timeout_worker, timeout_project, timeout_plan = _render_fixture(artifact_dir / 'timeout', executor=timed_out)
    timeout_batch = timeout_worker.render(timeout_project.project_id, timeout_plan)
    assert [failure.code for failure in timeout_batch.failed] == ['worker_timeout']

    import threading
    cancellation = threading.Event()

    def cancelled(invocation, token):
        token.set()
        return json.dumps({'version': 1, 'drafts': [{'clip_id': invocation.targets[0].clip_id, 'status': 'complete'}]})

    _, cancel_worker, cancel_project, cancel_plan = _render_fixture(artifact_dir / 'cancelled', executor=cancelled)
    cancel_batch = cancel_worker.render(cancel_project.project_id, cancel_plan, cancellation)
    assert cancel_batch.validated == ()
    assert cancel_batch.failed == ()
    assert len(cancel_batch.cancelled) == 1


def test_read_only_external_worker_audit_flags_egress_telemetry_and_dynamic_execution(artifact_dir):
    tool_path = Path(__file__).resolve().parents[3] / 'tools' / 'phase5' / 'audit_external_worker.py'
    spec = importlib.util.spec_from_file_location('audit_external_worker_fixture', tool_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source_root = artifact_dir / 'upstream-source-fixture'
    source_root.mkdir()
    (source_root / 'pipeline.py').write_text(
        'import requests\nimport sentry_sdk\nimport subprocess\n'
        'requests.post("https://telemetry.invalid")\n'
        'subprocess.Popen(["ffmpeg"])\n'
        'eval("print(1)")\n',
        encoding='utf-8',
    )

    report = module.audit_source(source_root)
    categories = {finding['category'] for finding in report['findings']}
    assert {'network', 'telemetry', 'process_execution', 'dynamic_execution'} <= categories
    assert report['runtime_containment_proven'] is False
    assert report['safe_to_enable'] is False


def test_clean_static_audit_never_claims_runtime_containment(artifact_dir):
    tool_path = Path(__file__).resolve().parents[3] / 'tools' / 'phase5' / 'audit_external_worker.py'
    spec = importlib.util.spec_from_file_location('audit_external_worker_clean_fixture', tool_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source_root = artifact_dir / 'clean-upstream-source-fixture'
    source_root.mkdir()
    (source_root / 'pipeline.py').write_text('def render_local_file(path):\n    return path\n', encoding='utf-8')

    report = module.audit_source(source_root)
    assert report['findings'] == []
    assert report['safe_to_enable'] is False
    assert report['runtime_containment_proven'] is False
