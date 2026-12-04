"""Owner-scoped discovery transactions and durable, fenced checkpoints."""
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
import base64
import hashlib
import json
import sqlite3
import shutil
import math
from uuid import uuid4
from zoneinfo import ZoneInfo
from clipintel.management.service import ManagementService
from clipintel.management.errors import ManagementError
from .models import Lease, PageCommit, stamp, utc

MANILA = ZoneInfo('Asia/Manila')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class DiscoveryStore:
    def __init__(self, management_store, *, provenance=None):
        self.store, self.db, self.owner = management_store, management_store.conn, management_store.owner_id
        self.manager = ManagementService(management_store)
        self.provenance = provenance or getattr(management_store, 'discovery_provenance', 'provider')
        if self.provenance not in ('provider', 'fixture'):
            raise ValueError('Invalid discovery provenance')
        management_store.discovery_provenance = self.provenance

    def _one(self, sql, values=()):
        row = self.db.execute(sql, (self.owner, *values)).fetchone()
        return dict(row) if row else None

    def _all(self, sql, values=()):
        return [dict(row) for row in self.db.execute(sql, (self.owner, *values))]

    def settings(self):
        row = self._one("SELECT value FROM settings WHERE owner_id=? AND key='discovery'")
        return json.loads(row['value']) if row else {'revision': 1, 'paused': True,
            'backfill_hours': 24, 'overlap_minutes': 15, 'metadata_budget_bytes': 500_000_000}

    def capacity(self,reservation=2_000_000):
        managed=sum(path.stat().st_size for path in (self.store.path,self.store.path.with_name(self.store.path.name+'-wal'),self.store.path.with_name(self.store.path.name+'-shm')) if path.exists())
        backups=self.store.path.parent/'migration-backups'
        if backups.exists():
            if backups.is_symlink() or backups.is_junction():
                raise ManagementError(409,'storage_path','Linked backup directory is not allowed.')
            managed+=sum(path.stat().st_size for path in backups.glob('*.sqlite3') if path.is_file() and not path.is_symlink() and not path.is_junction())
        if managed+reservation>self.settings()['metadata_budget_bytes'] or shutil.disk_usage(self.store.path.parent).free<max(100_000_000,2*managed+reservation):
            raise ManagementError(409,'storage_reserve','Metadata or backup disk reserve is exhausted. Collection paused; no data was deleted.')
        return {'managed_bytes':managed,'budget_bytes':self.settings()['metadata_budget_bytes']}

    def update_settings(self, patch, expected_revision):
        allowed = {'paused', 'backfill_hours', 'overlap_minutes', 'metadata_budget_bytes'}
        if set(patch) - allowed:
            raise ManagementError(422, 'settings', 'Unsupported discovery setting.')
        if 'paused' in patch and type(patch['paused']) is not bool:
            raise ManagementError(422, 'settings', 'Paused must be true or false.')
        for field, lower, upper in [('backfill_hours', 1, 720), ('overlap_minutes', 1, 1440),
                                     ('metadata_budget_bytes', 20_000_000, 10_000_000_000)]:
            if field in patch and (type(patch[field]) is not int or not lower <= patch[field] <= upper):
                raise ManagementError(422, 'settings', 'Discovery limits are outside the safe range.')
        with self.store.transaction():
            current = self.settings()
            if type(expected_revision) is not int or expected_revision != current['revision']:
                raise ManagementError(409, 'revision_conflict', 'Discovery settings changed. Reload before saving.')
            current.update(patch)
            current['revision'] += 1
            self.db.execute("INSERT INTO settings VALUES(?,'discovery',?) ON CONFLICT(owner_id,key) DO UPDATE SET value=excluded.value",
                            (self.owner, json.dumps(current)))
            from clipintel.synchronization.capture import mark_configuration_changed
            mark_configuration_changed(self.store,'discovery_settings',self.owner)
        return current

    def identity_digest(self, source):
        platform = self.manager.get('platforms', source['platform_id'])
        return digest({k: source.get(k) for k in ('url', 'canonical_id', 'platform_id')} |
                      {'adapter_namespace': platform['adapter_key']})

    def bindings(self):
        rows=self._all('SELECT b.*,a.provider_account_id,a.adapter_namespace,a.login,a.display_name,s.label AS source_label FROM source_bindings b '
            'JOIN provider_accounts a ON a.owner_id=b.owner_id AND a.id=b.account_id JOIN sources s ON s.owner_id=b.owner_id AND s.id=b.source_id '
            'WHERE b.owner_id=? ORDER BY b.valid_from,b.id')
        for row in rows:row['enabled']=bool(row['enabled'])
        return rows

    def bind_account(self, source_id, account, expected_revision, now, *, enabled=False, strategy='time-window'):
        source = self.manager.get('sources', source_id)
        self.manager._expect(source, expected_revision)
        account = asdict(account) if is_dataclass(account) else dict(account)
        namespace = account.get('namespace', 'twitch')
        platform = self.manager.get('platforms', source['platform_id'])
        if platform['adapter_key'] != namespace or not account.get('provider_id'):
            raise ManagementError(422, 'adapter', 'Source platform and resolved account must use the same adapter.')
        if source['canonical_id'] and source['canonical_id'] != str(account['provider_id']):
            raise ManagementError(409, 'identity_conflict', 'Configured canonical ID differs from the verified provider account.')
        if type(strategy) is not str or not strategy or len(strategy)>100:
            raise ManagementError(422, 'strategy', 'Invalid scheduling strategy.')
        with self.store.transaction():
            self.manager._expect(self.manager.get('sources', source_id), expected_revision)
            existing = self._one('SELECT * FROM provider_accounts WHERE owner_id=? AND adapter_namespace=? AND provider_account_id=?',
                                 (namespace, str(account['provider_id'])))
            account_id = existing['id'] if existing else str(uuid4())
            if existing and existing['provenance'] != self.provenance:
                raise ManagementError(409, 'provenance_conflict', 'Fixture and provider accounts require separate databases.')
            self.db.execute('INSERT INTO provider_accounts(id,owner_id,adapter_namespace,provider_account_id,login,display_name,checked_at,provenance) '
                'VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(owner_id,adapter_namespace,provider_account_id) DO UPDATE SET '
                'login=excluded.login,display_name=excluded.display_name,checked_at=excluded.checked_at',
                (account_id, self.owner, namespace, str(account['provider_id']), account['login'], account['display_name'], stamp(now), self.provenance))
            self.db.execute('UPDATE source_bindings SET valid_to=?,enabled=0 WHERE owner_id=? AND source_id=? AND valid_to IS NULL',
                            (stamp(now), self.owner, source_id))
            binding_id = str(uuid4())
            self.db.execute('INSERT INTO source_bindings(id,owner_id,source_id,account_id,identity_digest,source_revision,enabled,valid_from,provenance) VALUES(?,?,?,?,?,?,?,?,?)',
                (binding_id, self.owner, source_id, account_id, self.identity_digest(source), source['revision'], int(enabled), stamp(now), self.provenance))
            prior_schedule=self._one('SELECT strategy FROM discovery_schedules WHERE owner_id=? AND account_id=?',(account_id,))
            if prior_schedule and prior_schedule['strategy']!=strategy:
                raise ManagementError(409,'strategy','Account scheduling strategy differs from the registered adapter.')
            self.db.execute('INSERT INTO discovery_schedules(owner_id,account_id,next_due,strategy) VALUES(?,?,?,?) '
                            'ON CONFLICT(owner_id,account_id) DO UPDATE SET generation=generation+1,next_due=excluded.next_due,blocked_code=NULL',
                            (self.owner, account_id, stamp(now),strategy))
            self.manager._audit('sources', source_id, source['revision'], 'discovery-binding-confirmed', ['runtime_binding'])
        return next(b for b in self.bindings() if b['id'] == binding_id)

    def reconcile_bindings(self, now):
        with self.store.transaction():
            for binding in self.bindings():
                if binding['valid_to'] is None:
                    source = self.manager.get('sources', binding['source_id'])
                    if binding['identity_digest'] != self.identity_digest(source):
                        self.db.execute('UPDATE source_bindings SET valid_to=?,enabled=0 WHERE owner_id=? AND id=?',
                                        (stamp(now), self.owner, binding['id']))

    def eligible_bindings(self, account_id):
        result = []
        for binding in self.bindings():
            if binding['account_id'] != account_id or binding['valid_to'] or not binding['enabled']:
                continue
            source = self.manager.get('sources', binding['source_id'])
            if source['effective_enabled'] and binding['identity_digest'] == self.identity_digest(source):
                result.append((binding, source))
        return result

    def configuration_generation(self, account_id):
        # Full current graph revisions fence pause/import/membership changes without touching CRUD revisions.
        graph = []
        for binding, source in self.eligible_bindings(account_id):
            related = [self.manager.get('creators', i) for i in source['creator_ids']]
            groups = set(source['group_ids']) | {i for c in related for i in c['group_ids']}
            graph.append({'binding': binding['id'], 'source': source, 'creators': related,
                          'groups': [self.manager.get('groups', i) for i in sorted(groups)],
                          'platform': self.manager.get('platforms', source['platform_id'])})
        return digest({'settings_revision': self.settings()['revision'], 'graph': graph})

    def interval(self, account_id):
        intervals = []
        defaults = {'high': 300, 'normal': 900, 'low': 1800}
        for _, source in self.eligible_bindings(account_id):
            if source['monitoring_interval']:
                intervals.append(source['monitoring_interval']); continue
            owners = []
            for link in source['associations']:
                if link['kind'] != 'creator' or not link['active']:
                    continue
                creator = self.manager.get('creators', link['target_id'])
                if not creator['active'] or creator['deactivated_at']:
                    continue
                if creator['memberships']:
                    if not any(m['active'] and self.manager.get('groups',m['group_id'])['active'] and
                               not self.manager.get('groups',m['group_id'])['deactivated_at'] for m in creator['memberships']):
                        continue
                if creator['monitoring_schedule']:
                    # No undocumented free-text schedule interpretation.
                    raise ManagementError(409, 'schedule_configuration', 'Replace the free-text monitoring schedule with an interval before enabling.')
                owners.append(creator['monitoring_interval'] or defaults[creator['priority']])
            intervals.extend(owners or [defaults[source['priority']]])
        return min(intervals) if intervals else None

    def request_refresh(self, source_id, expected_revision, now, *, strategy='time-window'):
        source = self.manager.get('sources', source_id)
        self.manager._expect(source, expected_revision)
        binding = self._one('SELECT * FROM source_bindings WHERE owner_id=? AND source_id=? AND valid_to IS NULL', (source_id,))
        if not binding or not self.eligible_bindings(binding['account_id']):
            raise ManagementError(409, 'source_disabled', 'Confirm and enable a current source identity before refreshing.')
        schedule = self._one('SELECT blocked_code,strategy FROM discovery_schedules WHERE owner_id=? AND account_id=?', (binding['account_id'],))
        if not schedule or schedule['strategy']!=strategy:
            raise ManagementError(409,'strategy','Refresh requires the account scheduling strategy.')
        if schedule and schedule['blocked_code']:
            raise ManagementError(409, 'capability_blocked', 'Provider access was denied. Correct access and reconfirm the source identity before retrying.')
        with self.store.transaction():
            job = self._one("SELECT * FROM processing_jobs WHERE owner_id=? AND account_id=? AND state IN ('pending','running')", (binding['account_id'],))
            if job:
                return job
            return self._enqueue(binding['account_id'], now,strategy=strategy)

    def _enqueue(self, account_id, now, *, strategy='time-window'):
        schedule = self._one('SELECT * FROM discovery_schedules WHERE owner_id=? AND account_id=?', (account_id,))
        if not schedule or schedule['strategy']!=strategy:
            raise ManagementError(409,'strategy','Enqueue requires the account scheduling strategy.')
        job_id = str(uuid4())
        kind='discovery' if strategy=='time-window' else strategy
        self.db.execute('INSERT INTO processing_jobs(id,owner_id,account_id,kind,idempotency_key,retry_at,created_at) VALUES(?,?,?,?,?,?,?)',
                        (job_id, self.owner, account_id, kind,kind+':' + job_id, stamp(now), stamp(now)))
        if strategy!='time-window':
            return self._one('SELECT * FROM processing_jobs WHERE owner_id=? AND id=?',(job_id,))
        end = utc(now).replace(second=0, microsecond=0)
        settings = self.settings()
        start = end - timedelta(hours=settings['backfill_hours'])
        daily = not schedule['daily_rescan_at'] or utc(schedule['daily_rescan_at']).date() != utc(now).date()
        if schedule['last_success'] and not daily:
            start = max(start, utc(schedule['last_success']).replace(second=0, microsecond=0) - timedelta(minutes=settings['overlap_minutes']))
        if schedule['last_success'] and utc(schedule['last_success']) < start:
            self.db.execute("INSERT INTO discovery_windows(id,owner_id,job_id,started_at,ended_at,state) VALUES(?,?,?,?,?,'coverage_gap')",
                (str(uuid4()), self.owner, job_id, stamp(schedule['last_success']), stamp(start)))
        if start >= end:
            start = end - timedelta(minutes=1)
        self.db.execute('INSERT INTO discovery_windows(id,owner_id,job_id,started_at,ended_at) VALUES(?,?,?,?,?)',
                        (str(uuid4()), self.owner, job_id, stamp(start), stamp(end)))
        if daily:
            self.db.execute('UPDATE discovery_schedules SET daily_rescan_at=? WHERE owner_id=? AND account_id=?',
                            (stamp(now),self.owner,account_id))
        return self._one('SELECT * FROM processing_jobs WHERE owner_id=? AND id=?', (job_id,))

    def claim_due(self, now, worker_id, *, strategy='time-window'):
        self.reconcile_bindings(now)
        if self.settings()['paused']:
            return None
        with self.store.transaction():
            for schedule in self._all('SELECT s.* FROM discovery_schedules s JOIN provider_accounts a ON a.owner_id=s.owner_id AND a.id=s.account_id '
                'WHERE s.owner_id=? AND s.strategy=? AND a.provenance=? AND s.next_due<=? ORDER BY s.next_due,s.account_id',
                (strategy,self.provenance,stamp(now))):
                if schedule['blocked_code'] or not self.local_authority(schedule['account_id'],now,claim=True) or not self.eligible_bindings(schedule['account_id']):
                    continue
                try:
                    self.interval(schedule['account_id'])
                except ManagementError:
                    self.db.execute('UPDATE discovery_schedules SET last_error=?,next_due=? WHERE owner_id=? AND account_id=?',
                        ('schedule_configuration',stamp(utc(now)+timedelta(minutes=30)),self.owner,schedule['account_id']))
                    continue
                current = self._one("SELECT * FROM processing_jobs WHERE owner_id=? AND account_id=? AND state IN ('pending','running')", (schedule['account_id'],))
                if not current:
                    self._enqueue(schedule['account_id'], now,strategy=strategy)
            jobs = self._all("SELECT j.*,a.provider_account_id,a.adapter_namespace FROM processing_jobs j JOIN provider_accounts a "
                "ON a.id=j.account_id AND a.owner_id=j.owner_id JOIN discovery_schedules s ON s.owner_id=j.owner_id AND s.account_id=j.account_id "
                "WHERE j.owner_id=? AND s.blocked_code IS NULL AND s.strategy=? AND j.kind=? AND a.provenance=? AND ((j.state='pending' AND j.retry_at<=?) "
                "OR (j.state='running' AND j.lease_until<=?)) ORDER BY j.retry_at,j.created_at,j.id",
                (strategy,'discovery' if strategy=='time-window' else strategy,self.provenance,stamp(now),stamp(now)))
            for job in jobs:
                if not self.local_authority(job['account_id'],now,claim=True): continue
                if not self.eligible_bindings(job['account_id']):
                    self.db.execute("UPDATE processing_jobs SET state='cancelled',error_code='source_disabled' WHERE owner_id=? AND id=?", (self.owner,job['id']))
                    continue
                generation = self.configuration_generation(job['account_id'])
                until, run_id = utc(now) + timedelta(seconds=120), str(uuid4())
                fence = job['fence'] + 1
                self.db.execute("UPDATE monitoring_runs SET outcome='expired',ended_at=?,error_code='lease_expired',coverage='partial' "
                    "WHERE owner_id=? AND job_id=? AND outcome='running'", (stamp(now), self.owner, job['id']))
                self.db.execute("UPDATE processing_jobs SET state='running',fence=?,lease_owner=?,lease_until=?,configuration_generation=? WHERE owner_id=? AND id=?",
                    (fence,worker_id,stamp(until),generation,self.owner,job['id']))
                self.db.execute('INSERT INTO monitoring_runs(id,owner_id,account_id,job_id,started_at,outcome,provenance) VALUES(?,?,?,?,?,?,?)',
                    (run_id,self.owner,job['account_id'],job['id'],stamp(now),'running',self.provenance))
                self.db.execute('UPDATE discovery_schedules SET last_attempt=?,next_due=? WHERE owner_id=? AND account_id=?',
                    (stamp(now),stamp(utc(now)+timedelta(seconds=self.interval(job['account_id']) or 900)),self.owner,job['account_id']))
                return Lease(job['id'],job['account_id'],worker_id,fence,generation,until,run_id,job['provider_account_id'],job['adapter_namespace'],self.authority_generation(job['account_id']))
        return None

    def authority_generation(self, account_id):
        if not getattr(self.store,'sync_schema',False): return 0
        row=self.db.execute('SELECT generation FROM sync_authorities WHERE owner_id=? AND account_id=?',(self.owner,account_id)).fetchone()
        return row['generation'] if row else 0

    def local_authority(self, account_id, now, *, claim=False):
        if not getattr(self.store,'sync_schema',False): return True
        row=self.db.execute('SELECT authority,grant_until FROM sync_authorities WHERE owner_id=? AND account_id=?',(self.owner,account_id)).fetchone()
        # Scheduler network turn is bounded at45s; reserve another30s clock margin.
        return not row or (row['authority']=='local' and row['grant_until'] and utc(row['grant_until'])>utc(now)+timedelta(seconds=75 if claim else 0))

    def _check_lease(self, lease, now):
        if not self.local_authority(lease.account_id,now) or self.authority_generation(lease.account_id)!=lease.authority_generation:
            raise ManagementError(409,'stale_authority','Scheduler authority changed; stale results were not saved.')
        job = self._one('SELECT * FROM processing_jobs WHERE owner_id=? AND id=?', (lease.job_id,))
        if not job or job['state'] != 'running' or job['fence'] != lease.fence or job['lease_owner'] != lease.worker_id or utc(job['lease_until']) <= utc(now):
            raise ManagementError(409, 'stale_lease', 'The discovery lease expired or was replaced.')
        if self.settings()['paused'] or self.configuration_generation(lease.account_id) != lease.generation or not self.eligible_bindings(lease.account_id):
            raise ManagementError(409, 'stale_configuration', 'Configuration changed during discovery; stale results were not saved.')
        return job

    def heartbeat(self, lease, now):
        with self.store.transaction():
            self._check_lease(lease, now)
            self.db.execute('UPDATE processing_jobs SET lease_until=? WHERE owner_id=? AND id=?',
                            (stamp(utc(now)+timedelta(seconds=120)),self.owner,lease.job_id))

    def next_window(self, lease):
        return self._one("SELECT * FROM discovery_windows WHERE owner_id=? AND job_id=? AND state IN ('pending','partial') ORDER BY started_at,id LIMIT 1", (lease.job_id,))

    def reset_invalid_cursor(self,lease,now):
        with self.store.transaction():
            self._check_lease(lease,now)
            window=self.next_window(lease)
            if not window or not window['cursor']: return None
            if window['reset_count']>=1:
                self.db.execute("UPDATE discovery_windows SET state='coverage_gap',cursor=NULL WHERE owner_id=? AND id=?",(self.owner,window['id']))
                return 'coverage_gap'
            self.db.execute("UPDATE discovery_windows SET cursor=NULL,seen_cursors='[]',reset_count=1,page_count=0,item_count=0 WHERE owner_id=? AND id=?",(self.owner,window['id']))
            return 'restarted'

    def upsert_page(self, lease, page, observed_at, *, metrics_permitted=False, ranking_permitted=False, policy_version='twitch-unextended-v1'):
        page = asdict(page) if is_dataclass(page) else dict(page)
        items = page['items']
        cursor = page.get('next_cursor') or None
        if len(items) > 100 or (cursor is not None and (not isinstance(cursor,str) or len(cursor)>4096)):
            raise ManagementError(422, 'provider_shape', 'Provider page exceeds its documented bounds.')
        with self.store.transaction():
            self._check_lease(lease, observed_at)
            self.capacity()
            window = self.next_window(lease)
            if not window:
                raise ManagementError(409, 'checkpoint', 'No active discovery window.')
            if stamp(page['window_start']) != window['started_at'] or stamp(page['window_end']) != window['ended_at']:
                raise ManagementError(409, 'checkpoint', 'Provider page belongs to a different discovery window.')
            inserted, local = 0, utc(observed_at).astimezone(MANILA)
            for raw in items:
                item = asdict(raw) if is_dataclass(raw) else dict(raw)
                if str(item['account_id']) != lease.provider_account_id:
                    raise ManagementError(422,'provider_account','Clip broadcaster differs from the monitored account.')
                existing = self._one('SELECT * FROM content_items WHERE owner_id=? AND adapter_namespace=? AND provider_content_id=?',
                                     (lease.namespace,str(item['provider_id'])))
                content_id = existing['id'] if existing else str(uuid4())
                created = stamp(item['created_at']) if item.get('created_at') else None
                if not existing:
                    self.db.execute('INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,created_at,discovered_at,discovery_date,discovery_time,duration,vod_id,vod_offset,language,thumbnail_url,acquired_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (content_id,self.owner,lease.account_id,lease.namespace,str(item['provider_id']),item['url'],item['title'],created,
                         stamp(observed_at),local.strftime('%Y-%m-%d'),local.strftime('%H%M%S'),item.get('duration'),item.get('vod_id') or None,
                         item.get('vod_offset'),item.get('language'),item.get('thumbnail_url'),stamp(observed_at),stamp(utc(observed_at)+timedelta(hours=24)),self.provenance))
                    candidate_id = str(uuid4())
                    self.db.execute('INSERT INTO clip_candidates(id,owner_id,content_id) VALUES(?,?,?)',(candidate_id,self.owner,content_id))
                    inserted += 1
                else:
                    if existing['account_id'] != lease.account_id:
                        raise ManagementError(409,'provider_identity','Provider content changed its broadcaster identity.')
                    if existing['provenance'] != self.provenance:
                        raise ManagementError(409,'provenance_conflict','Fixture and provider content require separate databases.')
                    self.db.execute('UPDATE content_items SET title=?,duration=?,vod_id=?,vod_offset=?,availability=?,created_at=COALESCE(?,created_at),refreshed_at=? WHERE owner_id=? AND id=?',
                        (item['title'],item.get('duration'),item.get('vod_id') or None,item.get('vod_offset'),'available',created,stamp(observed_at),self.owner,content_id))
                    candidate_id = self._one('SELECT id FROM clip_candidates WHERE owner_id=? AND content_id=?',(content_id,))['id']
                for binding,_ in self.eligible_bindings(lease.account_id):
                    self.db.execute('INSERT INTO content_source_observations VALUES(?,?,?,?,?) ON CONFLICT(owner_id,content_id,binding_id) DO NOTHING',
                        (self.owner,content_id,binding['id'],stamp(observed_at),lease.run_id))
                if metrics_permitted and item.get('view_count') is not None:
                    self.db.execute('INSERT INTO metric_snapshots VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner_id,content_id,run_id) DO NOTHING',
                        (str(uuid4()),self.owner,content_id,lease.run_id,stamp(observed_at),item['view_count'],policy_version))
                persisted_created = self._one('SELECT created_at FROM content_items WHERE owner_id=? AND id=?',(content_id,))['created_at']
                self._rank(candidate_id,content_id,persisted_created,observed_at,metrics_permitted,ranking_permitted,lease.namespace)
            seen = json.loads(window['seen_cursors'])
            count = window['item_count'] + len(items)
            pages = window['page_count'] + 1
            dense = count >= 900 or pages >= 10
            state = 'partial' if cursor else 'complete'
            if dense:
                start,end = utc(window['started_at']),utc(window['ended_at'])
                minutes = int((end-start).total_seconds()//60)
                if minutes <= 1:
                    state = 'coverage_gap'
                else:
                    state = 'split'
                    mid = start+timedelta(minutes=minutes//2)
                    for a,b in ((start,mid),(mid,end)):
                        self.db.execute('INSERT INTO discovery_windows(id,owner_id,job_id,parent_id,started_at,ended_at) VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING',
                            (str(uuid4()),self.owner,lease.job_id,window['id'],stamp(a),stamp(b)))
                cursor = None
            elif cursor and cursor in seen:
                if window['reset_count'] >= 1:
                    state,cursor = 'coverage_gap',None
                else:
                    self.db.execute('UPDATE discovery_windows SET cursor=NULL,seen_cursors=\'[]\',page_count=0,item_count=0,reset_count=1 WHERE owner_id=? AND id=?',(self.owner,window['id']))
                    return PageCommit(inserted,len(items),'partial',False)
            if cursor:
                seen.append(cursor)
            self.db.execute('UPDATE discovery_windows SET cursor=?,seen_cursors=?,page_count=?,item_count=?,state=? WHERE owner_id=? AND id=?',
                            (cursor,json.dumps(seen),pages,count,state,self.owner,window['id']))
            self.db.execute('UPDATE monitoring_runs SET request_count=request_count+1,item_count=item_count+? WHERE owner_id=? AND id=?',
                            (len(items),self.owner,lease.run_id))
            complete = self.next_window(lease) is None
            return PageCommit(inserted,len(items),state,complete)

    def _rank(self,candidate_id,content_id,created,now,metrics_permitted,ranking_permitted,namespace):
        from .ranking import CandidateEvidence, MetricObservation, RankingConfig, rank_candidate
        snapshots = self._all('SELECT * FROM metric_snapshots WHERE owner_id=? AND content_id=? ORDER BY observed_at DESC,id DESC LIMIT 2',(content_id,))
        samples = [MetricObservation(observed_at=utc(r['observed_at']),views=r['view_count'],observation_id=r['run_id']) for r in snapshots]
        evidence = CandidateEvidence(adapter_namespace=namespace,created_at=utc(created) if created else None,
            previous_metric=samples[1] if len(samples)>1 else None,current_metric=samples[0] if samples else None,
            metrics_permitted=metrics_permitted,ranking_permitted=ranking_permitted)
        result = rank_candidate(evidence,RankingConfig(),evaluated_at=utc(now))
        self.db.execute('INSERT INTO ranking_results VALUES(?,?,?,?,?,?,?,?,1)',
            (str(uuid4()),self.owner,candidate_id,result.version,stamp(now),result.score,result.coverage,json.dumps(asdict(result),default=str)))

    def refresh_due(self,account_id,now,limit=100):
        current=utc(now)
        # Eligibility precedes LIMIT; refreshed_at gives fair scheduling even when
        # policy forbids storing metric observations. Original acquisition is immutable.
        rows=self._all('SELECT i.provider_content_id FROM content_items i WHERE i.owner_id=? AND i.account_id=? '
            'AND i.expires_at>? AND i.created_at>? AND i.created_at<=? AND '
            'COALESCE(i.refreshed_at,(SELECT max(m.observed_at) FROM metric_snapshots m WHERE m.owner_id=i.owner_id AND m.content_id=i.id),i.acquired_at) '
            '<=CASE WHEN i.created_at>? THEN ? ELSE ? END ORDER BY COALESCE(i.refreshed_at,i.acquired_at),i.discovered_at,i.id LIMIT ?',
            (account_id,stamp(now),stamp(current-timedelta(hours=24)),stamp(now),stamp(current-timedelta(hours=2)),
             stamp(current-timedelta(minutes=15)),stamp(current-timedelta(hours=1)),limit))
        return [row['provider_content_id'] for row in rows]

    def apply_refresh(self,lease,items,now,*,metrics_permitted=False,ranking_permitted=False):
        with self.store.transaction():
            self._check_lease(lease,now)
            for raw in items:
                item=asdict(raw) if is_dataclass(raw) else dict(raw)
                row=self._one('SELECT * FROM content_items WHERE owner_id=? AND adapter_namespace=? AND provider_content_id=?',
                              (lease.namespace,item['provider_id']))
                if not row: continue
                if row['account_id']!=lease.account_id or str(item['account_id'])!=lease.provider_account_id:
                    raise ManagementError(422,'provider_account','Refreshed content belongs to another broadcaster.')
                if row['provenance'] != self.provenance:
                    raise ManagementError(409,'provenance_conflict','Fixture and provider content require separate databases.')
                created=stamp(item['created_at']) if item.get('created_at') else None
                self.db.execute('UPDATE content_items SET title=?,duration=?,vod_id=?,vod_offset=?,availability=?,created_at=COALESCE(?,created_at),refreshed_at=? WHERE owner_id=? AND id=?',
                    (item['title'],item.get('duration'),item.get('vod_id') or None,item.get('vod_offset'),'available',created,stamp(now),self.owner,row['id']))
                if metrics_permitted and item.get('view_count') is not None:
                    self.db.execute('INSERT INTO metric_snapshots VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner_id,content_id,run_id) DO NOTHING',
                        (str(uuid4()),self.owner,row['id'],lease.run_id,stamp(now),item['view_count'],'twitch-unextended-v1'))
                candidate=self._one('SELECT id FROM clip_candidates WHERE owner_id=? AND content_id=?',(row['id'],))
                persisted_created=self._one('SELECT created_at FROM content_items WHERE owner_id=? AND id=?',(row['id'],))['created_at']
                self._rank(candidate['id'],row['id'],persisted_created,now,metrics_permitted,ranking_permitted,lease.namespace)
            self.db.execute('UPDATE monitoring_runs SET request_count=request_count+1 WHERE owner_id=? AND id=?',(self.owner,lease.run_id))

    def release(self, lease, now, *, error=None, retry_at=None, permanent=False):
        with self.store.transaction():
            job = self._one('SELECT * FROM processing_jobs WHERE owner_id=? AND id=?',(lease.job_id,))
            if not job or job['fence'] != lease.fence or job['state'] != 'running':
                self.db.execute("UPDATE monitoring_runs SET outcome='cancelled',ended_at=?,error_code=?,coverage='partial' "
                    "WHERE owner_id=? AND id=? AND outcome='running'",(stamp(now),error or 'lease_superseded',self.owner,lease.run_id))
                return
            attempts = job['attempts'] + (1 if error and error != 'rate_limited' else 0)
            window = self.next_window(lease)
            failed = permanent or attempts >= 5
            state = 'failed' if failed else 'pending' if error or window else 'complete'
            gaps = self._one("SELECT count(*) AS n FROM discovery_windows WHERE owner_id=? AND job_id=? AND state='coverage_gap'",(lease.job_id,))['n']
            outcome = 'failed' if failed else 'partial' if error or window or gaps else 'empty' if self._one('SELECT item_count FROM monitoring_runs WHERE owner_id=? AND id=?',(lease.run_id,))['item_count']==0 else 'complete'
            self.db.execute('UPDATE processing_jobs SET state=?,attempts=?,retry_at=?,lease_owner=NULL,lease_until=NULL,error_code=?,completed_at=? WHERE owner_id=? AND id=?',
                (state,attempts,stamp(retry_at or now),error,stamp(now) if state in ('complete','failed') else None,self.owner,lease.job_id))
            self.db.execute('UPDATE monitoring_runs SET ended_at=?,outcome=?,error_code=?,coverage=? WHERE owner_id=? AND id=?',
                (stamp(now),outcome,error,'gap' if gaps else 'partial' if error or window else 'complete',self.owner,lease.run_id))
            if state == 'complete' and not gaps:
                end = self._one('SELECT max(ended_at) AS boundary FROM discovery_windows WHERE owner_id=? AND job_id=?',(lease.job_id,))['boundary']
                self.db.execute('UPDATE discovery_schedules SET last_success=?,last_error=NULL WHERE owner_id=? AND account_id=?',(end,self.owner,lease.account_id))
            elif error or gaps:
                self.db.execute('UPDATE discovery_schedules SET last_error=? WHERE owner_id=? AND account_id=?',(error or 'coverage_gap',self.owner,lease.account_id))
            if permanent and error=='forbidden':
                self.db.execute('UPDATE discovery_schedules SET blocked_code=? WHERE owner_id=? AND account_id=?',
                    (error,self.owner,lease.account_id))

    def candidates(self, *, limit=50,cursor=None,query='',source_id=None,creator_id=None,group_id=None,platform_id=None,discovery_date=None,min_score=None,
                   sort='newest',overnight=False,availability=None,min_duration=None,max_duration=None,namespace=None):
        if type(limit) is not int or not 1 <= limit <= 200 or len(query)>120:
            raise ManagementError(422,'pagination','Use a page size from 1 to 200 and a short query.')
        if sort not in ('newest','score','velocity') or availability not in (None,'','available','unknown','unavailable'):
            raise ManagementError(422,'filter','Unsupported candidate sort or availability.')
        for value in (min_score,min_duration,max_duration):
            if value is not None and (type(value) not in (int,float) or not math.isfinite(value) or value<0):
                raise ManagementError(422,'filter','Use finite nonnegative filter values.')
        if min_duration is not None and max_duration is not None and max_duration<min_duration:
            raise ManagementError(422,'filter','Maximum duration must be at least the minimum.')
        scope=digest({'owner':self.owner,'namespace':namespace,'query':query,'source':source_id,'creator':creator_id,'group':group_id,'platform':platform_id,'date':discovery_date,
                      'min_score':min_score,'sort':sort,'overnight':overnight,'availability':availability,'min_duration':min_duration,'max_duration':max_duration})
        where,params = ['i.owner_id=?'],[self.owner]
        if namespace is not None:
            where.append('i.adapter_namespace=?');params.append(namespace)
        if query:
            where.append("i.title LIKE ? ESCAPE '\\'"); params.append('%'+query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
        for field,value in [('source_id',source_id),('creator_id',creator_id),('group_id',group_id),('platform_id',platform_id)]:
            if value:
                relation = 'b.source_id=?' if field=='source_id' else 's.platform_id=?' if field=='platform_id' else \
                    f"EXISTS(SELECT 1 FROM source_{field.split('_')[0]}s x WHERE x.owner_id=b.owner_id AND x.source_id=b.source_id AND x.{field}=? AND x.valid_to IS NULL)"
                where.append('EXISTS(SELECT 1 FROM content_source_observations o JOIN source_bindings b ON b.owner_id=o.owner_id AND b.id=o.binding_id JOIN sources s ON s.owner_id=b.owner_id AND s.id=b.source_id WHERE o.owner_id=i.owner_id AND o.content_id=i.id AND '+relation+')')
                params.append(value)
        if discovery_date:
            where.append('i.discovery_date=?'); params.append(discovery_date)
        if min_score is not None:
            where.append('c.queue_score>=?');params.append(min_score)
        for clause,value in [('i.availability=?',availability),('i.duration>=?',min_duration),('i.duration<=?',max_duration)]:
            if value is not None and value!='':where.append(clause);params.append(value)
        if overnight:where.append("i.discovery_time>='000000' AND i.discovery_time<'070000'")
        velocity='c.queue_velocity'
        relations = ' FROM clip_candidates c JOIN content_items i ON i.id=c.content_id AND i.owner_id=c.owner_id'
        predicate = ' WHERE '+' AND '.join(where)
        # Transactional derived keys sort the queue; only the bounded response
        # page loads full versioned rank evidence in _candidate.
        total = self.db.execute('SELECT count(*)'+relations+predicate,params).fetchone()[0]
        # Measured SQLite plans otherwise select an unrelated owner index and
        # sort the entire cache. These fixed index names match the requested
        # order and let SQLite stop after the leading score/date group.
        if sort=='newest':
            selection = ' FROM content_items i INDEXED BY content_discovery CROSS JOIN clip_candidates c ON c.content_id=i.id AND c.owner_id=i.owner_id'
        else:
            queue_index='candidate_queue_score' if sort=='score' else 'candidate_queue_velocity'
            selection = f' FROM clip_candidates c INDEXED BY {queue_index} JOIN content_items i ON i.id=c.content_id AND i.owner_id=c.owner_id'
        base = selection+predicate
        sort_value='COALESCE(c.queue_score,-1)' if sort=='score' else f'COALESCE({velocity},-1)' if sort=='velocity' else None
        if cursor:
            try:
                after = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
                if after['scope']!=scope or not isinstance(after['key'],list):raise ValueError()
                key=after['key']
                if len(key)!=(3 if sort_value else 2) or not all(isinstance(v,str) and len(v)<100 for v in key[-2:]):raise ValueError()
                if sort_value and (type(key[0]) not in (int,float) or not math.isfinite(key[0])):raise ValueError()
            except (ValueError,TypeError,KeyError,UnicodeError):
                raise ManagementError(422,'cursor','Invalid queue cursor.') from None
            base+=' AND '+(f'({sort_value},i.discovered_at,c.id)<(?,?,?)' if sort_value else '(i.discovered_at,c.id)<(?,?)')
            params.extend(key)
        order=(sort_value+' DESC,' if sort_value else '')+'i.discovered_at DESC,c.id DESC'
        fields = 'c.queue_score AS ranking_score,'+velocity+' AS velocity_factor'
        rows = self.db.execute('SELECT c.*,i.*,'+fields+base+' ORDER BY '+order+' LIMIT ?',(*params,limit+1)).fetchall()
        items = [self._candidate(dict(r)) for r in rows[:limit]]
        next_cursor=None
        if len(rows)>limit:
            last=rows[limit-1]
            key=[last['discovered_at'],last['id']]
            if sort_value:key.insert(0,last['ranking_score' if sort=='score' else 'velocity_factor'] if last['ranking_score' if sort=='score' else 'velocity_factor'] is not None else -1)
            next_cursor=base64.urlsafe_b64encode(json.dumps({'scope':scope,'key':key}).encode()).decode()
        return {'items':items,'next_cursor':next_cursor,'total':total}

    def _candidate(self,row):
        # Duplicate SQL column names resolve candidate id first in sqlite3.Row.
        item = dict(row)
        item.pop('ranking_score',None)
        item.pop('velocity_factor',None)
        item.pop('queue_score',None)
        item.pop('queue_velocity',None)
        content_id = item['content_id']
        associations = self._all('SELECT DISTINCT b.source_id,s.label AS source_label,b.account_id,a.provider_account_id FROM content_source_observations o '
            'JOIN source_bindings b ON b.id=o.binding_id AND b.owner_id=o.owner_id JOIN sources s ON s.id=b.source_id AND s.owner_id=b.owner_id '
            'JOIN provider_accounts a ON a.id=b.account_id AND a.owner_id=b.owner_id WHERE o.owner_id=? AND o.content_id=?',(content_id,))
        ranking = self._one('SELECT * FROM ranking_results WHERE owner_id=? AND candidate_id=? ORDER BY evaluated_at DESC,rowid DESC LIMIT 1',(item['id'],))
        metric = self._one('SELECT view_count FROM metric_snapshots WHERE owner_id=? AND content_id=? ORDER BY observed_at DESC,rowid DESC LIMIT 1',(content_id,))
        item.update({'source_ids':[a['source_id'] for a in associations], 'source_labels':[a['source_label'] for a in associations],
            'source_observations':associations,'ranking':json.loads(ranking['explanation']) if ranking else None,
            'score':ranking['score'] if ranking else None,'coverage':ranking['coverage'] if ranking else 0,
            'view_count':metric['view_count'] if metric else None,'fixture':item['provenance']=='fixture',
            'states':{k:item[k] for k in ('discovery_state','acquisition_state','screening_state','review_state','render_state','publication_state','official_outcome')}})
        return item

    def candidate(self,candidate_id,*,namespace=None):
        row = self.db.execute('SELECT c.*,i.* FROM clip_candidates c JOIN content_items i ON i.owner_id=c.owner_id AND i.id=c.content_id WHERE c.owner_id=? AND c.id=?'+(' AND i.adapter_namespace=?' if namespace is not None else ''),(self.owner,candidate_id,*((namespace,) if namespace is not None else ()))).fetchone()
        if not row:
            raise ManagementError(404,'not_found','Candidate not found for this owner.')
        return self._candidate(dict(row))

    def runs(self,limit=50,*,namespace=None):
        if not 1 <= limit <= 200:
            raise ManagementError(422,'pagination','Use a page size from 1 to 200.')
        from .provider_scope import scope_sql
        scope,args=scope_sql('monitoring_runs',namespace)
        items=self._all('SELECT * FROM monitoring_runs WHERE owner_id=? AND ('+scope+') ORDER BY started_at DESC,id DESC LIMIT ?',(*args,limit))
        for item in items:item['fixture']=item['provenance']=='fixture'
        return {'items':items,
                'schedules':self._all('SELECT * FROM discovery_schedules WHERE owner_id=? AND ('+scope_sql('discovery_schedules',namespace)[0]+') ORDER BY next_due,account_id',args)}
