"""Small immutable scheduling contracts; network calls never hold SQL transactions."""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from pydantic import BaseModel, ConfigDict, Field


def utc(value: datetime | str) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Timezone-aware timestamp required')
    return value.astimezone(timezone.utc)


def stamp(value: datetime | str) -> str:
    return utc(value).isoformat(timespec='microseconds')


@dataclass(frozen=True)
class Lease:
    job_id: str
    account_id: str
    worker_id: str
    fence: int
    generation: str
    expires_at: datetime
    run_id: str
    provider_account_id: str
    namespace: str
    authority_generation: int = 0


@dataclass(frozen=True)
class PageCommit:
    inserted: int
    observed: int
    window_state: str
    complete: bool


@dataclass(frozen=True)
class TickResult:
    status: str
    requests: int = 0
    discovered: int = 0
    errors: tuple[str, ...] = ()


class CandidateOutput(BaseModel):
    model_config=ConfigDict(extra='allow')
    id: str
    content_id: str
    account_id: str
    provider_content_id: str
    title: str
    url: str
    discovered_at: str
    discovery_date: str
    created_at: str|None=None
    duration: float|None=None
    vod_id: str|None=None
    vod_offset: float|None=None
    view_count: int|None=None
    score: float|None=None
    coverage: float=Field(0,ge=0,le=1)
    ranking: dict|None=None
    source_ids: list[str]=Field(default_factory=list)
    source_labels: list[str]=Field(default_factory=list)
    states: dict[str,str]=Field(default_factory=dict)
    fixture: bool=False


class CandidatePageOutput(BaseModel):
    items: list[CandidateOutput]
    total: int=Field(ge=0)
    next_cursor: str|None=None
