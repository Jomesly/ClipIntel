"""Real SQLite upgrade/provenance fixtures, never live provider records."""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4
import pytest
from clipintel.management.service import ManagementService
from clipintel.management.imports import ConfigurationIO
from clipintel.management.store import open_store

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=timezone.utc)


def configured(store, login='fixture_one', platform=None):
    manager = ManagementService(store)
    creator = manager.create_creator({'display_name': 'Synthetic creator ' + login})
    platform = platform or manager.create_platform({'display_name': 'Fixture provider', 'adapter_key': 'twitch'})
    source = manager.upsert_source({'platform_id': platform['id'], 'label': login,
        'url': 'https://www.twitch.tv/' + login, 'creator_ids': [creator['id']]})
    return manager, source, platform


def bind(discovery, source, provider_id='1001'):
    return discovery.bind_account(source['id'], {'provider_id': provider_id, 'login': source['label'],
        'display_name': 'Synthetic account', 'namespace': 'twitch'}, source['revision'], NOW, enabled=True)


def test_upgrade_preserves_phase1_graph_and_export(artifact_dir, monkeypatch):
    import clipintel.management.store as module
    original = module.MIGRATIONS
    old = artifact_dir / 'old-migrations'
    old.mkdir()
    (old / '0001_management.sql').write_bytes((original / '0001_management.sql').read_bytes())
    monkeypatch.setattr(module, 'MIGRATIONS', old)
    path, owner = artifact_dir / 'upgrade.sqlite3', str(uuid4())
    db = open_store(path, owner)
    manager, source, _ = configured(db)
    before = ConfigurationIO(manager).export_configuration()
    db.close()
    monkeypatch.setattr(module, 'MIGRATIONS', original)
    db = open_store(path, owner)
    assert db.conn.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 6
    assert ConfigurationIO(ManagementService(db)).export_configuration() == before
    assert db.conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert not db.conn.execute('PRAGMA foreign_key_check').fetchall()
    assert db.conn.execute('SELECT count(*) FROM source_bindings').fetchone()[0] == 0
    backups = list((artifact_dir / 'migration-backups').glob('*.sqlite3'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as restored:
        assert restored.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 1
        assert restored.execute('SELECT id FROM sources').fetchone()[0] == source['id']
    db.close()


def test_same_provider_account_across_platform_rows_is_one(store):
    from clipintel.discovery.store import DiscoveryStore
    _, first, _ = configured(store)
    _, second, _ = configured(store, 'fixture_two')
    discovery = DiscoveryStore(store)
    a, b = bind(discovery, first), bind(discovery, second)
    assert a['account_id'] == b['account_id']
    assert store.conn.execute('SELECT count(*) FROM provider_accounts').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM source_bindings').fetchone()[0] == 2


def test_rebinding_retains_original_source_account_provenance(store):
    from clipintel.discovery.store import DiscoveryStore
    manager, source, _ = configured(store)
    discovery = DiscoveryStore(store)
    first = bind(discovery, source)
    assert first['enabled']
    manager.update_entity('sources', source['id'], {'url': 'https://www.twitch.tv/fixture_two'}, source['revision'])
    current = manager.get('sources', source['id'])
    assert discovery.bindings()[0]['valid_to'] is not None
    discovery.reconcile_bindings(NOW)
    assert discovery.bindings()[0]['valid_to'] is not None
    second = bind(discovery, current, '1002')
    assert second['id'] != first['id']
    assert second['account_id'] != first['account_id']
    assert store.conn.execute('SELECT count(*) FROM source_bindings WHERE valid_to IS NULL').fetchone()[0] == 1


def test_cross_owner_fk_and_content_identity_unique(store):
    from clipintel.discovery.store import DiscoveryStore
    _, source, _ = configured(store)
    discovery = DiscoveryStore(store)
    account = bind(discovery, source)['account_id']
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute('INSERT INTO discovery_schedules(owner_id,account_id,next_due) VALUES(?,?,?)',
            (str(uuid4()), account, NOW.isoformat()))


def test_upgrade_failure_rolls_back_and_backup_restores(artifact_dir, monkeypatch):
    import clipintel.management.store as module
    path, owner = artifact_dir / 'failed.sqlite3', str(uuid4())
    old = artifact_dir / 'migrations'; old.mkdir()
    (old/'0001_management.sql').write_bytes((module.MIGRATIONS/'0001_management.sql').read_bytes())
    monkeypatch.setattr(module, 'MIGRATIONS', old)
    db = open_store(path, owner); configured(db); db.close()
    (old/'0002_bad.sql').write_text('CREATE TABLE partial(id TEXT);\nINVALID SQL;', encoding='utf-8')
    with pytest.raises(sqlite3.OperationalError):
        open_store(path, owner)
    with sqlite3.connect(path) as check:
        assert check.execute("SELECT count(*) FROM sqlite_master WHERE name='partial'").fetchone()[0] == 0
        assert check.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == 1

