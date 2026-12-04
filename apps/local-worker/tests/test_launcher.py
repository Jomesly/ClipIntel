"""Runs explicit Windows start/stop with only disposable application data."""
import os
from pathlib import Path
import subprocess
import time
from urllib.request import urlopen
import pytest

ROOT=Path(__file__).resolve().parents[3]


@pytest.mark.skipif(os.name!='nt',reason='Windows launcher')
def test_launcher_starts_loopback_and_stops_only_its_processes(artifact_dir):
    env={**os.environ,'TEMP':str(artifact_dir),'TMP':str(artifact_dir)}
    command=['powershell','-NoProfile','-File',str(ROOT/'scripts/start-local.ps1'),'-DataDirectory',str(artifact_dir/'launcher-data')]
    output=artifact_dir/'launcher-output.txt'
    with output.open('w',encoding='utf-8') as stream:
        started=subprocess.run(command,cwd=ROOT,stdout=stream,stderr=stream,stdin=subprocess.DEVNULL,env=env,timeout=40)
    actual=output.read_text(encoding='utf-8')
    assert started.returncode==0,actual
    try:
        assert 'http://127.0.0.1:3000/creators' in actual
        for _ in range(100):
            try:
                with urlopen('http://127.0.0.1:3000/creators',timeout=1) as response:
                    assert response.status==200
                break
            except OSError:
                time.sleep(.1)
        else:
            pytest.fail('Launcher UI failed to start')
        with urlopen('http://127.0.0.1:8765/api/v1/health',timeout=3) as response:
            assert b'ready' in response.read()
        assert (artifact_dir/'launcher-data/management.sqlite3').is_file()
    finally:
        stopped=subprocess.run(['powershell','-NoProfile','-File',str(ROOT/'scripts/stop-local.ps1')],cwd=ROOT,capture_output=True,text=True,env=env,timeout=30)
        assert stopped.returncode==0,stopped.stderr
    for port,path in ((3000,'/creators'),(8765,'/api/v1/health')):
        with pytest.raises(OSError):
            urlopen(f'http://127.0.0.1:{port}{path}',timeout=1)
