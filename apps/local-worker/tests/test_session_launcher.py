"""Foreground session boundaries; fixtures cannot establish native hidden-console acceptance."""
import importlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
import warnings

import pytest
import httpx
from clipintel.api import create_app
from clipintel.integrations import secrets
from test_session_credentials import CLIENT, SECRET, TOKEN

ROOT = Path(__file__).resolve().parents[3]


def session():
    return importlib.import_module('clipintel.integrations.session')


@pytest.fixture
def entry(artifact_dir, monkeypatch):
    module = session()
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    listener.close()
    args = ['--data-dir', str(artifact_dir / 'data'), '--api-origin', f'http://127.0.0.1:{port}']
    provider = secrets.MemoryCredentialStore()
    monkeypatch.setattr(module, 'MemoryCredentialStore', lambda: provider)
    monkeypatch.setattr(module.sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    values = iter((CLIENT, SECRET))
    monkeypatch.setattr(module.getpass, 'getpass', lambda prompt: next(values))
    yield module, args, provider, port


@pytest.mark.parametrize('mode', ['redirected', 'echo'])
def test_noninteractive_or_echo_fallback_refused(entry, monkeypatch, capsys, mode):
    module, args, provider, _ = entry
    if mode == 'redirected':
        monkeypatch.setattr(module.sys, 'stdin', SimpleNamespace(isatty=lambda: False))
    else:
        def echoed(prompt):
            warnings.warn('Cannot hide entry', module.getpass.GetPassWarning)
            pytest.fail('Echoed fallback continued')
        monkeypatch.setattr(module.getpass, 'getpass', echoed)
    monkeypatch.setattr(module, 'create_app', lambda *a, **k: pytest.fail('Unsafe app startup'))
    assert module.session_main(args) == 1
    assert provider.status()['state'] == 'missing'
    output = capsys.readouterr()
    assert CLIENT not in output.out + output.err and SECRET not in output.out + output.err


@pytest.mark.parametrize('failure', ['cancel', 'eof', 'construct', 'serve'])
def test_cancel_or_startup_failure_clears_store(entry, monkeypatch, capsys, failure):
    module, args, provider, _ = entry
    seen = []
    if failure in ('cancel', 'eof'):
        def cancelled(prompt):
            if not seen:
                seen.append(True)
                return CLIENT
            raise KeyboardInterrupt() if failure == 'cancel' else EOFError()
        monkeypatch.setattr(module.getpass, 'getpass', cancelled)
    elif failure == 'construct':
        def failed(*args, **kwargs):
            raise RuntimeError(SECRET)  # Never echo an unsafe exception.
        monkeypatch.setattr(module, 'create_app', failed)
    else:
        def failed(app, **kwargs):
            seen.append(app.state.discovery)
            raise RuntimeError(SECRET)
        monkeypatch.setattr(module.uvicorn, 'run', failed)
    assert module.session_main(args) == 1
    assert not provider.status()['configured']
    if failure == 'serve':
        assert seen[0].stopping.is_set()
        assert seen[0].http.client.is_closed
    output = capsys.readouterr()
    assert SECRET not in output.out + output.err


def test_server_uses_same_in_memory_provider_and_exit_closes_resources(entry, monkeypatch):
    module, args, provider, port = entry
    seen = []
    def serve(app, **kwargs):
        assert app.state.discovery.secret_store is provider
        assert provider.load_twitch().secret == SECRET
        assert kwargs['host'] == '127.0.0.1' and kwargs['port'] == port
        assert kwargs['access_log'] is False
        assert not kwargs.get('reload') and kwargs.get('workers', 1) == 1
        assert not app.state.discovery.gate().allowed
        seen.append(app.state.discovery)
    monkeypatch.setattr(module.uvicorn, 'run', serve)
    assert module.session_main(args) == 0
    assert provider.status()['state'] == 'missing'
    assert seen[0].stopping.is_set()
    assert seen[0].http.client.is_closed


def test_occupied_api_port_refused_before_prompts_or_app(entry, monkeypatch):
    module, args, provider, port = entry
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', port))
        listener.listen()
        monkeypatch.setattr(module.getpass, 'getpass', lambda *a: pytest.fail('Prompted on occupied port'))
        monkeypatch.setattr(module, 'create_app', lambda *a, **k: pytest.fail('Constructed on occupied port'))
        assert module.session_main(args) == 1
    assert not provider.status()['configured']


@pytest.mark.parametrize('origin', ['http://localhost:9876', 'https://127.0.0.1:9876',
                                  'http://127.0.0.1:0', 'http://127.0.0.1:99999',
                                  'http://a:b@127.0.0.1:9876', 'http://127.0.0.1:9876/path'])
def test_invalid_origins_refused_before_prompt(entry, monkeypatch, origin):
    module, args, _, _ = entry
    args[-1] = origin
    monkeypatch.setattr(module.getpass, 'getpass', lambda *a: pytest.fail('Prompted for unsafe origin'))
    assert module.session_main(args) == 1


def test_standalone_verifier_reports_scope_not_running_worker(artifact_dir, capsys):
    from clipintel.integrations.twitch_auth import verify_main
    assert verify_main(['--data-dir', str(artifact_dir / 'missing')]) == 2
    output = json.loads(capsys.readouterr().out)
    assert output['scope'] == 'separate_process'
    assert output['running_session_checked'] is False


@pytest.mark.skipif(os.name != 'nt', reason='Windows launcher')
@pytest.mark.parametrize('failure', [False, True])
def test_launcher_stops_only_owned_frontend_and_preserves_global_state(artifact_dir, failure):
    # Execute the actual script; replace only foreground executable invocation and
    # process/network boundaries. No production bypass or real PID termination.
    source = (ROOT / 'scripts/start-local.ps1').read_text()
    assert '[switch]$SessionOnly' in source
    invocation = '& $python @sessionArguments'
    assert invocation in source
    source = source.replace(invocation, 'Invoke-FixtureWorker @sessionArguments')
    source = source.replace('$projectRoot = Split-Path -Parent $PSScriptRoot',
                            "$projectRoot = '" + str(ROOT).replace("'", "''") + "'")
    global_state = ROOT / '.local/local-processes.json'
    before = global_state.read_bytes() if global_state.exists() else None
    fixture = artifact_dir / 'launcher-fixture.ps1'
    trace = artifact_dir / 'trace.json'
    script = r'''
$ErrorActionPreference = 'Stop'
$events = [Collections.Generic.List[string]]::new()
function Get-NetTCPConnection { return }
function Start-Process {
    param($FilePath,$ArgumentList,$WorkingDirectory,$WindowStyle,[switch]$PassThru,$RedirectStandardOutput,$RedirectStandardError)
    if ($FilePath -notlike '*node.exe' -or $WindowStyle -ne 'Hidden') { throw 'Unexpected child' }
    $events.Add('web-start')
    return [pscustomobject]@{Id=987654321;HasExited=$false;StartTime=[datetime]::UtcNow}
}
function Stop-Process { param($Id) $events.Add("stop-$Id") }
function Invoke-FixtureWorker {
    $events.Add('foreground-worker')
    $global:LASTEXITCODE = FAILURE
}
try {
    & ([scriptblock]::Create(__FIXTURE_SOURCE__)) -SessionOnly -DataDirectory __FIXTURE_DATA__
} catch { Write-Output $_.Exception.Message; $events.Add('failed') }
$events | ConvertTo-Json | Set-Content -LiteralPath __FIXTURE_TRACE__
'''.replace('FAILURE', '1' if failure else '0')
    # Single-quoted here-string preserves script text without evaluating it.
    script = script.replace('__FIXTURE_SOURCE__', "@'\n" + source + "\n'@")
    for key, value in [('__FIXTURE_DATA__', artifact_dir / 'data'), ('__FIXTURE_TRACE__', trace)]:
        script = script.replace(key, "'" + str(value).replace("'", "''") + "'")
    fixture.write_text(script, encoding='utf-8')
    result = subprocess.run(['powershell', '-NoProfile', '-File', str(fixture)],
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    events = json.loads(trace.read_text(encoding='utf-8-sig'))
    assert events == ['web-start', 'foreground-worker', 'stop-987654321'] + (['failed'] if failure else []), result.stdout
    assert (global_state.read_bytes() if global_state.exists() else None) == before
    assert CLIENT not in result.stdout + result.stderr and SECRET not in result.stdout + result.stderr


@pytest.mark.skipif(os.name != 'nt', reason='Windows launcher')
def test_launcher_refuses_current_occupied_ports_before_prompting(artifact_dir):
    # This test never invokes stop-local; an occupied port is the intended boundary.
    with socket.socket() as check:
        if check.connect_ex(('127.0.0.1', 3000)) != 0:
            pytest.skip('No occupied standard port available for safe refusal test')
    result = subprocess.run(['powershell', '-NoProfile', '-File', str(ROOT / 'scripts/start-local.ps1'),
                             '-SessionOnly', '-DataDirectory', str(artifact_dir / 'unused')],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
    assert result.returncode != 0 and 'occupied' in result.stderr
    assert 'hidden' not in result.stdout
    assert not (artifact_dir / 'unused').exists()


def test_actual_session_worker_restart_preserves_sqlite_but_not_credentials(artifact_dir):
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    origin = f'http://127.0.0.1:{port}'
    data = artifact_dir / 'data'
    # Test-only terminal boundary and shutdown signal; values imported from test
    # source, never sent via arguments/environment/files/stdin to production.
    helper = artifact_dir / 'fixture_worker.py'
    helper.write_text('''import json, sys, threading
from types import SimpleNamespace
from test_session_credentials import CLIENT, SECRET
from clipintel.integrations import session
from clipintel.integrations.secrets import MemoryCredentialStore
real_input = sys.stdin
sys.stdin = SimpleNamespace(isatty=lambda: True)
values = iter((CLIENT, SECRET))
session.getpass.getpass = lambda prompt: next(values)
store = MemoryCredentialStore()
session.MemoryCredentialStore = lambda: store
uvicorn = session.uvicorn
runtime = None
def serve(app, **kwargs):
    global runtime
    runtime = app.state.discovery
    server = uvicorn.Server(uvicorn.Config(app, **kwargs))
    def stop():
        real_input.readline()
        server.should_exit = True
    threading.Thread(target=stop, daemon=True).start()
    server.run()
session.uvicorn.run = serve
code = session.session_main(sys.argv[1:])
print(json.dumps({'fixture_cleanup': store.status()['state'],
                  'http_closed': runtime.http.client.is_closed if runtime else False}))
raise SystemExit(code)
''', encoding='utf-8')
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((str(ROOT / 'apps/local-worker'), str(Path(__file__).parent))),
           'CLIPINTEL_DATA_DIR': str(data), 'CLIPINTEL_API_ORIGIN': origin,
           'CLIPINTEL_WEB_ORIGIN': 'http://127.0.0.1:3000'}
    env.pop('CLIPINTEL_SECURE_COOKIES', None)

    def interact(command, configured, creator_id=None):
        log = artifact_dir / ('session-worker.log' if configured else 'restarted-worker.log')
        with log.open('w', encoding='utf-8') as output:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=output, stderr=output,
                                       text=True, env=env, cwd=ROOT)
            try:
                with httpx.Client(base_url=origin, trust_env=False, timeout=2) as client:
                    for _ in range(200):
                        assert process.poll() is None, log.read_text()
                        try:
                            if client.get('/api/v1/health').status_code == 200:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(.05)
                    else:
                        pytest.fail('Isolated fixture worker did not become ready')
                    client.headers['Origin'] = env['CLIPINTEL_WEB_ORIGIN']
                    token = json.loads((data / 'bootstrap.json').read_text())['token']
                    response = client.post('/api/v1/session/bootstrap', json={'token': token})
                    assert response.status_code == 200
                    client.headers['X-CSRF-Token'] = response.json()['csrf_token']
                    settings = client.get('/api/v1/discovery/settings').json()
                    assert settings['credentials_present'] is configured
                    assert settings['live_enabled'] is False
                    if configured:
                        result = client.post('/api/v1/creators', json={'display_name': 'Restart persistence fixture'})
                        assert result.status_code == 200
                        creator_id = result.json()['id']
                    else:
                        assert client.get('/api/v1/creators/' + creator_id).json()['display_name'] == 'Restart persistence fixture'
                    exported = client.get('/api/v1/exports/configuration').content
                    assert all(value.encode() not in exported for value in (CLIENT, SECRET, TOKEN))
            finally:
                # Only our child is signalled. Session helper exits gracefully;
                # ordinary restart has no credentials and is stopped by its handle.
                if configured and process.poll() is None:
                    process.stdin.write('stop\n')
                    process.stdin.flush()
                    process.wait(timeout=15)
                elif process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)
                process.stdin.close()
        if configured:
            assert process.returncode == 0, log.read_text()
            assert '"fixture_cleanup": "missing", "http_closed": true' in log.read_text()
        return creator_id

    creator_id = interact([sys.executable, '-B', str(helper), '--data-dir', str(data), '--api-origin', origin], True)
    interact([sys.executable, '-B', '-m', 'uvicorn', 'clipintel.api:create_local_app', '--factory',
              '--host', '127.0.0.1', '--port', str(port), '--no-access-log'], False, creator_id)
    assert not (data / 'credentials').exists()
    for path in artifact_dir.rglob('*'):
        if path.is_file():
            assert all(value.encode() not in path.read_bytes() for value in (CLIENT, SECRET, TOKEN))
