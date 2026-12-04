"""Real authenticated loopback middleware and manual-link HTTP contracts."""
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from clipintel.api import create_app
from test_manual_discovery import NOW


BASE = "/api/v1/discovery/manual/links"


@pytest.fixture
def manual_client(artifact_dir):
    config = {"data_dir": artifact_dir, "owner_id": str(uuid4()), "api_origin": "http://127.0.0.1:8877", "web_origin": "http://127.0.0.1:3117", "discovery_clock": lambda: NOW}
    app = create_app(config)
    c = TestClient(app, base_url=config["api_origin"])
    c.headers["Origin"] = config["web_origin"]
    bootstrap = json.loads((artifact_dir / "bootstrap.json").read_text(encoding="utf-8"))["token"]
    unlocked = c.post("/api/v1/session/bootstrap", json={"token": bootstrap})
    assert unlocked.status_code == 200
    c.headers["X-CSRF-Token"] = unlocked.json()["csrf_token"]
    yield app, c
    c.close()


def post(c, payload=None, key="fixture-operation"):
    return c.post(BASE, json=payload or {"url": "https://youtu.be/VideoFixture"}, headers={"Idempotency-Key": key})


def test_manual_api_works_with_missing_provider_credentials_and_zero_network(manual_client, monkeypatch):
    import socket
    def no_network(*args, **kwargs):
        pytest.fail("Manual API must not contact a provider")
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    app, c = manual_client
    assert not app.state.discovery.secret_store.status()["configured"]
    created = post(c)
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["segments"] == [] and row["selection_state"] == "none"
    assert row["origin"] == "user" and row["fixture"] is False
    assert row["acquisition_status"] == row["usage_status"] == "UNKNOWN"
    assert c.get(BASE).json()["total"] == 1
    assert c.get(BASE + "/" + row["id"]).json() == row
    assert post(c).json() == row


def test_revision_patch_and_segment_idempotency_are_exposed(manual_client):
    _, c = manual_client
    created = post(c).json()
    path = BASE + "/" + created["id"]
    updated = c.patch(path, json={"expected_revision": 1, "patch": {"notes": "Human review"}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["revision"] == 2
    assert c.patch(path, json={"expected_revision": 1, "patch": {"notes": "Stale"}}).status_code == 409
    data = {"expected_link_revision": 2, "start_ms": 0, "end_ms": 30000}
    segment = c.post(path + "/segments", json=data, headers={"Idempotency-Key": "segment-key"})
    assert segment.status_code == 201, segment.text
    assert segment.json()["segments"][0]["start_ms"] == 0
    assert segment.json()["revision"] == 3
    assert c.post(path + "/segments", json=data, headers={"Idempotency-Key": "segment-key"}).json() == segment.json()
    assert c.post(path + "/segments", json=data | {"end_ms": 40000}, headers={"Idempotency-Key": "segment-key"}).status_code == 409
    assert c.post(path + "/segments", json=data).status_code == 422


@pytest.mark.parametrize("extra", [{"origin": "user"}, {"fixture": False}, {"provider_title": "Copied"}, {"acquisition_status": "VERIFIED"}])
def test_client_cannot_forge_authorship_or_rights(manual_client, extra):
    _, c = manual_client
    result = post(c, {"url": "https://youtu.be/VideoFixture"} | extra)
    assert result.status_code == 422
    assert c.get(BASE).json()["total"] == 0


def test_request_keys_limits_filters_and_secret_errors(manual_client):
    _, c = manual_client
    assert c.post(BASE, json={"url": "https://example.com/Video"}).status_code == 422
    assert post(c, key="x"*201).status_code == 422
    assert c.get(BASE + "?limit=201").status_code == 422
    assert c.get(BASE + "?cursor=bad").status_code == 422
    assert c.get(BASE + "/not-a-uuid").status_code == 422
    assert c.get(BASE + "/" + str(uuid4())).status_code == 404
    bad = post(c, {"url": "https://example.com/?token=fixture-secret"})
    assert bad.status_code == 422 and "fixture-secret" not in bad.text


def test_manual_routes_keep_host_origin_csrf_and_session_guards(manual_client):
    _, c = manual_client
    assert c.post(BASE, json={"url": "https://example.com/Video"}, headers={"Idempotency-Key": "key", "X-CSRF-Token": "bad"}).status_code == 403
    assert c.get(BASE, headers={"Host": "evil.example"}).status_code == 403
    assert c.get(BASE, headers={"Origin": "https://evil.example"}).status_code == 403
    c.cookies.clear()
    assert c.get(BASE).status_code == 401


def test_duplicate_metadata_conflict_is_visible_and_safe_text_is_preserved(manual_client):
    _, c = manual_client
    first = post(c, {"url": "https://youtu.be/VideoFixture", "title": "Independently typed API-looking title", "notes": "<script>alert('untrusted')</script>"})
    assert first.status_code == 201
    assert first.json()["notes"] == "<script>alert('untrusted')</script>"
    assert post(c, {"url": "https://youtu.be/VideoFixture", "title": "Different"}, "another-key").status_code == 409
    assert c.get(BASE).json()["items"][0]["title"] == "Independently typed API-looking title"
