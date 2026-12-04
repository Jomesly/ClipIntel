"""Approved generated-test cleanup retains an independently checked archive."""
import hashlib
import subprocess
from pathlib import Path
from zipfile import ZipFile
import pytest
from conftest import ROOT,safe_artifact_dir


def test_compaction_preserves_every_byte_and_refuses_unapproved_target():
    path=safe_artifact_dir();nested=path/'nested';nested.mkdir()
    payload=b'SYNTHETIC ONLY\x00'*1024;(nested/'fixture.bin').write_bytes(payload)
    script=ROOT/'scripts/compact-test-artifacts.ps1'
    result=subprocess.run(['powershell','-NoProfile','-File',str(script),'-Directory',str(path)],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    assert not path.exists()
    with ZipFile(str(path)+'.zip') as archive:assert hashlib.sha256(archive.read('nested/fixture.bin')).digest()==hashlib.sha256(payload).digest()
    forbidden=subprocess.run(['powershell','-NoProfile','-File',str(script),'-Directory',str(ROOT/'apps')],capture_output=True,text=True)
    assert forbidden.returncode!=0 and (ROOT/'apps/local-worker').is_dir()
