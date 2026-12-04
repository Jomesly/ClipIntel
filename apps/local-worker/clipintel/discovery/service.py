"""Application orchestration; absent live authority is an explicit closed gate."""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import threading
from clipintel.management.store import open_store
from clipintel.integrations.secrets import MemoryCredentialStore, CredentialError
from clipintel.integrations.http import TwitchHttp
from clipintel.integrations.twitch_auth import TwitchTokenProvider
from clipintel.adapters.twitch import TwitchAdapter
from .models import TickResult, utc
from .retention import RetentionPolicy, LiveReadiness, GateDecision, check_live_readiness
from .scheduler import DiscoveryScheduler
from .store import DiscoveryStore
from .access import assert_read_allowed
from clipintel.management.errors import ManagementError


class DiscoveryRuntime:
    def __init__(self, config, database: Path, owner_id, *, credential_store=None, youtube_key_store=None):
        self.config,self.database,self.owner_id=config,Path(database),owner_id
        self.now=config.get('discovery_clock') or (lambda:datetime.now(timezone.utc))
        self.fixture_mode=config.get('discovery_fixture_mode') is True and bool(config.get('discovery_adapters'))
        self.secret_store=credential_store if credential_store is not None else MemoryCredentialStore()
        from clipintel.integrations.youtube_secrets import MemoryYouTubeKeyStore
        self.youtube_key_store=youtube_key_store if youtube_key_store is not None else MemoryYouTubeKeyStore()
        self.http=TwitchHttp()
        self.token_provider=TwitchTokenProvider(self.secret_store,self.http,clock=self.now)
        self.adapters=dict(config['discovery_adapters']) if self.fixture_mode else {'twitch':TwitchAdapter(self.http,self.token_provider)}
        from clipintel.integrations.youtube_http import YouTubeHttp
        from clipintel.adapters.youtube import YouTubeAdapter
        self.youtube_http=YouTubeHttp(self.youtube_key_store,_RuntimeYouTubeQuota(self),clock=self.now)
        if not self.fixture_mode:
            self.adapters['youtube']=YouTubeAdapter(self.youtube_http)
        self.stopping=threading.Event()
        self._turn=threading.Lock()
        self._recovery_fence=None

    @contextmanager
    def store(self):
        management=open_store(self.database,self.owner_id)
        try: yield DiscoveryStore(management,provenance='fixture' if self.fixture_mode else 'provider')
        finally: management.close()

    def policy(self):
        return self._load_policy('twitch')

    def provider_policy(self,namespace):
        return self.policy() if namespace=='twitch' else self._load_policy(namespace)

    def _load_policy(self,namespace):
        from .youtube_policy import YouTubeCachePolicy
        kind=YouTubeCachePolicy if namespace=='youtube' else RetentionPolicy
        path=Path(self.config['data_dir'])/(namespace+'-policy.json')
        empty=(kind(),LiveReadiness())
        if not path.exists(): return empty
        try:
            if path.is_symlink() or path.is_junction() or path.stat().st_size>32_768: return empty
            data=json.loads(path.read_text(encoding='utf-8'))
            policy=dict(data['policy'])
            for field in ('authority_checked_at','authority_expires_at'):
                if policy.get(field): policy[field]=utc(policy[field])
            hours=policy.pop('expire_after_hours',720 if namespace=='youtube' else 24)
            if type(hours) not in (int,float) or not 0<hours<=8760: return empty
            policy['expire_after']=timedelta(hours=hours)
            policy['refresh_after']=timedelta(hours=min(696 if namespace=='youtube' else 23,hours))
            return kind(**policy),LiveReadiness(**data['readiness'])
        except (ValueError,TypeError,KeyError,OSError):
            return empty

    def provider_fixture(self,namespace):
        return self.fixture_mode and namespace in self.config.get('discovery_adapters',{})

    def gate(self,now=None,*,namespace='twitch'):
        if self.stopping.is_set(): return GateDecision(False,('worker_stopping',))
        if self.provider_fixture(namespace): return GateDecision(True,())
        policy,readiness=self.provider_policy(namespace)
        decision=check_live_readiness(policy,readiness,utc(now or self.now()))
        reasons=list(decision.reasons)
        try:
            provider=self.youtube_key_store if namespace=='youtube' else self.secret_store
            if not provider.status().get('configured'): reasons.append('credentials_missing')
        except CredentialError:
            reasons.append('credentials_unavailable')
        if self.config.get('secure_cookies') is not True: reasons.append('secure_session_configuration_required')
        if not self.recovery_ready():reasons.append('synchronization_recovery_required')
        return GateDecision(not reasons,tuple(dict.fromkeys(reasons)))

    def recovery_ready(self):
        # No missing-journal auto-enrollment. A future private activation must
        # establish a known-new installation or reconcile an approved remote.
        from clipintel.synchronization.recovery import RecoveryFence
        try:
            if self._recovery_fence is None:
                self._recovery_fence=RecoveryFence(Path(self.config['data_dir'])/'sync-recovery',self.owner_id,clock=self.now)
            with self.store() as store:
                return self._recovery_fence.reconcile(store.store,None).ready
        except (OSError,ValueError,RuntimeError):return False

    def _authorization_generation(self,policy,readiness,namespace='twitch'):
        if self.provider_fixture(namespace): return 'fixture'
        try:
            provider=self.youtube_key_store if namespace=='youtube' else self.secret_store
            credentials=provider.status()
            credential_state={'configured':credentials.get('configured') is True,
                              'generation':credentials.get('generation')}
        except CredentialError:
            credential_state={'configured':False,'generation':'unavailable'}
        evidence=asdict(policy)
        evidence['allowed_uses']=sorted(policy.allowed_uses)
        payload={'policy':evidence,'readiness':asdict(readiness),'credentials':credential_state,
                 'secure_cookies':self.config.get('secure_cookies') is True}
        return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),default=str).encode()).hexdigest()

    def authorization_generation(self,namespace='twitch'):
        """Fence in-flight work to all current authority evidence without exposing secrets."""
        return self._authorization_generation(*self.provider_policy(namespace),namespace=namespace)

    @contextmanager
    def authorization_guard(self, expected,namespace='twitch'):
        provider=self.youtube_key_store if namespace=='youtube' else self.secret_store
        guard=getattr(provider,'generation_guard',nullcontext)
        with guard():
            current=self.authorization_generation() if namespace=='twitch' else self.authorization_generation(namespace)
            if not self.gate(namespace=namespace).allowed or current!=expected:
                raise ManagementError(409,'integration_changed','Integration authorization changed.')
            yield

    def status(self):
        gate=self.gate()
        try: present=self.secret_store.status().get('configured',False)
        except CredentialError: present=False
        policy,_=self.policy()
        with self.store() as store:
            settings=store.settings()
        return {**settings,'fixture_mode':self.fixture_mode,'live_enabled':gate.allowed and not self.fixture_mode,
            'gate_reasons':list(gate.reasons),'credentials_present':present,
            'velocity_permitted':self.fixture_mode or ('metrics' in policy.allowed_uses and 'ranking' in policy.allowed_uses and gate.allowed)}

    def _tick_twitch(self):
        if not self.gate().allowed: return TickResult('blocked')
        if not self._turn.acquire(blocking=False): return TickResult('busy')
        try:
            policy,readiness=self.policy()
            generation=self._authorization_generation(policy,readiness)
            with self.store() as store:
                def ready():
                    if not self.gate().allowed or self.authorization_generation()!=generation:
                        return False
                    try:
                        assert_read_allowed(store,self.policy()[0],self.now(),namespace='twitch')
                    except ManagementError:
                        return False
                    return True
                if not ready():
                    return TickResult('blocked',errors=('provider_cache_unavailable',))
                scheduler=DiscoveryScheduler(store,self.adapters,clock=self.now,
                    ready=ready,
                    metrics_permitted=self.fixture_mode or 'metrics' in policy.allowed_uses,
                    ranking_permitted=self.fixture_mode or 'ranking' in policy.allowed_uses,
                    commit_guard=lambda:self.authorization_guard(generation),
                    credential_generation=lambda:'fixture' if self.fixture_mode else self.secret_store.status().get('generation'))
                return scheduler.tick()
        finally:
            self._turn.release()

    def tick(self):
        twitch=self._tick_twitch()
        if not self.gate(namespace='youtube').allowed:
            return twitch
        if not self._turn.acquire(blocking=False):
            return TickResult('busy')
        try:
            from .youtube_store import YouTubeStore
            from .youtube_scheduler import YouTubeScheduler
            generation=self.authorization_generation('youtube')
            with self.store() as store:
                def ready():
                    if not self.gate(namespace='youtube').allowed or generation!=self.authorization_generation('youtube'):
                        return False
                    try:
                        assert_read_allowed(store,self.provider_policy('youtube')[0],self.now(),namespace='youtube')
                        return True
                    except ManagementError:
                        return False
                if not ready():
                    return TickResult('blocked',errors=('provider_cache_unavailable',))
                scheduler=YouTubeScheduler(YouTubeStore(store),self.adapters['youtube'],
                    policy_provider=lambda:self.provider_policy('youtube')[0],key_generation=lambda:self.authorization_generation('youtube'),
                    clock=self.now,ready=ready,commit_guard=lambda:self.authorization_guard(generation,'youtube'))
                return scheduler.tick()
        finally:
            self._turn.release()

    def close(self):
        self.stopping.set()
        self.youtube_key_store.clear()
        self.youtube_http.close()
        # Release the store lock before taking the token lock (token -> store).
        try:
            clear=getattr(self.secret_store,'clear',None)
            if clear: clear()
        finally:
            try: self.token_provider.invalidate()
            finally:
                close=getattr(self.http,'close',None)
                if close: close()


class _RuntimeYouTubeQuota:
    """Fresh owner-scoped SQLite connection per transport transition/thread."""
    def __init__(self,runtime):
        self.runtime=runtime

    def _call(self,method,reservation=None,*args):
        from clipintel.integrations.youtube_quota import YouTubeQuota
        project=reservation.project_reference if reservation is not None else self.runtime.youtube_key_store.load_key().project_reference
        with self.runtime.store() as store:
            from clipintel.synchronization.quota import QuotaCoordinator
            from clipintel.synchronization.recovery import RecoveryFence
            fence=None if self.runtime.fixture_mode else RecoveryFence(Path(self.runtime.config['data_dir'])/'sync-recovery',self.runtime.owner_id,clock=self.runtime.now)
            quota=QuotaCoordinator(store,None,clock=self.runtime.now,recovery=fence,console_limit=self.runtime.config.get('youtube_console_limit',10_000))
            if method=='reserve':return quota.reserve(project,args[0],now=args[1])
            return getattr(quota,method)(reservation,*args)

    def reserve(self,endpoint,now): return self._call('reserve',None,endpoint,now)
    def record_attempt(self,reservation): return self._call('record_attempt',reservation)
    def finish(self,reservation,outcome): return self._call('finish',reservation,outcome)
