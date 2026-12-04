"""Explicit, source-scoped permission bindings, independent of discovery APIs."""
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt

Scope = Annotated[str, Field(min_length=1, max_length=4000)]


class AcquisitionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    source_id: UUID
    expected_revision: StrictInt = Field(ge=1)
    mechanism: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,79}$')
    acquisition_scope: Scope
    usage_scope: Scope
    acquisition_evidence_id: UUID | None = None
    usage_evidence_id: UUID | None = None
    candidate_id: UUID | None = None
    selection_id: UUID | None = None


@dataclass(frozen=True)
class GateDecision:
    status: str
    reasons: tuple[str, ...]
    evidence_ids: tuple[str, ...] = ()
    revision: int | None = None


@dataclass(frozen=True)
class StorageOwner:
    kind: str
    entity_id: str
    label: str
    creator_labels: tuple[str, ...]
    attribution_kind: str = 'creator'
