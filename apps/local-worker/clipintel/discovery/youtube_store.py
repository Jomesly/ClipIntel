"""YouTube upload checkpoints compose the shared owner-scoped SQLite store.

Whole videos are metadata records, never fabricated highlight candidates.
"""
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
from uuid import uuid4
from .models import Lease, stamp, utc
from .store import MANILA, digest
from .youtube_policy import YouTubeCachePolicy
from clipintel.management.errors import ManagementError


def value(raw):
    return asdict(raw) if is_dataclass(raw) else dict(raw)


@dataclass(frozen=True)
class UploadCommit:
    inserted: int
    observed: int
    complete: bool
    coverage: str
    state: str


class YouTubeStore:
    def __init__(self, discovery_store, *, policy=None, authorization_generation=None):
        self.discovery=discovery_store
        self.store,self.db,self.owner=discovery_store.store,discovery_store.db,discovery_store.owner
        self.manager=discovery_store.manager
        self.policy=policy or YouTubeCachePolicy()
        self.authorization_generation=authorization_generation

    def _one(self,sql,params=()):return self.discovery._one(sql,params)
    def _all(self,sql,params=()):return self.discovery._all(sql,params)
    def _expiry(self,now):return stamp(utc(now)+self.policy.expire_after)

    def _provenance(self,raw):
        origin=raw.get('provenance','provider')
        if origin!=self.discovery.provenance:
            raise ManagementError(409,'provenance_conflict','Fixture and provider records require separate databases.')

    def bind_channel(self,source_id,channel,expected_revision,now,*,enabled=False):
        channel=value(channel);self._provenance(channel)
        observed=utc(channel['observed_at'])
        if observed>utc(now) or utc(now)-observed>=self.policy.expire_after:
            raise ManagementError(409,'provider_expired','Resolve a current channel before confirming.')
        if not channel.get('channel_id') or not channel.get('uploads_playlist_id'):
            raise ManagementError(422,'provider_shape','A resolved channel and uploads playlist are required.')
        with self.store.transaction():
            self.discovery.capacity()
            binding=self.discovery.bind_account(source_id,{'provider_id':channel['channel_id'],
                'login':channel.get('handle') or '', 'display_name':channel['title'],'namespace':'youtube'},
                expected_revision,now,enabled=enabled,strategy='uploads-playlist')
            self._put_channel(binding['account_id'],channel,observed)
            self.db.execute('UPDATE source_bindings SET observed_at=?,expires_at=? WHERE owner_id=? AND id=?',
                (stamp(observed),self._expiry(observed),self.owner,binding['id']))
        return next(b for b in self.discovery.bindings() if b['id']==binding['id'])

    def _put_channel(self,account_id,channel,observed):
        self.db.execute('INSERT INTO youtube_channels(owner_id,account_id,uploads_playlist_id,observed_at,expires_at,policy_version,provenance) VALUES(?,?,?,?,?,?,?) '
            'ON CONFLICT(owner_id,account_id) DO UPDATE SET uploads_playlist_id=excluded.uploads_playlist_id,observed_at=excluded.observed_at,'
            'expires_at=excluded.expires_at,policy_version=excluded.policy_version',
            (self.owner,account_id,channel['uploads_playlist_id'],stamp(observed),self._expiry(observed),self.policy.version,self.discovery.provenance))
        self.db.execute('UPDATE provider_accounts SET login=?,display_name=?,checked_at=?,observed_at=?,expires_at=? WHERE owner_id=? AND id=?',
            (channel.get('handle') or '',channel['title'],stamp(observed),stamp(observed),self._expiry(observed),self.owner,account_id))

    def channel_for(self,lease):
        from .youtube_models import YouTubeChannel
        row=self._one('SELECT a.*,y.uploads_playlist_id,y.observed_at AS channel_observed FROM provider_accounts a '
            'JOIN youtube_channels y ON y.owner_id=a.owner_id AND y.account_id=a.id WHERE a.owner_id=? AND a.id=?',(lease.account_id,))
        if not row:raise ManagementError(409,'channel_missing','Confirm a current channel before monitoring.')
        return YouTubeChannel(row['provider_account_id'],row['uploads_playlist_id'],row['display_name'],row['login'] or None,
            utc(row['channel_observed']),row['provenance'])

    def refresh_channel(self,lease,channel,now):
        channel=value(channel);self._provenance(channel)
        with self.store.transaction():
            self.discovery._check_lease(lease,now)
            old=self._one('SELECT * FROM youtube_channels WHERE owner_id=? AND account_id=?',(lease.account_id,))
            if channel['channel_id']!=lease.provider_account_id or channel['uploads_playlist_id']!=old['uploads_playlist_id']:
                raise ManagementError(409,'identity_conflict','Channel identity changed; review and reconfirm the source.')
            observed=utc(channel['observed_at'])
            if observed>utc(now) or utc(now)-observed>=self.policy.expire_after:
                raise ManagementError(409,'provider_expired','Channel observation is not current.')
            self._put_channel(lease.account_id,channel,observed)
            for binding,_ in self.discovery.eligible_bindings(lease.account_id):
                self.db.execute('UPDATE source_bindings SET observed_at=?,expires_at=? WHERE owner_id=? AND id=?',
                    (stamp(observed),self._expiry(observed),self.owner,binding['id']))

    def _interval(self,account_id):
        intervals=[]
        for _,source in self.discovery.eligible_bindings(account_id):
            if source['monitoring_interval']:
                intervals.append(source['monitoring_interval']);continue
            for creator in source['creator_ids']:
                item=self.manager.get('creators',creator)
                if item['monitoring_interval']:intervals.append(item['monitoring_interval'])
        return min(intervals) if intervals else 1800

    def _enqueue(self,account_id,now,mode):
        kind='youtube-'+mode
        current=self._one("SELECT * FROM processing_jobs WHERE owner_id=? AND account_id=? AND kind=? AND state IN ('pending','running')",(account_id,kind))
        if current:return current
        job_id,scan_id=str(uuid4()),str(uuid4())
        self.db.execute('INSERT INTO processing_jobs(id,owner_id,account_id,kind,idempotency_key,retry_at,created_at,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
            (job_id,self.owner,account_id,kind,kind+':'+job_id,stamp(now),stamp(now),stamp(now),self._expiry(now)))
        self.db.execute('INSERT INTO youtube_upload_scans(id,owner_id,account_id,job_id,mode,started_at,expires_at) VALUES(?,?,?,?,?,?,?)',
            (scan_id,self.owner,account_id,job_id,mode,stamp(now),self._expiry(now)))
        if mode=='backfill':
            self.db.execute('UPDATE discovery_schedules SET daily_rescan_at=? WHERE owner_id=? AND account_id=?',(stamp(now),self.owner,account_id))
        return self._one('SELECT * FROM processing_jobs WHERE owner_id=? AND id=?',(job_id,))

    def request_refresh(self,source_id,expected_revision,now,*,mode='head'):
        if mode not in ('head','backfill'):raise ManagementError(422,'scan_mode','Unsupported upload scan mode.')
        source=self.manager.get('sources',source_id);self.manager._expect(source,expected_revision)
        with self.store.transaction():
            self.manager._expect(self.manager.get('sources',source_id),expected_revision)
            binding=self._one('SELECT * FROM source_bindings WHERE owner_id=? AND source_id=? AND valid_to IS NULL',(source_id,))
            if not binding or not self.discovery.eligible_bindings(binding['account_id']):
                raise ManagementError(409,'source_disabled','Confirm and enable the source before refreshing.')
            schedule=self._one('SELECT * FROM discovery_schedules WHERE owner_id=? AND account_id=?',(binding['account_id'],))
            channel=self._one('SELECT * FROM youtube_channels WHERE owner_id=? AND account_id=?',(binding['account_id'],))
            if not schedule or schedule['strategy']!='uploads-playlist' or not channel:
                raise ManagementError(409,'strategy','Confirm a YouTube uploads source before refreshing.')
            if schedule['blocked_code']:raise ManagementError(409,'capability_blocked','Correct provider access and reconfirm before refreshing.')
            if utc(channel['expires_at'])<=utc(now):raise ManagementError(409,'provider_expired','Channel cache expired; current verification is required.')
            return self._enqueue(binding['account_id'],now,mode)

    def claim_uploads_due(self,now,worker_id,*,mode='head'):
        if mode not in ('head','backfill'):raise ManagementError(422,'scan_mode','Unsupported upload scan mode.')
        self.discovery.reconcile_bindings(now)
        if self.discovery.settings()['paused']:return None
        with self.store.transaction():
            schedules=self._all("SELECT s.*,y.expires_at FROM discovery_schedules s JOIN youtube_channels y ON y.owner_id=s.owner_id AND y.account_id=s.account_id "
                "WHERE s.owner_id=? AND s.strategy='uploads-playlist' AND s.blocked_code IS NULL AND y.provenance=? AND y.expires_at>? "
                "ORDER BY COALESCE(s.last_attempt,''),s.next_due,s.account_id",(self.discovery.provenance,stamp(now)))
            for schedule in schedules:
                if not self.discovery.local_authority(schedule['account_id'],now,claim=True):continue
                if not self.discovery.eligible_bindings(schedule['account_id']):continue
                due=utc(schedule['next_due'])<=utc(now) if mode=='head' else not schedule['daily_rescan_at'] or utc(schedule['daily_rescan_at']).date()!=utc(now).date()
                if due:self._enqueue(schedule['account_id'],now,mode)
            jobs=self._all("SELECT j.*,a.provider_account_id FROM processing_jobs j JOIN provider_accounts a ON a.owner_id=j.owner_id AND a.id=j.account_id "
                "JOIN discovery_schedules s ON s.owner_id=j.owner_id AND s.account_id=j.account_id JOIN youtube_channels y ON y.owner_id=j.owner_id AND y.account_id=j.account_id "
                "WHERE j.owner_id=? AND j.kind=? AND a.provenance=? AND s.strategy='uploads-playlist' AND s.blocked_code IS NULL AND y.expires_at>? "
                "AND j.expires_at>? AND ((j.state='pending' AND j.retry_at<=?) OR(j.state='running' AND j.lease_until<=?)) "
                "ORDER BY COALESCE(s.last_attempt,''),j.retry_at,j.created_at,j.id",
                ('youtube-'+mode,self.discovery.provenance,stamp(now),stamp(now),stamp(now),stamp(now)))
            for job in jobs:
                if not self.discovery.local_authority(job['account_id'],now,claim=True):continue
                if not self.discovery.eligible_bindings(job['account_id']):continue
                generation=self.discovery.configuration_generation(job['account_id'])
                run_id,until=str(uuid4()),utc(now)+timedelta(seconds=120)
                self.db.execute("UPDATE monitoring_runs SET outcome='expired',ended_at=?,error_code='lease_expired',coverage='partial' WHERE owner_id=? AND job_id=? AND outcome='running'",
                    (stamp(now),self.owner,job['id']))
                self.db.execute("UPDATE processing_jobs SET state='running',fence=fence+1,lease_owner=?,lease_until=?,configuration_generation=? WHERE owner_id=? AND id=?",
                    (worker_id,stamp(until),generation,self.owner,job['id']))
                self.db.execute('INSERT INTO monitoring_runs(id,owner_id,account_id,job_id,started_at,outcome,provenance,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
                    (run_id,self.owner,job['account_id'],job['id'],stamp(now),'running',self.discovery.provenance,stamp(now),self._expiry(now)))
                next_due=stamp(utc(now)+timedelta(seconds=self._interval(job['account_id']))) if mode=='head' else self._one('SELECT next_due FROM discovery_schedules WHERE owner_id=? AND account_id=?',(job['account_id'],))['next_due']
                self.db.execute('UPDATE discovery_schedules SET last_attempt=?,next_due=? WHERE owner_id=? AND account_id=?',
                    (stamp(now),next_due,self.owner,job['account_id']))
                return Lease(job['id'],job['account_id'],worker_id,job['fence']+1,generation,until,run_id,job['provider_account_id'],'youtube',self.discovery.authority_generation(job['account_id']))
        return None

    def scan_for(self,lease):
        scan=self._one('SELECT * FROM youtube_upload_scans WHERE owner_id=? AND job_id=?',(lease.job_id,))
        if not scan:raise ManagementError(409,'checkpoint','No upload checkpoint belongs to this job.')
        return scan

    def reset_invalid_cursor(self,lease,now,reason='invalid_page_token'):
        with self.store.transaction():
            self.discovery._check_lease(lease,now);scan=self.scan_for(lease)
            if scan['reset_count']>=1:
                self.db.execute("UPDATE youtube_upload_scans SET state='coverage_gap',coverage='gap',gap_reason=?,next_page_token=NULL WHERE owner_id=? AND id=?",(reason,self.owner,scan['id']))
                return 'coverage_gap'
            self.db.execute("UPDATE youtube_upload_scans SET next_page_token=NULL,seen_tokens='[]',reset_count=1,page_count=0,item_count=0,head_anchor=NULL,overlap_pages=0,state='partial',coverage='partial' WHERE owner_id=? AND id=?",
                (self.owner,scan['id']))
            return 'restarted'

    def commit_upload_page(self,lease,page,videos,observed_at,authorization_generation):
        page=value(page);items=tuple(value(i) for i in page['items']);videos=tuple(value(v) for v in videos)
        token=page.get('next_page_token') or None
        if len(items)>50 or len(videos)>50 or token is not None and (type(token) is not str or len(token)>4096):
            raise ManagementError(422,'provider_shape','Upload page exceeds supported bounds.')
        with self.store.transaction():
            self.discovery._check_lease(lease,observed_at);self.discovery.capacity()
            if self.authorization_generation is not None and self.authorization_generation()!=authorization_generation:
                raise ManagementError(409,'integration_changed','Provider authorization changed.')
            scan=self.scan_for(lease)
            if scan['state'] not in ('pending','partial') or utc(scan['expires_at'])<=utc(observed_at):
                raise ManagementError(409,'checkpoint','Upload checkpoint is no longer current.')
            channel=self._one('SELECT * FROM youtube_channels WHERE owner_id=? AND account_id=?',(lease.account_id,))
            if utc(channel['expires_at'])<=utc(observed_at):raise ManagementError(409,'provider_expired','Channel cache expired.')
            by_id={v['video_id']:v for v in videos}
            if len(by_id)!=len(videos) or set(by_id)-{i['video_id'] for i in items}:
                raise ManagementError(422,'provider_shape','Video details do not match this upload page.')
            inserted=0;local=utc(observed_at).astimezone(MANILA)
            for item in items:
                if item['channel_id']!=lease.provider_account_id or item['playlist_id']!=channel['uploads_playlist_id']:
                    raise ManagementError(422,'provider_account','Upload belongs to a different channel or playlist.')
                detail=by_id.get(item['video_id'])
                if detail:
                    self._provenance(detail)
                    if detail['channel_id']!=lease.provider_account_id:raise ManagementError(422,'provider_account','Video belongs to a different channel.')
                title=detail['title'] if detail else ''
                published=detail.get('published_at') if detail else item.get('video_published_at')
                duration=detail.get('duration_seconds') if detail else None
                availability=detail.get('availability','unknown') if detail else 'unknown'
                existing=self._one("SELECT * FROM content_items WHERE owner_id=? AND adapter_namespace='youtube' AND provider_content_id=?",(item['video_id'],))
                ident=existing['id'] if existing else str(uuid4());expiry=self._expiry(observed_at)
                if existing:
                    if existing['account_id']!=lease.account_id or existing['provenance']!=self.discovery.provenance:
                        raise ManagementError(409,'provider_identity','Video identity or origin conflicts with existing content.')
                    self.db.execute('UPDATE content_items SET title=?,created_at=?,duration=?,availability=?,refreshed_at=?,expires_at=? WHERE owner_id=? AND id=?',
                        (title,stamp(published) if published else None,duration,availability,stamp(observed_at),expiry,self.owner,ident))
                else:
                    self.db.execute('INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,created_at,discovered_at,discovery_date,discovery_time,duration,availability,acquired_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (ident,self.owner,lease.account_id,'youtube',item['video_id'],'https://www.youtube.com/watch?v='+item['video_id'],title,
                         stamp(published) if published else None,stamp(observed_at),local.strftime('%Y-%m-%d'),local.strftime('%H%M%S'),duration,availability,stamp(observed_at),expiry,self.discovery.provenance))
                    inserted+=1
                fields=[detail.get(key) if detail else None for key in ('reported_live_state','actual_start','actual_end','privacy_status','upload_status')]
                for pos in (1,2):
                    if fields[pos] is not None:fields[pos]=stamp(fields[pos])
                self.db.execute('INSERT INTO youtube_video_details(owner_id,content_id,account_id,playlist_item_id,playlist_id,playlist_added_at,reported_live_state,actual_start,actual_end,privacy_status,upload_status,observed_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                    'ON CONFLICT(owner_id,content_id) DO UPDATE SET playlist_item_id=excluded.playlist_item_id,playlist_id=excluded.playlist_id,playlist_added_at=excluded.playlist_added_at,'
                    'reported_live_state=excluded.reported_live_state,actual_start=excluded.actual_start,actual_end=excluded.actual_end,privacy_status=excluded.privacy_status,upload_status=excluded.upload_status,observed_at=excluded.observed_at,expires_at=excluded.expires_at',
                    (self.owner,ident,lease.account_id,item['playlist_item_id'],item['playlist_id'],stamp(item['added_at']) if item.get('added_at') else None,*fields,stamp(observed_at),expiry,self.discovery.provenance))
                for binding,_ in self.discovery.eligible_bindings(lease.account_id):
                    self.db.execute('INSERT INTO content_source_observations(owner_id,content_id,binding_id,observed_at,run_id) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING',
                        (self.owner,ident,binding['id'],stamp(observed_at),lease.run_id))
                origin='fixture' if self.discovery.provenance=='fixture' else 'user'
                manual=self._all("SELECT m.id FROM manual_links m LEFT JOIN platforms p ON p.owner_id=m.owner_id AND p.id=m.platform_id "
                    "WHERE m.owner_id=? AND m.canonical_identity=? AND m.origin=? AND (m.platform_id IS NULL OR p.adapter_key='youtube') "
                    "AND (m.source_id IS NULL OR EXISTS(SELECT 1 FROM source_bindings b WHERE b.owner_id=m.owner_id AND b.source_id=m.source_id AND b.account_id=? AND b.valid_to IS NULL))",
                    ('youtube:'+item['video_id'],origin,lease.account_id))
                for link in manual:
                    self.db.execute('INSERT INTO manual_content_references(owner_id,link_id,content_id) VALUES(?,?,?) ON CONFLICT DO NOTHING',
                        (self.owner,link['id'],ident))
            seen=json.loads(scan['seen_tokens']);hashed=hashlib.sha256(token.encode()).hexdigest() if token else None
            if hashed in seen:
                state=self.reset_invalid_cursor(lease,observed_at,'repeated_page_token')
                return UploadCommit(inserted,len(items),state=='coverage_gap','gap' if state=='coverage_gap' else 'partial',state)
            if hashed:seen.append(hashed)
            coverage=scan['coverage'];overlap=scan['overlap_pages'];state='partial' if token else 'complete'
            anchor=scan['head_anchor'] or (items[0]['video_id'] if items else None)
            previous=self._one("SELECT head_anchor FROM youtube_upload_scans WHERE owner_id=? AND account_id=? AND mode='head' AND id<>? AND state='complete' AND expires_at>? ORDER BY started_at DESC,id DESC LIMIT 1",
                (lease.account_id,scan['id'],stamp(observed_at))) if scan['mode']=='head' else None
            if coverage=='incremental-observed':overlap+=1
            elif previous and previous['head_anchor'] in {i['video_id'] for i in items}:coverage='incremental-observed'
            if token and scan['mode']=='head' and coverage=='incremental-observed' and overlap>=2:
                state='complete';token=None
            elif not token:coverage='full-accessible-collection'
            gap=None
            if len(seen)>1000:
                state,coverage,token,gap='coverage_gap','gap',None,'scan_page_budget'
            self.db.execute('UPDATE youtube_upload_scans SET next_page_token=?,seen_tokens=?,page_count=page_count+1,item_count=item_count+?,head_anchor=?,state=?,last_commit_at=?,coverage=?,gap_reason=?,overlap_pages=? WHERE owner_id=? AND id=?',
                (token,json.dumps(seen[-1000:]),len(items),anchor,state,stamp(observed_at),coverage,gap,overlap,self.owner,scan['id']))
            self.db.execute('UPDATE monitoring_runs SET request_count=request_count+?,item_count=item_count+? WHERE owner_id=? AND id=?',
                (2 if items else 1,len(items),self.owner,lease.run_id))
            return UploadCommit(inserted,len(items),state in ('complete','coverage_gap'),coverage,state)

    def finish_scan(self,lease,now,*,outcome,coverage,error=None,retry_at=None,requests=None):
        with self.store.transaction():
            job=self._one('SELECT * FROM processing_jobs WHERE owner_id=? AND id=?',(lease.job_id,))
            if not job or job['state']!='running' or job['fence']!=lease.fence or job['lease_owner']!=lease.worker_id:
                self.db.execute("UPDATE monitoring_runs SET outcome='cancelled',ended_at=?,error_code='lease_superseded',coverage='partial' WHERE owner_id=? AND id=? AND outcome='running'",(stamp(now),self.owner,lease.run_id));return
            if outcome!='cancelled':self.discovery._check_lease(lease,now)
            attempts=job['attempts']+(1 if error and error not in ('rate_limited','quota_exceeded','quota_exhausted','storage_reserve') else 0)
            scan=self.scan_for(lease)
            terminal=scan['state'] in ('complete','coverage_gap')
            cancelled=outcome=='cancelled'
            failed=outcome=='failed' and (error=='forbidden' or attempts>=5)
            state='cancelled' if cancelled else 'failed' if failed else 'complete' if terminal else 'pending'
            self.db.execute('UPDATE processing_jobs SET state=?,attempts=?,retry_at=?,lease_owner=NULL,lease_until=NULL,error_code=?,completed_at=? WHERE owner_id=? AND id=?',
                (state,attempts,stamp(retry_at or now),error,stamp(now) if state!='pending' else None,self.owner,lease.job_id))
            self.db.execute('UPDATE monitoring_runs SET ended_at=?,outcome=?,error_code=?,coverage=?,request_count=COALESCE(?,request_count) WHERE owner_id=? AND id=?',
                (stamp(now),outcome,error,coverage,requests,self.owner,lease.run_id))
            if terminal and scan['state']=='complete':
                self.db.execute('UPDATE discovery_schedules SET last_success=?,last_error=NULL WHERE owner_id=? AND account_id=?',(stamp(now),self.owner,lease.account_id))
            elif error:self.db.execute('UPDATE discovery_schedules SET last_error=? WHERE owner_id=? AND account_id=?',(error,self.owner,lease.account_id))
            if error=='forbidden':self.db.execute('UPDATE discovery_schedules SET blocked_code=? WHERE owner_id=? AND account_id=?',(error,self.owner,lease.account_id))

    def videos(self,*,limit=50,cursor=None,source_id=None,creator_id=None,group_id=None,discovery_date=None,now=None):
        if type(limit) is not int or not 1<=limit<=200:raise ManagementError(422,'pagination','Use a page size from 1 to 200.')
        current=stamp(now or datetime.now(timezone.utc));scope=digest([self.owner,'youtube',source_id,creator_id,group_id,discovery_date])
        where=["i.owner_id=?","i.adapter_namespace='youtube'",'i.expires_at>?'];params=[self.owner,current]
        for field,val in (('source_id',source_id),('creator_id',creator_id),('group_id',group_id)):
            if val:
                relation='b.source_id=?' if field=='source_id' else f"EXISTS(SELECT 1 FROM source_{field.split('_')[0]}s x WHERE x.owner_id=b.owner_id AND x.source_id=b.source_id AND x.{field}=? AND x.valid_to IS NULL)"
                # Resolve each association set once. Separate predicates retain
                # intersections through different historical source bindings.
                where.append('i.id IN(SELECT o.content_id FROM content_source_observations o WHERE o.owner_id=? '
                    'AND o.binding_id IN(SELECT b.id FROM source_bindings b WHERE b.owner_id=? AND '+relation+'))')
                params.extend((self.owner,self.owner,val))
        if discovery_date:where.append('i.discovery_date=?');params.append(discovery_date)
        predicate=' AND '.join(where);total=self.db.execute('SELECT count(*) FROM content_items i WHERE '+predicate,params).fetchone()[0]
        if cursor:
            try:
                if type(cursor) is not str or len(cursor)>2000:raise ValueError()
                after=json.loads(base64.urlsafe_b64decode(cursor).decode())
                if after['scope']!=scope or len(after['key'])!=2 or not all(type(i) is str and len(i)<100 for i in after['key']):raise ValueError()
            except (ValueError,TypeError,KeyError,UnicodeError):raise ManagementError(422,'cursor','Invalid video cursor.') from None
            predicate+=' AND (i.discovered_at,i.id)<(?,?)';params.extend(after['key'])
        rows=self.db.execute('SELECT i.*,y.reported_live_state,y.actual_start,y.actual_end,y.privacy_status,y.upload_status,y.playlist_added_at,y.observed_at FROM content_items i '
            'JOIN youtube_video_details y ON y.owner_id=i.owner_id AND y.content_id=i.id WHERE '+predicate+' ORDER BY i.discovered_at DESC,i.id DESC LIMIT ?',(*params,limit+1)).fetchall()
        items=[self._video(dict(r)) for r in rows[:limit]];next_cursor=None
        if len(rows)>limit:next_cursor=base64.urlsafe_b64encode(json.dumps({'scope':scope,'key':[rows[limit-1]['discovered_at'],rows[limit-1]['id']]}).encode()).decode()
        return {'items':items,'total':total,'next_cursor':next_cursor}

    def _video(self,row):
        refs=self._all('SELECT DISTINCT b.source_id,s.label FROM content_source_observations o JOIN source_bindings b ON b.owner_id=o.owner_id AND b.id=o.binding_id '
            'JOIN sources s ON s.owner_id=b.owner_id AND s.id=b.source_id WHERE o.owner_id=? AND o.content_id=? ORDER BY b.source_id',(row['id'],))
        keep=('id','account_id','provider_content_id','url','title','discovered_at','discovery_date','discovery_time','reported_live_state','actual_start','actual_end','privacy_status','upload_status','availability','observed_at','playlist_added_at','provenance')
        result={k:row.get(k) for k in keep};result.update(content_id=row['id'],published_at=row['created_at'],duration_seconds=row['duration'],
            fixture=row['provenance']=='fixture',content_type='UNKNOWN',source_ids=[r['source_id'] for r in refs],source_labels=[r['label'] for r in refs])
        return result

    def video(self,ident,*,now=None):
        row=self._one("SELECT i.*,y.reported_live_state,y.actual_start,y.actual_end,y.privacy_status,y.upload_status,y.playlist_added_at,y.observed_at FROM content_items i "
            "JOIN youtube_video_details y ON y.owner_id=i.owner_id AND y.content_id=i.id WHERE i.owner_id=? AND i.id=? AND i.adapter_namespace='youtube' AND i.expires_at>?",(ident,stamp(now or datetime.now(timezone.utc))))
        if not row:raise ManagementError(404,'not_found','Video not found for this owner.')
        return self._video(row)

    def runs(self,limit=50):
        if type(limit) is not int or not 1<=limit<=200:raise ManagementError(422,'pagination','Use a page size from 1 to 200.')
        return {'items':self._all("SELECT r.* FROM monitoring_runs r JOIN provider_accounts a ON a.owner_id=r.owner_id AND a.id=r.account_id WHERE r.owner_id=? AND a.adapter_namespace='youtube' ORDER BY r.started_at DESC,r.id DESC LIMIT ?",(limit,)),
            'schedules':self._all("SELECT s.* FROM discovery_schedules s JOIN provider_accounts a ON a.owner_id=s.owner_id AND a.id=s.account_id WHERE s.owner_id=? AND a.adapter_namespace='youtube' ORDER BY s.next_due,s.account_id")}
