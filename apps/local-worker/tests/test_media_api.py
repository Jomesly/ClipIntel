"""Authenticated media workspace API contract tests use isolated fixture runtime only."""
import json
from datetime import datetime, timezone
import time
from uuid import uuid4

from fastapi.testclient import TestClient

from clipintel.api import create_app
from clipintel.management.errors import ManagementError
from clipintel.management.store import open_store
from clipintel.acquisition.workspace import MediaWorkspace
from media_fixtures import component
from test_media_reconcile import seed_visible_asset, setup_root


class FixtureMediaRuntime:
    def __init__(self, owner_id, *, final_name="Creator_235959_fixture_FINAL.mp4"):
        self.owner_id = owner_id
        self.final_name = final_name
        self.reviews = []
        self.import_payloads = []
        self.deny_import = False

    def status(self):
        return {"state": "ready", "fixture_mode": True, "external_tools": "disabled"}

    def list_profiles(self):
        return {"items": []}

    def list_import_files(self, profile_id):
        return {"items": [{"file_token": "opaque-fixture-token", "name": "fixture.mp4", "byte_size": 100, "origin": "fixture"}], "state": "ready"}

    def list_final_files(self, clip_id):
        return {"items": [{"file_token": "opaque-final-token", "name": "fixture_FINAL.mp4", "byte_size": 100, "origin": "fixture"}], "state": "ready"}

    def list_media(self, *, limit, offset, state):
        return {"items": [{"clip_id": "clip-fixture", "revision": 1, "state": "Verify", "origin": "fixture"}], "total": 1, "limit": limit, "offset": offset}

    def import_local(self, payload):
        if self.deny_import:
            raise ManagementError(403, "rights_denied", "Current acquisition and usage evidence does not authorize import.")
        self.import_payloads.append(payload)
        return {"job_id": str(uuid4()), "state": "queued", "origin": "fixture"}

    def job(self, job_id):
        return {"job_id": job_id, "state": "partial", "revision": 2, "origin": "fixture"}

    def cancel(self, job_id, expected_revision):
        return {"job_id": job_id, "state": "cancelled", "revision": expected_revision + 1}

    def review(self, clip_id, payload):
        self.reviews.append((clip_id, payload))
        return {"clip_id": clip_id, "revision": payload["expected_revision"] + 1, "review_recorded": True, "organizer_status": "unknown", "rights_changed": False}

    def validate_final(self, clip_id, payload):
        return {"clip_id": clip_id, "validated": True, "full_decode_ok": True, "organizer_status": "unknown", "relative_path": f"Fixture Group/2026-12-04/Verify/{self.final_name}"}

    def read_preview(self, asset_id, *, offset, length):
        data = b"fixture-preview-bytes"
        return data[offset:offset + length], len(data), "video/mp4"


def client_for(artifact_dir, *, runtime=None):
    config = {
        "data_dir": artifact_dir,
        "owner_id": runtime.owner_id if runtime is not None else str(uuid4()),
        "api_origin": "http://127.0.0.1:8765",
        "web_origin": "http://127.0.0.1:3000",
    }
    app = create_app(config, media_runtime=runtime)
    client = TestClient(app, base_url=config["api_origin"])
    client.headers["Origin"] = config["web_origin"]
    token = json.loads((artifact_dir / "bootstrap.json").read_text())["token"]
    unlock = client.post("/api/v1/session/bootstrap", json={"token": token})
    client.headers["X-CSRF-Token"] = unlock.json()["csrf_token"]
    return app, client


def test_media_api_is_authenticated_and_csrf_protected(artifact_dir):
    runtime = FixtureMediaRuntime(str(uuid4()))
    _, client = client_for(artifact_dir, runtime=runtime)
    assert client.get("/api/v1/media").status_code == 200
    assert client.post("/api/v1/media/import", json={"file_token": "opaque"}, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    client.cookies.clear()
    assert client.get("/api/v1/media").status_code == 401
    client.close()


def test_media_api_without_root_reports_unknown_and_rejects_cross_owner_runtime(artifact_dir):
    app, client = client_for(artifact_dir)
    assert client.get("/api/v1/media/status").json()["state"] == "unknown"
    assert client.get("/api/v1/media").json()["readiness"] == "unknown"
    client.close()
    config = {"data_dir": artifact_dir / "other", "owner_id": str(uuid4()), "api_origin": "http://127.0.0.1:8875", "web_origin": "http://127.0.0.1:3115"}
    import pytest
    with pytest.raises(RuntimeError, match="owner"):
        create_app(config, media_runtime=FixtureMediaRuntime(str(uuid4())))


def test_media_import_accepts_only_opaque_tokens_and_forwards_fixture_origin(artifact_dir):
    runtime = FixtureMediaRuntime(str(uuid4()))
    _, client = client_for(artifact_dir, runtime=runtime)
    rejected = client.post("/api/v1/media/import", json={"path": "C:/private/video.mp4"})
    assert rejected.status_code == 422
    authorization = {"local_profile_id": str(uuid4()), "expected_revision": 1, "mechanism": "local-import", "acquisition_scope": "local-copy", "usage_scope": "edit-repost", "acquisition_evidence_id": str(uuid4()), "usage_evidence_id": str(uuid4())}
    result = client.post("/api/v1/media/import", json={"file_token": "opaque-fixture-token", "operation_id": "fixture-import-1", "authorization": authorization})
    assert result.status_code == 202, result.text
    assert result.json()["origin"] == "fixture"
    assert runtime.import_payloads == [{"file_token": "opaque-fixture-token", "operation_id": "fixture-import-1", "authorization": authorization}]
    runtime.deny_import = True
    denied = client.post("/api/v1/media/import", json={"file_token": "opaque-fixture-token", "operation_id": "fixture-import-2", "authorization": authorization})
    assert denied.status_code == 403
    assert len(runtime.import_payloads) == 1
    listed = client.get("/api/v1/media/import-files?profile_id="+str(uuid4()))
    assert listed.status_code == 200 and "file_token" in listed.json()["items"][0]
    assert "path" not in listed.json()["items"][0]
    client.close()


def test_media_review_and_final_validation_do_not_change_rights_or_organizer_status(artifact_dir):
    runtime = FixtureMediaRuntime(str(uuid4()))
    _, client = client_for(artifact_dir, runtime=runtime)
    review = client.post("/api/v1/media/clips/clip-fixture/review", json={
        "expected_revision": 1,
        "watched": True,
        "context_checked": True,
        "captions_checked": False,
        "crop_preset": "preserve_source",
        "quality": "needs_work",
        "reasons": ["context_incomplete"],
    })
    assert review.status_code == 200, review.text
    assert review.json()["rights_changed"] is False
    assert review.json()["organizer_status"] == "unknown"
    final = client.post("/api/v1/media/clips/clip-fixture/validate-final", json={"file_token": "opaque-final-token", "expected_revision": 2})
    assert final.status_code == 200, final.text
    assert final.json()["validated"] is True
    assert final.json()["organizer_status"] == "unknown"
    client.close()


def test_media_review_rejects_non_string_enums_as_validation_errors(artifact_dir):
    runtime = FixtureMediaRuntime(str(uuid4()))
    _, client = client_for(artifact_dir, runtime=runtime)
    payload = {"expected_revision": 1, "watched": True, "context_checked": True,
               "captions_checked": True, "crop_preset": [], "quality": {}, "reasons": []}
    response = client.post("/api/v1/media/clips/clip-fixture/review", json=payload)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "review"
    client.close()


def test_final_validation_accepts_case_variant_final_extension(artifact_dir):
    runtime = FixtureMediaRuntime(str(uuid4()), final_name="Creator_235959_fixture_final.MP4")
    _, client = client_for(artifact_dir, runtime=runtime)
    response = client.post("/api/v1/media/clips/clip-fixture/validate-final", json={
        "file_token": "opaque-final-token", "expected_revision": 1,
    })
    assert response.status_code == 200, response.text
    assert response.json()["validated"] is True
    client.close()


def test_configured_workspace_persists_reviews_with_revision_and_owner_fences(store, artifact_dir):
    root_id, inspected, journal, repo = setup_root(store, artifact_dir, name="workspace-media")
    clip = seed_visible_asset(store, root_id, inspected)
    runtime = MediaWorkspace(
        owner_id=store.owner_id,
        store_factory=lambda: open_store(store.path, store.owner_id),
        service_factory=lambda active_store: object(),
        root_id=root_id,
        journal=journal,
        repository_root=repo,
        tokens=component("acquisition.service").ImportTokenRegistry(),
    )
    app, client = client_for(artifact_dir / "review-api", runtime=runtime)
    assert client.get("/api/v1/media?state=Verify").json()["total"] == 1
    payload = {"expected_revision": 1, "watched": True, "context_checked": True, "captions_checked": False,
               "crop_preset": "preserve_source", "quality": "needs_work", "reasons": ["context_incomplete"]}
    result = client.post(f"/api/v1/media/clips/{clip['clip_id']}/review", json=payload)
    assert result.status_code == 200, result.text
    assert result.json() == {"clip_id": clip["clip_id"], "revision": 2, "review_recorded": True, "organizer_status": "unknown", "rights_changed": False}
    persisted = runtime.list_media(limit=10, offset=0, state="Verify")["items"][0]
    assert persisted["review"]["context_checked"] is True
    assert persisted["revision"] == 2
    stale = client.post(f"/api/v1/media/clips/{clip['clip_id']}/review", json=payload)
    assert stale.status_code == 409
    client.close()
    runtime.close()


def test_configured_workspace_applies_missing_and_quarantined_filters(store, artifact_dir):
    from test_media_reconcile import seed_visible_asset, setup_root
    root_id, inspected, journal, repo = setup_root(store, artifact_dir, name="workspace-state-filters")
    present = seed_visible_asset(store, root_id, inspected)
    missing = seed_visible_asset(store, root_id, inspected)
    quarantined = seed_visible_asset(store, root_id, inspected)
    store.conn.execute("UPDATE media_assets SET state='missing' WHERE owner_id=? AND id=?", (store.owner_id, missing['asset_id']))
    store.conn.execute("UPDATE media_assets SET state='quarantined' WHERE owner_id=? AND id=?", (store.owner_id, quarantined['asset_id']))
    runtime = MediaWorkspace(
        owner_id=store.owner_id, store_factory=lambda: open_store(store.path, store.owner_id),
        service_factory=lambda active_store: object(), root_id=root_id, journal=journal,
        repository_root=repo, tokens=component("acquisition.service").ImportTokenRegistry(),
    )
    assert [item["clip_id"] for item in runtime.list_media(limit=10, offset=0, state="missing")["items"]] == [missing["clip_id"]]
    assert [item["clip_id"] for item in runtime.list_media(limit=10, offset=0, state="quarantined")["items"]] == [quarantined["clip_id"]]
    runtime.close()


def test_restart_without_live_cancellation_handle_does_not_claim_cancelled(store, artifact_dir):
    from test_media_reconcile import seed_visible_asset, setup_root
    root_id, inspected, journal, repo = setup_root(store, artifact_dir, name="workspace-cancel-restart")
    seeded = seed_visible_asset(store, root_id, inspected)
    runtime = MediaWorkspace(
        owner_id=store.owner_id, store_factory=lambda: open_store(store.path, store.owner_id),
        service_factory=lambda active_store: object(), root_id=root_id, journal=journal,
        repository_root=repo, tokens=component("acquisition.service").ImportTokenRegistry(),
    )
    # The persisted job is queued, but this fresh runtime has no process-local cancellation event.
    with TestClient(create_app({
        "data_dir": artifact_dir / "cancel-restart-api", "owner_id": store.owner_id,
        "api_origin": "http://127.0.0.1:8876", "web_origin": "http://127.0.0.1:3116",
    }, media_runtime=runtime), base_url="http://127.0.0.1:8876") as client:
        client.headers["Origin"] = "http://127.0.0.1:3116"
        token = json.loads((artifact_dir / "cancel-restart-api" / "bootstrap.json").read_text())["token"]
        csrf = client.post("/api/v1/session/bootstrap", json={"token": token}).json()["csrf_token"]
        response = client.post(f"/api/v1/media/jobs/{seeded['job_id']}/cancel", json={"expected_revision": 1}, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "cancel_unavailable"
    runtime.close()


def test_configured_workspace_lists_only_profile_scoped_opaque_files(store, artifact_dir):
    from test_media_import import make_synthetic_video, setup_pipeline
    env = setup_pipeline(store, artifact_dir)
    make_synthetic_video(env['import_root'] / 'fixture.mp4', duration_s=1.0)
    runtime = MediaWorkspace(
        owner_id=store.owner_id,
        store_factory=lambda: open_store(store.path, store.owner_id),
        service_factory=lambda active_store: env['svc'],
        root_id=env['root_id'],
        journal=env['journal'],
        repository_root=env['repo'],
        tokens=env['tokens'],
    )
    profiles = runtime.list_profiles()['items']
    assert len(profiles) == 1 and profiles[0]['authorization_state'] == 'ready'
    files = runtime.list_import_files(env['profile']['id'])['items']
    assert len(files) == 1 and files[0]['name'] == 'fixture.mp4'
    assert 'path' not in files[0]
    resolved = env['tokens'].resolve_token(files[0]['file_token'], store.owner_id, datetime.now(timezone.utc))
    assert resolved.relative_path == 'fixture.mp4'
    runtime.close()


def test_api_import_review_restart_and_external_final_validation(store, artifact_dir):
    import shutil
    from clipintel.acquisition.store import MediaStore
    from clipintel.media.output_validation import MediaOutputValidator
    from test_media_import import make_synthetic_video, setup_pipeline
    paths = component('storage.paths')
    service_mod = component('acquisition.service')
    env = setup_pipeline(store, artifact_dir)
    sample = make_synthetic_video(env['import_root'] / 'api_fixture.mp4', duration_s=1.2)
    final_root_path = artifact_dir / 'external-editor-output'
    final_root_path.mkdir()
    final_root = paths.inspect_root(final_root_path, repository=env['repo'])
    make_synthetic_video(final_root_path / 'api_fixture_FINAL.mp4', duration_s=1.0)
    final_tokens = env['tokens']
    validator = MediaOutputValidator(repository_root=env['repo'], max_bytes=50_000_000)

    def service_factory(active_store):
        return service_mod.AcquisitionService(
            active_store, env['root_id'], env['journal'],
            staging_dir=env['staging_dir'], private_backing_dir=env['backing_dir'],
            token_registry=env['tokens'], repository_root=env['repo'],
            media_budget_bytes=500_000_000, os_headroom_bytes=100_000,
            free_bytes=lambda path: 10_000_000_000, origin='fixture', allow_staging_cleanup=True,
        )

    def runtime():
        return MediaWorkspace(
            owner_id=store.owner_id,
            store_factory=lambda: open_store(store.path, store.owner_id),
            service_factory=service_factory, root_id=env['root_id'], journal=env['journal'],
            repository_root=env['repo'], tokens=final_tokens, final_output_root=final_root,
            output_validator=validator,
        )

    current = runtime()
    app, client = client_for(artifact_dir / 'workflow-api', runtime=current)
    profile = current.list_profiles()['items'][0]
    file_token = current.list_import_files(profile['id'])['items'][0]['file_token']
    queued = client.post('/api/v1/media/import', json={
        'file_token': file_token, 'operation_id': 'api-fixture-workflow-1',
        'authorization': profile['authorization'], 'selections': [{'start_ms': 0, 'end_ms': 1000}],
    })
    assert queued.status_code == 202, queued.text
    job = None
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        response = client.get('/api/v1/media/jobs/api-fixture-workflow-1')
        if response.status_code == 200:
            job = response.json()
            if job['state'] in ('succeeded', 'failed', 'cancelled'):
                break
        time.sleep(0.2)
    future = current._futures.get('api-fixture-workflow-1')
    failure = repr(future.exception()) if future is not None and future.done() else 'still running'
    assert job is not None and job['state'] == 'succeeded', {'job': job, 'response': response.text, 'worker': failure}
    page = client.get('/api/v1/media?state=Verify').json()
    assert page['total'] == 1 and page['items'][0]['origin'] == 'fixture'
    item = page['items'][0]
    import pytest
    from pathlib import Path
    wrong_token = final_tokens.mint_token(store.owner_id, final_root, 'api_fixture_FINAL.mp4', now=datetime.now(timezone.utc))
    assert current.list_final_files(item['clip_id'])['items'] == []
    with pytest.raises(ManagementError) as wrong_final:
        current.validate_final(item['clip_id'], {'file_token': wrong_token.token, 'expected_revision': item['revision']})
    assert wrong_final.value.code == 'final_output'
    matching_final = final_root_path / (Path(item['relative_path']).stem + '_FINAL.mp4')
    (final_root_path / 'api_fixture_FINAL.mp4').replace(matching_final)
    review = client.post(f"/api/v1/media/clips/{item['clip_id']}/review", json={
        'expected_revision': item['revision'], 'watched': True, 'context_checked': True,
        'captions_checked': True, 'crop_preset': 'preserve_source', 'quality': 'good', 'reasons': [],
    })
    assert review.status_code == 200, review.text
    client.close()
    current.close()

    current = runtime()  # A fresh runtime/store handle sees the durable review and job.
    assert current.job('api-fixture-workflow-1')['state'] == 'succeeded'
    persisted = current.list_media(limit=10, offset=0, state='Verify')['items'][0]
    assert persisted['review']['watched'] is True
    final_token = current.list_final_files(item['clip_id'])['items'][0]['file_token']
    _, client = client_for(artifact_dir / 'workflow-api-after-restart', runtime=current)
    validated = client.post(f"/api/v1/media/clips/{item['clip_id']}/validate-final", json={
        'file_token': final_token, 'expected_revision': persisted['revision'],
    })
    assert validated.status_code == 200, validated.text
    assert validated.json()['full_decode_ok'] is True
    assert validated.json()['organizer_status'] == 'unknown'
    assert client.get('/api/v1/media?state=Verify').json()['items'][0]['final_validation']['validated'] is True
    client.close()
    current.close()


def test_media_job_states_cancel_and_preview_ranges_are_bounded(artifact_dir):
    runtime = FixtureMediaRuntime(str(uuid4()))
    _, client = client_for(artifact_dir, runtime=runtime)
    assert client.get("/api/v1/media/jobs/job-fixture").json()["state"] == "partial"
    cancelled = client.post("/api/v1/media/jobs/job-fixture/cancel", json={"expected_revision": 2})
    assert cancelled.json()["state"] == "cancelled"
    response = client.get("/api/v1/media/assets/asset-fixture/preview?offset=1&length=8")
    assert response.status_code == 206
    assert response.content == b"ixture-p"
    assert response.headers["content-range"] == "bytes 1-8/21"
    ranged = client.get("/api/v1/media/assets/asset-fixture/preview", headers={"Range": "bytes=0-5"})
    assert ranged.status_code == 206 and ranged.content == b"fixtur"
    assert ranged.headers["content-range"] == "bytes 0-5/21"
    assert client.get("/api/v1/media/assets/asset-fixture/preview?offset=0&length=99999999").status_code == 422
    client.close()
