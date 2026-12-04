"""Input contracts. Response-only identities and lifecycle fields cannot be mass-assigned."""
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Name = Annotated[str, Field(min_length=1, max_length=120)]
Text = Annotated[str, Field(max_length=4000)]
Priority = Literal['high','normal','low']
Interval = Annotated[int, Field(ge=60, le=604800)]


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    @field_validator('*', mode='after')
    @classmethod
    def no_controls(cls, value):
        if isinstance(value, str) and any(ord(c)<32 and c not in '\n\t' for c in value):
            raise ValueError('Control characters are not allowed')
        return value


class GroupInput(Input):
    display_name: Name


class PlatformInput(Input):
    display_name: Name
    adapter_key: Annotated[str, Field(pattern=r'^[a-z0-9_-]{1,80}$')] | None = None


class CreatorInput(Input):
    display_name: Name
    aliases: list[Name] = Field(default_factory=list)
    priority: Priority = 'normal'
    language: Annotated[str, Field(min_length=1, max_length=40)] = 'en'
    notes: Text = ''
    profile_label: Annotated[str, Field(max_length=120)] = ''
    editing_preset: Annotated[str, Field(max_length=120)] = ''
    monitoring_interval: Interval | None = None
    monitoring_schedule: Annotated[str, Field(max_length=500)] = ''
    group_ids: list[UUID] = Field(default_factory=list)
    primary_storage_group_id: UUID | None = None


class SourceInput(Input):
    platform_id: UUID
    label: Name
    url: Annotated[str, Field(min_length=1, max_length=2048)]
    canonical_id: Annotated[str, Field(min_length=1,max_length=200)] | None = None
    content_type: Literal['live','vod','clips','long-form','shorts','podcast','other'] = 'other'
    ownership: Literal['creator-owned','group-owned','approved-third-party','unknown'] = 'unknown'
    priority: Priority = 'normal'
    monitoring_interval: Interval | None = None
    creator_ids: list[UUID] = Field(default_factory=list)
    group_ids: list[UUID] = Field(default_factory=list)


class PermissionEvidenceInput(Input):
    kind: Literal['acquisition','usage']
    status: Literal['UNKNOWN','VERIFIED','DENIED'] = 'UNKNOWN'
    mechanism: Annotated[str, Field(max_length=200)] = ''
    scope: Text = ''
    evidence_reference: Annotated[str, Field(max_length=500)] = ''
    checked_at: datetime
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    @model_validator(mode='after')
    def meaningful_evidence(self):
        for value in (self.checked_at,self.expires_at,self.revoked_at):
            if value is not None and value.utcoffset() is None:
                raise ValueError('Evidence timestamps require a timezone')
        if self.status == 'VERIFIED' and not all((self.mechanism,self.scope,self.evidence_reference)):
            raise ValueError('Verified evidence requires mechanism, scope and reference')
        # References are opaque document labels, never credentials or local paths.
        if any(c in self.evidence_reference for c in '/\\:?#'):
            raise ValueError('Use a nonsecret document reference label')
        if self.expires_at and self.expires_at <= self.checked_at:
            raise ValueError('Expiry must follow the checked time')
        return self


MODELS = {'groups':GroupInput,'creators':CreatorInput,'platforms':PlatformInput,'sources':SourceInput}
