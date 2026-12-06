"""Planning paths does not create media folders or grant file access."""
from datetime import timedelta
from uuid import uuid4

import pytest

from media_fixtures import NOW, component


def test_original_manila_midnight_and_stable_filename_roles():
    paths = component('storage.paths')
    clip = str(uuid4())
    first = paths.media_relative_path('Fixture Group',('Fixture Creator',),NOW,clip)
    second = paths.media_relative_path('Fixture Group',('Fixture Creator',),NOW+timedelta(seconds=1),clip,final=True)
    assert str(first).replace('\\','/').startswith('Fixture Group/2026-12-04/Verify/Fixture Creator_235959_')
    assert str(second).replace('\\','/').startswith('Fixture Group/2026-12-05/Verify/Fixture Creator_000000_')
    assert second.name.endswith('_FINAL.mp4')
    assert paths.media_relative_path('Fixture Group',('Fixture Creator',),NOW,clip) == first
    assert paths.media_relative_path('Fixture Group',('Fixture Creator',),NOW,str(uuid4())) != first


@pytest.mark.parametrize('label', ['..','a/b','a\\b','CON','a:stream','trailing.','NUL.mp4','a\x00b'])
def test_invalid_storage_components_are_refused(label):
    with pytest.raises(ValueError):
        component('storage.paths').media_relative_path(label,('Fixture',),NOW,str(uuid4()))


def test_root_identity_preflight_refuses_missing_root_and_repository(artifact_dir):
    paths = component('storage.paths')
    with pytest.raises(ValueError):
        paths.inspect_root(artifact_dir/'absent',repository=artifact_dir)
    root = artifact_dir/'fixture-media'
    root.mkdir()
    with pytest.raises(ValueError):
        paths.inspect_root(root,repository=artifact_dir)
    inspected = paths.inspect_root(root,repository=artifact_dir/'different-repository')
    assert inspected.path == root.absolute()
    assert inspected.identity
    inspected.revalidate()
    # Existing root disappearance is unavailable; never recreate it.
    root.rmdir()  # Unique generated fixture under the pre-approved artifact root.
    with pytest.raises(ValueError):
        inspected.revalidate()


def test_handle_level_safety_rejects_junctions_and_reads_verified_files(artifact_dir):
    import os
    import subprocess
    paths = component('storage.paths')
    root = artifact_dir / 'safe-root'
    outside = artifact_dir / 'outside-secret'
    root.mkdir()
    outside.mkdir()
    (outside / 'escape.mp4').write_bytes(b'escape')
    inspected = paths.inspect_root(root, repository=artifact_dir / 'other-repo')

    # Verified safe subdirectory creation & regular file read succeed.
    verify_dir = paths.ensure_safe_subdirectories(inspected, ('Fixture Group', '2026-12-04', 'Verify'))
    assert verify_dir.is_dir()
    sample = verify_dir / 'sample.mp4'
    sample.write_bytes(b'hello-media')
    with paths.safe_open_read(inspected, 'Fixture Group/2026-12-04/Verify/sample.mp4') as stream:
        assert stream.read() == b'hello-media'
    with pytest.raises(ValueError):
        with paths.safe_open_read(inspected, '../outside-secret/escape.mp4'):
            pass

    # Real NTFS junction on Windows (or symlink on POSIX) MUST be rejected by handle checks.
    linked = root / 'LinkedGroup'
    if os.name == 'nt':
        res = subprocess.run(['cmd', '/c', 'mklink', '/J', str(linked), str(outside)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
    else:
        linked.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        paths.inspect_root(linked, repository=artifact_dir / 'other-repo')
    with pytest.raises(ValueError):
        paths.ensure_safe_subdirectories(inspected, ('LinkedGroup', '2026-12-04', 'Verify'))
    with pytest.raises(ValueError):
        with paths.safe_open_read(inspected, 'LinkedGroup/escape.mp4'):
            pass


def test_atomic_promote_file_moves_without_overwrite_or_visible_partials(artifact_dir):
    paths = component('storage.paths')
    root = artifact_dir / 'visible-lib'
    staging = artifact_dir / 'private-staging'
    root.mkdir()
    staging.mkdir()
    inspected = paths.inspect_root(root, repository=artifact_dir / 'other-repo')

    staged_one = staging / 'draft-one.mp4'
    staged_one.write_bytes(b'first-validated-mp4')
    rel = paths.media_relative_path('Fixture Group', ('Fixture Creator',), NOW, str(uuid4()))

    promoted = paths.atomic_promote_file(staged_one, inspected, rel)
    assert promoted == inspected.path / rel
    assert promoted.read_bytes() == b'first-validated-mp4'
    assert not staged_one.exists()
    assert [p.name for p in promoted.parent.iterdir()] == [rel.name]

    # A second promotion to the exact same path MUST fail and never overwrite existing media.
    staged_two = staging / 'draft-two.mp4'
    staged_two.write_bytes(b'second-must-not-overwrite')
    with pytest.raises(FileExistsError):
        paths.atomic_promote_file(staged_two, inspected, rel)
    assert promoted.read_bytes() == b'first-validated-mp4'
    assert staged_two.is_file()


@pytest.mark.parametrize('bad_rel', [
    'Fixture/./2026-12-04/Verify/a.mp4',
    'Fixture//2026-12-04/Verify/a.mp4',
    'Fixture/2026-12-04/Verify/CON .mp4',
    'Fixture/2026-12-04/Verify/CONIN$.mp4',
    'Fixture/2026-12-04/Verify/COM\u00b9.mp4',
    'Fixture/Raw/Verify/clip.mp4',
    'Fixture/2026-12-04/Verify/.mp4',
])
def test_paths_reject_dot_segments_dos_device_names_and_invalid_visible_dates(artifact_dir, bad_rel):
    paths = component('storage.paths')
    root = artifact_dir / 'strict-lib'
    staging = artifact_dir / 'strict-staging'
    root.mkdir()
    staging.mkdir()
    inspected = paths.inspect_root(root, repository=artifact_dir / 'other-repo')
    staged = staging / 'ok.mp4'
    staged.write_bytes(b'valid-mp4')
    with pytest.raises(ValueError):
        paths.atomic_promote_file(staged, inspected, bad_rel)
    assert staged.is_file()
