"""Bounded scheduler turns; fake clocks/transports are injected only by tests."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import random as random_module
import time
from uuid import uuid4
from clipintel.management.errors import ManagementError
from .models import TickResult, utc


class DiscoveryScheduler:
    def __init__(self, store, adapters, clock=None, random=None, *, metrics_permitted=False,
                 ranking_permitted=False, ready=None, credential_generation=None, commit_guard=None):
        self.store,self.adapters = store,adapters
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.random=random or random_module.random
        self.metrics_permitted,self.ranking_permitted=metrics_permitted,ranking_permitted
        self.ready=ready or (lambda:True)
        self.credential_generation=credential_generation or (lambda:None)
        self.commit_guard=commit_guard or nullcontext
        self.worker_id=str(uuid4())

    def tick(self, now=None):
        now=utc(now or self.clock())
        if not self.ready(): return TickResult('blocked')
        try:self.store.capacity()
        except ManagementError:return TickResult('blocked',errors=('storage_reserve',))
        lease=self.store.claim_due(now,self.worker_id)
        if lease is None: return TickResult('paused' if self.store.settings()['paused'] else 'idle')
        adapter=self.adapters.get(lease.namespace)
        if adapter is None:
            self.store.release(lease,now,error='unsupported_adapter',permanent=True)
            return TickResult('failed',errors=('unsupported_adapter',))
        requests,discovered,started,heartbeat=0,0,time.monotonic(),now
        generation=self.credential_generation()
        refreshed=False
        try:
            while requests<20 and time.monotonic()-started<45:
                current=utc(self.clock())
                if not self.ready() or self.credential_generation()!=generation:
                    raise ManagementError(409,'integration_changed','Integration authorization changed during discovery.')
                window=self.store.next_window(lease)
                if window is None:
                    if not refreshed and hasattr(adapter,'refresh'):
                        ids=self.store.refresh_due(lease.account_id,current)
                        if ids:
                            self.store._check_lease(lease,utc(self.clock()))
                            values=adapter.refresh(ids)
                            with self.commit_guard():
                                if not self.ready() or self.credential_generation()!=generation:
                                    raise ManagementError(409,'integration_changed','Integration authorization changed during refresh.')
                                self.store.apply_refresh(lease,values,utc(self.clock()),metrics_permitted=self.metrics_permitted,
                                                         ranking_permitted=self.ranking_permitted)
                            requests+=1
                        refreshed=True
                    self.store.release(lease,current)
                    gaps=self.store._one("SELECT count(*) AS n FROM discovery_windows WHERE owner_id=? AND job_id=? AND state='coverage_gap'",(lease.job_id,))['n']
                    return TickResult('partial' if gaps else 'complete',requests,discovered)
                if (current-heartbeat).total_seconds()>=30:
                    self.store.heartbeat(lease,current);heartbeat=current
                self.store._check_lease(lease,utc(self.clock()))
                page=adapter.discover(lease.provider_account_id,utc(window['started_at']),utc(window['ended_at']),cursor=window['cursor'])
                requests+=1
                # Recheck permissions/credential revision after network I/O, before persistence.
                with self.commit_guard():
                    if not self.ready() or self.credential_generation()!=generation:
                        raise ManagementError(409,'integration_changed','Integration authorization changed during discovery.')
                    committed=self.store.upsert_page(lease,page,utc(self.clock()),metrics_permitted=self.metrics_permitted,
                                                      ranking_permitted=self.ranking_permitted)
                discovered+=committed.inserted
                # Finish via the next iteration so older recent items can be refreshed independently.
            self.store.release(lease,utc(self.clock()))
            return TickResult('yielded',requests,discovered)
        except ManagementError as error:
            self.store.release(lease,utc(self.clock()),error=error.code if hasattr(error,'code') else 'configuration_changed',permanent=True)
            return TickResult('cancelled',requests,discovered,('configuration_changed',))
        except Exception as error:
            # Error text/URLs may contain secrets: persist allowlisted codes only.
            from clipintel.integrations.http import ProviderError
            if not isinstance(error,ProviderError):
                self.store.release(lease,utc(self.clock()),error='internal_discovery_error',permanent=True)
                return TickResult('failed',requests,discovered,('internal_discovery_error',))
            code=error.code
            if code=='invalid_request':
                reset=self.store.reset_invalid_cursor(lease,utc(self.clock()))
                if reset=='restarted':
                    self.store.release(lease,utc(self.clock()),error='cursor_restart',retry_at=utc(self.clock()))
                    return TickResult('retrying',requests,discovered,('cursor_restart',))
                if reset=='coverage_gap':
                    self.store.release(lease,utc(self.clock()))
                    return TickResult('partial',requests,discovered,('coverage_gap',))
            retry=error.retry_at
            if not isinstance(retry,datetime):
                job=self.store._one('SELECT attempts FROM processing_jobs WHERE owner_id=? AND id=?',(lease.job_id,))
                retry=utc(self.clock())+timedelta(seconds=min(300,2**(job['attempts']+1))*self.random())
            permanent=not error.retryable and code!='rate_limited'
            self.store.release(lease,utc(self.clock()),error=code,retry_at=retry,permanent=permanent)
            return TickResult('rate-limited' if code=='rate_limited' else 'failed' if permanent else 'retrying',requests,discovered,(code,))
