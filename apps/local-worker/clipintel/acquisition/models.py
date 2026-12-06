"""Explicit, source- or local-profile-scoped permission bindings, independent of discovery APIs."""
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

Scope = Annotated[str, Field(min_length=1, max_length=4000)]


class AcquisitionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    source_id: UUID | None = None
    local_profile_id: UUID | None = None
    expected_revision: StrictInt = Field(ge=1)
    mechanism: str = Field(pattern=r'^[a-z][a-z0-9_-]{0,79}$')
    acquisition_scope: Scope
    usage_scope: Scope
    acquisition_evidence_id: UUID | None = None
    usage_evidence_id: UUID | None = None
    candidate_id: UUID | None = None
    selection_id: UUID | None = None

    @model_validator(mode='after')
    def single_subject(self):
        if (self.source_id is None) == (self.local_profile_id is None):
            raise ValueError('Specify exactly one of source_id or local_profile_id')
        return self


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
