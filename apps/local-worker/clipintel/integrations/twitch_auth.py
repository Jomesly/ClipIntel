"""Memory-only app tokens with generation fencing and required validation."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import threading
from .http import ProviderError, utcnow
from .secrets import CredentialError


@dataclass(frozen=True)
class AppToken:
    client_id: str = field(repr=False)
    access_token: str = field(repr=False)
    expires_at: datetime
    generation: str


class TwitchTokenProvider:
    def __init__(self, credentials, http, clock=None):
        self.credentials, self.http = credentials, http
        self.clock = clock or utcnow
        self._lock = threading.RLock()
        self._token = None
        self._validated_at = None
        self._blocked_generation = None
        self._error = None

    def status(self):
        with self._lock:
            if self._token is not None and self.credentials.status().get('generation') != self._token.generation:
                self.invalidate()
            return {'state': 'blocked' if self._error else ('ready' if self._token else 'unvalidated'),
                    'error': self._error,
                    'expires_at': self._token.expires_at.isoformat() if self._token else None,
                    'validated_at': self._validated_at.isoformat() if self._validated_at else None}

    def block(self, code, generation=None):
        with self._lock:
            guard=getattr(self.credentials,'generation_guard',nullcontext)
            with guard():
                if generation is not None:
                    self._current_generation(generation)
                self._blocked_generation = generation if generation is not None else self.credentials.status().get('generation')
                self._error = code if code in {'authentication', 'client_mismatch', 'invalid_token', 'credentials_changed'} else 'authentication'
                self._token = None
                self._validated_at = None

    def invalidate(self):
        with self._lock:
            self._token = None
            self._validated_at = None

    def _current_generation(self, expected):
        if self.credentials.status().get('generation') != expected:
            self.invalidate()
            raise ProviderError('credentials_changed')

    @contextmanager
    def _generation_guard(self, expected):
        guard=getattr(self.credentials,'generation_guard',nullcontext)
        with guard():
            self._current_generation(expected)
            yield

    def _validated(self, token):
        response = self.http.request('validate', token=token.access_token).data
        with self._generation_guard(token.generation):
            if response.get('client_id') != token.client_id:
                raise ProviderError('client_mismatch', 401)
            expiry = response.get('expires_in')
            scopes = response.get('scopes')
            if type(expiry) is not int or not 0 < expiry <= 31_536_000 or scopes != [] or response.get('user_id') not in (None, '') or response.get('login') not in (None, ''):
                raise ProviderError('invalid_token', 401)
            now = self.clock()
            self._token = AppToken(token.client_id, token.access_token, min(token.expires_at, now + timedelta(seconds=expiry)), token.generation)
            self._validated_at = now

    def get_token(self):
        with self._lock:
            try:
                credentials = self.credentials.load_twitch()
            except CredentialError:
                self.invalidate()
                raise ProviderError('credentials_missing') from None
            if self._error and self._blocked_generation == credentials.generation:
                raise ProviderError(self._error, 401)
            if self._blocked_generation != credentials.generation:
                self._error = self._blocked_generation = None
            if self._token is not None and self._token.generation != credentials.generation:
                self.invalidate()
            now = self.clock()
            if self._token is not None and self._token.expires_at > now + timedelta(seconds=60):
                if self._validated_at is not None and now - self._validated_at < timedelta(hours=1):
                    with self._generation_guard(credentials.generation):
                        return self._token
                try:
                    self._validated(self._token)
                    with self._generation_guard(credentials.generation):
                        return self._token
                except ProviderError as error:
                    self.invalidate()
                    self._current_generation(credentials.generation)
                    if error.code != 'authentication':
                        if error.status == 401:
                            self.block(error.code, credentials.generation)
                        raise
            # One renewal after an unauthorized validation; no recursive retry.
            for attempt in range(2):
                try:
                    response = self.http.request('token', form={'client_id': credentials.client_id,
                        'client_secret': credentials.secret, 'grant_type': 'client_credentials'}).data
                    value, expiry = response.get('access_token'), response.get('expires_in')
                    if not isinstance(value, str) or not value or len(value) > 8192 or any(ord(c) < 33 or ord(c) > 126 for c in value) or type(expiry) is not int or not 60 < expiry <= 31_536_000 or str(response.get('token_type', '')).lower() != 'bearer' or response.get('scope', []) not in (None, []):
                        raise ProviderError('invalid_token', 401)
                    self._current_generation(credentials.generation)
                    token = AppToken(credentials.client_id, value, self.clock() + timedelta(seconds=expiry), credentials.generation)
                    self._validated(token)
                    with self._generation_guard(credentials.generation):
                        self._error = None
                        return self._token
                except ProviderError as error:
                    self.invalidate()
                    self._current_generation(credentials.generation)
                    if error.code == 'authentication' and attempt == 0:
                        continue
                    if error.status == 401:
                        self.block(error.code, credentials.generation)
                    raise
            raise ProviderError('authentication', 401)

    def validate(self):
        with self._lock:
            self._validated_at = None
        self.get_token()
        return self.status()


def verify_main(argv=None):
    """Status is passive. Live mode uses the same readiness and source gates.

    This performs one bounded scheduler turn; it reports the actual outcome and
    never treats a partial/blocked/empty turn as full integration acceptance.
    """
    import argparse
    from dataclasses import asdict
    import json
    import os
    from pathlib import Path
    from uuid import UUID
    parser = argparse.ArgumentParser(description='Check a separate ClipIntel process; cannot inspect running session memory. Live calls require explicit --live.')
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--source-id', action='append', default=[])
    args = parser.parse_args(argv)
    def report(value):
        print(json.dumps({**value, 'scope': 'separate_process', 'running_session_checked': False,
                          'session_guidance': 'Use the authenticated running Discover controls for session readiness.'}))
    runtime = None
    try:
        # Constructor path validation performs no directory creation/decryption.
        store = __import__('clipintel.integrations.secrets', fromlist=['SecretStore']).SecretStore(args.data_dir)
        identity = store.data_dir / 'owner.json'
        if not identity.exists():
            report({'state': 'blocked', 'reasons': ['local_owner_missing']})
            return 2
        if identity.is_symlink() or identity.is_junction() or identity.stat().st_size > 4096:
            raise CredentialError('Invalid application owner.')
        owner_id = str(UUID(json.loads(identity.read_text(encoding='utf-8'))['id']))
        from ..discovery.service import DiscoveryRuntime
        config = {'data_dir': store.data_dir, 'web_origin': 'http://127.0.0.1:3000',
                  'api_origin': 'http://127.0.0.1:8765',
                  'secure_cookies': os.environ.get('CLIPINTEL_SECURE_COOKIES') == '1'}
        runtime = DiscoveryRuntime(config, store.data_dir / 'management.sqlite3', owner_id)
        gate = runtime.gate()
        if not args.live:
            report({'state': 'ready' if gate.allowed else 'blocked', 'reasons': list(gate.reasons),
                              'live_requested': False, 'status': runtime.status()})
            return 0 if gate.allowed else 2
        if not gate.allowed:
            report({'state': 'blocked', 'reasons': list(gate.reasons), 'live_requested': True})
            return 2
        source_ids = list(dict.fromkeys(str(UUID(value)) for value in args.source_id))
        if not source_ids:
            report({'state': 'blocked', 'reasons': ['confirmed_source_selection_required']})
            return 2
        from ..management.store import open_store
        from ..discovery.store import DiscoveryStore
        database = open_store(runtime.database, owner_id)
        try:
            discovery = DiscoveryStore(database)
            bindings = discovery.bindings()
            selected = []
            for source_id in source_ids:
                source = discovery.manager.get('sources', source_id)
                binding = next((value for value in bindings if value['source_id'] == source_id and value['valid_to'] is None), None)
                if not binding or binding['adapter_namespace'] != 'twitch' or not binding['enabled'] or not source['effective_enabled'] or binding['identity_digest'] != discovery.identity_digest(source):
                    report({'state': 'blocked', 'reasons': ['current_confirmed_twitch_binding_required']})
                    return 2
                selected.append(source)
            if discovery.settings()['paused']:
                report({'state': 'blocked', 'reasons': ['monitoring_paused']})
                return 2
            runtime.token_provider.validate()
            for source in selected:
                discovery.request_refresh(source['id'], source['revision'], runtime.now())
        finally:
            database.close()
        result = runtime.tick()
        state = result.state if hasattr(result, 'state') else asdict(result).get('status', 'unknown')
        report({'state': state, 'live_requested': True, 'selected_sources': source_ids,
                          'turn': asdict(result), 'integration_acceptance': 'requires actual per-source clip and restart evidence'})
        return 0 if state in ('complete', 'partial', 'yielded', 'idle') else 2
    except (CredentialError, ProviderError, OSError, ValueError, KeyError, RuntimeError):
        report({'state': 'blocked', 'reasons': ['local_verification_failed'], 'detail': 'Inspect local configuration and readiness; no secret is included.'})
        return 2
    finally:
        if runtime is not None and hasattr(runtime, 'token_provider'):
            runtime.close()


if __name__ == '__main__':
    raise SystemExit(verify_main())
