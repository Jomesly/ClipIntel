"""Memory credentials by default; explicit legacy Windows encrypted storage."""
import argparse
import base64
import csv
import ctypes
from dataclasses import dataclass, field
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import warnings
from uuid import uuid4
from ..security import protect_directory, protect_acl


class CredentialError(RuntimeError):
    """Safe to display; never includes a path, payload or operating-system error."""


@dataclass(frozen=True)
class TwitchCredentials:
    client_id: str = field(repr=False)
    secret: str = field(repr=False)
    generation: str


def _validate_twitch(client_id, secret):
    if not isinstance(client_id, str) or not re.fullmatch(r'[A-Za-z0-9]{1,200}', client_id) or not isinstance(secret, str) or not 1 <= len(secret) <= 4096 or any(ord(c) < 33 for c in secret):
        raise CredentialError('Provide valid Twitch application credentials locally.')


class MemoryCredentialStore:
    """One process owns these references. No persistence or DPAPI fallback."""
    def __init__(self):
        self._lock = threading.RLock()
        self._credentials = None

    def status(self):
        with self._lock:
            value = self._credentials
            return {'configured': value is not None,
                    'generation': value.generation if value is not None else None,
                    'state': 'memory' if value is not None else 'missing'}

    def store_twitch(self, client_id: str, secret: str):
        _validate_twitch(client_id, secret)
        with self._lock:
            self._credentials = TwitchCredentials(client_id, secret, uuid4().hex)
            return self.status()

    def load_twitch(self):
        with self._lock:
            if self._credentials is None:
                raise CredentialError('Enter Twitch application credentials privately for this session.')
            return self._credentials

    def clear(self):
        with self._lock:
            self._credentials = None

    def generation_guard(self):
        """Serialize final generation checks/publication with replacement/clear.

        Callers must not perform network I/O or acquire token locks inside this
        guard. Token operations acquire their own lock before this store lock.
        """
        return self._lock


def _crypt(data: bytes, decrypt=False) -> bytes:
    if os.name != 'nt':
        raise CredentialError('Windows credential encryption is required.')
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    if decrypt:
        function = crypt32.CryptUnprotectData
        function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        okay = function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        function = crypt32.CryptProtectData
        function.argtypes = [ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
        okay = function(ctypes.byref(source), 'ClipIntel Twitch credentials', None, None, None, 1, ctypes.byref(output))
    function.restype = wintypes.BOOL
    if not okay:
        raise CredentialError('Unable to access encrypted credentials for this Windows user.')
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(output.data)


def _protect(data):
    return _crypt(data)


def _unprotect(data):
    return _crypt(data, decrypt=True)


class SecretStore:
    def __init__(self, data_dir: Path, owner_id=None):
        self.data_dir = Path(data_dir).absolute()
        self.directory = self.data_dir / 'credentials'
        self.path = self.directory / 'twitch.dpapi'
        self.owner_id = owner_id
        self._lock = threading.RLock()
        self._paths()

    def _paths(self):
        for path in (self.path, self.directory, self.data_dir, *self.data_dir.parents):
            if path.is_symlink() or path.is_junction():
                raise CredentialError('Credential paths cannot contain links or junctions.')

    def _owner(self):
        identity = self.data_dir / 'owner.json'
        if identity.is_symlink() or identity.is_junction():
            raise CredentialError('Credential owner identity cannot be linked.')
        existing = json.loads(identity.read_text(encoding='utf-8'))['id'] if identity.exists() else None
        if self.owner_id is not None and existing is not None and self.owner_id != existing:
            raise CredentialError('Credential owner does not match this application.')
        return self.owner_id or existing

    def _secure(self):
        self._paths()
        protect_directory(self.data_dir)
        protect_directory(self.directory)
        if os.name != 'nt':
            raise CredentialError('Windows credential encryption is required.')
        result = subprocess.run(['whoami', '/user', '/fo', 'csv', '/nh'], capture_output=True, text=True, check=True)
        sid = next(csv.reader([result.stdout.strip()]))[1]
        if self.path.exists():
            protect_acl(self.path, sid)
        return sid

    def _envelope(self):
        self._paths()
        if self.path.stat().st_size > 16_384:
            raise CredentialError('Encrypted credential file is invalid.')
        value = json.loads(self.path.read_text(encoding='utf-8'))
        if value.get('version') != 1 or not isinstance(value.get('generation'), str) or len(value['generation']) != 32:
            raise CredentialError('Encrypted credential file is invalid.')
        return value

    def status(self):
        try:
            self._paths()
            if not self.path.exists():
                return {'configured': False, 'generation': None, 'state': 'missing'}
            envelope = self._envelope()
            return {'configured': True, 'generation': envelope['generation'], 'state': 'stored'}
        except (OSError, ValueError, KeyError, CredentialError):
            return {'configured': False, 'generation': None, 'state': 'invalid'}

    def store_twitch(self, client_id: str, secret: str):
        _validate_twitch(client_id, secret)
        with self._lock:
            try:
                sid = self._secure()
                generation = uuid4().hex
                payload = json.dumps({'client_id': client_id, 'secret': secret, 'owner_id': self._owner(), 'generation': generation}).encode()
                encrypted = _protect(payload)
                envelope = json.dumps({'version': 1, 'generation': generation, 'ciphertext': base64.b64encode(encrypted).decode('ascii')}).encode()
                temporary = self.directory / ('twitch-' + uuid4().hex + '.pending')
                with temporary.open('xb') as output:
                    protect_acl(temporary, sid)
                    output.write(envelope)
                    output.flush()
                    os.fsync(output.fileno())
                self._paths()
                os.replace(temporary, self.path)
                protect_acl(self.path, sid)
                return self.status()
            except (OSError, ValueError, KeyError, CredentialError, subprocess.SubprocessError):
                raise CredentialError('Unable to store encrypted credentials safely.') from None

    def load_twitch(self):
        with self._lock:
            try:
                self._secure()
                envelope = self._envelope()
                raw = _unprotect(base64.b64decode(envelope['ciphertext'], validate=True))
                value = json.loads(raw)
                if value['owner_id'] != self._owner() or value['generation'] != envelope['generation']:
                    raise CredentialError('Encrypted credential owner or generation is invalid.')
                if not isinstance(value['client_id'], str) or not isinstance(value['secret'], str):
                    raise CredentialError('Encrypted credential payload is invalid.')
                return TwitchCredentials(value['client_id'], value['secret'], envelope['generation'])
            except (OSError, ValueError, KeyError, CredentialError, subprocess.SubprocessError):
                raise CredentialError('Unable to load encrypted credentials for this Windows user.') from None


def main():
    parser = argparse.ArgumentParser(description='Configure encrypted Twitch credentials through private local prompts.')
    parser.add_argument('--data-dir', type=Path, required=True)
    args = parser.parse_args()
    try:
        if not sys.stdin.isatty():
            raise CredentialError('Run credential setup in your own local terminal.')
        # Never fall back to echoed input if a terminal cannot hide characters.
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            client = getpass.getpass('Twitch Client ID (hidden): ')
            secret = getpass.getpass('Twitch Client secret (hidden): ')
        SecretStore(args.data_dir).store_twitch(client, secret)
        print('Encrypted Twitch credentials saved. Monitoring remains separately gated.')
        return 0
    except (CredentialError, EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        print('Credential configuration did not complete. No secret is included in this message.')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
