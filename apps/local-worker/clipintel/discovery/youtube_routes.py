"""YouTube metadata is a video collection; it never becomes scored clips."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict

from clipintel.management.errors import ManagementError
from .access import assert_read_allowed
from .routes import RefreshRequest


class VideoOutput(BaseModel):
    model_config = ConfigDict(extra='ignore')
    id: str
    content_id: str
    account_id: str
    provider_content_id: str
    url: str
    title: str
    published_at: str | None
    duration_seconds: float | None
    discovered_at: str
    discovery_date: str
    discovery_time: str
    reported_live_state: str | None
    actual_start: str | None
    actual_end: str | None
    privacy_status: str | None
    upload_status: str | None
    availability: str
    content_type: Literal['UNKNOWN'] = 'UNKNOWN'
    highlight_state: Literal['not-selected'] = 'not-selected'
    fixture: bool
    provenance: Literal['provider', 'fixture']
    source_ids: list[str]
    source_labels: list[str]


class VideoPageOutput(BaseModel):
    items: list[VideoOutput]
    total: int
    next_cursor: str | None


def router(runtime):
    routes = APIRouter(prefix='/api/v1/discovery')

    def guard(store):
        assert_read_allowed(store, runtime.provider_policy('youtube')[0], runtime.now(), namespace='youtube')

    @routes.get('/videos', response_model=VideoPageOutput)
    def videos(limit: int = Query(50, ge=1, le=200), cursor: str | None = Query(None, max_length=512),
               source_id: UUID | None = None, creator_id: UUID | None = None, group_id: UUID | None = None,
               discovery_date: str | None = Query(None, pattern=r'^\d{4}-\d{2}-\d{2}$')):
        from .youtube_store import YouTubeStore
        with runtime.store() as store:
            guard(store)
            return YouTubeStore(store).videos(limit=limit,cursor=cursor,source_id=str(source_id) if source_id else None,now=runtime.now(),
                creator_id=str(creator_id) if creator_id else None,group_id=str(group_id) if group_id else None,
                discovery_date=discovery_date)

    @routes.get('/videos/{content_id}', response_model=VideoOutput)
    def video(content_id: UUID):
        from .youtube_store import YouTubeStore
        with runtime.store() as store:
            guard(store)
            return YouTubeStore(store).video(str(content_id),now=runtime.now())

    @routes.get('/youtube/runs')
    def runs(limit: int = Query(50, ge=1, le=200)):
        from .youtube_store import YouTubeStore
        with runtime.store() as store:
            guard(store)
            return YouTubeStore(store).runs(limit)

    @routes.post('/youtube/refresh', status_code=202)
    def refresh(data: RefreshRequest):
        from .youtube_store import YouTubeStore
        if not runtime.gate(namespace='youtube').allowed:
            raise ManagementError(409, 'live_not_ready', 'YouTube discovery requires its own private key and documented policy readiness.')
        generation = runtime.authorization_generation('youtube')
        with runtime.authorization_guard(generation,'youtube'), runtime.store() as store:
            guard(store)
            youtube = YouTubeStore(store)
            if data.source_id is not None:
                if data.expected_revision is None:
                    raise ManagementError(422, 'revision', 'A source refresh requires its current revision.')
                return youtube.request_refresh(str(data.source_id),data.expected_revision,runtime.now())
            if data.expected_revision is not None:
                raise ManagementError(422, 'revision', 'Provide a source when specifying a revision.')
            jobs = {}
            for binding in store.bindings():
                if binding['adapter_namespace'] != 'youtube' or binding['valid_to'] or not binding['enabled']:
                    continue
                source = store.manager.get('sources',binding['source_id'])
                if source['effective_enabled'] and store.eligible_bindings(binding['account_id']):
                    job = youtube.request_refresh(source['id'],source['revision'],runtime.now())
                    jobs[job['id']] = job
            return {'queued':len(jobs),'jobs':list(jobs.values()),'status':'queued' if jobs else 'no-eligible-sources'}

    return routes
