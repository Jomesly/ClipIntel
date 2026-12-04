"""Offline manual link identity; no provider lookup, metadata copy or URL fetch."""
from dataclasses import dataclass
import re
from urllib.parse import parse_qsl, urlsplit

from clipintel.adapters.url_rules import normalize_url
from clipintel.management.errors import ManagementError


_MAX_MS = 2**53 - 1
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_TIME_COMPONENTS = re.compile(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", re.ASCII)


@dataclass(frozen=True, slots=True)
class ManualLinkURL:
    typed_url: str
    canonical_url: str
    canonical_identity: str
    provider_namespace: str | None
    platform_content_id: str | None
    start_ms: int | None
    end_ms: int | None
    selection_method: str | None
    selection_state: str


def _invalid_url():
    raise ManagementError(
        422, "unsafe_url",
        "Use a public HTTPS link without credentials, fragments or unsupported query fields.",
        ["url"],
    ) from None


def _validate_ms(value, field):
    if value is not None and (type(value) is not int or not 0 <= value <= _MAX_MS):
        raise ManagementError(
            422, "invalid_bounds", "Timestamps must be nonnegative safe integer milliseconds.", [field],
        ) from None


def _url_start_ms(value, key):
    if re.fullmatch(r"[0-9]+", value):
        seconds = int(value)
    elif key == "t" and value and (match := _TIME_COMPONENTS.fullmatch(value)):
        hours, minutes, seconds = (int(part or 0) for part in match.groups())
        seconds += hours * 3600 + minutes * 60
    else:
        _invalid_url()
    milliseconds = seconds * 1000
    if milliseconds > _MAX_MS:
        _invalid_url()
    return milliseconds


def normalize_manual_link(
    url: str,
    explicit_start_ms: int | None = None,
    explicit_end_ms: int | None = None,
) -> ManualLinkURL:
    """Preserve exact validated input and derive only offline identity/bounds.

    YouTube video aliases use a video identity independent of timestamps. ``t``
    accepts integer seconds or ordered h/m/s components; ``start`` accepts integer
    seconds. Other public links stay generic and must have no query or fragment.
    URL-provided starts keep ``user-url`` provenance even when explicit values
    agree. No URL or explicit bound implies no selection, never a fake highlight.
    """
    _validate_ms(explicit_start_ms, "start_ms")
    _validate_ms(explicit_end_ms, "end_ms")
    if not isinstance(url, str):
        _invalid_url()
    canonical_url = normalize_url(url)
    parsed = urlsplit(url)
    pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    query = dict(pairs)
    provider_namespace = video_id = None
    url_start = None

    if parsed.hostname.lower() in _YOUTUBE_HOSTS:
        path = parsed.path.rstrip("/")
        if parsed.hostname.lower() == "youtu.be":
            video_id = path.removeprefix("/")
            allowed_query = {"t", "start"}
        elif path == "/watch":
            video_id = query.get("v", "")
            allowed_query = {"v", "t", "start"}
        elif path in ("/shorts", "/live") or path.startswith(("/shorts/", "/live/")):
            video_id = path.split("/", 2)[-1] if path.count("/") >= 2 else ""
            allowed_query = {"t", "start"}
        else:
            allowed_query = set()
        if any(key not in allowed_query for key in query):
            _invalid_url()
        if video_id is not None:
            if not _VIDEO_ID.fullmatch(video_id):
                _invalid_url()
            provider_namespace = "youtube"
            canonical_url = f"https://www.youtube.com/watch?v={video_id}"
            starts = [_url_start_ms(query[key], key) for key in ("t", "start") if key in query]
            if starts:
                if any(value != starts[0] for value in starts):
                    _invalid_url()
                url_start = starts[0]
    elif parsed.query:
        # normalize_url already rejects this for unrecognized hosts; keep this
        # boundary explicit if source management gains other query forms later.
        _invalid_url()

    if url_start is not None and explicit_start_ms is not None and url_start != explicit_start_ms:
        raise ManagementError(
            422, "conflicting_bounds", "URL and explicit start timestamps disagree.", ["url", "start_ms"],
        ) from None
    start_ms = url_start if url_start is not None else explicit_start_ms
    if explicit_end_ms is not None and (start_ms is None or explicit_end_ms <= start_ms):
        raise ManagementError(
            422, "invalid_bounds", "An end timestamp requires a start and must be later than it.",
            ["start_ms", "end_ms"],
        ) from None
    method = "user-url" if url_start is not None else "human-selected" if start_ms is not None else None
    state = "none" if start_ms is None else "start-only" if explicit_end_ms is None else "bounded"
    identity = f"youtube:{video_id}" if video_id is not None else canonical_url
    return ManualLinkURL(
        typed_url=url, canonical_url=canonical_url, canonical_identity=identity,
        provider_namespace=provider_namespace, platform_content_id=video_id,
        start_ms=start_ms, end_ms=explicit_end_ms,
        selection_method=method, selection_state=state,
    )
