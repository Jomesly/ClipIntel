"""Bounded, synthetic Phase 4 synchronization measurements; no network or media.

Run with the existing project interpreter. Every content row is created by the
real SyncService. Evidence is retained under unique approved artifact paths.
Cold means a new database/application cache, never an evicted OS disk cache.
"""
import argparse
from contextlib import closing,contextmanager
from dataclasses import dataclass
from datetime import datetime,timedelta,timezone
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import sqlite3
import statistics
import subprocess
import sys
import time
from uuid import UUID,uuid4,uuid5

ROOT=Path(__file__).resolve().parents[2]
ARTIFACTS=ROOT/'.local'/'test-artifacts'
POOL_PREFIX='sync-capacity-'
TASK_CAP=128*1024*1024
NOW=datetime(2026,11,29,0,0,tzinfo=timezone.utc)
sys.path.insert(0,str(ROOT/'apps/local-worker'))
from clipintel.discovery.access import assert_read_allowed
from clipintel.discovery.models import stamp
from clipintel.discovery.service import DiscoveryRuntime
from clipintel.discovery.retention import GateDecision,RetentionPolicy
from clipintel.discovery.store import DiscoveryStore
from clipintel.discovery.youtube_models import YouTubeChannel
from clipintel.discovery.youtube_policy import YouTubeCachePolicy
from clipintel.discovery.youtube_store import YouTubeStore
from clipintel.management.service import ManagementService
from clipintel.management.store import open_store
from clipintel.synchronization.models import SyncPage,canonical
from clipintel.synchronization.service import SyncService
from clipintel.synchronization.runtime import SyncRuntime
from clipintel.synchronization.store import SyncStore


class CapacityStop(RuntimeError):pass


def artifact_path(path):
    path=Path(path).absolute()
    if any(part.is_symlink() or part.is_junction() for part in (path,*path.parents)):
        raise ValueError('Benchmark paths cannot use links or junctions')
    if not path.resolve().is_relative_to(ARTIFACTS.resolve()) or path==ARTIFACTS:
        raise ValueError('Benchmark must use a unique generated artifact directory')
    first=path.relative_to(ARTIFACTS).parts[0]
    if not first.startswith(POOL_PREFIX):raise ValueError('Benchmark path is outside its reserved artifact pool')
    return path


def create_directory(label='matrix'):
    directory=artifact_path(ARTIFACTS/(POOL_PREFIX+label+'-'+uuid4().hex))
    directory.mkdir(parents=True)
    return directory


def archive_closed_artifacts(directory):
    """Preserve evidence and use only the approved generated-test cleanup seam."""
    directory=artifact_path(directory)
    completed=subprocess.run(['powershell','-NoProfile','-File',str(ROOT/'tools/phase4/archive-capacity.ps1'),
        '-Directory',str(directory),'-LimitBytes',str(TASK_CAP)],cwd=ROOT,text=True,capture_output=True,timeout=120)
    if completed.returncode:raise CapacityStop('Capacity archive stopped; original evidence retained: '+completed.stderr[-1200:])
    return json.loads(completed.stdout)


def files(directory):
    result={}
    for path in directory.rglob('*'):
        if path.is_symlink() or path.is_junction():raise CapacityStop('Linked generated artifact refused')
        if path.is_file():result[path.relative_to(directory).as_posix()]=path.stat().st_size
    return result


class ArtifactBudget:
    """One 128 MiB pool includes unit evidence and all benchmark subprocesses."""
    def __init__(self,limit_bytes=TASK_CAP,active_directory=None):
        if type(limit_bytes) is not int or not 0<limit_bytes<=TASK_CAP:raise ValueError('Invalid artifact reservation')
        self.limit_bytes=limit_bytes;self.peak_bytes=0
        self.active_directory=artifact_path(active_directory) if active_directory is not None else None
        self.static_bytes=self._all_retained()-sum(files(self.active_directory).values()) if self.active_directory else None

    def _all_retained(self):
        total=0
        for directory in ARTIFACTS.glob(POOL_PREFIX+'*'):
            artifact_path(directory)
            total+=sum(files(directory).values())
        return total

    def retained(self):
        total=self.static_bytes+sum(files(self.active_directory).values()) if self.active_directory else self._all_retained()
        self.peak_bytes=max(self.peak_bytes,total)
        return total

    def ensure(self,additional=0):
        current=self.retained()
        # Reserve report/failure evidence and filesystem bookkeeping headroom.
        if current+additional+1024*1024>self.limit_bytes:
            raise CapacityStop('128 MiB task artifact reservation exhausted; nothing was deleted')
        return current

    def summary(self):
        current=self.retained()
        if self.active_directory and self._all_retained()!=current:raise CapacityStop('Static artifact pool changed during isolated measurement; evidence retained')
        return {'limit_bytes':self.limit_bytes,'retained_bytes':current,'observed_peak_bytes':self.peak_bytes,
            'static_pool_reconciled':True,'accounting':'static pool verified before/after isolated child; active directory measured per page' if self.active_directory else 'full pool scan',
            'measurement':'logical file bytes; directory/NTFS allocation is not measured','report_headroom_bytes':1024*1024}


@dataclass
class TransportProfile:
    rtt_seconds: float=0
    bits_per_second: float=10_000_000
    requests: int=0
    request_bytes: int=0
    response_bytes: int=0
    requested_sleep_seconds: float=0
    actual_sleep_seconds: float=0

    def __post_init__(self):
        if not math.isfinite(self.rtt_seconds) or self.rtt_seconds<0 or not math.isfinite(self.bits_per_second) or self.bits_per_second<=0:
            raise ValueError('Invalid simulated transport profile')

    def exchange(self,request,response):
        sent,received=len(canonical(request)),len(canonical(response))
        delay=self.rtt_seconds+(sent+received)*8/self.bits_per_second if self.rtt_seconds else 0
        self.requests+=1;self.request_bytes+=sent;self.response_bytes+=received;self.requested_sleep_seconds+=delay
        if delay:
            started=time.perf_counter();time.sleep(delay);self.actual_sleep_seconds+=time.perf_counter()-started
        return response

    def summary(self):return dict(self.__dict__)


class FixturePolicy:
    def authorize_metadata(self,event):return GateDecision(event.provenance=='fixture',())
    def preserve_local_state(self,content_id):return None
    def metrics_permitted(self,event):return event.namespace=='twitch'
    def ranking_permitted(self,event):return event.namespace=='twitch'


@contextmanager
def network_forbidden():
    original_connect,original_connection,original_dns=socket.socket.connect,socket.create_connection,socket.getaddrinfo
    calls={'attempts':0}
    def forbidden(*args,**kwargs):
        calls['attempts']+=1;raise RuntimeError('Network forbidden in synthetic synchronization benchmark')
    socket.socket.connect=forbidden;socket.create_connection=forbidden;socket.getaddrinfo=forbidden
    try:yield calls
    finally:socket.socket.connect=original_connect;socket.create_connection=original_connection;socket.getaddrinfo=original_dns


def memory():
    if os.name=='nt':
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_=[('cb',wintypes.DWORD),('faults',wintypes.DWORD),*[(name,ctypes.c_size_t) for name in
                ('peak_rss','rss','peak_paged','paged','peak_nonpaged','nonpaged','pagefile','peak_pagefile')]]
        value=Counters();value.cb=ctypes.sizeof(value)
        kernel=ctypes.WinDLL('kernel32',use_last_error=True);kernel.GetCurrentProcess.restype=wintypes.HANDLE
        psapi=ctypes.WinDLL('psapi',use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes=[wintypes.HANDLE,ctypes.POINTER(Counters),wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(),ctypes.byref(value),value.cb):raise ctypes.WinError()
        return {'rss_bytes':value.rss,'process_peak_rss_bytes':value.peak_rss}
    import resource
    peak=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {'rss_bytes':None,'process_peak_rss_bytes':peak*(1 if sys.platform=='darwin' else 1024)}


def io_counters():
    if os.name!='nt':return {'read_bytes':None,'write_bytes':None,'scope':'unavailable on this harness platform'}
    from ctypes import wintypes
    class Counters(ctypes.Structure):
        _fields_=[(key,ctypes.c_ulonglong) for key in ('read_ops','write_ops','other_ops','read_bytes','write_bytes','other_bytes')]
    value=Counters();kernel=ctypes.WinDLL('kernel32',use_last_error=True);kernel.GetCurrentProcess.restype=wintypes.HANDLE
    kernel.GetProcessIoCounters.argtypes=[wintypes.HANDLE,ctypes.POINTER(Counters)]
    if not kernel.GetProcessIoCounters(kernel.GetCurrentProcess(),ctypes.byref(value)):raise ctypes.WinError()
    return {'read_bytes':value.read_bytes,'write_bytes':value.write_bytes,'scope':'process logical I/O; OS cache is not bypassed'}


def core_hashes():
    paths=[ROOT/'apps/local-worker/clipintel'/name for name in
        ('synchronization/models.py','synchronization/service.py','synchronization/runtime.py','synchronization/capture.py',
         'discovery/store.py','discovery/youtube_store.py','discovery/access.py','management/store.py')]
    paths+=sorted((ROOT/'database/migrations/local').rglob('*.sql'))
    paths+=[Path(__file__).resolve(),ROOT/'tools/phase4/archive-capacity.ps1']
    return {path.relative_to(ROOT).as_posix():hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def create_sources(store,accounts):
    manager=ManagementService(store);discovery=DiscoveryStore(store,provenance='fixture')
    group=manager.create_group({'display_name':'SYNTHETIC synchronization group'})
    platforms={namespace:manager.create_platform({'display_name':'SYNTHETIC '+namespace,'adapter_key':namespace}) for namespace in ('twitch','youtube')}
    creators=[manager.create_creator({'display_name':f'SYNTHETIC creator {i}','group_ids':[group['id']]}) for i in range(math.ceil(accounts/6))]
    result=[]
    for index in range(accounts):
        namespace='twitch' if index%2==0 else 'youtube';creator=creators[index//6]
        source=manager.upsert_source({'platform_id':platforms[namespace]['id'],'label':f'SYNTHETIC source {index}',
            'url':f'https://www.twitch.tv/synthetic_sync_{index}' if namespace=='twitch' else f'https://www.youtube.com/channel/UCsynthetic{index}',
            'creator_ids':[] if index%7==0 else [creator['id']],'group_ids':[group['id']]})
        if namespace=='twitch':
            binding=discovery.bind_account(source['id'],{'namespace':namespace,'provider_id':str(700000+index),
                'login':f'synthetic_sync_{index}','display_name':f'SYNTHETIC channel {index}'},source['revision'],NOW,enabled=True)
        else:
            binding=YouTubeStore(discovery).bind_channel(source['id'],YouTubeChannel(f'UCsynthetic{index}',f'UUsynthetic{index}',
                f'SYNTHETIC channel {index}',None,NOW,'fixture'),source['revision'],NOW,enabled=True)
        result.append({'index':index,'account_id':binding['account_id'],'namespace':namespace,
            'scope_id':str(uuid5(UUID(binding['account_id']),'synthetic-sync-v1')),'source_id':source['id']})
    discovery.update_settings({'paused':False},discovery.settings()['revision'])
    for account in result:account['config_generation']=discovery.configuration_generation(account['account_id'])
    return result


def make_page(owner,account,accounts,event_count,after=0):
    upper=event_count//accounts+(1 if account['index']<event_count%accounts else 0)
    last=min(after+100,upper);events=[]
    for sequence in range(after+1,last+1):
        index=(sequence-1)*accounts+account['index'];ident=f'Fix{account["index"]:03d}{sequence:05d}'
        discovered=datetime(2026,11,28,15,59,59,tzinfo=timezone.utc)+timedelta(seconds=index%2)
        events.append({'id':str(uuid5(UUID(account['account_id']),f'event:{sequence}')),'owner_id':owner,
            'scope_id':account['scope_id'],'account_id':account['account_id'],'namespace':account['namespace'],
            'provider_content_id':ident,'config_generation':account['config_generation'],'authority_generation':0,
            'policy_generation':'synthetic-fixture-v1','sequence':sequence,'discovered_at':stamp(discovered),
            'observed_at':stamp(NOW),'expires_at':stamp(NOW+timedelta(hours=24)),'created_at':stamp(discovered-timedelta(minutes=2)),
            'provenance':'fixture','metadata':{'url':'https://clips.twitch.tv/'+ident if account['namespace']=='twitch' else 'https://www.youtube.com/watch?v='+ident,
                'title':f'SYNTHETIC synchronization item {index}','duration':30,'language':'en',
                'view_count':10+sequence if account['namespace']=='twitch' else None}})
    return SyncPage.model_validate({'schema_version':1,'owner_id':owner,'scope_id':account['scope_id'],'stream_epoch':'synthetic-epoch-v1',
        'after_cursor':after,'upper_watermark':upper,'next_cursor':last,'events':events})


def pages(owner,accounts,event_count):
    maximum=math.ceil(event_count/len(accounts))
    for after in range(0,maximum,100):
        for account in accounts:
            page=make_page(owner,account,len(accounts),event_count,after)
            if page.events:yield page


def identity_digest(connection):
    digest=hashlib.sha256()
    for row in connection.execute('SELECT i.id,i.provider_content_id,i.discovered_at,i.discovery_date,i.discovery_time,c.id FROM content_items i '
        'LEFT JOIN clip_candidates c ON c.owner_id=i.owner_id AND c.content_id=i.id ORDER BY i.id'):
        digest.update(canonical(list(row)))
    return digest.hexdigest()


def file_measurements(directory,path):
    values=files(directory)
    return {'main_bytes':values.get(path.name,0),'wal_bytes':values.get(path.name+'-wal',0),'shm_bytes':values.get(path.name+'-shm',0),
        'backup_bytes':sum(size for name,size in values.items() if name.startswith('migration-backups/')),
        'all_files_bytes':sum(values.values()),'files':values}


def merge_pass(store,accounts,event_count,profile,budget,directory,peak):
    service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True)
    counts={'inserted_events':0,'updated_events':0,'replayed_events':0,'pages':0};first=[]
    wall,cpu=time.perf_counter(),time.process_time()
    for page in pages(store.owner_id,accounts,event_count):
        budget.ensure(len(canonical(page))*12+256*1024)
        profile.exchange({'scope_id':page.scope_id,'after_cursor':page.after_cursor},page)
        result=service.apply_page(page)
        profile.exchange({'scope_id':page.scope_id,'cursor':page.next_cursor,'digest':hashlib.sha256(canonical(page)).hexdigest()},{'accepted':True})
        counts['inserted_events']+=result.inserted;counts['updated_events']+=result.updated;counts['replayed_events']+=result.replayed;counts['pages']+=1
        first.append(page.scope_id)
        budget.ensure();peak['disk_bytes']=max(peak['disk_bytes'],sum(files(directory).values()))
    return {**counts,'wall_seconds':time.perf_counter()-wall,'cpu_seconds':time.process_time()-cpu,'first_scope_order':first,'transport':profile.summary()}


class FixtureRemote:
    """In-memory RPC boundary; real byte delay, real runtime, no provider calls."""
    fixture=True

    def __init__(self,owner,accounts,event_count,profile,budget):
        self.owner,self.accounts,self.event_count,self.profile=owner,accounts,event_count,profile
        self.budget=budget
        self.scopes={item['scope_id']:item for item in accounts};self.epoch=0;self.staged={};self.calls=[];self.first_scopes=[]
        self.config_committed_before_read=True

    def rpc(self,name,request):
        self.calls.append(name)
        if name=='read_health':
            response={'server_time':stamp(NOW),'config_epoch':self.epoch,'scopes':[
                {'scope_id':item['scope_id'],'account_id':item['account_id'],'namespace':item['namespace'],'stream_epoch':'synthetic-epoch-v1',
                 'upper_watermark':self.event_count//len(self.accounts)+(item['index']<self.event_count%len(self.accounts))}
                for item in self.accounts]}
        elif name=='stage_config':
            key=request['snapshot_id'];self.staged.setdefault(key,{})[request['index']]=request
            next_index=next((index for index in range(request['total']) if index not in self.staged[key]),request['total'])
            response={'accepted':True,'next_index':next_index}
        elif name=='commit_config':
            chunks=self.staged[request['snapshot_id']]
            if len(chunks)!=chunks[0]['total']:raise AssertionError('Incomplete configuration published')
            self.epoch=chunks[0]['epoch'];response={'accepted':True,'epoch':self.epoch}
        elif name=='read_events':
            self.config_committed_before_read &= self.epoch>0
            self.first_scopes.append(request['scope_id'])
            response=make_page(self.owner,self.scopes[request['scope_id']],len(self.accounts),self.event_count,request['after_cursor']).model_dump(mode='json')
        elif name=='ack_events':response={'accepted':True,'cursor':request['cursor']}
        else:raise AssertionError('Unexpected fixture RPC: '+name)
        self.budget.ensure(len(canonical(response))*12+256*1024)
        return self.profile.exchange(request,response)


def runtime_pass(path,owner,accounts,event_count,profile,budget,directory,peak,continuation_seconds):
    """Measure actual startup/config/drain with the application's 1s continuation."""
    if not math.isfinite(continuation_seconds) or continuation_seconds<0:raise ValueError('Invalid continuation cadence')
    remote=FixtureRemote(owner,accounts,event_count,profile,budget)
    wall,cpu=time.perf_counter(),time.process_time();turns=0;waited=0
    discovery=DiscoveryRuntime({'data_dir':directory,'discovery_clock':lambda:NOW,
        'discovery_fixture_mode':True,'discovery_adapters':{'twitch':object(),'youtube':object()},
        'sync_fixture_mode':True,'sync_fixture_transport':remote},path,owner)
    runtime=SyncRuntime(discovery)
    try:
        complete=False
        while turns<max(20,len(accounts)*2) and time.perf_counter()-wall<300:
            budget.ensure(1024*1024);status=runtime.tick();turns+=1
            budget.ensure();peak['disk_bytes']=max(peak['disk_bytes'],sum(files(directory).values()))
            with discovery.store() as store:
                cursors=SyncStore(store.store)
                complete=all(cursors.cursor(item['scope_id'])==('synthetic-epoch-v1',event_count//len(accounts)+(item['index']<event_count%len(accounts))) for item in accounts)
                count=store.db.execute('SELECT count(*) FROM content_items').fetchone()[0]
            if complete and status['pending_ack']==0 and status['pending_config']==0:break
            if status['state'] not in ('partial','pending-config'):break
            # Same wait used by the background runtime continuation, included
            # in wall timing; never force past the runtime's scheduling gate.
            started=time.perf_counter();time.sleep(continuation_seconds);waited+=time.perf_counter()-started
        return {'wall_seconds':time.perf_counter()-wall,'cpu_seconds':time.process_time()-cpu,'turns':turns,
            'continuation_wait_seconds':waited,'continuation_seconds':continuation_seconds,'first_scope_order':remote.first_scopes,
            'inserted_events':count,'updated_events':0,'replayed_events':0,'pages':remote.calls.count('read_events'),
            'transport':profile.summary(),'config_committed_before_read':remote.config_committed_before_read,
            'all_scope_cursors_complete':complete,'pending_ack':status['pending_ack'],'pending_config':status['pending_config'],
            'state':status['state'],'rpc_counts':{name:remote.calls.count(name) for name in sorted(set(remote.calls))}}
    finally:runtime.close();discovery.close()


def sample_query(action,repetitions):
    started=time.perf_counter();action();cold=time.perf_counter()-started
    timings=[]
    for _ in range(repetitions):
        started=time.perf_counter();action();timings.append(time.perf_counter()-started)
    return {'first_after_replay_seconds':cold,'samples':repetitions,'p50_seconds':statistics.median(timings),
        'p95_seconds':sorted(timings)[max(0,math.ceil(repetitions*.95)-1)],'max_seconds':max(timings)}


def measure_workload(directory,accounts,event_count,query_samples=20,budget=None,profile=None,runtime=False,continuation_seconds=1):
    directory=artifact_path(directory)
    if type(accounts) is not int or type(event_count) is not int or accounts<1 or event_count<accounts or query_samples<1:raise ValueError('Invalid synthetic workload')
    budget=budget or ArtifactBudget(active_directory=directory);budget.ensure(2*1024*1024+event_count*4500)
    directory.mkdir(parents=True,exist_ok=True);path=directory/'synthetic.sqlite3';owner=str(uuid4())
    if path.exists():raise ValueError('Benchmark cannot reuse an existing database')
    hashes=core_hashes();io_start=io_counters();wall,cpu=time.perf_counter(),time.process_time();peak={'disk_bytes':0}
    store=None
    with network_forbidden() as network:
        try:
            store=open_store(path,owner)
            # SQLite-level resource fence supplements checks before each page.
            available=budget.limit_bytes-budget.retained()-1024*1024
            # Reserve one full logical backup plus the bounded WAL/headroom.
            # Closed artifacts are verified/archived between matrix cases.
            max_pages=max(128,(available-8*1024*1024)//(2*4096));store.conn.execute(f'PRAGMA max_page_count={max_pages}')
            configured_at,configured_cpu=time.perf_counter(),time.process_time();sources=create_sources(store,accounts)
            configuration={'wall_seconds':time.perf_counter()-configured_at,'cpu_seconds':time.process_time()-configured_cpu}
            if runtime:
                store.close();store=None
                cold=runtime_pass(path,owner,sources,event_count,profile or TransportProfile(),budget,directory,peak,continuation_seconds)
                store=open_store(path,owner)
            else:cold=merge_pass(store,sources,event_count,profile or TransportProfile(),budget,directory,peak)
            before=identity_digest(store.conn);before_counts=store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]
            before_close=file_measurements(directory,path);store.close();store=None
            reopen_wall=time.perf_counter();store=open_store(path,owner)
            restart={'wall_seconds':time.perf_counter()-reopen_wall,'identities_preserved':identity_digest(store.conn)==before,
                'content_count_preserved':store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]==before_counts}
            replay=merge_pass(store,sources,event_count,TransportProfile(),budget,directory,peak)
            discovery=DiscoveryStore(store,provenance='fixture');youtube=YouTubeStore(discovery)
            def candidates(sort='newest'):
                assert_read_allowed(discovery,RetentionPolicy(),NOW,namespace='twitch');return discovery.candidates(limit=50,sort=sort,namespace='twitch')
            def videos():
                assert_read_allowed(discovery,YouTubeCachePolicy(),NOW,namespace='youtube');return youtube.videos(limit=50)
            queries={name:sample_query(action,query_samples) for name,action in
                [('candidates_newest',candidates),('candidates_score',lambda:candidates('score')),('youtube_videos',videos),('sync_status',lambda:SyncStore(store).status())]}
            counts={name:store.conn.execute('SELECT count(*) FROM '+table).fetchone()[0] for name,table in
                [('contents','content_items'),('aliases','sync_aliases'),('candidates','clip_candidates'),('metrics','metric_snapshots'),('rankings','ranking_results'),('receipts','sync_inbox')]}
            dates=dict(store.conn.execute('SELECT discovery_date,count(*) FROM content_items GROUP BY discovery_date'))
            per_account={row[0]:row[1] for row in store.conn.execute('SELECT account_id,count(*) FROM content_items GROUP BY account_id')}
            expected={account['account_id']:event_count//accounts+(account['index']<event_count%accounts) for account in sources}
            fairness={'served_accounts':len(per_account),'expected_accounts':accounts,'first_round_distinct':len(set(cold['first_scope_order'][:accounts])),
                'minimum_events_per_account':min(per_account.values()),'maximum_events_per_account':max(per_account.values()),'pass':per_account==expected and len(set(cold['first_scope_order'][:accounts]))==accounts}
            budget.ensure(store.conn.execute('PRAGMA page_count').fetchone()[0]*4096+65536)
            backup_dir=directory/'migration-backups';backup_dir.mkdir();backup_path=backup_dir/'synthetic-backup.sqlite3';store.backup(backup_path)
            with closing(sqlite3.connect(backup_path.absolute().as_uri()+'?mode=ro&immutable=1',uri=True)) as backup:
                backup_result={'identities_preserved':identity_digest(backup)==before,'integrity':backup.execute('PRAGMA integrity_check').fetchone()[0],
                    'foreign_key_errors':len(backup.execute('PRAGMA foreign_key_check').fetchall())}
            integrity=store.conn.execute('PRAGMA integrity_check').fetchone()[0];fk=len(store.conn.execute('PRAGMA foreign_key_check').fetchall())
            disk=file_measurements(directory,path);peak['disk_bytes']=max(peak['disk_bytes'],disk['all_files_bytes']);budget.ensure()
            unchanged=core_hashes()==hashes
            result={'fixture':True,'provider_requests':network['attempts'],'accounts':accounts,'events':event_count,'configuration':configuration,
                'runtime_cold' if runtime else 'zero_latency_cold':cold,'restart':restart,'replay':replay,'counts':counts,'dates':dates,'fairness':fairness,
                'queries':queries,'query_p95_under_2_seconds':all(item['p95_seconds']<2 for item in queries.values()),
                'backup':backup_result,'integrity':integrity,'foreign_key_errors':fk,'disk':disk,'disk_before_restart':before_close,
                'peak_observed_workload_disk_bytes':peak['disk_bytes'],'resources':memory(),'source_hashes':hashes,'source_unchanged':unchanged,
                'measurement_scope':'fresh application/SQLite cache and warm replay; OS filesystem cache not evicted; fixed labeled provider clock',
                'logical_db_bytes':store.conn.execute('PRAGMA page_count').fetchone()[0]*store.conn.execute('PRAGMA page_size').fetchone()[0]}
            store.close();store=None
            result['disk_after_close']=file_measurements(directory,path);result['artifact_budget']=budget.summary()
            io_end=io_counters();result['process_io']={**io_end,'read_bytes_delta':None if io_start['read_bytes'] is None else io_end['read_bytes']-io_start['read_bytes'],
                'write_bytes_delta':None if io_start['write_bytes'] is None else io_end['write_bytes']-io_start['write_bytes']}
            result['total_wall_seconds']=time.perf_counter()-wall;result['total_cpu_seconds']=time.process_time()-cpu
            expected_dates={'2026-11-28':math.ceil(event_count/2),'2026-11-29':event_count//2}
            result['manila_dates_correct']=dates==expected_dates
            result['pass']=counts['contents']==event_count and counts['aliases']==event_count and cold['inserted_events']==event_count and replay['replayed_events']==event_count and replay['inserted_events']==0 and fairness['pass'] and restart['identities_preserved'] and restart['content_count_preserved'] and backup_result['identities_preserved'] and backup_result['integrity']=='ok' and backup_result['foreign_key_errors']==0 and integrity=='ok' and fk==0 and result['manila_dates_correct'] and result['query_p95_under_2_seconds'] and unchanged
            if runtime:result['pass'] &= cold['all_scope_cursors_complete'] and cold['config_committed_before_read'] and cold['pending_ack']==0 and cold['pending_config']==0 and cold['state']=='fixture'
            return result
        finally:
            if store is not None:store.close()


def write_report(directory,value):
    directory=artifact_path(directory);ArtifactBudget().ensure(131072)
    raw=json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False)+'\n'
    path=directory/'report.json';path.write_text(raw,encoding='utf-8');return path


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workload',nargs=2,type=int,metavar=('ACCOUNTS','EVENTS'))
    parser.add_argument('--destination',type=Path)
    parser.add_argument('--simulated',action='store_true')
    args=parser.parse_args()
    if args.workload:
        if args.destination is None:parser.error('--workload requires a unique --destination')
        profile=TransportProfile(.1,10_000_000) if args.simulated else TransportProfile()
        try:
            result=measure_workload(args.destination,*args.workload,profile=profile,runtime=args.simulated)
            if args.simulated:
                result['startup_1000_under_60_seconds']=result['runtime_cold']['wall_seconds']<=60
                result['pass'] &= result['startup_1000_under_60_seconds']
            output=write_report(args.destination,result)
            print(json.dumps({'report':str(output),'pass':result['pass'],'accounts':args.workload[0],'events':args.workload[1]}),flush=True)
            return 0 if result['pass'] else 1
        except Exception as error:
            write_report(args.destination,{'fixture':True,'pass':False,'status':'STOPPED','error_class':type(error).__name__,'reason':str(error)})
            raise
    directory=create_directory('matrix');report={'fixture':True,'provider_requests':0,'python':sys.version,'started_at':stamp(datetime.now(timezone.utc)),
        'task_artifact_limit_bytes':TASK_CAP,'workloads':[],'simulated_transport':[],
        'prior_attempt_reports':[str(path/'report.json') for path in ARTIFACTS.glob(POOL_PREFIX+'matrix-*') if path!=directory and (path/'report.json').exists()],
        'observed_pool_peak_bytes':ArtifactBudget().retained(),
        'exclusions':['real Internet/provider/cloud/Workers CPU and database RLS','OS cache eviction','physical media','per-index allocation without dbstat','unrelated host process profiling','archive compression CPU/RSS outside measured workload process']}
    for accounts,event_count,simulated in [(a,n,False) for a in (20,100) for n in (1000,10000)]+[(a,1000,True) for a in (20,100)]:
        target=directory/(f'{accounts}-accounts-{event_count}-events'+('-simulated' if simulated else '-local'));target.mkdir()
        command=[sys.executable,'-B',str(Path(__file__).resolve()),'--workload',str(accounts),str(event_count),'--destination',str(target)]
        if simulated:command.append('--simulated')
        completed=subprocess.run(command,cwd=ROOT,text=True,capture_output=True,timeout=900)
        if completed.stdout:print(completed.stdout.strip(),flush=True)
        result=json.loads((target/'report.json').read_text(encoding='utf-8'))
        report['simulated_transport' if simulated else 'workloads'].append(result)
        result['retained_archive']=archive_closed_artifacts(target)
        report['observed_pool_peak_bytes']=max(report['observed_pool_peak_bytes'],result.get('artifact_budget',{}).get('observed_peak_bytes',0),result['retained_archive']['observed_archive_peak_bytes'])
        report['artifact_budget']=ArtifactBudget().summary();write_report(directory,report)
        if completed.returncode or not result.get('pass'):
            if completed.stderr:print(completed.stderr[-6000:],file=sys.stderr,flush=True)
            print('Stopped; retained evidence: '+str(directory/'report.json'),flush=True);return 1
    report['pass']=True;report['completed_at']=stamp(datetime.now(timezone.utc));write_report(directory,report)
    print('Report: '+str(directory/'report.json'),flush=True);return 0


if __name__=='__main__':raise SystemExit(main())
