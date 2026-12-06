"""Additive media inventory cannot rewrite legacy management/discovery records."""
import hashlib
import sqlite3
from uuid import uuid4

import pytest

from clipintel.management.store import MIGRATIONS, open_store


TABLES = {'media_roots', 'media_jobs', 'media_reservations', 'media_assets',
          'media_clips', 'media_clip_files', 'media_tombstones', 'media_decisions',
          'local_import_profiles', 'local_profile_evidence', 'media_candidate_assets'}


def test_media_schema_is_nested_and_empty_with_owner_constraints(store):
    present = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= present, 'durable media inventory is missing'
    assert (MIGRATIONS/'phase5'/'0006_media.sql').is_file()
    assert (MIGRATIONS/'phase5'/'0007_media_profiles.sql').is_file()
    assert not (MIGRATIONS/'0006_media.sql').exists()
    assert not (MIGRATIONS/'0007_media_profiles.sql').exists()
    assert all(store.conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0] == 0 for t in TABLES)
    asset_cols = {r[1] for r in store.conn.execute('PRAGMA table_info(media_assets)')}
    assert {'storage_scope', 'origin'} <= asset_cols
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)',
                           (str(uuid4()), str(uuid4()), 'fixture', 'fixture-root', str(uuid4())))
    # media_jobs must bind EITHER source_id OR local_profile_id, never neither.
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute(
            'INSERT INTO media_jobs(id,owner_id,mechanism,usage_scope,operation_key,payload_digest,created_at) VALUES(?,?,?,?,?,?,?)',
            (str(uuid4()), store.owner_id, 'local-import', 'edit-repost', str(uuid4()), 'a'*64, '2026-12-04T00:00:00Z'),
        )


@pytest.mark.parametrize('version', [4, 5, 6])
def test_v4_v5_v6_upgrade_preserves_rows_and_original_backup(artifact_dir, version):
    path, owner, creator = artifact_dir/f'v{version}.sqlite3', str(uuid4()), str(uuid4())
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,checksum TEXT NOT NULL)')
        files = sorted([*MIGRATIONS.glob('*.sql'), *(MIGRATIONS/'phase4').glob('*.sql'), *(MIGRATIONS/'phase5').glob('*.sql')], key=lambda p:int(p.name.split('_')[0]))
        for p in files:
            v = int(p.name.split('_')[0])
            if v <= version:
                db.executescript(p.read_text(encoding='utf-8'))
                db.execute('INSERT INTO schema_migrations VALUES(?,?)', (v, hashlib.sha256(p.read_bytes()).hexdigest()))
                db.commit()
        db.execute('INSERT INTO users VALUES(?)', (owner,))
        db.execute('INSERT INTO storage_labels VALUES(?,?,?,?,?)', (owner,'creator',creator,'Fixture','fixture'))
        db.execute('INSERT INTO creators(id,owner_id,display_name,storage_label) VALUES(?,?,?,?)', (creator,owner,'Fixture','Fixture'))
    db = open_store(path, owner)
    try:
        assert db.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 7
        assert tuple(db.conn.execute('SELECT id,display_name,revision FROM creators').fetchone()) == (creator,'Fixture',1)
        assert db.conn.execute('PRAGMA foreign_key_check').fetchall() == []
        backup = next((artifact_dir/'migration-backups').glob('*.sqlite3'))
        with sqlite3.connect(backup) as original:
            assert original.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == version
            assert original.execute('SELECT id FROM creators').fetchone()[0] == creator
        restored_path = artifact_dir/'roundtrip.sqlite3'
        db.backup(restored_path)
    finally:
        db.close()
    restored = open_store(restored_path, owner)
    assert restored.conn.execute('SELECT count(*) FROM media_assets').fetchone()[0] == 0
    restored.close()


def test_provider_lifecycle_erasure_preserves_user_media_and_backup_restore_check(store, artifact_dir):
    from datetime import timedelta
    from clipintel.discovery.lifecycle import DiscoveryLifecycle
    from clipintel.discovery.retention import ErasureAuthorization, RetentionPolicy
    from clipintel.discovery.store import DiscoveryStore
    from clipintel.management.service import ManagementService
    from media_fixtures import NOW

    manager = ManagementService(store)
    creator = manager.create_creator({'display_name': 'Lifecycle Media Creator'})
    platform = manager.create_platform({'display_name': 'Fixture Twitch', 'adapter_key': 'twitch'})
    source = manager.upsert_source({'platform_id': platform['id'], 'label': 'Fixture ch',
                                    'url': 'https://www.twitch.tv/fixture_media_lc', 'creator_ids': [creator['id']]})
    discovery = DiscoveryStore(store, provenance='fixture')
    old_at = NOW - timedelta(days=2)
    discovery.bind_account(source['id'], {'provider_id': '2002', 'login': 'fixture_media_lc',
                           'display_name': 'Fixture', 'namespace': 'twitch'}, source['revision'], old_at, enabled=True)
    # Seed user-owned local media root + local import profile (NOT provider-derived).
    root_id, profile_id = str(uuid4()), str(uuid4())
    store.conn.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)',
                       (root_id, store.owner_id, str(artifact_dir/'media'), 'root-id', str(uuid4())))
    store.conn.execute(
        'INSERT INTO local_import_profiles(id,owner_id,label,import_root_path,import_root_identity,entity_kind,entity_id,created_at) VALUES(?,?,?,?,?,?,?,?)',
        (profile_id, store.owner_id, 'Local pack', str(artifact_dir/'imports'), 'imp-id', 'creator', creator['id'], NOW.isoformat()),
    )

    policy = RetentionPolicy(allowed_uses=frozenset({'discovery'}), authority_reference='fixture-ref',
                             authority_checked_at=NOW - timedelta(days=3), authority_expires_at=NOW + timedelta(days=30))
    lc = DiscoveryLifecycle(discovery, policy, namespace='twitch')
    preview = lc.preview(NOW)
    assert 'media_roots' not in preview['counts']
    assert 'local_import_profiles' not in preview['counts']
    auth = ErasureAuthorization(approved=True, preview_digest=preview['digest'], approval_reference='fixture-approve', approved_at=NOW)
    lc.apply(preview['preview_id'], preview['digest'], auth, NOW)
    assert store.conn.execute('SELECT count(*) FROM provider_accounts').fetchone()[0] == 0
    assert store.conn.execute('SELECT count(*) FROM media_roots').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM local_import_profiles').fetchone()[0] == 1
    assert store.conn.execute('PRAGMA foreign_key_check').fetchall() == []
    backup = artifact_dir / 'schema7-clean-backup.sqlite3'
    store.backup(backup)
    assert lc.check_backup_restore(backup, NOW).allowed is True


def test_populated_v6_media_upgrade_to_v7_preserves_all_rows_and_fks(artifact_dir):
    path, owner = artifact_dir / 'v6-populated.sqlite3', str(uuid4())
    creator, platform, source = str(uuid4()), str(uuid4()), str(uuid4())
    root, job, res, asset, clip, dec = (str(uuid4()) for _ in range(6))
    with sqlite3.connect(path) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,checksum TEXT NOT NULL)')
        files = sorted([*MIGRATIONS.glob('*.sql'), *(MIGRATIONS/'phase4').glob('*.sql'), *(MIGRATIONS/'phase5').glob('*.sql')], key=lambda p:int(p.name.split('_')[0]))
        for p in files:
            v = int(p.name.split('_')[0])
            if v <= 6:
                db.executescript(p.read_text(encoding='utf-8'))
                db.execute('INSERT INTO schema_migrations VALUES(?,?)', (v, hashlib.sha256(p.read_bytes()).hexdigest()))
                db.commit()
        db.execute('INSERT INTO users VALUES(?)', (owner,))
        db.execute('INSERT INTO storage_labels VALUES(?,?,?,?,?)', (owner, 'creator', creator, 'PopCreator', 'popcreator'))
        db.execute('INSERT INTO creators(id,owner_id,display_name,storage_label) VALUES(?,?,?,?)', (creator, owner, 'PopCreator', 'PopCreator'))
        db.execute('INSERT INTO platforms(id,owner_id,display_name) VALUES(?,?,?)', (platform, owner, 'PopPlatform'))
        db.execute('INSERT INTO sources(id,owner_id,platform_id,label,url) VALUES(?,?,?,?,?)', (source, owner, platform, 'PopSrc', 'https://example.com/pop'))
        db.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)', (root, owner, 'pop-root', '1:2', str(uuid4())))
        db.execute('INSERT INTO media_jobs(id,owner_id,source_id,mechanism,usage_scope,operation_key,payload_digest,created_at) VALUES(?,?,?,?,?,?,?,?)',
                   (job, owner, source, 'local-import', 'edit-repost', 'op-pop', 'a'*64, '2026-12-04T00:00:00Z'))
        db.execute('INSERT INTO media_reservations(id,owner_id,job_id,root_id,max_bytes) VALUES(?,?,?,?,?)', (res, owner, job, root, 1024))
        db.execute('INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path) VALUES(?,?,?,?,?,?)',
                   (asset, owner, root, 'b'*64, 512, 'PopCreator/2026-12-04/Verify/PopCreator_080000_abc.mp4'))
        db.execute('INSERT INTO media_clips(id,owner_id,job_id,input_asset_id,selection_key,start_ms,end_ms,creator_label,storage_label,discovered_at,discovery_date,discovery_time) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                   (clip, owner, job, asset, '0:5000', 0, 5000, 'PopCreator', 'PopCreator', '2026-12-04T00:00:00Z', '2026-12-04', '080000'))
        db.execute("INSERT INTO media_clip_files(owner_id,clip_id,asset_id,role) VALUES(?,?,?,'source')", (owner, clip, asset))
        db.execute("INSERT INTO media_decisions(id,owner_id,clip_id,kind,policy_version,outcome,details,created_at) VALUES(?,?,?,'review','v1','watched','{}','2026-12-04T00:00:00Z')",
                   (dec, owner, clip))
        db.commit()
    upgraded = open_store(path, owner)
    try:
        assert upgraded.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 7
        assert upgraded.conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert upgraded.conn.execute('SELECT source_id,local_profile_id FROM media_jobs WHERE id=?', (job,)).fetchone()[:] == (source, None)
        assert upgraded.conn.execute('SELECT id FROM media_reservations WHERE job_id=?', (job,)).fetchone()[0] == res
        assert upgraded.conn.execute('SELECT id FROM media_clips WHERE id=?', (clip,)).fetchone()[0] == clip
        assert upgraded.conn.execute('SELECT asset_id FROM media_clip_files WHERE clip_id=?', (clip,)).fetchone()[0] == asset
        assert upgraded.conn.execute('SELECT id FROM media_decisions WHERE id=?', (dec,)).fetchone()[0] == dec
    finally:
        upgraded.close()


def test_media_constraints_reject_duplicate_physical_hash_and_cross_owner_root(store):
    present = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert 'media_assets' in present, 'physical-media deduplication schema is missing'
    owner, root, asset = store.owner_id, str(uuid4()), str(uuid4())
    store.conn.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)', (root,owner,'fixture','root',str(uuid4())))
    values = (asset,owner,root,'a'*64,30,'fixture.mp4')
    store.conn.execute('INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path) VALUES(?,?,?,?,?,?)',values)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path) VALUES(?,?,?,?,?,?)',(str(uuid4()),owner,root,'a'*64,30,'other.mp4'))
    other = str(uuid4())
    store.conn.execute('INSERT INTO users VALUES(?)',(other,))
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO media_assets(id,owner_id,root_id,sha256,byte_size,relative_path) VALUES(?,?,?,?,?,?)',(str(uuid4()),other,root,'b'*64,30,'other.mp4'))


def test_upgrade_reserves_logical_database_bytes_while_main_file_is_small(artifact_dir,monkeypatch):
    import clipintel.management.store as module
    original=module.MIGRATIONS
    old=artifact_dir/'v5-migrations';old.mkdir()
    (old/'phase4').mkdir()
    for p in original.glob('*.sql'):(old/p.name).write_bytes(p.read_bytes())
    for p in (original/'phase4').glob('*.sql'):(old/'phase4'/p.name).write_bytes(p.read_bytes())
    monkeypatch.setattr(module,'MIGRATIONS',old)
    path=artifact_dir/'wal-upgrade.sqlite3';owner=str(uuid4())
    previous=open_store(path,owner)
    upgraded=None
    try:
        previous.conn.execute('PRAGMA wal_autocheckpoint=0')
        previous.conn.execute("INSERT INTO settings VALUES(?,'synthetic-large-row',?)",(owner,'x'*12_000_000))
        assert path.stat().st_size < 10_000_000
        monkeypatch.setattr(module,'MIGRATIONS',original)
        from collections import namedtuple
        Usage=namedtuple('Usage','total used free')
        monkeypatch.setattr(module.shutil,'disk_usage',lambda p:Usage(100_000_000,79_999_999,20_000_001))
        with pytest.raises(RuntimeError,match='disk reserve'):
            upgraded=open_store(path,owner)
        assert previous.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 5
    finally:
        if upgraded:upgraded.close()
        previous.close()
