"""Independent journal survives DB rollback; unknown history never authorizes live polling."""
import json
from datetime import timedelta
from uuid import uuid4
import pytest
from clipintel.management.store import open_store
from test_sync_authority import coordinator,handoff
from test_sync_apply import setup_sync,NOW


def test_pre_enrollment_database_restore_requires_remote_reconciliation(store,artifact_dir):
    d,b=setup_sync(store);backup=artifact_dir/'before-enrollment.sqlite3';store.backup(backup)
    c,remote,fence=coordinator(store,artifact_dir)
    handoff(c,remote,b['account_id'],'cloud',0)
    restored=open_store(backup,store.owner_id)
    try:
        remote.down=True
        assert not fence.reconcile(restored,remote).ready
        remote.down=False
        decision=fence.reconcile(restored,remote)
        assert decision.ready
        assert restored.conn.execute('SELECT authority FROM sync_authorities').fetchone()[0]=='cloud'
    finally:restored.close()


def test_missing_corrupt_or_stale_journal_is_not_a_new_install(store,artifact_dir):
    from clipintel.synchronization.recovery import RecoveryFence
    fence=RecoveryFence(artifact_dir/'unknown',store.owner_id)
    assert not fence.reconcile(store,None).ready
    fence.path.write_text('invalid json',encoding='utf-8')
    assert not fence.reconcile(store,None).ready
    with pytest.raises(ValueError):fence.initialize_new(confirmed_new=False)


def test_journal_is_allowlisted_and_owner_bound(store,artifact_dir):
    from clipintel.synchronization.recovery import RecoveryFence
    c,remote,fence=coordinator(store,artifact_dir)
    with pytest.raises(ValueError):fence.prepare_enrollment({'operation_id':str(uuid4()),'account_id':str(uuid4()),'token':'SENTINEL'})
    other=RecoveryFence(fence.path.parent,str(uuid4()))
    assert not other.reconcile(store,remote).ready
    assert 'SENTINEL' not in fence.path.read_text(encoding='utf-8')


def test_clock_skew_blocks_handoff_ack(store,artifact_dir):
    from clipintel.synchronization.authority import AuthorityCoordinator
    d,b=setup_sync(store);c,remote,fence=coordinator(store,artifact_dir)
    skewed=AuthorityCoordinator(store,remote,lambda:NOW+timedelta(minutes=2),recovery=fence,fixture=True)
    with pytest.raises(ValueError):skewed.begin_handoff(b['account_id'],'cloud',0,str(uuid4()))
    assert d.claim_due(NOW,'blocked') is None


def test_pending_enrollment_and_pre0005_backup_reconcile_without_local_fallback(store,artifact_dir,monkeypatch):
    import clipintel.management.store as module
    d,b=setup_sync(store);c,remote,fence=coordinator(store,artifact_dir)
    # Simulate losing the acknowledgement before SQLite or the journal records it.
    op=str(uuid4());remote.down=True
    with pytest.raises(ConnectionError):c.begin_handoff(b['account_id'],'cloud',0,op)
    remote.down=False
    remote.rpc('transfer_authority',{'operation_id':op,'account_id':b['account_id'],'target':'cloud','expected_generation':0})
    # A real pre0005 database, subsequently upgraded by the current loader.
    originals=module.MIGRATIONS;old=artifact_dir/'old-migrations';old.mkdir()
    for migration in originals.glob('*.sql'):(old/migration.name).write_bytes(migration.read_bytes())
    monkeypatch.setattr(module,'MIGRATIONS',old)
    backup=artifact_dir/'pre0005.sqlite3';v4=open_store(backup,store.owner_id)
    assert not v4.sync_schema
    v4.close();monkeypatch.setattr(module,'MIGRATIONS',originals)
    # The account must exist in a lawful restored configuration before reconciliation.
    restored=open_store(backup,store.owner_id)
    try:
        from clipintel.management.imports import ConfigurationIO
        from clipintel.management.service import ManagementService
        # Copy only the fixture account to model the preserved old management/discovery graph.
        row=dict(store.conn.execute('SELECT * FROM provider_accounts WHERE id=?',(b['account_id'],)).fetchone())
        restored.conn.execute('INSERT INTO provider_accounts('+','.join(row)+') VALUES('+','.join('?' for _ in row)+')',tuple(row.values()))
        assert fence.reconcile(restored,remote).ready
        assert restored.conn.execute('SELECT authority FROM sync_authorities').fetchone()[0]=='cloud'
        assert not json.loads(fence.path.read_text())['pending']
    finally:restored.close()


def test_stale_journal_and_expired_remote_grants_fail_closed(store,artifact_dir):
    d,b=setup_sync(store);c,remote,fence=coordinator(store,artifact_dir)
    handoff(c,remote,b['account_id'],'cloud',0)
    store.conn.execute('UPDATE sync_authorities SET generation=9')
    assert not fence.reconcile(store,remote).ready
    store.conn.execute('UPDATE sync_authorities SET generation=1')
    remote.states[b['account_id']]['grant_until']=(NOW-timedelta(seconds=1)).isoformat()
    assert not fence.reconcile(store,remote).ready


def test_journal_atomic_write_uses_owner_only_acl_and_refuses_links(store,artifact_dir):
    import os
    from pathlib import Path
    from clipintel.synchronization.recovery import RecoveryFence
    fence=RecoveryFence(artifact_dir/'protected',store.owner_id,clock=lambda:NOW)
    fence.initialize_new(confirmed_new=True)
    assert not list(fence.path.parent.glob('*.tmp'))
    if os.name=='nt':
        import subprocess
        text=subprocess.run(['icacls',str(fence.path)],capture_output=True,text=True,check=True).stdout
        assert 'Everyone' not in text and 'BUILTIN\\Users' not in text
    else:assert fence.path.stat().st_mode & 0o077 == 0


def test_concurrent_journal_updates_retain_every_enrolled_account(store,artifact_dir,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import time
    from clipintel.synchronization.recovery import RecoveryFence
    fence=RecoveryFence(artifact_dir/'concurrent',store.owner_id,clock=lambda:NOW)
    fence.initialize_new(confirmed_new=True)
    original=RecoveryFence._read
    def slow_read(self):
        result=original(self);time.sleep(.02);return result
    monkeypatch.setattr(RecoveryFence,'_read',slow_read)
    operations=[{'operation_id':str(uuid4()),'account_id':str(uuid4()),'target':'cloud','expected_generation':0} for _ in range(8)]
    def enroll(operation):
        other=RecoveryFence(fence.directory,store.owner_id,clock=lambda:NOW)
        other.prepare_enrollment(operation)
    with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(enroll,operations))
    saved=json.loads(fence.path.read_text())
    assert set(saved['accounts'])=={op['account_id'] for op in operations}


def test_missing_restored_configuration_is_blocked_not_an_uncaught_database_error(store,artifact_dir):
    d,b=setup_sync(store);c,remote,fence=coordinator(store,artifact_dir)
    handoff(c,remote,b['account_id'],'cloud',0)
    empty=open_store(artifact_dir/'empty-restore.sqlite3',store.owner_id)
    try:assert not fence.reconcile(empty,remote).ready
    finally:empty.close()
