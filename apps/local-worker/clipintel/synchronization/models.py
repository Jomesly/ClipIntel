"""Strict, bounded wire contracts; external text remains inert data."""
from datetime import datetime, timedelta, timezone
import json
from typing import Annotated, Literal
from urllib.parse import urlsplit
from ipaddress import ip_address
from pydantic import BaseModel, ConfigDict, Field, AwareDatetime, StrictBool, StrictInt, create_model, field_validator, model_validator
from clipintel.adapters.url_rules import normalize_url

Identifier = Annotated[str, Field(pattern=r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')]
Namespace = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_-]{0,63}$')]
Digest = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
CONFIG_FIELDS={
    'groups':('id','revision','display_name','storage_label','active','deactivated_at'),
    'creators':('id','revision','display_name','storage_label','active','deactivated_at','priority','language','monitoring_interval','primary_storage_group_id','group_ids'),
    'platforms':('id','revision','display_name','adapter_key','active','deactivated_at'),
    'sources':('id','revision','platform_id','label','url','canonical_id','content_type','ownership','priority','monitoring_interval','active','deactivated_at','creator_ids','group_ids','effective_enabled','associations','permissions'),
    'discovery_settings':('revision','paused','backfill_hours','overlap_minutes'),
}


class StrictModel(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True,allow_inf_nan=False)

    def __getitem__(self,key):return getattr(self,key)


class ConfigAssociation(StrictModel):
    kind: Literal['creator','group']
    target_id: Identifier
    active: StrictBool
    revision: Annotated[int,Field(ge=1,strict=True)]


class ConfigPermissions(StrictModel):
    acquisition: Literal['UNKNOWN','VERIFIED','DENIED']
    usage: Literal['UNKNOWN','VERIFIED','DENIED']


class ConfigIdentity(StrictModel):
    id: Identifier
    revision: Annotated[int,Field(ge=1,strict=True)]


class GroupData(ConfigIdentity):
    display_name: str=Field(default='',max_length=200)
    storage_label: str=Field(default='',max_length=200)
    active: StrictBool=True
    deactivated_at: AwareDatetime|None=None


class CreatorData(GroupData):
    priority: Literal['low','normal','high']='normal'
    language: str|None=Field(default=None,max_length=40)
    monitoring_interval: Annotated[int,Field(ge=1,strict=True)]|None=None
    primary_storage_group_id: Identifier|None=None
    group_ids: list[Identifier]=Field(default_factory=list)


class PlatformData(ConfigIdentity):
    display_name: str=Field(default='',max_length=200)
    adapter_key: Annotated[str,Field(pattern=r'^[a-z0-9_-]{1,80}$')]|None=None
    active: StrictBool=True
    deactivated_at: AwareDatetime|None=None


class SourceData(ConfigIdentity):
    platform_id: Identifier|None=None
    label: str=Field(default='',max_length=200)
    url: str=Field(default='',max_length=4096)
    canonical_id: str|None=Field(default=None,max_length=4096)
    content_type: str|None=Field(default=None,max_length=64)
    ownership: str|None=Field(default=None,max_length=64)
    priority: Literal['low','normal','high']='normal'
    monitoring_interval: Annotated[int,Field(ge=1,strict=True)]|None=None
    active: StrictBool=True
    deactivated_at: AwareDatetime|None=None
    creator_ids: list[Identifier]=Field(default_factory=list)
    group_ids: list[Identifier]=Field(default_factory=list)
    effective_enabled: StrictBool=False
    associations: list[ConfigAssociation]=Field(default_factory=list)
    permissions: ConfigPermissions|None=None


class DiscoverySettingsData(StrictModel):
    revision: Annotated[int,Field(ge=1,strict=True)]
    paused: StrictBool=True
    backfill_hours: Annotated[int,Field(ge=1,le=168,strict=True)]=24
    overlap_minutes: Annotated[int,Field(ge=0,le=60,strict=True)]=5


class MonitorAccountData(StrictModel):
    account_id: Identifier
    namespace: Namespace
    provider_account_id: str=Field(min_length=1,max_length=256)
    config_generation: Digest
    policy_generation: str=Field(min_length=1,max_length=120)
    policy_expires_at: AwareDatetime
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    provenance: Literal['fixture','provider']
    enabled: StrictBool
    interval_seconds: Annotated[int,Field(ge=60,le=604800,strict=True)]
    checkpoint: dict[str,str|None]=Field(default_factory=dict)
    project_reference: str|None=Field(default=None,pattern=r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$')
    binding_ids: list[Identifier]
    source_ids: list[Identifier]
    metrics_permitted: StrictBool=False
    ranking_permitted: StrictBool=False

    @model_validator(mode='after')
    def checkpoint_allowlist(self):
        if set(self.checkpoint)-{'cursor','uploads_playlist_id','window_start','window_end'} or any(v is not None and len(v)>4096 for v in self.checkpoint.values()):raise ValueError('Invalid provider checkpoint')
        if self.namespace=='youtube' and (self.metrics_permitted or self.ranking_permitted):raise ValueError('YouTube scoring is disabled')
        return self


GroupConfig=create_model('GroupConfig',__base__=StrictModel,kind=(Literal['groups'],...),data=(GroupData,...))
CreatorConfig=create_model('CreatorConfig',__base__=StrictModel,kind=(Literal['creators'],...),data=(CreatorData,...))
PlatformConfig=create_model('PlatformConfig',__base__=StrictModel,kind=(Literal['platforms'],...),data=(PlatformData,...))
SourceConfig=create_model('SourceConfig',__base__=StrictModel,kind=(Literal['sources'],...),data=(SourceData,...))
SettingsConfig=create_model('SettingsConfig',__base__=StrictModel,kind=(Literal['discovery_settings'],...),data=(DiscoverySettingsData,...))
MonitorConfig=create_model('MonitorConfig',__base__=StrictModel,kind=(Literal['monitor_accounts'],...),data=(MonitorAccountData,...))
ConfigRecord=Annotated[GroupConfig|CreatorConfig|PlatformConfig|SourceConfig|SettingsConfig|MonitorConfig,Field(discriminator='kind')]


class ContentMetadata(StrictModel):
    url: str=Field(max_length=4096)
    title: str=Field(max_length=4000)
    duration: float|None=Field(default=None,ge=0)
    vod_id: str|None=Field(default=None,max_length=256)
    vod_offset: float|None=Field(default=None,ge=0)
    language: str|None=Field(default=None,max_length=40)
    view_count: int|None=Field(default=None,ge=0,strict=True)
    availability: Literal['available','unavailable']='available'

    @field_validator('url')
    @classmethod
    def public_url(cls,value):
        parsed=urlsplit(value)
        if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None,443):
            raise ValueError('Public HTTPS link required')
        host=parsed.hostname.lower()
        if '.' not in host or host.endswith(('.localhost','.local','.internal')):
            raise ValueError('Public hostname required')
        try:
            if not ip_address(host).is_global:raise ValueError('Public hostname required')
        except ValueError as err:
            if str(err)=='Public hostname required':raise
        return normalize_url(value)


class SyncEnvelope(StrictModel):
    id: Identifier
    owner_id: Identifier
    scope_id: Identifier
    account_id: Identifier
    namespace: Namespace
    provider_content_id: str=Field(min_length=1,max_length=256)
    config_generation: Digest
    authority_generation: int=Field(ge=0,strict=True)
    policy_generation: str=Field(min_length=1,max_length=120)
    sequence: int=Field(ge=1,strict=True)
    discovered_at: AwareDatetime
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    created_at: AwareDatetime|None=None
    provenance: Literal['fixture','provider']
    metadata: ContentMetadata

    @field_validator('discovered_at','observed_at','expires_at','created_at')
    @classmethod
    def utc(cls,value):return value.astimezone(timezone.utc) if value else value

    @model_validator(mode='after')
    def clocks(self):
        if self.discovered_at>self.observed_at or self.expires_at<=self.observed_at:
            raise ValueError('Inconsistent clocks')
        if self.created_at and self.created_at>self.observed_at:raise ValueError('Future creation')
        if len(self.model_dump_json().encode())>16384:raise ValueError('Event too large')
        return self


class SyncPage(StrictModel):
    schema_version: Literal[1]
    owner_id: Identifier
    scope_id: Identifier
    stream_epoch: str=Field(min_length=1,max_length=120)
    after_cursor: int=Field(ge=0,strict=True)
    upper_watermark: int=Field(ge=0,strict=True)
    next_cursor: int=Field(ge=0,strict=True)
    events: list[SyncEnvelope]=Field(max_length=100)

    @model_validator(mode='after')
    def scope_and_order(self):
        if not self.after_cursor<=self.next_cursor<=self.upper_watermark:raise ValueError('Cursor range')
        previous=self.after_cursor
        scope=None
        for e in self.events:
            if e.owner_id!=self.owner_id or e.scope_id!=self.scope_id:raise ValueError('Foreign event')
            if not previous<e.sequence<=self.next_cursor:raise ValueError('Event order')
            identity=(e.account_id,e.namespace,e.policy_generation)
            if scope is not None and scope!=identity:raise ValueError('Mixed authorization scope')
            previous,scope=e.sequence,identity
        return self


class ConfigChunk(StrictModel):
    snapshot_id: Identifier
    owner_id: Identifier
    epoch: int=Field(ge=0,strict=True)
    index: int=Field(ge=0,strict=True)
    total: int=Field(ge=1,strict=True)
    digest: Digest
    records: list[ConfigRecord]=Field(max_length=50)

    @model_validator(mode='after')
    def allowlist(self):
        if self.index>=self.total:raise ValueError('Invalid chunk index')
        if len(self.model_dump_json().encode())>65536:raise ValueError('Configuration chunk too large')
        return self


class AuthorityGrant(StrictModel):
    account_id: Identifier
    generation: int=Field(ge=0,strict=True)
    authority: Literal['local','cloud']
    expires_at: AwareDatetime


class SyncStatus(StrictModel):
    state: Literal['disabled','fixture','pending-config','syncing','partial','stale','paused','quota','conflict','blocked','offline']
    fixture: bool=False
    revision: int=1
    last_success: str|None=None
    cloud_last_success: str|None=None
    coverage: str|None=None
    last_error: str|None=None
    pending_ack: int=0
    pending_config: int=0
    live_enabled: bool=False
    gate_reasons: list[str]=Field(default_factory=lambda:['cloud_activation_not_approved','session_only_remote_credentials'])


def parse_page(raw: bytes,owner_id: str,now: datetime) -> SyncPage:
    if not isinstance(raw,bytes) or len(raw)>262144:raise ValueError('Page too large')
    try:
        page=SyncPage.model_validate_json(raw)
        if page.owner_id!=owner_id:raise ValueError('Foreign owner')
        for event in page.events:
            if event.observed_at>now+timedelta(seconds=30):raise ValueError('Future observation')
        return page
    except (ValueError,TypeError):
        # Never include original untrusted input or secrets in diagnostics.
        raise ValueError('Invalid synchronization page') from None


def canonical(value) -> bytes:
    if isinstance(value,BaseModel):value=value.model_dump(mode='json')
    return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()
