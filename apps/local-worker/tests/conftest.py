"""Disposable fixtures stay inside the user-approved artifact directory."""
from pathlib import Path
from uuid import uuid4
import pytest

ROOT = Path(__file__).resolve().parents[3]
ARTIFACTS = ROOT / ".local" / "test-artifacts"


def safe_artifact_dir(prefix="pytest"):
    # No cleanup is needed here: retain evidence. Pytest tmp_path is not used.
    path = ARTIFACTS / f"{prefix}-{uuid4().hex}"
    for parent in (ROOT / ".local", ARTIFACTS):
        if parent.is_symlink() or parent.is_junction():
            raise RuntimeError("Test root cannot be a link or junction")
    path.mkdir(parents=True)
    if not path.resolve().is_relative_to(ARTIFACTS.resolve()):
        raise RuntimeError("Test directory escapes approved root")
    return path


@pytest.fixture
def artifact_dir():
    return safe_artifact_dir()


@pytest.fixture
def store(artifact_dir):
    from clipintel.management.store import open_store
    db = open_store(artifact_dir / "test.sqlite3", str(uuid4()))
    yield db
    db.close()
