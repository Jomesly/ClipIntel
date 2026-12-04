"""YouTube-only foreground entry needs no Twitch key, file or secret IPC."""
import importlib
import socket
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from clipintel.integrations.youtube_secrets import MemoryYouTubeKeyStore

KEY = 'SyntheticYouTubeKey000000000000001'


def test_youtube_entry_prompts_for_one_key_same_process_and_clears(artifact_dir, monkeypatch, capsys):
    module = importlib.import_module('clipintel.integrations.session')
    store = MemoryYouTubeKeyStore()
    monkeypatch.setattr(module, 'MemoryYouTubeKeyStore', lambda: store, raising=False)
    monkeypatch.setattr(module.sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    prompts = []
    def prompt(label):
        prompts.append(label)
        assert 'Twitch' not in label
        return KEY
    monkeypatch.setattr(module.getpass, 'getpass', prompt)
    seen = []
    def serve(app, **kwargs):
        assert app.state.discovery.youtube_key_store is store
        assert store.load_key().api_key == KEY
        assert not app.state.discovery.secret_store.status()['configured']
        assert not kwargs.get('reload') and kwargs.get('workers', 1) == 1
        seen.append(app.state.discovery)
    monkeypatch.setattr(module.uvicorn, 'run', serve)
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0)); port = probe.getsockname()[1]
    result = module.session_main(['--data-dir',str(artifact_dir/'data'),'--api-origin',f'http://127.0.0.1:{port}',
        '--provider','youtube','--project-reference','synthetic-project','--youtube-console-limit','5000'])
    assert result == 0
    assert len(prompts) == 1 and seen[0].stopping.is_set()
    assert not store.status()['configured']
    assert seen[0].config['youtube_console_limit'] == 5000
    output = capsys.readouterr()
    assert KEY not in output.out+output.err
    assert not any(KEY.encode() in p.read_bytes() for p in (artifact_dir/'data').rglob('*') if p.is_file())


def test_youtube_project_validation_happens_before_private_entry(artifact_dir, monkeypatch):
    module = importlib.import_module('clipintel.integrations.session')
    monkeypatch.setattr(module.getpass, 'getpass', lambda label: (_ for _ in ()).throw(AssertionError('Prompted too early')))
    assert module.session_main(['--data-dir',str(artifact_dir),'--provider','youtube','--project-reference','invalid/reference']) == 1


def test_standalone_verifier_is_passive_and_names_its_separate_process_scope(artifact_dir):
    root=Path(__file__).resolve().parents[3]
    result=subprocess.run(['powershell','-NoProfile','-File',str(root/'scripts/verify-youtube.ps1')],
        capture_output=True,text=True,timeout=20)
    assert result.returncode == 0, result.stderr
    status=json.loads(result.stdout)
    assert status['scope'] == 'separate-process'
    assert status['configured'] is False and status['state'] == 'missing'
    assert status['live_verification'] == 'NOT RUN'
