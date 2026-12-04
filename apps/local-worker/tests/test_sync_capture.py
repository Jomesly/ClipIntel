"""Capture the final committed allowlist, not sensitive export snapshots."""
import json
from uuid import uuid4
import pytest
from clipintel.management.service import ManagementService
from clipintel.management.imports import ConfigurationIO
from clipintel.management.store import open_store


def epoch(store):
    row=store.conn.execute('SELECT epoch FROM sync_config_state WHERE owner_id=?',(store.owner_id,)).fetchone()
    return row[0] if row else 0


def test_crud_and_marker_commit_together_and_rollback_leaves_no_marker(store):
    manager=ManagementService(store)
    manager.create_creator({'display_name':'Fixture creator','notes':'private sentinel'})
    assert epoch(store)==1
    with pytest.raises(RuntimeError):
        with store.transaction():
            manager.create_group({'display_name':'rolled back'})
            raise RuntimeError('rollback')
    assert epoch(store)==1
    assert manager.list_entities('groups')['total']==0


def test_import_emits_one_final_marker_and_preview_emits_nothing(store,artifact_dir):
    from clipintel.synchronization.capture import capture_configuration
    m=ManagementService(store);creator=m.create_creator({'display_name':'original'})
    creator=m.update_entity('creators',creator['id'],{'display_name':'renamed'},creator['revision'])
    raw=json.dumps(ConfigurationIO(m).export_configuration()).encode()
    target=open_store(artifact_dir/'target.sqlite3',str(uuid4()))
    try:
        io=ConfigurationIO(ManagementService(target));before=epoch(target)
        preview=io.preview_import(raw,'json')
        assert preview['can_apply'] and epoch(target)==before
        io.apply_import(preview['id'],preview['digest'])
        assert epoch(target)==before+1
        snapshot=capture_configuration(target,epoch(target))
        record=next(r for chunk in snapshot.chunks for r in chunk.records if r['kind']=='creators')
        assert record['data']['revision']==2 and record['data']['display_name']=='renamed'
    finally:target.close()


def test_allowlist_shared_same_platform_and_concurrent_epoch_conflict(store):
    from clipintel.synchronization.capture import capture_configuration
    m=ManagementService(store);g=m.create_group({'display_name':'Shared group'})
    c=m.create_creator({'display_name':'Owner','notes':'DO-NOT-SYNC','group_ids':[g['id']]})
    p=m.create_platform({'display_name':'Dynamic fixture','adapter_key':'arbitrary'})
    for n in range(3):
        m.upsert_source({'platform_id':p['id'],'label':str(n),'url':f'https://example.com/{n}','creator_ids':[c['id']],'group_ids':[g['id']]})
    snapshot=capture_configuration(store,epoch(store))
    text=''.join(chunk.model_dump_json() for chunk in snapshot.chunks)
    assert 'DO-NOT-SYNC' not in text and 'notes' not in text and 'evidence_reference' not in text
    sources=[r for chunk in snapshot.chunks for r in chunk.records if r['kind']=='sources']
    assert len(sources)==3
    assert all(r['data']['creator_ids']==[c['id']] and r['data']['group_ids']==[g['id']] for r in sources)
    old=epoch(store);m.create_group({'display_name':'later'})
    with pytest.raises(ValueError):capture_configuration(store,old)


def test_mutators_and_restart_preserve_final_config_epoch(store):
    from clipintel.discovery.store import DiscoveryStore
    from test_discovery_migration import configured,bind,NOW
    m,source,_=configured(store)
    before=epoch(store)
    m.set_active('sources',source['id'],False,source['revision'])
    assert epoch(store)==before+1
    d=DiscoveryStore(store,provenance='fixture');bind(d,m.get('sources',source['id']))
    assert epoch(store)==before+2
    d.update_settings({'paused':False},1)
    assert epoch(store)==before+3
    reopened=open_store(store.path,store.owner_id)
    try:assert epoch(reopened)==before+3
    finally:reopened.close()


def test_chunk_rejects_unallowlisted_nested_data():
    from clipintel.synchronization.models import ConfigChunk
    with pytest.raises(ValueError):
        ConfigChunk(snapshot_id=str(uuid4()),owner_id=str(uuid4()),epoch=1,index=0,total=1,digest='a'*64,
            records=[{'kind':'creators','data':{'notes':'private'}}])


def test_snapshot_digest_matches_exact_typed_records(store):
    import hashlib
    from clipintel.synchronization.capture import capture_configuration
    from clipintel.synchronization.models import canonical
    ManagementService(store).create_group({'display_name':'Synthetic'})
    snapshot=capture_configuration(store,epoch(store))
    records=[record.model_dump(mode='json') for chunk in snapshot.chunks for record in chunk.records]
    assert snapshot.digest==hashlib.sha256(canonical(records)).hexdigest()


def test_monitor_mirror_has_explicit_local_account_binding_and_config_digest(store):
    from test_sync_apply import setup_sync,NOW
    from clipintel.synchronization.capture import capture_configuration
    d,b=setup_sync(store)
    snapshot=capture_configuration(store,epoch(store),fixture=True,now=NOW)
    records=[r for chunk in snapshot.chunks for r in chunk.records if r.kind=='monitor_accounts']
    assert len(records)==1
    value=records[0].data
    assert value.account_id==b['account_id'] and value.config_generation==d.configuration_generation(b['account_id'])
    assert value.binding_ids==[b['id']] and value.enabled and value.provenance=='fixture'
    assert value.policy_generation and value.policy_expires_at>NOW
    # Without a trusted fixture/policy boundary the provider account is not mirrored.
    blocked=capture_configuration(store,epoch(store),now=NOW)
    assert not any(r.kind=='monitor_accounts' for chunk in blocked.chunks for r in chunk.records)


def test_sync_preserves_full_existing_dynamic_platform_and_language_ranges(store):
    from clipintel.synchronization.capture import capture_configuration
    m=ManagementService(store)
    platform=m.create_platform({'display_name':'Dynamic namespace','adapter_key':'x'*80})
    creator=m.create_creator({'display_name':'Language fixture','language':'x'*40})
    snapshot=capture_configuration(store,epoch(store))
    data=[r.data for c in snapshot.chunks for r in c.records]
    assert any(getattr(r,'adapter_key',None)=='x'*80 for r in data)
    assert any(getattr(r,'language',None)=='x'*40 for r in data)
