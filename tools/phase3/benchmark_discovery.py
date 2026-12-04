"""Explicitly synthetic, network-free Phase 3 SQLite capacity measurements.

Run with the installed project interpreter. All databases stay under a new
`.local/test-artifacts` directory. No user data, ports or resources are opened.
Each workload uses a fresh Python process so its peak RAM has a clear scope.
"""
import argparse
import ctypes
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / '.local' / 'test-artifacts'
sys.path.insert(0, str(ROOT / 'apps/local-worker'))
sys.path.insert(0, str(ROOT / 'tools/phase2'))
from benchmark_discovery import memory, measure
from clipintel.discovery.access import assert_read_allowed
from clipintel.discovery.manual import ManualDiscoveryService
from clipintel.discovery.models import stamp
from clipintel.discovery.store import DiscoveryStore
from clipintel.discovery.youtube_models import YouTubeChannel
from clipintel.discovery.youtube_policy import YouTubeCachePolicy
from clipintel.discovery.youtube_store import YouTubeStore
from clipintel.integrations.youtube_quota import YouTubeQuota
from clipintel.management.errors import ManagementError
from clipintel.management.service import ManagementService
from clipintel.management.store import open_store


def artifact_path(path):
    path = Path(path).absolute()
    if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
        raise RuntimeError('Benchmark paths cannot use links or junctions')
    if not path.resolve().is_relative_to(ARTIFACTS.resolve()):
        raise RuntimeError('Benchmark path must stay inside the generated artifact root')
    return path


def files(directory):
    return {str(path.relative_to(directory)): path.stat().st_size
            for path in directory.rglob('*') if path.is_file()}


def page_bytes(connection, names):
    try:
        expanded = set(names)
        expanded.update(row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name IN ("+
            ','.join('?' for _ in names)+')', names))
        return connection.execute('SELECT COALESCE(sum(pgsize),0) FROM dbstat WHERE name IN (' +
            ','.join('?' for _ in expanded) + ')', tuple(expanded)).fetchone()[0]
    except sqlite3.OperationalError:
        return None


def no_network(*args, **kwargs):
    raise RuntimeError('Network access is forbidden in the synthetic capacity benchmark')


def core_hashes():
    names = ('discovery/access.py', 'discovery/store.py', 'discovery/youtube_store.py', 'discovery/manual.py')
    paths = [ROOT/'apps/local-worker/clipintel'/name for name in names]
    paths += sorted((ROOT/'database/migrations/local').glob('*.sql'))
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def available_ram():
    class Status(ctypes.Structure):
        _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong),
            *[(name, ctypes.c_ulonglong) for name in ('total_physical', 'available_physical',
              'total_pagefile', 'available_pagefile', 'total_virtual', 'available_virtual', 'available_extended_virtual')]]
    status = Status()
    status.length = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise ctypes.WinError()
    return status.available_physical


def create_sources(db, channels, now):
    discovery = DiscoveryStore(db, provenance='fixture')
    manager = ManagementService(db)
    youtube = YouTubeStore(discovery)
    platform = manager.create_platform({'display_name': 'SYNTHETIC Phase3 capacity', 'adapter_key': 'youtube'})
    bindings = []
    for index in range(channels):
        creator = manager.create_creator({'display_name': f'SYNTHETIC capacity creator {index}'})
        source = manager.upsert_source({'platform_id': platform['id'], 'label': f'SYNTHETIC channel {index}',
            'url': f'https://www.youtube.com/channel/UCsynthetic{index}', 'creator_ids': [creator['id']]})
        channel = YouTubeChannel(f'UCsynthetic{index}', f'UUsynthetic{index}', 'SYNTHETIC capacity',
                                  f'@synthetic{index}', now, 'fixture')
        binding = youtube.bind_channel(source['id'], channel, source['revision'], now, enabled=True)
        job_id, run_id = str(uuid4()), str(uuid4())
        with db.transaction():
            db.conn.execute('INSERT INTO processing_jobs(id,owner_id,account_id,kind,idempotency_key,state,retry_at,'
                'created_at,completed_at,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (job_id, db.owner_id, binding['account_id'], 'synthetic-capacity-seed', job_id, 'complete',
                 stamp(now), stamp(now), stamp(now), stamp(now), stamp(now+timedelta(days=30))))
            db.conn.execute('INSERT INTO monitoring_runs(id,owner_id,account_id,job_id,started_at,ended_at,outcome,'
                'provenance,observed_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (run_id, db.owner_id, binding['account_id'], job_id, stamp(now), stamp(now), 'synthetic-capacity-seed',
                 'fixture', stamp(now), stamp(now+timedelta(days=30))))
        bindings.append({**binding, 'source_id': source['id'], 'creator_id': creator['id'], 'run_id': run_id,
                         'playlist_id': channel.uploads_playlist_id})
    discovery.update_settings({'paused': False}, 1)
    return discovery, youtube, platform['id'], bindings


def seed(db, platform, bindings, count, now):
    owner = db.owner_id
    acquired, expiry = stamp(now), stamp(now+timedelta(days=30))
    manila = ZoneInfo('Asia/Manila')
    # Explicit bulk seed isolates read/queue costs from API and per-link form
    # validation. Unlike production intake, seeding may exceed the storage cap.
    with db.transaction():
        for offset in range(0, count, 1000):
            content, details, observations, links, segments, creators, operations = [], [], [], [], [], [], []
            for index in range(offset, min(offset+1000, count)):
                binding = bindings[index % len(bindings)]
                content_id, link_id, segment_id = str(uuid4()), str(uuid4()), str(uuid4())
                first = now-timedelta(seconds=index % 86400)
                local = first.astimezone(manila)
                first_stamp, date, clock = stamp(first), local.strftime('%Y-%m-%d'), local.strftime('%H%M%S')
                video_id = f'SyntheticUpload{index}'
                content.append((content_id, owner, binding['account_id'], 'youtube', video_id,
                    'https://www.youtube.com/watch?v='+video_id, f'SYNTHETIC upload {index}', first_stamp,
                    first_stamp, date, clock, 75., 'available', acquired, expiry, 'fixture'))
                details.append((owner, content_id, binding['account_id'], f'PlaylistItem{index}', binding['playlist_id'],
                    first_stamp, 'none', None, None, 'public', 'processed', acquired, expiry, 'fixture'))
                observations.append((owner, content_id, binding['id'], acquired, binding['run_id']))
                url = f'https://example.com/synthetic-capacity-video/{index}'
                title, notes = f'SYNTHETIC manual selection {index}', 'Synthetic benchmark user-authored input; no footage or rights claim.'
                links.append((link_id, owner, platform, binding['source_id'], url, url, title, notes,
                    first_stamp, date, clock, 'normal', 'fixture'))
                segments.append((segment_id, owner, link_id, 1000, 31000, 'human-selected', 'fixture', acquired))
                creators.append((owner, link_id, binding['creator_id']))
                # Production saves complete idempotent output snapshots. Keep a
                # representative duplicate payload rather than understating it.
                snapshot = {'id': link_id, 'url': url, 'canonical_identity': url, 'platform_id': platform,
                    'source_id': binding['source_id'], 'title': title, 'notes': notes, 'priority': 'normal',
                    'creator_ids': [binding['creator_id']], 'group_ids': [], 'origin': 'fixture', 'fixture': True,
                    'acquisition_status': 'UNKNOWN', 'usage_status': 'UNKNOWN', 'revision': 1,
                    'discovered_at': first_stamp, 'discovery_date': date, 'discovery_time': clock,
                    'selection_state': 'bounded', 'segments': [{'id': segment_id, 'link_id': link_id,
                        'start_ms': 1000, 'end_ms': 31000, 'selection_method': 'human-selected', 'origin': 'fixture',
                        'created_at': acquired, 'revision': 1, 'selection_state': 'bounded'}]}
                operations.append((owner, 'synthetic-operation-'+str(index), '0'*64, link_id, segment_id,
                                   json.dumps(snapshot, separators=(',', ':')), acquired))
            db.conn.executemany('INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,'
                'created_at,discovered_at,discovery_date,discovery_time,duration,availability,acquired_at,expires_at,provenance) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', content)
            db.conn.executemany('INSERT INTO youtube_video_details(owner_id,content_id,account_id,playlist_item_id,playlist_id,'
                'playlist_added_at,reported_live_state,actual_start,actual_end,privacy_status,upload_status,observed_at,expires_at,provenance) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', details)
            db.conn.executemany('INSERT INTO content_source_observations(owner_id,content_id,binding_id,observed_at,run_id) VALUES(?,?,?,?,?)', observations)
            db.conn.executemany('INSERT INTO manual_links(id,owner_id,platform_id,source_id,url,canonical_identity,title,notes,'
                'discovered_at,discovery_date,discovery_time,priority,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', links)
            db.conn.executemany('INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,created_at) VALUES(?,?,?,?,?,?,?,?)', segments)
            db.conn.executemany('INSERT INTO manual_link_creators(owner_id,link_id,creator_id) VALUES(?,?,?)', creators)
            db.conn.executemany('INSERT INTO manual_operations(owner_id,idempotency_key,payload_digest,link_id,segment_id,result_json,created_at) VALUES(?,?,?,?,?,?,?)', operations)


def fairness(youtube, channels, now):
    started = time.perf_counter()
    served, budget_pauses = [], 0
    for index in range(channels):
        lease = youtube.claim_uploads_due(now, 'synthetic-capacity-worker')
        if lease is None:
            break
        served.append(lease.account_id)
        try:
            youtube.commit_upload_page(lease, {'items': (), 'next_page_token': None}, (), now, 'fixture-generation')
        except ManagementError as error:
            if error.code != 'storage_reserve':
                raise
            budget_pauses += 1
            # Measure queue selection independently of an expected cap pause.
            # Fixture-only bookkeeping completes an empty scan; no product
            # intake bypass or successful collection is inferred from it.
            youtube.db.execute("UPDATE youtube_upload_scans SET state='complete',coverage='full-accessible-collection' "
                'WHERE owner_id=? AND job_id=?', (youtube.owner, lease.job_id))
        youtube.finish_scan(lease, now, outcome='complete', coverage='full-accessible-collection', requests=0)
    return {'served_distinct': len(set(served)), 'expected': channels, 'pass': len(set(served)) == channels,
            'wall_seconds': time.perf_counter()-started, 'intake_budget_pauses': budget_pauses,
            'scope': 'head lease selection fairness; empty fixture commits where budget permits; seed-only completion for expected cap pauses;zero network'}


def startup(path, owner):
    path = artifact_path(path)
    started, cpu = time.perf_counter(), time.process_time()
    db = open_store(path, owner)
    discovery = DiscoveryStore(db, provenance='fixture')
    counts = (YouTubeStore(discovery).videos(limit=1)['total'], ManualDiscoveryService(discovery).list(limit=1)['total'])
    db.close()
    return {'open_and_first_read_seconds': time.perf_counter()-started, 'cpu_seconds': time.process_time()-cpu,
            'counts': counts, **memory(), 'scope': 'fresh Python process; OS filesystem cache was not evicted'}


def profile_guard(directory):
    """Time the actual guard's bounded SQL, separately for current and backup."""
    from clipintel.discovery.access import _scoped_connection
    directory = artifact_path(directory)
    result = {'fixture': True, 'provider_requests': 0, 'samples': 3,
              'scope': 'one excluded warmup;three actual scoped-guard SQL traces per closed/checkpointed file', 'files': {}}
    class Rows:
        def __init__(self, rows): self.rows = rows
        def __iter__(self): return iter(self.rows)
        def fetchone(self): return self.rows[0] if self.rows else None
    class Timed:
        def __init__(self, connection): self.connection,self.trace = connection,[]
        def execute(self, sql, params=()):
            started = time.perf_counter()
            rows = self.connection.execute(sql, params).fetchall()
            self.trace.append({'sql': sql, 'seconds': time.perf_counter()-started})
            return Rows(rows)
    for label, path in [('current', directory/'synthetic.sqlite3'),
                        ('backup', directory/'migration-backups/synthetic-current.sqlite3')]:
        artifact_path(path)
        if any(path.with_name(path.name+suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
            raise RuntimeError('Profile only after the isolated workload has closed/checkpointed')
        with sqlite3.connect(path.absolute().as_uri()+'?mode=ro&immutable=1', uri=True) as connection:
            owner = connection.execute('SELECT id FROM users').fetchone()[0]
            now = datetime.now(timezone.utc)
            _scoped_connection(connection, owner, YouTubeCachePolicy(), now, 'youtube')
            traces = []
            for _ in range(3):
                timed = Timed(connection)
                _scoped_connection(timed, owner, YouTubeCachePolicy(), now, 'youtube')
                traces.append(timed.trace)
            sqls = {}
            for trace in traces:
                for row in trace:
                    sqls.setdefault(row['sql'], []).append(row['seconds'])
            result['files'][label] = {'path': str(path.relative_to(ROOT)), 'bytes': path.stat().st_size,
                'median_guard_seconds': statistics.median(sum(row['seconds'] for row in trace) for trace in traces),
                'queries': sorted([{'sql': sql, 'samples': len(values),
                    'median_seconds': statistics.median(values), 'max_seconds': max(values)}
                    for sql, values in sqls.items()], key=lambda row: row['median_seconds'], reverse=True)}
    (directory/'guard-profile.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
    return result


def workload(directory, channels, count):
    directory = artifact_path(directory)
    if shutil.disk_usage(directory).free < 2_000_000_000:
        raise RuntimeError('At least 2 GB disk headroom is required before a capacity workload')
    socket.create_connection = no_network
    socket.getaddrinfo = no_network
    now, owner = datetime.now(timezone.utc), str(uuid4())
    baseline_hashes = core_hashes()
    baseline_available = available_ram()
    baseline = memory()
    started, cpu = time.perf_counter(), time.process_time()
    path = directory/'synthetic.sqlite3'
    db = open_store(path, owner)
    discovery, youtube, platform, bindings = create_sources(db, channels, now)
    # These are fixture quota-accounting transitions, never provider requests.
    quota = YouTubeQuota(discovery, 'synthetic-capacity-project', clock=lambda: now)
    for _ in range(channels):
        reservation = quota.reserve('videos', now)
        quota.record_attempt(reservation)
        quota.finish(reservation, 'success')
    seed(db, platform, bindings, count, now)
    result = {'channels': channels, 'uploads': count, 'manual_links': count, 'fixture': True,
        'provider_requests': 0, 'population_wall_seconds': time.perf_counter()-started,
        'population_cpu_seconds': time.process_time()-cpu, 'baseline_memory': baseline,
        'benchmarked_core_sha256': baseline_hashes,
        'system_available_ram_before_bytes': baseline_available}
    result['scheduler'] = fairness(youtube, channels, now)
    # Record a complete current backup so guarded reads include both in-use and
    # retained identifying copies, matching the product lifecycle boundary.
    backup_dir = directory/'migration-backups'
    backup_dir.mkdir(exist_ok=True)
    backup = backup_dir/'synthetic-current.sqlite3'
    started = time.perf_counter()
    db.backup(backup)
    result['backup_wall_seconds'] = time.perf_counter()-started
    manual = ManualDiscoveryService(discovery)
    policy = YouTubeCachePolicy()
    def guarded_video(**kwargs):
        assert_read_allowed(discovery, policy, now, namespace='youtube')
        return youtube.videos(limit=50, now=now, **kwargs)
    first_video, first_manual = guarded_video(), manual.list(limit=50)
    assert first_video['total'] == count and first_manual['total'] == count
    cases = {'youtube_first': lambda: guarded_video(),
        'youtube_next': lambda: guarded_video(cursor=first_video['next_cursor']),
        'youtube_source': lambda: guarded_video(source_id=bindings[0]['source_id']),
        'youtube_creator': lambda: guarded_video(creator_id=bindings[0]['creator_id']),
        'manual_first': lambda: manual.list(limit=50),
        'manual_next': lambda: manual.list(limit=50, cursor=first_manual['next_cursor']),
        'manual_source': lambda: manual.list(limit=50, source_id=bindings[0]['source_id']),
        'manual_creator': lambda: manual.list(limit=50, creator_id=bindings[0]['creator_id'])}
    started, cpu = time.perf_counter(), time.process_time()
    result['scoped_read_guard'] = measure(lambda: assert_read_allowed(discovery, policy, now, namespace='youtube'))
    result['queries'] = {}
    for label, query in cases.items():
        result['queries'][label] = measure(query)
        if count == 100_000:
            print(json.dumps({'progress': label, 'channels': channels, 'items': count,
                'p95_seconds': result['queries'][label]['p95_seconds']}), flush=True)
    result['query_wall_seconds'] = time.perf_counter()-started
    result['query_cpu_seconds'] = time.process_time()-cpu
    result['logical_processors'] = os.cpu_count()
    result['population_cpu_percent_of_one_core'] = 100*result['population_cpu_seconds']/result['population_wall_seconds']
    result['query_cpu_percent_of_one_core'] = 100*result['query_cpu_seconds']/result['query_wall_seconds']
    result['cached_p95_under_2_seconds'] = all(row['p95_seconds'] < 2. for row in result['queries'].values())
    result['default_metadata_budget_bytes'] = discovery.settings()['metadata_budget_bytes']
    assert result['default_metadata_budget_bytes'] == 500_000_000
    result['disk_bytes_before_close'] = files(directory)
    result['total_disk_bytes_before_close'] = sum(result['disk_bytes_before_close'].values())
    result['allocated_pages_bytes'] = {
        'provider_quota_reservations_and_days': page_bytes(db.conn, ('provider_quota_reservations', 'provider_quota_days', 'provider_quota_reservation_day')),
        'youtube_items_and_details': page_bytes(db.conn, ('content_items', 'youtube_video_details')),
        'manual_links_selections_operations': page_bytes(db.conn, ('manual_links', 'manual_segments', 'manual_operations')),
        'read_guard_indexes': page_bytes(db.conn, ('content_cache_observed', 'content_cache_acquired',
            'content_cache_invalid_observed', 'content_cache_invalid_acquired', 'content_provider_provenance',
            'observation_cache_observed', 'observation_cache_invalid', 'youtube_details_observed', 'youtube_details_invalid'))}
    result['allocated_pages_status'] = ('AVAILABLE' if all(value is not None
        for value in result['allocated_pages_bytes'].values()) else
        'UNAVAILABLE: installed SQLite lacks dbstat; whole-file byte measurements remain exact')
    try:
        result['capacity'] = {'status': 'PASS', **discovery.capacity()}
    except ManagementError as error:
        if error.code != 'storage_reserve':
            raise
        before = db.conn.execute('SELECT count(*) FROM provider_quota_reservations').fetchone()[0]
        try:
            quota.reserve('videos', now)
        except ManagementError as quota_error:
            assert quota_error.code == 'storage_reserve'
        else:
            raise AssertionError('Quota intake did not stop at the metadata budget')
        assert before == db.conn.execute('SELECT count(*) FROM provider_quota_reservations').fetchone()[0]
        result['capacity'] = {'status': 'PAUSED_AT_DEFAULT_BUDGET', 'error_code': error.code,
                              'new_quota_reservation_blocked': True, 'rows_deleted': 0}
    result['integrity'] = db.conn.execute('PRAGMA integrity_check').fetchone()[0]
    result['foreign_key_errors'] = len(db.conn.execute('PRAGMA foreign_key_check').fetchall())
    result.update(memory())
    result['system_available_ram_after_reads_bytes'] = available_ram()
    db.close()
    result['disk_bytes_after_close'] = files(directory)
    result['total_disk_bytes_after_close'] = sum(result['disk_bytes_after_close'].values())
    result['database_bytes_per_upload_plus_manual_link'] = path.stat().st_size/count
    started = time.perf_counter()
    child = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--startup', str(path), '--owner', owner],
                           check=True, capture_output=True, text=True, timeout=60)
    result['startup'] = json.loads(child.stdout)
    result['startup']['process_launch_to_exit_seconds'] = time.perf_counter()-started
    assert result['startup']['counts'] == [count, count]
    result['core_unchanged_during_workload'] = core_hashes() == baseline_hashes
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workload', type=Path)
    parser.add_argument('--channels', type=int, choices=(20, 100))
    parser.add_argument('--items', type=int, choices=(1000, 10_000, 100_000))
    parser.add_argument('--startup', type=Path)
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--owner')
    args = parser.parse_args()
    if args.profile:
        result = profile_guard(args.profile)
        print(json.dumps({label: {'median_seconds': row['median_guard_seconds'], 'slowest': row['queries'][:4]}
                         for label,row in result['files'].items()}), flush=True)
        return
    if args.startup:
        print(json.dumps(startup(args.startup, args.owner)), flush=True)
        return
    if args.workload:
        result = workload(args.workload, args.channels, args.items)
        (args.workload/'result.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
        print(json.dumps({'channels': args.channels, 'items': args.items,
            'pass': result['cached_p95_under_2_seconds'], 'p95_seconds': {key: value['p95_seconds'] for key,value in result['queries'].items()},
            'fairness': result['scheduler'], 'capacity': result['capacity']}), flush=True)
        return
    destination = artifact_path(ARTIFACTS/('youtube-manual-capacity-'+uuid4().hex))
    destination.mkdir(parents=True)
    report = {'fixture': True, 'provider_requests': 0, 'python': sys.version,
        'sqlite_version': sqlite3.sqlite_version, 'started_at': stamp(datetime.now(timezone.utc)),
        'artifact_directory': str(destination.relative_to(ROOT)),
        'measurement_scope': 'fresh process per workload;20 warm samples+excluded warmup;complete scoped read guard including current backup;zero media/network',
        'workloads': []}
    for channels in (20, 100):
        for items in (1000, 10_000, 100_000):
            directory = destination/f'{channels}-channels-{items}-uploads-and-manual'
            directory.mkdir()
            subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--workload', str(directory),
                            '--channels', str(channels), '--items', str(items)], check=True)
            report['workloads'].append(json.loads((directory/'result.json').read_text(encoding='utf-8')))
            (destination/'report.json').write_text(json.dumps(report, indent=2)+'\n', encoding='utf-8')
            if (destination/'STOP_AFTER_WORKLOAD').exists():
                report['status'] = 'STOPPED_AT_REQUESTED_WORKLOAD_BOUNDARY'
                report['pass'] = False
                (destination/'report.json').write_text(json.dumps(report, indent=2)+'\n', encoding='utf-8')
                print('Stopped after completed workload; evidence retained: '+str(destination/'report.json'), flush=True)
                raise SystemExit(2)
    report['finished_at'] = stamp(datetime.now(timezone.utc))
    report['core_consistent_across_workloads'] = len({json.dumps(row['benchmarked_core_sha256'], sort_keys=True)
        for row in report['workloads']}) == 1
    report['pass'] = all(row['cached_p95_under_2_seconds'] and row['scheduler']['pass']
        and row['integrity'] == 'ok' and row['foreign_key_errors'] == 0
        and row['core_unchanged_during_workload'] for row in report['workloads']) and report['core_consistent_across_workloads']
    (destination/'report.json').write_text(json.dumps(report, indent=2)+'\n', encoding='utf-8')
    print('Report: '+str(destination/'report.json'), flush=True)
    if not report['pass']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
