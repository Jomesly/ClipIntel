"""Crash/replay/resnapshot on real isolated SQLite; no remote requests."""
import sqlite3
from uuid import uuid4
import pytest
from clipintel.management.store import open_store
from test_sync_apply import FixturePolicy,setup_sync,incoming,NOW


def test_lost_ack_replay_after_restart_is_idempotent(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);p=incoming(store,d,b)
    assert SyncService(store,FixturePolicy(),lambda:NOW,fixture=True).apply_page(p).inserted==1
    reopened=open_store(store.path,store.owner_id)
    try:
        result=SyncService(reopened,FixturePolicy(),lambda:NOW,fixture=True).apply_page(p)
        assert result.replayed==1 and result.inserted==0
        assert reopened.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]==1
        assert reopened.conn.execute('SELECT count(*) FROM sync_inbox').fetchone()[0]==1
    finally:reopened.close()


def test_crash_between_content_and_cursor_rolls_back_everything(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);p=incoming(store,d,b)
    store.conn.execute("CREATE TRIGGER fixture_crash BEFORE INSERT ON sync_inbox BEGIN SELECT RAISE(ABORT,'fixture crash'); END")
    with pytest.raises(sqlite3.IntegrityError):SyncService(store,FixturePolicy(),lambda:NOW,fixture=True).apply_page(p)
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]==0
    assert store.conn.execute('SELECT count(*) FROM monitoring_runs').fetchone()[0]==0
    assert store.conn.execute('SELECT count(*) FROM sync_cursors').fetchone()[0]==0


def test_mutated_receipt_out_of_order_and_changed_epoch_conflict(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);p=incoming(store,d,b,sequence=7)
    service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True);service.apply_page(p)
    for changed in (p.model_copy(update={'stream_epoch':'other'}),
        p.model_copy(update={'events':[p.events[0].model_copy(update={'id':str(uuid4())})]}),
        incoming(store,d,b,scope=p.scope_id,sequence=10,after=8)):
        with pytest.raises(ValueError):service.apply_page(changed)
    assert store.conn.execute('SELECT count(*) FROM content_items').fetchone()[0]==1


def test_resnapshot_new_epoch_merges_without_erasing_human_state(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);p=incoming(store,d,b,sequence=7)
    service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True);service.apply_page(p)
    store.conn.execute("UPDATE clip_candidates SET review_state='kept'")
    new=incoming(store,d,b,scope=p.scope_id,sequence=3).model_copy(update={'stream_epoch':'new-epoch'})
    service.apply_snapshot([new],p.scope_id,expected_epoch='epoch-one',expected_cursor=7)
    assert store.conn.execute('SELECT review_state FROM clip_candidates').fetchone()[0]=='kept'
    assert store.conn.execute('SELECT stream_epoch,cursor FROM sync_cursors').fetchone()[:]==('new-epoch',3)


def test_truncated_or_mixed_watermark_resnapshot_never_publishes_epoch(store):
    from clipintel.synchronization.service import SyncService
    d,b=setup_sync(store);first=incoming(store,d,b)
    service=SyncService(store,FixturePolicy(),lambda:NOW,fixture=True);service.apply_page(first)
    truncated=incoming(store,d,b,scope=first.scope_id).model_copy(update={'stream_epoch':'replacement','upper_watermark':99})
    with pytest.raises(ValueError):service.apply_snapshot([truncated],first.scope_id,expected_epoch='epoch-one',expected_cursor=1)
    assert store.conn.execute('SELECT stream_epoch,cursor FROM sync_cursors').fetchone()[:]==('epoch-one',1)
