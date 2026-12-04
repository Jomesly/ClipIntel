"""Catch destructive link edits, stale writes, unsafe URLs and moving storage labels."""
from datetime import datetime, timezone
import json
from uuid import uuid4
import pytest
from clipintel.management.service import ManagementService


def setup(service):
    p = service.create_platform({"display_name":"Fixture network"})
    a = service.create_creator({"display_name":"First fixture"})
    b = service.create_creator({"display_name":"Second fixture"})
    g = service.create_group({"display_name":"Group fixture"})
    return p,a,b,g


def test_arbitrary_platform_registration_and_same_platform_links(store):
    s = ManagementService(store)
    p,a,b,g = setup(s)
    sources = [s.upsert_source({"platform_id":p["id"],"label":f"Account {i}","url":f"https://example.com/Account{i}","creator_ids":[a["id"]]}) for i in range(3)]
    assert len(s.list_entities("sources")["items"]) == 3
    assert len({r["id"] for r in sources}) == 3
    assert all(r["capability"] == "manual-only" and r["canonical_id"] is None for r in sources)
    assert sources[0]["permissions"] == {"acquisition":"UNKNOWN", "usage":"UNKNOWN"}


def test_three_same_platform_links_and_shared_source_detach(store):
    s = ManagementService(store)
    p,a,b,g = setup(s)
    row = s.upsert_source({"platform_id":p["id"],"label":"Shared","url":"https://www.youtube.com/channel/FixtureABC/","creator_ids":[a["id"],b["id"]],"group_ids":[g["id"]]})
    duplicate = s.upsert_source({"platform_id":p["id"],"label":"Shared","url":"https://youtube.com/channel/FixtureABC","creator_ids":[a["id"]]}, expected_revision=row["revision"])
    assert duplicate["id"] == row["id"]
    assert set(duplicate["creator_ids"]) == {a["id"],b["id"]}
    row = s.detach_source(row["id"], "creator", a["id"], duplicate["revision"])
    assert row["creator_ids"] == [b["id"]] and row["group_ids"] == [g["id"]]
    assert s.list_entities("sources")["total"] == 1


def test_pause_rename_deactivate_preserve_history(store):
    s = ManagementService(store)
    p,a,b,g = setup(s)
    row = s.upsert_source({"platform_id":p["id"],"label":"Shared","url":"https://example.com/shared","creator_ids":[a["id"],b["id"]]})
    paused = s.set_active("creators",a["id"],False,a["revision"])
    assert s.get("sources",row["id"])["effective_enabled"] is True
    renamed = s.update_entity("creators",a["id"],{"display_name":"Renamed fixture"},paused["revision"])
    assert renamed["storage_label"] == a["storage_label"]
    s.deactivate("creators",a["id"],renamed["revision"])
    assert s.get("creators",a["id"])["deactivated_at"] is not None
    assert len(s.history("creators",a["id"])) == 4
    row = s.set_association(row["id"],"creator",b["id"],False,row["revision"])
    assert not row["effective_enabled"]
    assert len(row["creator_ids"]) == 2


def test_stale_revision_rejected(store):
    s = ManagementService(store)
    p,a,b,g = setup(s)
    s.update_entity("creators",a["id"],{"notes":"new"},1)
    with pytest.raises(Exception) as caught:
        s.update_entity("creators",a["id"],{"notes":"old"},1)
    assert caught.value.status == 409
    assert s.get("creators",a["id"])["notes"] == "new"


@pytest.mark.parametrize("url", ["file:///C:/private", "https://user:secret@example.com", "https://127.0.0.1/a", "https://example.com/?token=fixture-secret", "https://example.com/?X-Amz-Signature=fixture-secret", "https://example.com/#access_token=fixture-secret", "https://example.com/?unknown=value", "https://example.com/" + "a"*2050])
def test_token_query_fragment_rejected_and_redacted(store,url,caplog):
    s = ManagementService(store)
    p,a,b,g = setup(s)
    with pytest.raises(Exception) as caught:
        s.upsert_source({"platform_id":p["id"],"label":"Bad","url":url,"creator_ids":[a["id"]]})
    assert caught.value.status == 422
    assert "fixture-secret" not in str(caught.value) + caplog.text + json.dumps(s.history("creators",a["id"]))
    assert s.list_entities("sources")["total"] == 0


@pytest.mark.parametrize("name", ["CORE", "CON", "aux.txt", "name. ", "Cafe\u0301", "../escape"])
def test_group_independent_creator_storage_namespace_collision(store,name):
    s = ManagementService(store)
    g = s.create_group({"display_name":name})
    a = s.create_creator({"display_name":name})
    assert g["storage_label"].casefold() != a["storage_label"].casefold()
    assert not any(c in a["storage_label"] for c in '/\\:')
    old = a["storage_label"]
    a = s.update_entity("creators",a["id"],{"display_name":"A different name"},1)
    assert a["storage_label"] == old
    assert s.storage_destination(a["id"], datetime(2026,11,27,16,1,tzinfo=timezone.utc),"Verify") == f"{old}/2026-11-28/Verify"


def test_memberships_primary_group_and_permission_history(store):
    s = ManagementService(store)
    p,a,b,g = setup(s)
    a = s.update_entity("creators",a["id"],{"group_ids":[g["id"]],"primary_storage_group_id":g["id"]},1)
    assert s.storage_destination(a["id"],datetime(2026,11,27,15,59,tzinfo=timezone.utc),"Approved") == "Group fixture/2026-11-27/Approved"
    row = s.upsert_source({"platform_id":p["id"],"label":"Owned by group","url":"https://example.com/group","group_ids":[g["id"]]})
    row = s.add_permission(row["id"],{"kind":"usage","status":"VERIFIED","mechanism":"written grant","scope":"fixture test only","evidence_reference":"Fixture grant 1","checked_at":"2026-11-28T00:00:00Z"},1)
    assert row["permissions"]["usage"] == "VERIFIED"
    assert row["permissions"]["acquisition"] == "UNKNOWN"
    row = s.add_permission(row["id"],{"kind":"usage","status":"DENIED","checked_at":"2026-11-28T01:00:00Z"},row["revision"])
    assert row["permissions"]["usage"] == "DENIED"
    assert len(row["permission_evidence"]) == 2
    with pytest.raises(Exception) as caught:
        s.update_entity("creators",a["id"],{"group_ids":[]},a["revision"])
    assert caught.value.status == 422


def test_unsafe_url_rejected_without_request_and_case_preserved(store,monkeypatch):
    import socket
    def forbidden(*args,**kwargs):
        pytest.fail("Management must not resolve or contact a source")
    monkeypatch.setattr(socket,"getaddrinfo",forbidden)
    s = ManagementService(store)
    p,a,b,g = setup(s)
    for suffix in ("Case", "case"):
        s.upsert_source({"platform_id":p["id"],"label":suffix,"url":f"https://example.com/{suffix}","creator_ids":[a["id"]]})
    assert s.list_entities("sources")["total"] == 2
    with pytest.raises(Exception) as caught:
        s.upsert_source({"platform_id":p["id"],"label":"Bad","url":"javascript:alert(1)","creator_ids":[a["id"]]})
    assert caught.value.status == 422


def test_source_pages_filter_by_current_association(store):
    s = ManagementService(store)
    p,a,b,g = setup(s)
    r=s.upsert_source({'platform_id':p['id'],'label':'Attached','url':'https://example.com/a','creator_ids':[a['id']]})
    s.upsert_source({'platform_id':p['id'],'label':'Group only','url':'https://example.com/g','group_ids':[g['id']]})
    assert s.list_entities('sources',creator_id=a['id'])['total']==1
    assert s.list_entities('sources',group_id=g['id'])['total']==1
    assert s.list_entities('sources',creator_id=b['id'])['total']==0
    s.detach_source(r['id'],'creator',a['id'],1)
    assert s.list_entities('sources',creator_id=a['id'])['total']==0


def test_membership_pause_gates_only_its_creator_path(store):
    s=ManagementService(store)
    p,a,b,g=setup(s)
    a=s.update_entity('creators',a['id'],{'group_ids':[g['id']]},a['revision'])
    row=s.upsert_source({'platform_id':p['id'],'label':'Grouped','url':'https://example.com/grouped','creator_ids':[a['id']]})
    a=s.set_membership(a['id'],g['id'],False,a['revision'])
    assert not s.get('sources',row['id'])['effective_enabled']
    row=s.set_association(row['id'],'creator',b['id'],True,row['revision'])
    assert row['effective_enabled']


def test_many_to_many_memberships_and_sources_beyond_one_page(store):
    s=ManagementService(store)
    p,a,b,g=setup(s)
    second=s.create_group({'display_name':'Second fixture group'})
    a=s.update_entity('creators',a['id'],{'group_ids':[g['id'],second['id']],'primary_storage_group_id':second['id']},1)
    b=s.update_entity('creators',b['id'],{'group_ids':[g['id']]},1)
    assert set(a['group_ids'])=={g['id'],second['id']}
    assert b['group_ids']==[g['id']]
    with store.transaction():
        for i in range(101):
            s.upsert_source({'platform_id':p['id'],'label':f'Paged fixture {i}','url':f'https://example.com/paged/{i}','creator_ids':[a['id'],b['id']]})
    pages=[s.list_entities('sources',limit=50,offset=offset,creator_id=a['id']) for offset in (0,50,100)]
    assert [len(page['items']) for page in pages]==[50,50,1]
    assert {page['total'] for page in pages}=={101}
    assert len({row['id'] for page in pages for row in page['items']})==101
    assert s.storage_destination(a['id'],datetime(2026,11,27,16,0,tzinfo=timezone.utc),'Verify')=='Second fixture group/2026-11-28/Verify'


def test_shared_source_edit_retains_deactivated_owner_without_reactivation(store):
    s=ManagementService(store)
    p,a,b,g=setup(s)
    row=s.upsert_source({'platform_id':p['id'],'label':'Shared before','url':'https://example.com/shared-edit','creator_ids':[a['id'],b['id']]})
    s.deactivate('creators',a['id'],a['revision'])
    row=s.update_entity('sources',row['id'],{'label':'Shared after'},row['revision'])
    assert row['label']=='Shared after' and row['effective_enabled']
    assert set(row['creator_ids'])=={a['id'],b['id']}
    assert s.get('creators',a['id'])['deactivated_at'] is not None
    dead=s.create_creator({'display_name':'New deactivated fixture'})
    s.deactivate('creators',dead['id'],dead['revision'])
    with pytest.raises(Exception) as error:
        s.update_entity('sources',row['id'],{'creator_ids':row['creator_ids']+[dead['id']]},row['revision'])
    assert error.value.status==422
