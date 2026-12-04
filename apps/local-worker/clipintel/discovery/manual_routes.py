"""Authenticated manual APIs use the existing loopback middleware unchanged."""
from uuid import UUID

from fastapi import APIRouter, Header, Query

from .manual import ManualDiscoveryService
from .manual_models import ManualInput, ManualOutput, ManualPageOutput, ManualPatch, SegmentInput


def router(runtime):
    routes = APIRouter(prefix="/api/v1/discovery/manual/links")

    @routes.get("", response_model=ManualPageOutput)
    def links(limit: int = Query(50, ge=1, le=200), cursor: str | None = Query(None, max_length=512),
              source_id: UUID | None = None, creator_id: UUID | None = None, group_id: UUID | None = None):
        with runtime.store() as store:
            return ManualDiscoveryService(store).list(limit=limit, cursor=cursor, source_id=source_id, creator_id=creator_id, group_id=group_id)

    @routes.post("", response_model=ManualOutput, status_code=201)
    def create(data: ManualInput, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=200)):
        with runtime.store() as store:
            return ManualDiscoveryService(store).create(data, idempotency_key, runtime.now())

    @routes.get("/{link_id}", response_model=ManualOutput)
    def link(link_id: UUID):
        with runtime.store() as store:
            return ManualDiscoveryService(store).get(str(link_id))

    @routes.patch("/{link_id}", response_model=ManualOutput)
    def update(link_id: UUID, data: ManualPatch):
        with runtime.store() as store:
            return ManualDiscoveryService(store).update(str(link_id), data.patch, data.expected_revision, runtime.now())

    @routes.post("/{link_id}/segments", response_model=ManualOutput, status_code=201)
    def segment(link_id: UUID, data: SegmentInput,
                idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=200)):
        with runtime.store() as store:
            return ManualDiscoveryService(store).add_segment(str(link_id), data, idempotency_key, runtime.now())

    return routes
