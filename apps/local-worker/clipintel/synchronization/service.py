"""Transactional metadata merge. Never fabricates leases or modifies human state."""
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime,timezone
import hashlib
from uuid import uuid4
from zoneinfo import ZoneInfo
from clipintel.discovery.store import DiscoveryStore
from clipintel.discovery.models import stamp,utc
from .models import SyncPage,parse_page,canonical
from .store import SyncStore


@dataclass(frozen=True)
class ApplyResult:
    status: str='complete'
    inserted: int=0
    updated: int=0
    replayed: int=0
    rejected: int=0
    next_cursor: int=0


class SyncService:
    def __init__(self,store,policy,clock=None,*,fixture=False,commit_guard=None):
        self.store,self.db,self.owner=store,store.conn,store.owner_id
        self.policy,self.clock=policy,clock or (lambda:datetime.now(timezone.utc))
        self.fixture=fixture is True
        self.state=SyncStore(store)
        self.discovery=DiscoveryStore(store,provenance='fixture' if self.fixture else 'provider')
        self.commit_guard=commit_guard or nullcontext

    def _authorize(self,event,now):
        if event.owner_id!=self.owner or event.provenance!=('fixture' if self.fixture else 'provider'):
            raise ValueError('Synchronization provenance/owner conflict')
        account=self.db.execute('SELECT * FROM provider_accounts WHERE owner_id=? AND id=?',(self.owner,event.account_id)).fetchone()
        if not account or account['adapter_namespace']!=event.namespace or account['provenance']!=event.provenance:
            raise ValueError('Synchronization account conflict')
        if event.expires_at<=now or event.observed_at>now or not self.policy.authorize_metadata(event).allowed:
            raise ValueError('Synchronization policy unavailable')
        if self.discovery.settings()['paused'] or not self.discovery.eligible_bindings(event.account_id):
            raise ValueError('Synchronization source unavailable')
        if event.config_generation!=self.discovery.configuration_generation(event.account_id):
            raise ValueError('Synchronization configuration changed')
        authority=self.state.authority(event.account_id)
        if authority['generation']!=event.authority_generation or authority['authority']=='quiescing':
            raise ValueError('Synchronization authority changed')
        if not self.fixture and authority['authority']!='cloud':raise ValueError('Cloud authority required')

    def apply_pages(self,pages):
        results=[]
        for page in pages:
            try:results.append(self.apply_page(page))
            except ValueError:results.append(ApplyResult(status='blocked',rejected=1))
        return results

    def apply_page(self,page: SyncPage):
        now=utc(self.clock())
        page=parse_page(canonical(page),self.owner,now)
        if not page.events:
            if page.next_cursor!=page.after_cursor:raise ValueError('Unproven synchronization gap')
            return ApplyResult(next_cursor=page.next_cursor)
        digest=hashlib.sha256(canonical(page)).hexdigest()
        with self.commit_guard(),self.store.transaction():
            for event in page.events:self._authorize(event,now)
            first=page.events[0]
            self.state.check_scope(page.scope_id,first.namespace,first.account_id,first.policy_generation,first.provenance)
            receipt=self.db.execute('SELECT digest,next_cursor FROM sync_inbox WHERE owner_id=? AND scope_id=? AND stream_epoch=? AND after_cursor=?',
                (self.owner,page.scope_id,page.stream_epoch,page.after_cursor)).fetchone()
            if receipt:
                if receipt['digest']!=digest or receipt['next_cursor']!=page.next_cursor:raise ValueError('Mutated synchronization page')
                return ApplyResult(replayed=len(page.events),next_cursor=page.next_cursor)
            epoch,cursor=self.state.cursor(page.scope_id)
            if cursor!=page.after_cursor or epoch is not None and epoch!=page.stream_epoch:raise ValueError('Resnapshot or expected cursor required')
            self.state.capacity(len(canonical(page))*4+32768)
            first=page.events[0]
            job_id,run_id=str(uuid4()),str(uuid4())
            observed=stamp(min(e.observed_at for e in page.events))
            expires=stamp(min(e.expires_at for e in page.events))
            self.db.execute('INSERT INTO processing_jobs(id,owner_id,account_id,kind,idempotency_key,state,retry_at,created_at,completed_at,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (job_id,self.owner,first.account_id,'cloud-sync','sync:'+str(uuid4()),'complete',observed,observed,stamp(now),observed,expires))
            self.db.execute('INSERT INTO monitoring_runs(id,owner_id,account_id,job_id,started_at,ended_at,outcome,item_count,coverage,provenance,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (run_id,self.owner,first.account_id,job_id,observed,stamp(now),'sync-applied',len(page.events),'complete',first.provenance,observed,expires))
            inserted=updated=0
            for event in page.events:
                was_new=self._merge(event,run_id)
                inserted+=int(was_new);updated+=int(not was_new)
            for event in page.events:self._authorize(event,utc(self.clock()))
            self.state.record_page(page.scope_id,page.stream_epoch,page.after_cursor,page.next_cursor,digest,
                expires_at=min(e.expires_at for e in page.events),namespace=first.namespace,account_id=first.account_id,
                policy_generation=first.policy_generation,provenance=first.provenance,acquired_at=min(e.observed_at for e in page.events))
            return ApplyResult(inserted=inserted,updated=updated,next_cursor=page.next_cursor)

    def _merge(self,event,run_id):
        row=self.db.execute('SELECT * FROM content_items WHERE owner_id=? AND adapter_namespace=? AND provider_content_id=?',
            (self.owner,event.namespace,event.provider_content_id)).fetchone()
        if row and (row['account_id']!=event.account_id or row['provenance']!=event.provenance):raise ValueError('Content identity changed')
        metadata=event.metadata
        observed,expires=stamp(event.observed_at),stamp(event.expires_at)
        if event.namespace=='youtube':
            channel=self.db.execute('SELECT * FROM youtube_channels WHERE owner_id=? AND account_id=?',(self.owner,event.account_id)).fetchone()
            if not channel or utc(channel['expires_at'])<=utc(self.clock()):raise ValueError('Current channel confirmation required')
        if row:
            content_id=row['id']
            if event.observed_at>=utc(row['refreshed_at'] or row['acquired_at']):
                acquired=observed if event.namespace=='youtube' else row['acquired_at']
                content_expiry=expires if event.namespace=='youtube' else min(expires,row['expires_at'])
                self.db.execute('UPDATE content_items SET url=?,title=?,duration=?,vod_id=?,vod_offset=?,language=?,created_at=COALESCE(?,created_at),'
                    'availability=?,acquired_at=?,expires_at=?,refreshed_at=? WHERE owner_id=? AND id=?',
                    (metadata.url,metadata.title,metadata.duration,metadata.vod_id,metadata.vod_offset,metadata.language,
                     stamp(event.created_at) if event.created_at else None,metadata.availability,acquired,content_expiry,observed,self.owner,content_id))
        else:
            content_id=str(uuid4());local=event.discovered_at.astimezone(ZoneInfo('Asia/Manila'))
            self.db.execute('INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,created_at,discovered_at,discovery_date,discovery_time,'
                'duration,vod_id,vod_offset,language,availability,acquired_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (content_id,self.owner,event.account_id,event.namespace,event.provider_content_id,metadata.url,metadata.title,
                 stamp(event.created_at) if event.created_at else None,stamp(event.discovered_at),local.strftime('%Y-%m-%d'),local.strftime('%H%M%S'),
                 metadata.duration,metadata.vod_id,metadata.vod_offset,metadata.language,metadata.availability,observed,expires,event.provenance))
            if event.namespace=='twitch':
                self.db.execute('INSERT INTO clip_candidates(id,owner_id,content_id) VALUES(?,?,?)',(str(uuid4()),self.owner,content_id))
        event_digest=hashlib.sha256(canonical(event)).hexdigest()
        alias=self.db.execute('SELECT content_id,event_digest FROM sync_aliases WHERE owner_id=? AND scope_id=? AND remote_id=?',(self.owner,event.scope_id,event.id)).fetchone()
        if alias and (alias['content_id']!=content_id or alias['event_digest']!=event_digest):raise ValueError('Remote identity conflict')
        self.db.execute('INSERT INTO sync_aliases VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING',
            (self.owner,event.scope_id,event.id,content_id,event.namespace,observed,expires,event_digest,event.provenance))
        if event.namespace=='youtube':
            self.db.execute('INSERT INTO youtube_video_details(owner_id,content_id,account_id,playlist_id,observed_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?) '
                'ON CONFLICT(owner_id,content_id) DO UPDATE SET observed_at=excluded.observed_at,expires_at=excluded.expires_at '
                'WHERE excluded.observed_at>=youtube_video_details.observed_at',
                (self.owner,content_id,event.account_id,channel['uploads_playlist_id'],observed,expires,event.provenance))
        elif event.namespace=='twitch':
            metrics=bool(getattr(self.policy,'metrics_permitted',lambda e:False)(event))
            ranking=metrics and bool(getattr(self.policy,'ranking_permitted',lambda e:False)(event))
            if metrics and metadata.view_count is not None:
                self.db.execute('INSERT INTO metric_snapshots VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner_id,content_id,run_id) DO NOTHING',
                    (str(uuid4()),self.owner,content_id,run_id,observed,metadata.view_count,event.policy_generation))
            candidate=self.db.execute('SELECT id FROM clip_candidates WHERE owner_id=? AND content_id=?',(self.owner,content_id)).fetchone()
            created=self.db.execute('SELECT created_at FROM content_items WHERE owner_id=? AND id=?',(self.owner,content_id)).fetchone()[0]
            if candidate and ranking:self.discovery._rank(candidate[0],content_id,created,event.observed_at,metrics,ranking,event.namespace)
        for binding,_ in self.discovery.eligible_bindings(event.account_id):
            self.db.execute('INSERT INTO content_source_observations VALUES(?,?,?,?,?) ON CONFLICT(owner_id,content_id,binding_id) DO UPDATE SET '
                'observed_at=excluded.observed_at,run_id=excluded.run_id WHERE excluded.observed_at>=content_source_observations.observed_at',
                (self.owner,content_id,binding['id'],observed,run_id))
        return row is None

    def apply_snapshot(self,pages,scope_id,*,expected_epoch,expected_cursor):
        if not pages or any(p.scope_id!=scope_id for p in pages):raise ValueError('Invalid resnapshot')
        if sum(len(canonical(p)) for p in pages)>8_388_608:raise ValueError('Snapshot budget exceeded')
        epoch,watermark=pages[0].stream_epoch,pages[0].upper_watermark
        cursor=0
        for page in pages:
            if page.stream_epoch!=epoch or page.upper_watermark!=watermark or page.after_cursor!=cursor:raise ValueError('Inconsistent resnapshot chain')
            cursor=page.next_cursor
        if cursor!=watermark:raise ValueError('Incomplete resnapshot')
        with self.store.transaction():
            if self.state.cursor(scope_id)!=(expected_epoch,expected_cursor):raise ValueError('Resnapshot revision conflict')
            staging='snapshot:'+hashlib.sha256(canonical(pages[0])).hexdigest()
            self.db.execute('UPDATE sync_cursors SET stream_epoch=?,cursor=0 WHERE owner_id=? AND scope_id=?',(staging,self.owner,scope_id))
            results=[]
            for page in pages:
                staged=page.model_copy(update={'stream_epoch':staging})
                if not page.events and page.next_cursor>page.after_cursor:
                    row=self.db.execute('SELECT provenance FROM sync_cursors WHERE owner_id=? AND scope_id=?',(self.owner,scope_id)).fetchone()
                    if not row or row['provenance']!='fixture' or not self.fixture or not getattr(self.policy,'authorize_gap',lambda s:False)(scope_id):raise ValueError('Gap advancement lacks retention authority')
                    self.db.execute('UPDATE sync_cursors SET cursor=? WHERE owner_id=? AND scope_id=?',(page.next_cursor,self.owner,scope_id))
                    results.append(ApplyResult(status='partial',next_cursor=page.next_cursor))
                else:results.append(self.apply_page(staged))
            self.db.execute('UPDATE sync_cursors SET stream_epoch=? WHERE owner_id=? AND scope_id=?',(epoch,self.owner,scope_id))
            return results
