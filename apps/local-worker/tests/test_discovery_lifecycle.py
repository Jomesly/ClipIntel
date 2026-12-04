"""Real SQLite lifecycle fixtures, confined to approved generated test paths."""
from datetime import datetime, timedelta, timezone
import sqlite3
from uuid import uuid4
import pytest
from clipintel.management.errors import ManagementError
from clipintel.management.imports import ConfigurationIO
from clipintel.management.service import ManagementService

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=timezone.utc)


def lifecycle(store, *, previews=None):
    from clipintel.discovery.lifecycle import DiscoveryLifecycle
    from clipintel.discovery.retention import RetentionPolicy
    from clipintel.discovery.store import DiscoveryStore
    return DiscoveryLifecycle(DiscoveryStore(store), RetentionPolicy(
        allowed_uses=frozenset({'discovery'}), authority_reference='fixture-rights',
        authority_checked_at=NOW - timedelta(days=3), authority_expires_at=NOW + timedelta(days=30)),
        previews=previews)


def populated(store, at=None):
    from clipintel.discovery.store import DiscoveryStore
    at = at or NOW - timedelta(days=2)
    manager = ManagementService(store)
    creator = manager.create_creator({'display_name': 'Synthetic lifecycle creator'})
    platform = manager.create_platform({'display_name': 'Fixture provider', 'adapter_key': 'twitch'})
    source = manager.upsert_source({'platform_id': platform['id'], 'label': 'Fixture source',
        'url': 'https://www.twitch.tv/fixture_lifecycle', 'creator_ids': [creator['id']]})
    discovery = DiscoveryStore(store)
    discovery.bind_account(source['id'], {'provider_id': '1001', 'login': 'fixture_lifecycle',
        'display_name': 'Synthetic broadcaster', 'namespace': 'twitch'}, source['revision'], at, enabled=True)
    discovery.update_settings({'paused': False}, 1)
    lease = discovery.claim_due(at, 'fixture-worker')
    window = discovery.next_window(lease)
    discovery.upsert_page(lease, {'items': [{'provider_id': 'FixtureClip', 'account_id': '1001',
        'url': 'https://clips.twitch.tv/FixtureClip', 'title': 'Synthetic fixture clip', 'created_at': at,
        'duration': 30, 'vod_id': None, 'vod_offset': None, 'view_count': 100}], 'next_cursor': None,
        'window_start': window['started_at'], 'window_end': window['ended_at']}, at,
        metrics_permitted=True, ranking_permitted=True)
    discovery.release(lease, at)
    return discovery


def authorization(preview):
    from clipintel.discovery.retention import ErasureAuthorization
    return ErasureAuthorization(approved=True, preview_digest=preview['digest'],
                                approval_reference='fixture-explicit-deletion-approval', approved_at=NOW)


def test_preview_lists_every_provider_table_without_deleting(store):
    populated(store)
    preview = lifecycle(store).preview(NOW)
    assert preview['counts'] == {
        'provider_accounts': 1, 'source_bindings': 1, 'discovery_schedules': 1,
        'processing_jobs': 1, 'discovery_windows': 1, 'monitoring_runs': 1,
        'content_items': 1, 'content_source_observations': 1, 'clip_candidates': 1,
        'metric_snapshots': 1, 'ranking_results': 1,
    }
    assert len(preview['record_ids']) == 11
    assert preview['backups'] == []
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0] == 1


def test_authorized_erasure_is_atomic_and_preserves_management_export_audit(store):
    populated(store)
    before = ConfigurationIO(ManagementService(store)).export_configuration()
    audit_count = store.conn.execute('SELECT count(*) FROM audit_logs').fetchone()[0]
    service = lifecycle(store)
    preview = service.preview(NOW)
    counts = service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert counts['content_items'] == 1
    assert counts['source_bindings'] == 1
    assert store.conn.execute('SELECT count(*) FROM provider_accounts').fetchone()[0] == 0
    assert store.conn.execute('SELECT count(*) FROM ranking_results').fetchone()[0] == 0
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    assert ConfigurationIO(ManagementService(store)).export_configuration() == before
    assert store.conn.execute('SELECT count(*) FROM audit_logs').fetchone()[0] == audit_count


def test_erasure_requires_explicit_matching_current_approval(store):
    from clipintel.discovery.retention import ErasureAuthorization
    populated(store)
    service = lifecycle(store)
    preview = service.preview(NOW)
    with pytest.raises(ManagementError) as error:
        service.apply(preview['preview_id'], preview['digest'], ErasureAuthorization(), NOW)
    assert error.value.code == 'retention_authorization'
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0] == 1
    store.conn.execute("UPDATE content_items SET title='Changed after preview'")
    with pytest.raises(ManagementError) as error:
        service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert error.value.code == 'retention_preview_changed'
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0] == 1


def test_shared_preview_cache_supports_request_scoped_store_wrapper(store):
    populated(store)
    previews = {}
    preview = lifecycle(store, previews=previews).preview(NOW)
    counts = lifecycle(store, previews=previews).apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert counts['content_items'] == 1


def test_fresh_records_are_not_selected_but_23_hour_target_is(store):
    populated(store, NOW)
    service = lifecycle(store)
    assert service.preview(NOW)['record_ids'] == []
    assert service.preview(NOW + timedelta(hours=23))['counts']['content_items'] == 1


def test_selected_human_review_state_fails_closed_instead_of_losing_it(store):
    populated(store)
    store.conn.execute("UPDATE clip_candidates SET review_state='verified',revision=2")
    service = lifecycle(store)
    preview = service.preview(NOW)
    with pytest.raises(ManagementError) as error:
        service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert error.value.code == 'retention_user_state'
    assert store.conn.execute('SELECT review_state FROM clip_candidates').fetchone()[0] == 'verified'


def test_backed_up_provider_data_blocks_erasure_until_backup_lifecycle_authorized(store):
    populated(store)
    backup_dir = store.path.parent / 'migration-backups'
    backup_dir.mkdir()
    backup = backup_dir / 'fixture-provider.sqlite3'
    store.backup(backup)
    service = lifecycle(store)
    preview = service.preview(NOW)
    assert preview['backups'][0]['name'] == backup.name
    assert preview['backups'][0]['counts']['content_items'] == 1
    with pytest.raises(ManagementError) as error:
        service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert error.value.code == 'retention_backup_authorization'
    assert backup.is_file()
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0] == 1


def test_real_backup_manifest_restore_gate_rejects_expired_metadata(store):
    populated(store)
    backup = store.path.parent / 'fixture-restore.sqlite3'
    store.backup(backup)
    result = lifecycle(store).check_backup_restore(backup, NOW)
    assert result.allowed is False
    assert result.expired_record_ids


def test_read_only_backup_inspection_creates_no_sqlite_sidecars(store):
    populated(store)
    backup = store.path.parent / 'fixture-readonly.sqlite3'
    store.backup(backup)
    before = {path.name for path in store.path.parent.iterdir()}
    lifecycle(store).check_backup_restore(backup, NOW)
    assert {path.name for path in store.path.parent.iterdir()} == before


def test_backup_with_uncheckpointed_wal_cannot_be_accepted_as_complete(store):
    populated(store)
    backup = store.path.parent / 'fixture-incomplete.sqlite3'
    store.backup(backup)
    wal = backup.with_name(backup.name + '-wal')
    wal.write_bytes(b'fixture-unmerged-wal')
    with pytest.raises(ManagementError) as error:
        lifecycle(store).check_backup_restore(backup, NOW)
    assert error.value.code == 'retention_backup_sidecar'


def test_deletion_failure_rolls_back_all_preceding_child_erasure(store):
    populated(store)
    store.conn.execute("CREATE TRIGGER fixture_block_erasure BEFORE DELETE ON content_items BEGIN SELECT RAISE(ABORT,'fixture-lock'); END")
    service = lifecycle(store)
    preview = service.preview(NOW)
    with pytest.raises(sqlite3.IntegrityError):
        service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert store.conn.execute('SELECT count(*) FROM ranking_results').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM metric_snapshots').fetchone()[0] == 1
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0] == 1


def test_phase1_only_backup_has_no_provider_copy_and_remains_preserved(store):
    backup_dir = store.path.parent / 'migration-backups'
    backup_dir.mkdir()
    backup = backup_dir / 'fixture-management-only.sqlite3'
    store.backup(backup)
    populated(store)
    service = lifecycle(store)
    preview = service.preview(NOW)
    assert preview['backups'][0]['counts'] == {}
    service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert backup.is_file()


def test_erasure_is_owner_scoped_even_when_database_is_shared(store):
    from clipintel.management.store import open_store
    populated(store)
    other = open_store(store.path, str(uuid4()))
    try:
        populated(other)
        service = lifecycle(store)
        preview = service.preview(NOW)
        service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
        assert other.conn.execute('SELECT count(*) FROM content_items WHERE owner_id=?', (other.owner_id,)).fetchone()[0] == 1
        assert not other.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        other.close()


def test_expired_preview_and_replay_cannot_erase(store):
    populated(store)
    service = lifecycle(store)
    preview = service.preview(NOW)
    with pytest.raises(ManagementError) as error:
        service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW + timedelta(minutes=15))
    assert error.value.code == 'retention_preview_expired'
    preview = service.preview(NOW)
    service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    with pytest.raises(ManagementError) as error:
        service.apply(preview['preview_id'], preview['digest'], authorization(preview), NOW)
    assert error.value.code == 'retention_preview_expired'
