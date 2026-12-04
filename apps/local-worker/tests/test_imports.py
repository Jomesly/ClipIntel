import json
from uuid import uuid4
import pytest
from clipintel.management.service import ManagementService
from clipintel.management.store import open_store
from clipintel.management.imports import ConfigurationIO


def configured(store):
    s = ManagementService(store)
    p = s.create_platform({'display_name':'Fixture arbitrary platform'})
    g = s.create_group({'display_name':'Fixture group'})
    a = s.create_creator({'display_name':'Fixture creator','aliases':['one','semi;colon'], 'group_ids':[g['id']]})
    for i in range(3):
        r = s.upsert_source({'platform_id':p['id'],'label':f'Fixture {i}','url':f'https://example.com/{i}','creator_ids':[a['id']],'group_ids':[g['id']]})
    s.add_permission(r['id'],{'kind':'usage','status':'VERIFIED','mechanism':'written','scope':'fixture only','evidence_reference':'Grant 1','checked_at':'2026-11-27T00:00:00Z'},r['revision'])
    return ConfigurationIO(s)


@pytest.mark.parametrize('format',['json','csv'])
def test_csv_json_roundtrip_multiple_sources(store,artifact_dir,format):
    io = configured(store)
    exported = io.export_configuration()
    raw = json.dumps(exported).encode() if format=='json' else io.export_csv().encode()
    target = open_store(artifact_dir/'restored.sqlite3',str(uuid4()))
    other = ConfigurationIO(ManagementService(target))
    preview = other.preview_import(raw,format)
    assert preview['errors'] == [] and preview['can_apply']
    assert other.service.list_entities('sources')['total'] == 0
    result = other.apply_import(preview['id'],preview['digest'])
    assert result['applied'] == 14  # Six entities, seven relationships, one evidence record.
    restored = other.export_configuration()
    assert restored['creators'] == exported['creators']
    assert restored['sources'] == exported['sources']
    assert restored['permission_evidence'] == exported['permission_evidence']
    assert restored['memberships'] == exported['memberships']
    assert restored['associations'] == exported['associations']
    target.close()


def test_invalid_preview_no_writes(store):
    io = configured(store)
    before = list(store.conn.iterdump())
    config = io.export_configuration()
    config['sources'][0]['url'] = 'https://example.com/?token=fixture-secret'
    config['creators'][0]['display_name'] = ''
    preview = io.preview_import(json.dumps(config).encode(),'json',duplicate_policy='merge')
    assert len(preview['errors']) >= 2
    assert not preview['can_apply']
    assert 'fixture-secret' not in json.dumps(preview)
    with pytest.raises(Exception):
        io.apply_import(preview['id'],preview['digest'])
    assert list(store.conn.iterdump()) == before


def test_preview_expired_or_stale_rejected(store):
    io = configured(store)
    data = json.dumps(io.export_configuration()).encode()
    preview = io.preview_import(data,'json',duplicate_policy='merge')
    io.previews[preview['id']]['expires'] = 0
    with pytest.raises(Exception) as err:
        io.apply_import(preview['id'],preview['digest'])
    assert err.value.status == 409
    preview = io.preview_import(data,'json',duplicate_policy='merge')
    io.service.create_group({'display_name':'Changed after preview'})
    before = list(store.conn.iterdump())
    with pytest.raises(Exception) as err:
        io.apply_import(preview['id'],preview['digest'])
    assert err.value.status == 409
    assert list(store.conn.iterdump()) == before


def test_duplicate_preview_requires_resolution(store):
    io = configured(store)
    raw = json.dumps(io.export_configuration()).encode()
    preview = io.preview_import(raw,'json')
    assert preview['duplicates'] and not preview['can_apply']
    preview = io.preview_import(raw,'json',duplicate_policy='merge')
    assert preview['can_apply'] and preview['duplicates']
    io.apply_import(preview['id'],preview['digest'])
    assert io.service.list_entities('sources')['total'] == 3
    with pytest.raises(Exception):
        io.apply_import(preview['id'],preview['digest'])


def test_csv_formula_neutralized(store):
    io = configured(store)
    a = io.service.create_creator({'display_name':'=HYPERLINK("bad")','notes':'\t+cmd','aliases':["'literal"]})
    csv = io.export_csv()
    assert "'=HYPERLINK" in csv
    assert "'+cmd" in csv
    assert io.export_configuration()['creators'][-1]['display_name'] == a['display_name']


def test_import_size_and_row_bounds(store):
    io = configured(store)
    for raw in (b'x'*5_000_001, json.dumps({'schema_version':1,'groups':[{}]*10001}).encode()):
        with pytest.raises(Exception) as err:
            io.preview_import(raw,'json')
        assert err.value.status == 413
    preview = io.preview_import(b'{"schema_version":99}','json')
    assert not preview['can_apply'] and preview['errors']


def test_bad_digest_cannot_confirm_and_atomic_fk_failure(store):
    io = configured(store)
    preview = io.preview_import(json.dumps(io.export_configuration()).encode(),'json',duplicate_policy='merge')
    with pytest.raises(Exception) as err:
        io.apply_import(preview['id'],'wrong')
    assert err.value.status == 409
    config = io.export_configuration()
    config['sources'][0]['creator_ids'] = [str(uuid4())]
    preview = io.preview_import(json.dumps(config).encode(),'json',duplicate_policy='merge')
    assert not preview['can_apply']


def test_documented_csv_template_previews_and_applies(store):
    from pathlib import Path
    io=ConfigurationIO(ManagementService(store))
    raw=(Path(__file__).resolve().parents[3]/'docs/phase-1/import-template.csv').read_bytes()
    preview=io.preview_import(raw,'csv')
    assert preview['errors']==[],preview
    io.apply_import(preview['id'],preview['digest'])
    assert io.service.list_entities('sources')['total']==1


@pytest.mark.parametrize('scenario',['deactivated_group','deactivated_platform','detached_source','long_collision'])
def test_export_restores_every_supported_lifecycle(store,artifact_dir,scenario):
    io=configured(store)
    if scenario=='long_collision':
        io.service.create_group({'display_name':'A'*120})
        io.service.create_group({'display_name':'A'*120})
    elif scenario=='detached_source':
        row=io.service.list_entities('sources')['items'][0]
        for kind,ids in [('creator',row['creator_ids']),('group',row['group_ids'])]:
            for entity_id in ids:
                row=io.service.detach_source(row['id'],kind,entity_id,row['revision'])
    else:
        kind='groups' if scenario=='deactivated_group' else 'platforms'
        row=io.service.list_entities(kind)['items'][0]
        io.service.deactivate(kind,row['id'],row['revision'])
    exported=io.export_configuration()
    target=open_store(artifact_dir/'lifecycle-restored.sqlite3',str(uuid4()))
    try:
        other=ConfigurationIO(ManagementService(target))
        preview=other.preview_import(json.dumps(exported).encode(),'json')
        assert preview['can_apply'],preview['errors']
        other.apply_import(preview['id'],preview['digest'])
        assert other.export_configuration()==exported
    finally:
        target.close()


def test_malformed_identifiers_collect_all_row_errors(store):
    io=ConfigurationIO(ManagementService(store))
    preview=io.preview_import(json.dumps({'schema_version':1,'groups':[{'id':3,'display_name':'Malformed'},{'id':{},'display_name':'Also malformed'}]}).encode(),'json')
    assert len(preview['errors'])==2 and not preview['can_apply']
    assert io.service.list_entities('groups')['total']==0


def test_evidence_only_import_is_visible_revisioned_and_preserves_newer_denial(store):
    io=configured(store)
    row=io.service.list_entities('sources')['items'][0]
    row=io.service.add_permission(row['id'],{'kind':'usage','status':'DENIED','checked_at':'2026-11-28T00:00:00Z'},row['revision'])
    prior_history=io.service.history('sources',row['id'])
    raw=json.dumps({'schema_version':1,'permission_evidence':[{'id':str(uuid4()),'revision':1,'source_id':row['id'],'kind':'usage','status':'VERIFIED','mechanism':'written','scope':'fixture only','evidence_reference':'Earlier grant','checked_at':'2026-11-27T00:00:00Z'}]}).encode()
    preview=io.preview_import(raw,'json')
    assert preview['count']==1
    assert preview['duplicates'] and not preview['can_apply']
    preview=io.preview_import(raw,'json',duplicate_policy='merge')
    assert preview['can_apply']
    result=io.apply_import(preview['id'],preview['digest'])
    assert result['applied']==1
    current=io.service.get('sources',row['id'])
    assert current['revision']>row['revision']
    assert len(io.service.history('sources',row['id']))>len(prior_history)
    assert current['permissions']['usage']=='DENIED'


def test_unchanged_csv_merges_back_with_nullable_relationship_history(store):
    io=configured(store)
    before=io.export_configuration()
    preview=io.preview_import(io.export_csv().encode(),'csv',duplicate_policy='merge')
    assert preview['can_apply'],preview['errors']
    io.apply_import(preview['id'],preview['digest'])
    after=io.export_configuration()
    assert after['memberships']==before['memberships']
    assert after['associations']==before['associations']
