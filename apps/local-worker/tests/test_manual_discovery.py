"""User-owned offline manual intake, real SQLite transactions and restart."""
from datetime import datetime, timedelta, timezone
import json
import socket
from uuid import uuid4

import pytest

from clipintel.discovery.store import DiscoveryStore
from clipintel.management.errors import ManagementError
from clipintel.management.imports import ConfigurationIO
from clipintel.management.service import ManagementService
from clipintel.management.store import open_store


NOW = datetime(2026, 11, 29, 15, 59, 59, tzinfo=timezone.utc)


def service(store, fixture=False):
    from clipintel.discovery.manual import ManualDiscoveryService
    return ManualDiscoveryService(DiscoveryStore(store, provenance="fixture" if fixture else "provider"))


def setup(store):
    manager = ManagementService(store)
    creator = manager.create_creator({"display_name": "Manual fixture creator"})
    group = manager.create_group({"display_name": "Manual fixture group"})
    platform = manager.create_platform({"display_name": "Any configurable platform"})
    source = manager.upsert_source({"platform_id": platform["id"], "label": "Shared fixture", "url": "https://example.com/channel", "group_ids": [group["id"]]})
    return manager, creator, group, platform, source


def test_create_group_only_and_independent_links_without_network_or_provider(store, monkeypatch):
    manager, creator, group, platform, source = setup(store)
    before = ConfigurationIO(manager).export_configuration()
    def no_network(*args, **kwargs):
        pytest.fail("Manual intake must remain offline")
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    s = service(store)
    grouped = s.create({"url": "https://example.com/Video", "source_id": source["id"], "group_ids": [group["id"]]}, "group-only", NOW)
    independent = s.create({"url": "https://example.com/Other", "creator_ids": [creator["id"]]}, "independent", NOW)
    assert grouped["group_ids"] == [group["id"]]
    assert grouped["creator_ids"] == []
    assert grouped["platform_id"] == platform["id"]
    assert independent["creator_ids"] == [creator["id"]]
    assert independent["group_ids"] == []
    assert grouped["selection_state"] == "none" and grouped["segments"] == []
    assert grouped["acquisition_status"] == grouped["usage_status"] == "UNKNOWN"
    assert grouped["origin"] == "user" and grouped["fixture"] is False
    assert s.list()["total"] == 2
    assert store.conn.execute("SELECT count(*) FROM provider_accounts").fetchone()[0] == 0
    assert store.conn.execute("SELECT count(*) FROM processing_jobs").fetchone()[0] == 0
    assert ConfigurationIO(manager).export_configuration() == before


def test_three_same_platform_links_and_durable_alias_selection_dedup(store):
    _, creator, _, platform, _ = setup(store)
    s = service(store)
    for i in range(3):
        s.create({"url": f"https://youtu.be/Video{i}", "platform_id": platform["id"], "creator_ids": [creator["id"]]}, f"video-{i}", NOW)
    first = s.create({"url": "https://youtu.be/Video0?t=30", "platform_id": platform["id"], "creator_ids": [creator["id"]]}, "bookmark", NOW)
    duplicate = s.create({"url": "https://www.youtube.com/shorts/Video0", "start_ms": 30000, "platform_id": platform["id"], "creator_ids": [creator["id"]]}, "same-bookmark", NOW + timedelta(days=1))
    assert first["id"] == duplicate["id"]
    assert len(duplicate["segments"]) == 1
    assert duplicate["segments"][0]["start_ms"] == 30000
    assert duplicate["selection_state"] == "start-only"
    assert duplicate["segments"][0]["selection_method"] == "user-url"
    assert s.list()["total"] == 3


def test_distinct_segments_share_link_without_false_provider_candidate(store):
    s = service(store)
    first = s.create({"url": "https://youtu.be/Video1", "start_ms": 0, "end_ms": 30000}, "segment-one", NOW)
    second = s.create({"url": "https://youtube.com/live/Video1", "start_ms": 40000, "end_ms": 60000}, "segment-two", NOW)
    assert first["id"] == second["id"]
    assert second["selection_state"] == "multiple"
    assert [(r["start_ms"], r["end_ms"]) for r in second["segments"]] == [(0, 30000), (40000, 60000)]
    assert second["revision"] == 2
    assert store.conn.execute("SELECT count(*) FROM clip_candidates").fetchone()[0] == 0


@pytest.mark.parametrize("change", [
    {"title": "Different"}, {"notes": "Different"}, {"priority": "high"},
])
def test_duplicate_selection_never_silently_overwrites_metadata(store, change):
    s = service(store)
    original = {"url": "https://example.com/Video", "title": "User title"}
    first = s.create(original, "first", NOW)
    with pytest.raises(ManagementError) as caught:
        s.create(original | change, "second", NOW)
    assert caught.value.status == 409
    assert s.get(first["id"])["title"] == "User title"
    assert store.conn.execute("SELECT count(*) FROM manual_operations").fetchone()[0] == 1


def test_idempotency_replays_original_result_after_restart_without_time_change(artifact_dir):
    owner, path = str(uuid4()), artifact_dir / "manual.sqlite3"
    db = open_store(path, owner)
    s = service(db, fixture=True)
    first = s.create({"url": "https://youtu.be/Video1", "start_ms": 0}, "durable-key", NOW)
    db.close()
    db = open_store(path, owner)
    try:
        s = service(db)
        replay = s.create({"url": "https://youtu.be/Video1", "start_ms": 0}, "durable-key", NOW + timedelta(days=10))
        assert replay == first
        persisted = s.get(first["id"])
        assert persisted["origin"] == "fixture" and persisted["fixture"] is True
        assert persisted["segments"][0]["origin"] == "fixture"
        assert persisted["discovery_date"] == "2026-11-29"
        assert persisted["discovery_time"] == "235959"
        assert persisted["discovered_at"] == "2026-11-29T15:59:59.000000+00:00"
        assert len(persisted["segments"]) == 1
        with pytest.raises(ManagementError) as caught:
            s.create({"url": "https://youtu.be/Video2", "start_ms": 0}, "durable-key", NOW)
        assert caught.value.status == 409
    finally:
        db.close()


def test_revision_update_preserves_discovery_event_and_association_history(store):
    manager, creator, group, _, _ = setup(store)
    s = service(store)
    first = s.create({"url": "https://example.com/Video", "creator_ids": [creator["id"]]}, "create", NOW)
    updated = s.update(first["id"], {"title": "Reviewed", "group_ids": [group["id"]]}, 1, NOW + timedelta(days=2))
    assert updated["revision"] == 2 and updated["title"] == "Reviewed"
    assert updated["discovered_at"] == first["discovered_at"]
    assert updated["discovery_date"] == "2026-11-29"
    manager.update_entity("creators", creator["id"], {"display_name": "Renamed"}, 1)
    assert s.get(first["id"])["creator_ids"] == [creator["id"]]
    assert s.get(first["id"])["group_ids"] == [group["id"]]
    with pytest.raises(ManagementError) as caught:
        s.update(first["id"], {"notes": "Stale edit"}, 1, NOW)
    assert caught.value.status == 409
    assert store.conn.execute("SELECT count(*) FROM audit_logs WHERE entity_id=?", (first["id"],)).fetchone()[0] == 2


def test_segment_operation_replay_precedes_expected_revision_check(store):
    s = service(store)
    first = s.create({"url": "https://example.com/Video"}, "create", NOW)
    operation = {"expected_link_revision": 1, "start_ms": 0, "end_ms": 30000}
    added = s.add_segment(first["id"], operation, "selection-key", NOW)
    assert added["revision"] == 2 and len(added["segments"]) == 1
    assert s.add_segment(first["id"], operation, "selection-key", NOW + timedelta(days=1)) == added
    with pytest.raises(ManagementError) as caught:
        s.add_segment(first["id"], operation | {"end_ms": 40000}, "selection-key", NOW)
    assert caught.value.status == 409
    with pytest.raises(ManagementError) as caught:
        s.add_segment(first["id"], operation | {"start_ms": 1}, "new-key", NOW)
    assert caught.value.status == 409
    duplicate = s.add_segment(first["id"], operation | {"expected_link_revision": 2}, "duplicate-key", NOW)
    assert duplicate["revision"] == 2 and len(duplicate["segments"]) == 1


def test_manual_owner_isolation_and_same_owner_source_platform_consistency(store, artifact_dir):
    _, creator, _, platform, source = setup(store)
    s = service(store)
    record = s.create({"url": "https://example.com/Video", "creator_ids": [creator["id"]]}, "owner-key", NOW)
    other = open_store(store.path, str(uuid4()))
    try:
        foreign = service(other)
        with pytest.raises(ManagementError) as caught:
            foreign.get(record["id"])
        assert caught.value.status == 404
        with pytest.raises(ManagementError) as caught:
            foreign.create({"url": "https://example.com/Other", "creator_ids": [creator["id"]]}, "foreign", NOW)
        assert caught.value.status == 403
        assert foreign.list()["total"] == 0
    finally:
        other.close()
    second = ManagementService(store).create_platform({"display_name": "Different source platform"})
    with pytest.raises(ManagementError) as caught:
        s.create({"url": "https://example.com/Other", "platform_id": second["id"], "source_id": source["id"]}, "mismatch", NOW)
    assert caught.value.status == 422
    assert s.list()["total"] == 1


def test_keyset_pagination_scopes_cursors_to_owner_and_filters(store):
    _, creator, group, _, _ = setup(store)
    s = service(store)
    for i in range(3):
        s.create({"url": f"https://example.com/Video{i}", "creator_ids": [creator["id"]], "group_ids": [group["id"]]}, str(i), NOW + timedelta(seconds=i))
    first = s.list(limit=2, creator_id=creator["id"])
    assert first["total"] == 3 and len(first["items"]) == 2 and first["next_cursor"]
    second = s.list(limit=2, creator_id=creator["id"], cursor=first["next_cursor"])
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    assert len({r["id"] for r in first["items"] + second["items"]}) == 3
    for kwargs in ({"group_id": group["id"]}, {}, {"creator_id": str(uuid4())}):
        with pytest.raises(ManagementError) as caught:
            s.list(limit=2, cursor=first["next_cursor"], **kwargs)
        assert caught.value.status == 422


@pytest.mark.parametrize("data", [
    {"url": "https://example.com/Video", "origin": "user"},
    {"url": "https://example.com/Video", "fixture": False},
    {"url": "https://example.com/Video", "provider_title": "Injected"},
    {"url": "https://example.com/Video", "start_ms": False},
    {"url": "https://example.com/Video", "end_ms": 1000},
    {"url": "https://example.com/Video", "start_ms": 1.5},
    {"url": "https://example.com/Video", "start_ms": 0, "end_ms": 0},
    {"url": "https://example.com/Video", "notes": "control\u0000secret"},
    {"url": "https://example.com/?token=fixture-secret"},
])
def test_untrusted_or_invalid_manual_input_does_not_persist(store, data, caplog):
    with pytest.raises(ManagementError) as caught:
        service(store).create(data, "invalid", NOW)
    assert caught.value.status == 422
    assert "fixture-secret" not in str(caught.value) + caplog.text
    assert store.conn.execute("SELECT count(*) FROM manual_links").fetchone()[0] == 0


@pytest.mark.parametrize("key", ["", "x"*201, "line\nbreak", " leading-space"])
def test_invalid_operation_keys_leave_no_records(store, key):
    with pytest.raises(ManagementError) as caught:
        service(store).create({"url": "https://example.com/Video"}, key, NOW)
    assert caught.value.status == 422
    assert store.conn.execute("SELECT count(*) FROM manual_links").fetchone()[0] == 0


def test_different_video_edit_does_not_move_existing_timestamps(store):
    s = service(store)
    first = s.create({"url": "https://youtu.be/Video1", "start_ms": 0, "end_ms": 30000}, "create", NOW)
    alias = s.update(first["id"], {"url": "https://youtube.com/watch?v=Video1"}, first["revision"], NOW)
    with pytest.raises(ManagementError) as caught:
        s.update(first["id"], {"url": "https://youtu.be/Video2"}, alias["revision"], NOW)
    assert caught.value.status == 409 and caught.value.code == "selection_conflict"
    assert s.get(first["id"])["canonical_identity"] == "youtube:Video1"


def test_url_edit_link_only_updates_identity_without_refreshing_discovery_time(store):
    s = service(store)
    first = s.create({"url": "https://youtu.be/Video1", "title": "Independently typed title"}, "create", NOW)
    result = s.update(first["id"], {"url": "https://youtu.be/Video2"}, 1, NOW + timedelta(days=1))
    assert result["canonical_identity"] == "youtube:Video2"
    assert result["title"] == "Independently typed title"
    assert result["discovered_at"] == first["discovered_at"]
    assert result["segments"] == []
    assert store.conn.execute("SELECT count(*) FROM manual_content_references").fetchone()[0] == 0


def test_manual_remains_usable_with_expired_unreadable_provider_graph(store):
    from test_discovery_migration import configured, bind
    manager, source, _ = configured(store)
    discovery = DiscoveryStore(store)
    bind(discovery, source)
    s = service(store)
    row = s.create({"url": "https://example.com/Video", "notes": "Human input"}, "expired-provider", NOW + timedelta(days=31))
    assert s.get(row["id"])["notes"] == "Human input"
    assert s.list()["total"] == 1


def test_capacity_rejection_is_atomic_and_never_deletes(store, monkeypatch):
    s = service(store)
    first = s.create({"url": "https://example.com/First"}, "first", NOW)
    def full(*args, **kwargs):
        raise ManagementError(409, "storage_reserve", "Full")
    monkeypatch.setattr(s.discovery, "capacity", full)
    with pytest.raises(ManagementError) as caught:
        s.create({"url": "https://example.com/Second"}, "second", NOW)
    assert caught.value.code == "storage_reserve"
    assert s.get(first["id"])["url"] == "https://example.com/First"
    assert s.list()["total"] == 1


def test_explicit_segment_does_not_conflict_with_original_url_bookmark(store):
    s = service(store)
    first = s.create({"url": "https://youtube.com/watch?v=Video1&t=30"}, "bookmark", NOW)
    result = s.add_segment(first["id"], {"expected_link_revision": 1, "start_ms": 60000, "end_ms": 90000}, "explicit-selection", NOW)
    assert [(row["start_ms"], row["end_ms"]) for row in result["segments"]] == [(30000, None), (60000, 90000)]
    assert result["segments"][1]["selection_method"] == "human-selected"


def test_durable_create_replay_survives_reference_deactivation(store):
    manager, creator, _, _, _ = setup(store)
    s = service(store)
    data = {"url": "https://example.com/Video", "creator_ids": [creator["id"]]}
    first = s.create(data, "durable", NOW)
    manager.deactivate("creators", creator["id"], creator["revision"])
    assert s.create(data, "durable", NOW + timedelta(days=1)) == first
    assert s.list()["total"] == 1


def test_edit_preserves_existing_deactivated_associations_without_reactivation(store):
    manager, creator, _, _, _ = setup(store)
    s = service(store)
    first = s.create({"url": "https://example.com/Video", "creator_ids": [creator["id"]]}, "create", NOW)
    manager.deactivate("creators", creator["id"], creator["revision"])
    updated = s.update(first["id"], {"notes": "Historical review"}, first["revision"], NOW)
    assert updated["creator_ids"] == [creator["id"]]
    assert updated["notes"] == "Historical review"
    assert manager.get("creators", creator["id"])["deactivated_at"] is not None


def test_url_edits_detach_provider_reference_without_exposing_provider_fields(store):
    from test_discovery_migration import configured, bind
    _, source, _ = configured(store)
    account = bind(DiscoveryStore(store), source)["account_id"]
    content_id = str(uuid4())
    store.conn.execute("INSERT INTO content_items(id,owner_id,account_id,adapter_namespace,provider_content_id,url,title,discovered_at,discovery_date,discovery_time,acquired_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (content_id, store.owner_id, account, "twitch", "ProviderFixture", "https://example.com/Video", "Provider title must never hydrate", NOW.isoformat(), "2026-11-29", "235959", NOW.isoformat(), (NOW+timedelta(hours=1)).isoformat(), "fixture"))
    s = service(store)
    first = s.create({"url": "https://example.com/Video", "title": "Independently typed"}, "create", NOW)
    assert store.conn.execute("SELECT count(*) FROM manual_content_references").fetchone()[0] == 0
    store.conn.execute("INSERT INTO manual_content_references(owner_id,link_id,content_id) VALUES(?,?,?)", (store.owner_id, first["id"], content_id))
    assert "Provider title" not in json.dumps(s.get(first["id"]))
    updated = s.update(first["id"], {"url": "https://example.com/Other"}, 1, NOW)
    assert updated["title"] == "Independently typed"
    assert store.conn.execute("SELECT count(*) FROM manual_content_references").fetchone()[0] == 0


def test_operation_failure_rolls_back_link_and_associations(store, monkeypatch):
    _, creator, _, _, _ = setup(store)
    s = service(store)
    def fail(*args, **kwargs):
        raise RuntimeError("simulated interrupted operation")
    monkeypatch.setattr(s, "_record_operation", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        s.create({"url": "https://example.com/Video", "creator_ids": [creator["id"]], "start_ms": 0}, "operation", NOW)
    for table in ("manual_links", "manual_segments", "manual_link_creators", "manual_operations"):
        assert store.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
