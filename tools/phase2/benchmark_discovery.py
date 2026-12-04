"""Offline synthetic SQLite capacity measurements; never calls a provider.

Run with the already-installed project interpreter. Evidence is retained in a
unique approved artifact directory. Nothing in the user's app data is opened.
"""
from datetime import datetime, timedelta, timezone
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import statistics
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'apps/local-worker'))
from clipintel.management.store import open_store
from clipintel.management.service import ManagementService
from clipintel.discovery.store import DiscoveryStore
from clipintel.discovery.models import stamp
from clipintel.discovery.access import assert_read_allowed
from clipintel.discovery.retention import RetentionPolicy


def memory():
    class Counters(ctypes.Structure):
        _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
            *[(name, ctypes.c_size_t) for name in ('PeakWorkingSetSize', 'WorkingSetSize',
              'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
              'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]]
    result = Counters()
    result.cb = ctypes.sizeof(result)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi = ctypes.WinDLL('psapi', use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(result), result.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return {'working_set_bytes': result.WorkingSetSize, 'process_peak_working_set_bytes': result.PeakWorkingSetSize}


def measure(fn, repetitions=20):
    fn()  # warm once, excluded
    values = []
    for _ in range(repetitions):
        start = time.perf_counter()
        fn()
        values.append(time.perf_counter() - start)
    return {'samples': repetitions, 'p50_seconds': statistics.median(values),
            'p95_seconds': sorted(values)[int(repetitions * .95) - 1], 'max_seconds': max(values)}


def workload(directory, accounts, items):
    now = datetime.now(timezone.utc)
    owner = str(uuid4())
    db = open_store(directory / 'synthetic.sqlite3', owner)
    discovery = DiscoveryStore(db, provenance='fixture')
    manager = ManagementService(db)
    wall, cpu = time.perf_counter(), time.process_time()
    platform = manager.create_platform({'display_name': 'SYNTHETIC capacity platform', 'adapter_key': 'twitch'})
    bindings = []
    for index in range(accounts):
        creator = manager.create_creator({'display_name': f'SYNTHETIC capacity creator {index}'})
        source = manager.upsert_source({'platform_id': platform['id'], 'label': f'SYNTHETIC {index}',
            'url': f'https://www.twitch.tv/capacity_fixture_{index}', 'creator_ids': [creator['id']]})
        binding = discovery.bind_account(source['id'], {'provider_id': str(1000 + index),
            'login': f'capacity_fixture_{index}', 'display_name': 'SYNTHETIC', 'namespace': 'twitch'}, 1, now, enabled=True)
        bindings.append(binding)
    discovery.update_settings({'paused': False}, 1)
    # Seed in bounded batches; bulk fixtures isolate query cost from HTTP or ranking CPU.
    with db.transaction():
        for offset in range(0, items, 1000):
            content, candidates, ranks = [], [], []
            for index in range(offset, min(offset + 1000, items)):
                content_id, candidate_id = str(uuid4()), str(uuid4())
                first = now - timedelta(seconds=index % 40_000)
                content.append((content_id, owner, bindings[index % accounts]['account_id'], 'twitch',
                    f'SyntheticCapacity{index}', f'https://clips.twitch.tv/SyntheticCapacity{index}',
                    f'SYNTHETIC capacity item {index}', stamp(first), stamp(first), first.strftime('%Y-%m-%d'),
                    '120000', 30, stamp(now), stamp(now + timedelta(hours=24)), 'fixture'))
                candidates.append((candidate_id, owner, content_id))
                ranks.append((str(uuid4()), owner, candidate_id, 'synthetic-capacity-v1', stamp(now),
                    index % 101, .2, json.dumps({'factors': {'velocity': {'value': index % 100}}})))
            db.conn.executemany('INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,created_at,discovered_at,discovery_date,discovery_time,duration,acquired_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', content)
            db.conn.executemany('INSERT INTO clip_candidates(id,owner_id,content_id) VALUES(?,?,?)', candidates)
            db.conn.executemany('INSERT INTO ranking_results VALUES(?,?,?,?,?,?,?,?,1)', ranks)
    result = {'accounts': accounts, 'items': items, 'fixture': True,
        'population_wall_seconds': time.perf_counter() - wall, 'population_cpu_seconds': time.process_time() - cpu}
    wall, cpu = time.perf_counter(), time.process_time()
    def query(**kwargs):
        assert_read_allowed(discovery, RetentionPolicy(), now)
        return discovery.candidates(limit=50, **kwargs)
    result['queries'] = {sort: measure(lambda s=sort: query(sort=s))
                         for sort in ('newest', 'score', 'velocity')}
    first = query()
    result['queries']['next_page'] = measure(lambda: query(cursor=first['next_cursor']))
    result['query_wall_seconds'] = time.perf_counter() - wall
    result['query_cpu_seconds'] = time.process_time() - cpu
    result['cached_p95_under_2_seconds'] = all(q['p95_seconds'] < 2 for q in result['queries'].values())
    # Claim/release each due account, without I/O. Every account must be served once.
    wall, served = time.perf_counter(), []
    for index in range(accounts):
        lease = discovery.claim_due(now, 'synthetic-capacity')
        if lease is None:
            break
        served.append(lease.account_id)
        db.conn.execute("UPDATE discovery_windows SET state='complete' WHERE job_id=?", (lease.job_id,))
        discovery.release(lease, now)
    result['scheduler'] = {'served_distinct': len(set(served)), 'expected': accounts,
        'fairness_pass': len(set(served)) == accounts, 'wall_seconds': time.perf_counter() - wall}
    result.update(memory())
    backups=directory/'migration-backups'
    backups.mkdir()
    db.backup(backups / 'synthetic-backup.sqlite3')
    result['disk_bytes_before_checkpoint'] = {str(p.relative_to(directory)): p.stat().st_size for p in directory.rglob('*') if p.is_file()}
    result['total_disk_bytes_before_checkpoint']=sum(result['disk_bytes_before_checkpoint'].values())
    try:
        result['capacity'] = {'status': 'PASS', **discovery.capacity()}
    except Exception as error:
        if getattr(error, 'code', None) != 'storage_reserve':
            raise
        result['capacity'] = {'status': 'PAUSED_AT_DEFAULT_BUDGET', 'error_code': error.code}
    result['integrity'] = db.conn.execute('PRAGMA integrity_check').fetchone()[0]
    result['foreign_key_errors'] = len(db.conn.execute('PRAGMA foreign_key_check').fetchall())
    db.close()
    result['disk_bytes_after_close']={str(p.relative_to(directory)):p.stat().st_size for p in directory.rglob('*') if p.is_file()}
    result['total_disk_bytes_after_close']=sum(result['disk_bytes_after_close'].values())
    return result


def main():
    artifacts = ROOT / '.local' / 'test-artifacts'
    if any(p.is_symlink() or p.is_junction() for p in (artifacts, *artifacts.parents)):
        raise RuntimeError('Artifact root cannot use linked paths')
    destination = artifacts / ('discovery-capacity-' + uuid4().hex)
    destination.mkdir(parents=True)
    report = {'fixture': True, 'provider_requests': 0, 'python': sys.version,
              'started_at': stamp(datetime.now(timezone.utc)), 'workloads': []}
    for accounts in (20, 100):
        for items in (1000, 10_000, 100_000):
            directory = destination / f'{accounts}-accounts-{items}-items'
            directory.mkdir()
            result = workload(directory, accounts, items)
            report['workloads'].append(result)
            (destination / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
            print(json.dumps({'accounts': accounts, 'items': items, 'pass': result['cached_p95_under_2_seconds'],
                'p95_seconds': {k: v['p95_seconds'] for k, v in result['queries'].items()},
                'scheduler': result['scheduler']}), flush=True)
    print('Report: ' + str(destination / 'report.json'), flush=True)
    if any(not result['cached_p95_under_2_seconds'] or not result['scheduler']['fairness_pass'] or
           result['integrity']!='ok' or result['foreign_key_errors'] for result in report['workloads']):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
