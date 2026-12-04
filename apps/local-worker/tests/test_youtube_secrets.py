"""Session-only YouTube keys; all values below are explicit fixtures."""
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from clipintel.integrations.secrets import CredentialError

KEY = 'fixture_youtube_key_never_live_123456789'
PROJECT = 'fixture-project'


def memory():
    name = 'clipintel.integrations.youtube_secrets'
    assert importlib.util.find_spec(name) is not None, 'Phase 3 memory-only YouTube key store is missing'
    return importlib.import_module(name).MemoryYouTubeKeyStore()


def test_store_missing_set_rotate_clear_and_no_secret_repr():
    store = memory()
    assert store.status() == {'configured': False, 'generation': None, 'state': 'missing', 'project_reference': None}
    with pytest.raises(CredentialError) as error:
        store.load_key()
    assert KEY not in str(error.value)
    first = store.store_key(KEY, PROJECT)
    assert first['configured'] and first['state'] == 'memory'
    assert first['project_reference'] == PROJECT
    credentials = store.load_key()
    assert credentials.api_key == KEY and credentials.project_reference == PROJECT
    assert KEY not in repr(credentials) + repr(store) + json.dumps(store.status())
    second = store.store_key(KEY, PROJECT)
    assert first['generation'] != second['generation']
    store.clear()
    store.clear()
    assert store.status()['state'] == 'missing'
    with pytest.raises(CredentialError):
        store.load_key()


@pytest.mark.parametrize('key,project', [('', PROJECT), (None, PROJECT), (True, PROJECT),
    ('a b', PROJECT), ('secret\nvalue', PROJECT), ('x' * 257, PROJECT),
    (KEY, ''), (KEY, None), (KEY, 'project\nsecret'), (KEY, 'x' * 201),
    (KEY, 'project-' + KEY), (KEY, 'project:reference'), (KEY, 'x' * 121)])
def test_invalid_input_does_not_replace_active_key(key, project):
    store = memory()
    active = store.store_key(KEY, PROJECT)
    with pytest.raises(CredentialError):
        store.store_key(key, project)
    assert store.status() == active
    assert store.load_key().api_key == KEY


def test_store_never_reads_files_env_or_legacy_credentials(artifact_dir, monkeypatch):
    legacy = artifact_dir / 'credentials'
    legacy.mkdir()
    path = legacy / 'youtube.dpapi'
    payload = b'fixture encrypted value must remain untouched'
    path.write_bytes(payload)
    monkeypatch.chdir(artifact_dir)
    monkeypatch.setenv('YOUTUBE_API_KEY', KEY)
    store = memory()
    assert not store.status()['configured']
    store.store_key(KEY, PROJECT)
    store.clear()
    assert path.read_bytes() == payload
    assert list(artifact_dir.rglob('*')) == [legacy, path]


def test_generation_guard_serializes_clear_and_replacement():
    store = memory()
    store.store_key(KEY, PROJECT)
    entered, finished = threading.Event(), threading.Event()
    def change():
        entered.set()
        store.clear()
        finished.set()
    with store.generation_guard():
        worker = threading.Thread(target=change)
        worker.start()
        assert entered.wait(2)
        assert not finished.wait(.02)
        assert store.load_key().api_key == KEY
    worker.join(2)
    assert finished.is_set() and not store.status()['configured']


def test_fresh_process_does_not_inherit_key():
    store = memory()
    store.store_key(KEY, PROJECT)
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).parents[1])}
    result = subprocess.run([sys.executable, '-B', '-c',
        'import json; from clipintel.integrations.youtube_secrets import MemoryYouTubeKeyStore; '
        'print(json.dumps(MemoryYouTubeKeyStore().status()))'],
        env=env, capture_output=True, text=True, timeout=20, check=True)
    assert KEY not in result.stdout + result.stderr
    assert json.loads(result.stdout)['state'] == 'missing'
