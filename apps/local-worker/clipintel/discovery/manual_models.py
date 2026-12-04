"""Strict manual-input and public-output contracts; authorship is server-owned."""
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator


Milliseconds = Annotated[StrictInt, Field(ge=0, le=2**53-1)]


class ManualBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("*", mode="after")
    @classmethod
    def no_controls(cls, value):
        if isinstance(value, str) and any(ord(c) < 32 and c not in "\n\t" for c in value):
            raise ValueError("Control characters are not allowed")
        return value


class ManualInput(ManualBase):
    url: str = Field(min_length=1, max_length=2048)
    platform_id: UUID | None = None
    source_id: UUID | None = None
    creator_ids: tuple[UUID, ...] = ()
    group_ids: tuple[UUID, ...] = ()
    title: str = Field(default="", max_length=500)
    notes: str = Field(default="", max_length=4000)
    start_ms: Milliseconds | None = None
    end_ms: Milliseconds | None = None
    priority: Literal["high", "normal", "low"] = "normal"


class ManualPatch(ManualBase):
    expected_revision: StrictInt = Field(ge=1)
    patch: dict


class SegmentInput(ManualBase):
    expected_link_revision: StrictInt = Field(ge=1)
    start_ms: Milliseconds
    end_ms: Milliseconds | None = None


class ManualSegmentOutput(ManualBase):
    id: str
    link_id: str
    start_ms: Milliseconds
    end_ms: Milliseconds | None
    selection_method: Literal["human-selected", "user-url"]
    selection_state: Literal["start-only", "bounded"]
    origin: Literal["user", "fixture"]
    revision: int
    created_at: str


class ManualOutput(ManualBase):
    id: str
    platform_id: str | None
    source_id: str | None
    url: str
    canonical_identity: str
    title: str
    notes: str
    creator_ids: list[str]
    group_ids: list[str]
    discovered_at: str
    discovery_date: str
    discovery_time: str
    priority: Literal["high", "normal", "low"]
    acquisition_status: Literal["UNKNOWN", "VERIFIED", "DENIED"]
    usage_status: Literal["UNKNOWN", "VERIFIED", "DENIED"]
    origin: Literal["user", "fixture"]
    fixture: bool
    revision: int
    selection_state: Literal["none", "start-only", "bounded", "multiple"]
    segments: list[ManualSegmentOutput]


class ManualPageOutput(ManualBase):
    items: list[ManualOutput]
    total: int = Field(ge=0)
    next_cursor: str | None = None
