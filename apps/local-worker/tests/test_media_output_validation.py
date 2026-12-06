"""AutoClip draft output acceptance is local, bounded, and fixture-only."""

from pathlib import Path

import pytest

from media_fixtures import component
from test_media_import import make_synthetic_video


def test_valid_h264_mp4_is_fully_decoded_and_hashed_inside_private_output_root(artifact_dir):
    mod = component('media.output_validation')
    repository = artifact_dir / 'repository'
    repository.mkdir()
    output_root = artifact_dir / 'private-job' / 'outputs'
    output_root.mkdir(parents=True)
    output = make_synthetic_video(output_root / 'draft.mp4', duration_s=2.0, with_audio=True)

    result = mod.MediaOutputValidator(repository_root=repository).validate(
        output,
        output_root=output_root,
        expected_duration_ms=2000,
        source_has_audio=True,
        crop_preset_id='preserve_source',
        source_dimensions=(320, 180),
    )

    assert result.path == output.absolute()
    assert result.actual_bytes == output.stat().st_size
    assert len(result.sha256) == 64
    assert result.video_codec == 'h264'
    assert result.full_decode_ok is True
    assert result.has_audio is True


def test_output_validator_rejects_outside_paths_bad_media_missing_audio_and_wrong_duration(artifact_dir):
    mod = component('media.output_validation')
    repository = artifact_dir / 'repository'
    repository.mkdir()
    output_root = artifact_dir / 'private-job' / 'outputs'
    output_root.mkdir(parents=True)
    outside = make_synthetic_video(artifact_dir / 'outside.mp4', duration_s=2.0, with_audio=True)
    validator = mod.MediaOutputValidator(repository_root=repository)

    with pytest.raises(ValueError, match='inside|outside|root'):
        validator.validate(
            outside,
            output_root=output_root,
            expected_duration_ms=2000,
            source_has_audio=True,
            crop_preset_id='preserve_source',
            source_dimensions=(320, 180),
        )

    malformed = output_root / 'malformed.mp4'
    malformed.write_bytes(b'not a playable video')
    with pytest.raises(ValueError):
        validator.validate(
            malformed,
            output_root=output_root,
            expected_duration_ms=2000,
            source_has_audio=True,
            crop_preset_id='preserve_source',
            source_dimensions=(320, 180),
        )

    silent = make_synthetic_video(output_root / 'silent.mp4', duration_s=2.0, with_audio=False)
    with pytest.raises(ValueError, match='audio'):
        validator.validate(
            silent,
            output_root=output_root,
            expected_duration_ms=2000,
            source_has_audio=True,
            crop_preset_id='preserve_source',
            source_dimensions=(320, 180),
        )

    with pytest.raises(ValueError, match='duration'):
        validator.validate(
            silent,
            output_root=output_root,
            expected_duration_ms=5000,
            source_has_audio=False,
            crop_preset_id='preserve_source',
            source_dimensions=(320, 180),
        )
