"""Provider-neutral discovery contracts. Registry entries are executable code only."""
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class ProviderAccount:
    provider_id: str
    login: str
    display_name: str
    namespace: str = 'twitch'


@dataclass(frozen=True)
class DiscoveredItem:
    provider_id: str
    account_id: str
    url: str
    title: str
    created_at: datetime | None = None
    duration: float | None = None
    vod_id: str | None = None
    vod_offset: float | None = None
    view_count: int | None = None
    language: str | None = None
    thumbnail_url: str | None = None


@dataclass(frozen=True)
class DiscoveryPage:
    items: tuple[DiscoveredItem, ...]
    next_cursor: str | None
    window_start: datetime
    window_end: datetime


class SourceAdapter(Protocol):
    def resolve(self, source: dict) -> ProviderAccount: ...
    def discover(self, account, start: datetime, end: datetime, *, cursor=None) -> DiscoveryPage: ...
    def refresh(self, ids: list[str]) -> tuple[DiscoveredItem, ...]: ...
    def context(self, account_ids=(), vod_ids=()) -> dict: ...


def adapter_capability(namespace):
    if namespace == 'twitch':
        return {'namespace': 'twitch', 'discovery': 'automated', 'acquisition': 'unavailable', 'credential_type': 'app-token'}
    return {'namespace': namespace, 'discovery': 'manual-only', 'acquisition': 'unavailable', 'credential_type': None}
