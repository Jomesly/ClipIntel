"""Local bootstrap and memory-only sessions; secrets never enter logs or URLs."""
import csv
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
from uuid import uuid4, UUID
from .management.errors import ManagementError


def protect_acl(path: Path, sid: str, directory=False):
    """Replace the DACL, including explicit grants, with an owner-only protected ACL."""
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL('advapi32',use_last_error=True)
    kernel = ctypes.WinDLL('kernel32',use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,ctypes.POINTER(ctypes.c_void_p),ctypes.POINTER(wintypes.DWORD)]
    convert.restype = wintypes.BOOL
    set_security = advapi.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR,wintypes.DWORD,ctypes.c_void_p]
    set_security.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    descriptor = ctypes.c_void_p()
    flags = 'OICI' if directory else ''
    if not convert(f'D:P(A;{flags};FA;;;{sid})',1,ctypes.byref(descriptor),None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not set_security(str(path),0x80000004,descriptor):  # protected DACL + DACL_SECURITY_INFORMATION
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


def protect_directory(path: Path):
    path = Path(path).absolute()
    for part in (path,*path.parents):
        if part.is_symlink() or part.is_junction():
            raise RuntimeError('Application data cannot use symlinks or junctions')
    path.mkdir(parents=True,exist_ok=True,mode=0o700)
    if os.name == 'nt':
        result = subprocess.run(['whoami','/user','/fo','csv','/nh'],capture_output=True,text=True,check=True)
        sid = next(csv.reader([result.stdout.strip()]))[1]
        # Replace rather than merely adding a grant; restored files may have explicit broad ACLs.
        protect_acl(path,sid,directory=True)
        for name in ('owner.json','bootstrap.json','management.sqlite3','management.sqlite3-wal','management.sqlite3-shm'):
            child = path/name
            if child.is_symlink() or child.is_junction():
                raise RuntimeError('Application data files cannot be links')
            if child.exists():
                protect_acl(child,sid)
    else:
        path.chmod(0o700)
    return path


def protected_write(path, content):
    if path.is_symlink() or path.is_junction():
        raise RuntimeError('Secret file cannot be a link')
    # Existing files were created inside the protected directory. No secret values are logged.
    path.write_text(content,encoding='utf-8')
    if os.name != 'nt':
        path.chmod(0o600)


class LocalSecurity:
    def __init__(self, data_dir, owner_id=None):
        self.data_dir = protect_directory(data_dir)
        identity = self.data_dir/'owner.json'
        if identity.is_symlink() or identity.is_junction():
            raise RuntimeError('Owner identity cannot be a link')
        if identity.exists():
            self.owner_id = str(UUID(json.loads(identity.read_text())['id']))
            if owner_id is not None and str(UUID(owner_id)) != self.owner_id:
                raise RuntimeError('Owner identity mismatch')
        else:
            self.owner_id = str(UUID(owner_id)) if owner_id else str(uuid4())
            protected_write(identity,json.dumps({'id':self.owner_id}))
        token = secrets.token_urlsafe(32)
        self.bootstrap_hash = self.digest(token)
        self.bootstrap_expires = time.monotonic()+300
        self.bootstrap_attempts = 0
        self.sessions = {}
        protected_write(self.data_dir/'bootstrap.json', json.dumps({'token':token,'expires_in_seconds':300}))

    @staticmethod
    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    def bootstrap(self, token):
        self.bootstrap_attempts += 1
        if not isinstance(token,str) or len(token)>200 or self.bootstrap_attempts>20 or time.monotonic()>=self.bootstrap_expires or not self.bootstrap_hash or not secrets.compare_digest(self.bootstrap_hash,self.digest(token)):
            raise ManagementError(401,'bootstrap','Bootstrap code is invalid, expired or already used. Restart locally for a new code.')
        self.bootstrap_hash = None
        sid,csrf = secrets.token_urlsafe(32),secrets.token_urlsafe(32)
        self.sessions[self.digest(sid)] = {'csrf_token':csrf,'expires':time.monotonic()+8*3600}
        # Overwrite the consumed secret; there is no reusable credential on disk.
        protected_write(self.data_dir/'bootstrap.json',json.dumps({'consumed':True}))
        return sid,csrf

    def authenticate(self, cookie):
        key = self.digest(cookie or '')
        session = self.sessions.get(key)
        if session is None or session['expires']<=time.monotonic():
            self.sessions.pop(key,None)
            raise ManagementError(401,'unauthenticated','Unlock this local session to continue.')
        return session

    def csrf(self, session, token):
        if not token or not secrets.compare_digest(session['csrf_token'],token):
            raise ManagementError(403,'csrf','Session verification failed. Reload before retrying.')
