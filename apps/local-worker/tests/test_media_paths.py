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
