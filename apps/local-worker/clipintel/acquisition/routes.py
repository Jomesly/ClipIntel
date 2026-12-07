"""Authenticated HTTP boundary for the local media workspace.

The runtime is intentionally injected. A runtime can only be created after an
explicitly registered media root and local import profile exist; this module
never accepts filesystem paths from HTTP requests.
"""
import re
from uuid import UUID
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from clipintel.management.errors import ManagementError

_MAX_PREVIEW_BYTES = 1_048_576
_STATES = {"unknown", "paused", "offline", "reentry_required", "partial", "failed", "ready"}
_CROPS = {"preserve_source", "center_9_16"}
_QUALITY = {"good", "needs_work", "unusable", "unknown"}


def _exact(data, allowed, required):
    if not isinstance(data, dict) or set(data) - set(allowed) or set(required) - set(data):
        raise ManagementError(422, "validation", "Missing or unsupported media request fields.")


def _runtime(runtime):
    if runtime is None:
        raise ManagementError(409, "media_unavailable", "Local media storage is not configured. Register an approved media root first.")
    return runtime


def router(runtime):
    api = APIRouter(prefix="/api/v1/media")

    @api.get("")
    async def list_media(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0), state: str | None = None):
        if state is not None and state not in {"Verify", "Approved", "missing", "quarantined"}:
            raise ManagementError(422, "media_state", "Choose a supported local media state.")
        if runtime is None:
            return {"items": [], "total": 0, "limit": limit, "offset": offset, "readiness": "unknown"}
        result = runtime.list_media(limit=limit, offset=offset, state=state)
        return {**result, "readiness": runtime.status()["state"]}

    @api.get("/status")
    async def status():
        if runtime is None:
            return {"state": "unknown", "reason": "media_root_not_configured", "fixture_mode": False, "external_tools": "disabled"}
        result = runtime.status()
        if result.get("state") not in _STATES:
            raise ManagementError(500, "media_state", "Media runtime returned an invalid readiness state.")
        return result

    @api.get("/profiles")
    async def profiles():
        return {"items": []} if runtime is None else _runtime(runtime).list_profiles()

    @api.get("/import-files")
    async def import_files(profile_id: str):
        try:
            profile_id = str(UUID(profile_id))
        except (ValueError, TypeError, AttributeError):
            raise ManagementError(422, "profile_id", "Choose a valid local import profile.") from None
        return _runtime(runtime).list_import_files(profile_id)

    @api.get("/final-files")
    async def final_files(clip_id: str):
        try:
            clip_id = str(UUID(clip_id))
        except (ValueError, TypeError, AttributeError):
            raise ManagementError(422, "clip_id", "Choose a valid clip ID.") from None
        return _runtime(runtime).list_final_files(clip_id)

    @api.post("/import", status_code=202)
    async def import_media(request: Request):
        payload = await request.json()
        _exact(payload, {"file_token", "operation_id", "authorization", "selections", "discovered_at", "campaign_keys"}, {"file_token", "operation_id", "authorization"})
        if not isinstance(payload["file_token"], str) or not 16 <= len(payload["file_token"]) <= 256:
            raise ManagementError(422, "file_token", "Choose a valid opaque file token.")
        if not isinstance(payload["operation_id"], str) or not 1 <= len(payload["operation_id"]) <= 200:
            raise ManagementError(422, "operation_id", "Provide a valid operation ID.")
        if "selections" in payload and (not isinstance(payload["selections"], list) or len(payload["selections"]) > 20 or any(not isinstance(row, dict) or set(row) != {"start_ms", "end_ms"} or type(row["start_ms"]) is not int or type(row["end_ms"]) is not int or row["start_ms"] < 0 or row["end_ms"] <= row["start_ms"] for row in payload["selections"])):
            raise ManagementError(422, "selections", "Selections must contain up to 20 valid start and end bounds.")
        if "campaign_keys" in payload and (not isinstance(payload["campaign_keys"], list) or len(payload["campaign_keys"]) > 20 or any(not isinstance(key, str) or not 1 <= len(key) <= 120 for key in payload["campaign_keys"])):
            raise ManagementError(422, "campaign_keys", "Campaign keys must be a list of up to 20 short identifiers.")
        result = _runtime(runtime).import_local(payload)
        return JSONResponse(result, status_code=202)

    @api.get("/jobs/{job_id}")
    async def job(job_id: str):
        return _runtime(runtime).job(job_id)

    @api.post("/jobs/{job_id}/cancel")
    async def cancel(job_id: str, request: Request):
        payload = await request.json()
        _exact(payload, {"expected_revision"}, {"expected_revision"})
        if type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1:
            raise ManagementError(422, "revision", "Provide the current job revision.")
        return _runtime(runtime).cancel(job_id, payload["expected_revision"])

    @api.post("/clips/{clip_id}/review")
    async def review(clip_id: str, request: Request):
        payload = await request.json()
        allowed = {"expected_revision", "watched", "context_checked", "captions_checked", "crop_preset", "quality", "reasons"}
        _exact(payload, allowed, allowed)
        if type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1:
            raise ManagementError(422, "revision", "Provide the current clip revision.")
        for key in ("watched", "context_checked", "captions_checked"):
            if type(payload[key]) is not bool:
                raise ManagementError(422, "review", "Review checks must be true or false.")
        if (not isinstance(payload["crop_preset"], str) or payload["crop_preset"] not in _CROPS
                or not isinstance(payload["quality"], str) or payload["quality"] not in _QUALITY):
            raise ManagementError(422, "review", "Choose a supported crop preset and quality rating.")
        reasons = payload["reasons"]
        if not isinstance(reasons, list) or len(reasons) > 20 or any(not isinstance(item, str) or not 1 <= len(item) <= 120 for item in reasons):
            raise ManagementError(422, "review", "Provide up to 20 concise review reason codes.")
        return _runtime(runtime).review(clip_id, payload)

    @api.post("/clips/{clip_id}/validate-final")
    async def validate_final(clip_id: str, request: Request):
        payload = await request.json()
        _exact(payload, {"file_token", "expected_revision"}, {"file_token", "expected_revision"})
        if not isinstance(payload["file_token"], str) or not 16 <= len(payload["file_token"]) <= 256:
            raise ManagementError(422, "file_token", "Choose a valid opaque final-file token.")
        if type(payload["expected_revision"]) is not int or payload["expected_revision"] < 1:
            raise ManagementError(422, "revision", "Provide the current clip revision.")
        result = _runtime(runtime).validate_final(clip_id, payload)
        if result.get("validated") and not result.get("relative_path", "").casefold().endswith("_final.mp4"):
            raise ManagementError(500, "media_output", "Validated output did not retain its final filename.")
        return result

    @api.get("/assets/{asset_id}/preview")
    async def preview(request: Request, asset_id: str, offset: int = Query(0, ge=0), length: int = Query(262_144, ge=1, le=_MAX_PREVIEW_BYTES)):
        range_header = request.headers.get("range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_header.strip())
            if match is None:
                raise ManagementError(416, "preview_range", "Use one bounded byte range for previews.")
            offset = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else offset + _MAX_PREVIEW_BYTES - 1
            if end < offset or end - offset + 1 > _MAX_PREVIEW_BYTES:
                raise ManagementError(416, "preview_range", "Preview ranges are limited to one megabyte.")
            length = end - offset + 1
        data, total, mime = _runtime(runtime).read_preview(asset_id, offset=offset, length=length)
        if type(total) is not int or total <= 0 or offset >= total or not isinstance(data, bytes) or len(data) > length:
            raise ManagementError(416, "preview_range", "The requested preview range is unavailable.")
        end = offset + len(data) - 1
        return Response(data, status_code=206, media_type=mime, headers={
            "Accept-Ranges": "bytes", "Content-Range": f"bytes {offset}-{end}/{total}",
            "Content-Length": str(len(data)),
        })

    return api
