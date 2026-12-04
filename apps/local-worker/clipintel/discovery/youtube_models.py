"""YouTube metadata contracts; whole uploads are not selected highlights."""
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class YouTubeChannel:
    channel_id: str
    uploads_playlist_id: str
    title: str
    handle: str | None
    observed_at: datetime
    provenance: str = 'provider'


@dataclass(frozen=True)
class UploadItem:
    playlist_item_id: str
    video_id: str
    playlist_id: str
    channel_id: str
    added_at: datetime | None
    video_published_at: datetime | None


@dataclass(frozen=True)
class UploadPage:
    items: tuple[UploadItem, ...]
    next_page_token: str | None


@dataclass(frozen=True)
class YouTubeVideo:
    video_id: str
    channel_id: str
    title: str
    published_at: datetime | None
    duration_seconds: float | None
    reported_live_state: str | None
    actual_start: datetime | None
    actual_end: datetime | None
    privacy_status: str | None
    upload_status: str | None
    availability: str
    observed_at: datetime
    provenance: str = 'provider'
