"""Additive Phase 3 storage and strategy isolation; synthetic SQLite only."""
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
import hashlib
import sqlite3
import pytest
from clipintel.discovery.store import DiscoveryStore
from clipintel.management.errors import ManagementError
from clipintel.management.imports import ConfigurationIO
from clipintel.management.service import ManagementService
from clipintel.management.store import open_store
from test_discovery_migration import configured, bind, NOW


def youtube(store, *, discovery=None):
    manager = ManagementService(store)
    creator = manager.create_creator({'display_name': 'Synthetic upload owner'})
    platform = manager.create_platform({'display_name': 'Upload fixture', 'adapter_key': 'youtube'})
    source = manager.upsert_source({'platform_id': platform['id'], 'label': 'Synthetic uploads',
        'url': 'https://www.youtube.com/channel/UCfixture', 'creator_ids': [creator['id']]})
    d = discovery or DiscoveryStore(store, provenance='fixture')
    binding = d.bind_account(source['id'], {'provider_id': 'UCfixture', 'login': 'fixture',
        'display_name': 'Synthetic channel', 'namespace': 'youtube'}, source['revision'], NOW,
        enabled=True, strategy='uploads-playlist')
    return d, manager, source, binding


def link(store, *, identity='https://example.com/video', origin='fixture', platform_id=None, source_id=None):
    ident = str(uuid4())
    store.conn.execute('INSERT INTO manual_links(id,owner_id,platform_id,source_id,url,canonical_identity,'
        'title,notes,discovered_at,discovery_date,discovery_time,origin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        (ident, store.owner_id, platform_id, source_id, identity, identity, 'Synthetic link', '',
         NOW.isoformat(), '2026-11-30', '000000', origin))
    return ident


def test_upgrade_v2_preserves_management_export_and_twitch_queue(artifact_dir, monkeypatch):
    import clipintel.management.store as module
    original = module.MIGRATIONS
    old = artifact_dir / 'old-migrations'; old.mkdir()
    for name in ('0001_management.sql', '0002_discovery.sql'):
        (old / name).write_bytes((original / name).read_bytes())
    monkeypatch.setattr(module, 'MIGRATIONS', old)
    path, owner = artifact_dir / 'upgrade.sqlite3', str(uuid4())
    db = open_store(path, owner)
    manager, source, _ = configured(db)
    d = DiscoveryStore(db, provenance='fixture')
    # Materialize the applied v2 shape directly; current code correctly expects
    # its own current schema and must never add compatibility fallbacks to SQL.
    account_id,binding_id,job_id,window_id=(str(uuid4()) for _ in range(4))
    stamp=NOW.isoformat(timespec='microseconds')
    db.conn.execute('INSERT INTO provider_accounts(id,owner_id,adapter_namespace,provider_account_id,login,display_name,checked_at,provenance) VALUES(?,?,?,?,?,?,?,?)',
        (account_id,owner,'twitch','1001','fixture_one','Synthetic account',stamp,'fixture'))
    db.conn.execute('INSERT INTO source_bindings(id,owner_id,source_id,account_id,identity_digest,source_revision,enabled,valid_from,provenance) VALUES(?,?,?,?,?,?,?,?,?)',
        (binding_id,owner,source['id'],account_id,d.identity_digest(source),source['revision'],1,stamp,'fixture'))
    db.conn.execute('INSERT INTO discovery_schedules(owner_id,account_id,next_due) VALUES(?,?,?)',(owner,account_id,stamp))
    db.conn.execute('INSERT INTO processing_jobs(id,owner_id,account_id,idempotency_key,retry_at,created_at) VALUES(?,?,?,?,?,?)',
        (job_id,owner,account_id,'discovery:'+job_id,stamp,stamp))
    db.conn.execute('INSERT INTO discovery_windows(id,owner_id,job_id,started_at,ended_at) VALUES(?,?,?,?,?)',
        (window_id,owner,job_id,(NOW-timedelta(hours=24)).isoformat(timespec='microseconds'),stamp))
    d.update_settings({'paused': False}, 1)
    before = ConfigurationIO(manager).export_configuration()
    windows = [tuple(r) for r in db.conn.execute('SELECT * FROM discovery_windows')]
    db.close()
    monkeypatch.setattr(module, 'MIGRATIONS', original)
    db = open_store(path, owner)
    try:
        assert db.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 6
        assert ConfigurationIO(ManagementService(db)).export_configuration() == before
        assert [tuple(r) for r in db.conn.execute('SELECT * FROM discovery_windows')] == windows
        lease = DiscoveryStore(db, provenance='fixture').claim_due(NOW, 'resumed')
        assert lease.job_id == job_id and lease.namespace == 'twitch'
        assert db.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert not db.conn.execute('PRAGMA foreign_key_check').fetchall()
        for table in ('manual_links', 'youtube_channels', 'provider_quota_days'):
            assert db.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
        backups = list((artifact_dir / 'migration-backups').glob('*.sqlite3'))
        assert len(backups) == 1
        with sqlite3.connect(backups[0]) as backup:
            assert backup.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 2
    finally:
        db.close()


def test_migration_failure_restores_v2(artifact_dir, monkeypatch):
    import clipintel.management.store as module
    old = artifact_dir / 'migration-fixture'; old.mkdir()
    for name in ('0001_management.sql', '0002_discovery.sql'):
        (old / name).write_bytes((module.MIGRATIONS / name).read_bytes())
    monkeypatch.setattr(module, 'MIGRATIONS', old)
    path, owner = artifact_dir / 'rollback.sqlite3', str(uuid4())
    db = open_store(path, owner); _, source, _ = configured(db); db.close()
    (old / '0003_bad.sql').write_text('ALTER TABLE discovery_schedules ADD COLUMN strategy TEXT;\nINVALID SQL;', encoding='utf-8')
    with pytest.raises(sqlite3.OperationalError):
        open_store(path, owner)
    with sqlite3.connect(path) as check:
        assert check.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 2
        assert 'strategy' not in {r[1] for r in check.execute('PRAGMA table_info(discovery_schedules)')}
    backup = next((artifact_dir / 'migration-backups').glob('*.sqlite3'))
    with sqlite3.connect(backup) as restored:
        assert restored.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 2
        assert restored.execute('SELECT id FROM sources').fetchone()[0] == source['id']


def test_legacy_migration_bytes_are_unchanged():
    from clipintel.management.store import MIGRATIONS
    assert hashlib.sha256((MIGRATIONS / '0001_management.sql').read_bytes()).hexdigest() == '0c07f7177bdfe54512a23e025a04877d7d2540a9f814c3db5905f8290342360e'
    assert hashlib.sha256((MIGRATIONS / '0002_discovery.sql').read_bytes()).hexdigest() == '5c470419700a933017c468988974c7a2e6d1ad9d2d26432fe023163a74db939a'


def test_time_window_claim_never_enqueues_or_claims_uploads_strategy(store):
    d, _, source, binding = youtube(store)
    d.update_settings({'paused': False}, 1)
    assert d.claim_due(NOW, 'twitch-worker') is None
    assert not store.conn.execute('SELECT * FROM processing_jobs').fetchall()
    with pytest.raises(ManagementError, match='strategy'):
        d._enqueue(binding['account_id'], NOW)
    with pytest.raises(ManagementError, match='strategy'):
        d.request_refresh(source['id'], source['revision'], NOW)
    assert not store.conn.execute('SELECT * FROM processing_jobs').fetchall()
    job = d.request_refresh(source['id'], source['revision'], NOW, strategy='uploads-playlist')
    assert job['kind'] == 'uploads-playlist'
    assert not store.conn.execute('SELECT * FROM discovery_windows').fetchall()
    assert d.claim_due(NOW, 'twitch-worker') is None
    lease = d.claim_due(NOW, 'upload-worker', strategy='uploads-playlist')
    assert lease.job_id == job['id']
    assert not store.conn.execute('SELECT * FROM discovery_windows').fetchall()
    assert d.claim_due(NOW + timedelta(seconds=121), 'twitch-worker') is None


def test_default_twitch_strategy_and_shared_binding_compatibility(store):
    manager, source, _ = configured(store)
    d = DiscoveryStore(store, provenance='fixture'); first = bind(d, source)
    schedule = store.conn.execute('SELECT strategy FROM discovery_schedules').fetchone()[0]
    assert schedule == 'time-window'
    d.update_settings({'paused': False}, 1)
    lease = d.claim_due(NOW, 'twitch')
    assert lease.account_id == first['account_id'] and d.next_window(lease)


def test_manual_and_youtube_cross_owner_fks(store):
    ident = link(store)
    other = str(uuid4()); store.conn.execute('INSERT INTO users VALUES(?)', (other,))
    for sql, values in (
        ('INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,created_at) VALUES(?,?,?,?,?,?,?,?)',
         (str(uuid4()), other, ident, 0, 1000, 'human-selected', 'fixture', NOW.isoformat())),
        ('INSERT INTO manual_operations(owner_id,idempotency_key,payload_digest,link_id,created_at) VALUES(?,?,?,?,?)',
         (other, 'operation', 'digest', ident, NOW.isoformat())),
        ('INSERT INTO manual_content_references(owner_id,link_id,content_id) VALUES(?,?,?)',
         (other, ident, str(uuid4()))),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            store.conn.execute(sql, values)
    d, _, _, binding = youtube(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO youtube_channels(owner_id,account_id,uploads_playlist_id,observed_at,expires_at,policy_version,provenance) VALUES(?,?,?,?,?,?,?)',
            (other, binding['account_id'], 'UUfixture', NOW.isoformat(), (NOW+timedelta(days=30)).isoformat(), 'fixture-v1', 'fixture'))
    store.conn.execute('INSERT INTO provider_quota_days(owner_id,provider,project_reference,quota_day,bucket) VALUES(?,?,?,?,?)',
        (store.owner_id, 'youtube', 'fixture-project', '2026-11-29', 'ordinary'))
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO provider_quota_reservations(id,owner_id,provider,project_reference,quota_day,bucket,endpoint,units,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (str(uuid4()), other, 'youtube', 'fixture-project', '2026-11-29', 'ordinary', 'channels', 1, 'reserved', NOW.isoformat()))


def test_manual_source_platform_and_segment_result_consistency(store):
    manager, source, platform = configured(store)
    second = manager.create_platform({'display_name': 'Other fixture'})
    with pytest.raises(sqlite3.IntegrityError):
        link(store, platform_id=second['id'], source_id=source['id'])
    with pytest.raises(sqlite3.IntegrityError):
        link(store, source_id=source['id'])
    first = link(store, platform_id=platform['id'], source_id=source['id'])
    other = link(store, identity='https://example.com/second')
    segment = str(uuid4())
    store.conn.execute('INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,created_at) VALUES(?,?,?,?,?,?,?,?)',
        (segment, store.owner_id, first, 0, 1000, 'human-selected', 'fixture', NOW.isoformat()))
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO manual_operations(owner_id,idempotency_key,payload_digest,link_id,segment_id,created_at) VALUES(?,?,?,?,?,?)',
            (store.owner_id, 'wrong-result', 'digest', other, segment, NOW.isoformat()))


@pytest.mark.parametrize('start,end', [(None, None), (0, None), (0, 1000)])
def test_manual_null_aware_bounds_are_exactly_unique(store, start, end):
    ident = link(store)
    values = (store.owner_id, ident, start, end, 'human-selected', 'fixture', NOW.isoformat())
    sql = 'INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,created_at) VALUES(?,?,?,?,?,?,?,?)'
    store.conn.execute(sql, (str(uuid4()), *values))
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(sql, (str(uuid4()), *values))
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('start,end', [(None, 1000), (-1, None), (0, 0), (2, 1), (1.5, 2), (0, 2**53)])
def test_manual_bounds_invalid_at_storage_boundary(store, start, end):
    ident = link(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,created_at) VALUES(?,?,?,?,?,?,?,?)',
            (str(uuid4()), store.owner_id, ident, start, end, 'human-selected', 'fixture', NOW.isoformat()))


def test_persisted_fixture_provenance_survives_factory_change(store):
    ident = link(store)
    DiscoveryStore(store, provenance='provider')
    assert store.conn.execute('SELECT origin FROM manual_links WHERE id=?', (ident,)).fetchone()[0] == 'fixture'
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO manual_segments(id,owner_id,link_id,start_ms,end_ms,selection_method,origin,created_at) VALUES(?,?,?,?,?,?,?,?)',
            (str(uuid4()), store.owner_id, ident, 0, 1000, 'human-selected', 'user', NOW.isoformat()))


def test_youtube_scan_cannot_reference_another_accounts_job(store):
    d, _, _, binding = youtube(store)
    _, source, _ = configured(store); twitch = bind(d, source)
    d.update_settings({'paused': False}, 1)
    job = d.request_refresh(source['id'], source['revision'], NOW)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO youtube_upload_scans(id,owner_id,account_id,job_id,mode,started_at,expires_at) VALUES(?,?,?,?,?,?,?)',
            (str(uuid4()), store.owner_id, binding['account_id'], job['id'], 'head', NOW.isoformat(), (NOW+timedelta(days=30)).isoformat()))


def test_observation_expiry_columns_do_not_replace_human_event_columns(store):
    for table in ('provider_accounts', 'source_bindings', 'processing_jobs', 'monitoring_runs'):
        columns = {r[1] for r in store.conn.execute(f'PRAGMA table_info({table})')}
        assert {'observed_at', 'expires_at'} <= columns
