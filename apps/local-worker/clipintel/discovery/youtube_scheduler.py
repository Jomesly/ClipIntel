"""Bounded upload turns with head priority, independent backfill and auth fences."""
from contextlib import nullcontext
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
import random as random_module
import time
from uuid import uuid4
from clipintel.integrations.http import ProviderError
from clipintel.management.errors import ManagementError
from .models import TickResult, utc
from .youtube_policy import YouTubeCachePolicy


class YouTubeScheduler:
    def __init__(self,store,adapter,policy_provider=None,key_generation=None,clock=None,random=None,*,ready=None,commit_guard=None):
        self.store,self.adapter=store,adapter
        self.policy_provider=policy_provider or (lambda:YouTubeCachePolicy())
        self.key_generation=key_generation or (lambda:None)
        self.clock=clock or (lambda:datetime.now(timezone.utc))
        self.random=random or random_module.random
        self.ready=ready or (lambda:True)
        self.commit_guard=commit_guard or nullcontext
        self.worker_id=str(uuid4())

    def tick(self,now=None):
        current=utc(now or self.clock())
        if not self.ready():return TickResult('blocked')
        self.store.policy=self.policy_provider()
        try:self.store.discovery.capacity()
        except ManagementError:return TickResult('blocked',errors=('storage_reserve',))
        lease=self.store.claim_uploads_due(current,self.worker_id)
        if lease is None:lease=self.store.claim_uploads_due(current,self.worker_id,mode='backfill')
        if lease is None:return TickResult('paused' if self.store.discovery.settings()['paused'] else 'idle')
        generation=self.key_generation();policy=self.policy_provider()
        requests,discovered,started,heartbeat=0,0,time.monotonic(),current

        def check():
            if not self.ready() or self.key_generation()!=generation or self.policy_provider()!=policy:
                raise ManagementError(409,'integration_changed','YouTube authorization changed during discovery.')
            self.store.discovery._check_lease(lease,utc(self.clock()))

        def finish(outcome,coverage,error=None,retry_at=None):
            if outcome=='cancelled':
                self.store.finish_scan(lease,utc(self.clock()),outcome=outcome,coverage=coverage,error=error,retry_at=retry_at,requests=requests)
            else:
                with self.commit_guard():
                    check()
                    self.store.finish_scan(lease,utc(self.clock()),outcome=outcome,coverage=coverage,error=error,retry_at=retry_at,requests=requests)

        try:
            while requests<=18 and time.monotonic()-started<45:
                check();current=utc(self.clock())
                self.store.discovery._check_lease(lease,current)
                scan=self.store.scan_for(lease)
                if scan['state'] in ('complete','coverage_gap'):
                    finish('partial' if scan['state']=='coverage_gap' else 'complete',scan['coverage'])
                    return TickResult('partial' if scan['state']=='coverage_gap' else 'complete',requests,discovered)
                if (current-heartbeat).total_seconds()>=30:
                    self.store.discovery.heartbeat(lease,current);heartbeat=current
                channel=self.store.channel_for(lease)
                if current-utc(channel.observed_at)>=policy.refresh_after:
                    bindings=self.store.discovery.eligible_bindings(lease.account_id)
                    # Confirmation already established stable identity. Refresh that
                    # ID directly; an old handle may disappear or belong to someone else.
                    source={**bindings[0][1],'url':'https://www.youtube.com/channel/'+lease.provider_account_id,
                            'canonical_id':lease.provider_account_id}
                    refreshed=self.adapter.resolve(source);requests+=1
                    with self.commit_guard():
                        check();self.store.refresh_channel(lease,refreshed,utc(self.clock()))
                    channel=self.store.channel_for(lease)
                    if requests>18:break
                page=self.adapter.list_uploads(channel,page_token=scan['next_page_token']);requests+=1
                check()
                raw=asdict(page) if is_dataclass(page) else dict(page)
                ids=list(dict.fromkeys((asdict(i) if is_dataclass(i) else dict(i))['video_id'] for i in raw['items']))
                if time.monotonic()-started>=45:break
                videos=self.adapter.get_videos(ids) if ids else ()
                requests+=1 if ids else 0
                with self.commit_guard():
                    check()
                    committed=self.store.commit_upload_page(lease,page,videos,utc(self.clock()),generation)
                discovered+=committed.inserted
                if committed.complete:
                    outcome='partial' if committed.coverage=='gap' else 'complete'
                    finish(outcome,committed.coverage)
                    return TickResult(outcome,requests,discovered)
            finish('partial','partial')
            return TickResult('yielded',requests,discovered)
        except ManagementError as error:
            if error.code in ('quota_exhausted','storage_reserve'):
                from clipintel.integrations.youtube_quota import next_reset
                retry=next_reset(utc(self.clock())) if error.code=='quota_exhausted' else utc(self.clock())+timedelta(minutes=5)
                try:finish('partial','partial',error.code,retry)
                except ManagementError:
                    finish('cancelled','partial','integration_changed')
                    return TickResult('cancelled',requests,discovered,('integration_changed',))
                return TickResult('rate-limited' if error.code=='quota_exhausted' else 'blocked',requests,discovered,(error.code,))
            finish('cancelled','partial',error.code)
            return TickResult('cancelled',requests,discovered,(error.code,))
        except ProviderError as error:
            # Error strings/URLs/provider bodies never enter durable records.
            requests+=1
            try:
                check()
                if error.code in ('invalid_request','invalid_page_token') and self.store.scan_for(lease)['next_page_token']:
                    with self.commit_guard():
                        check();reset=self.store.reset_invalid_cursor(lease,utc(self.clock()))
                    finish('partial','gap' if reset=='coverage_gap' else 'partial',None if reset=='coverage_gap' else 'cursor_restart')
                    return TickResult('partial' if reset=='coverage_gap' else 'retrying',requests,discovered,(reset,))
                retry=error.retry_at
                if retry is None:
                    job=self.store._one('SELECT attempts FROM processing_jobs WHERE owner_id=? AND id=?',(lease.job_id,))
                    retry=utc(self.clock())+timedelta(seconds=min(300,2**(job['attempts']+1))*self.random())
                quota=error.code in ('quota_exceeded','rate_limited')
                finish('partial' if quota or error.retryable else 'failed','partial',error.code,retry)
                return TickResult('rate-limited' if quota else 'retrying' if error.retryable else 'failed',requests,discovered,(error.code,))
            except ManagementError:
                finish('cancelled','partial','integration_changed')
                return TickResult('cancelled',requests,discovered,('integration_changed',))
        except Exception:
            finish('failed','partial','internal_discovery_error')
            return TickResult('failed',requests,discovered,('internal_discovery_error',))
