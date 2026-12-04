"""Offline manual identity and timestamp validation, without changing source URLs."""
import json
import socket

import pytest

from clipintel.management.errors import ManagementError


def normalize(url, start=None, end=None):
    # Import in the behavior call so the initial absent feature is a test failure,
    # rather than preventing collection of the rest of the regression suite.
    from clipintel.discovery.manual_urls import normalize_manual_link
    return normalize_manual_link(url, start, end)


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=Video_Abc-1",
    "https://youtube.com/watch?v=Video_Abc-1",
    "https://m.youtube.com/watch?v=Video_Abc-1",
    "https://youtu.be/Video_Abc-1",
    "https://www.youtube.com/shorts/Video_Abc-1",
    "https://www.youtube.com/live/Video_Abc-1/",
])
def test_video_aliases_share_identity_but_keep_typed_user_input(url, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("Manual URL normalization must not resolve or fetch links")
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    result = normalize(url)
    assert result.typed_url == url
    assert result.canonical_url == "https://www.youtube.com/watch?v=Video_Abc-1"
    assert result.canonical_identity == "youtube:Video_Abc-1"
    assert result.provider_namespace == "youtube"
    assert result.platform_content_id == "Video_Abc-1"
    assert result.start_ms is None
    assert result.end_ms is None
    assert result.selection_method is None
    assert result.selection_state == "none"


@pytest.mark.parametrize("suffix, expected_ms", [
    ("t=0", 0), ("t=90", 90000), ("t=90s", 90000),
    ("t=1m30s", 90000), ("t=1h2m3s", 3723000),
    ("t=2h", 7200000), ("start=120", 120000),
    ("t=1m&start=60", 60000),
])
def test_supported_url_timestamp_is_separate_from_video_identity(suffix, expected_ms):
    result = normalize("https://youtu.be/Video_Abc-1?" + suffix)
    assert result.canonical_identity == "youtube:Video_Abc-1"
    assert result.start_ms == expected_ms
    assert result.end_ms is None
    assert result.selection_method == "user-url"
    assert result.selection_state == "start-only"


def test_equal_explicit_and_url_start_remains_attributable_to_user_url():
    result = normalize("https://youtube.com/watch?v=Video_Abc-1&t=30", 30000, 45000)
    assert (result.start_ms, result.end_ms) == (30000, 45000)
    assert result.selection_method == "user-url"
    assert result.selection_state == "bounded"


@pytest.mark.parametrize("start,end,state", [
    (None, None, "none"), (0, None, "start-only"),
    (0, 30000, "bounded"), (12345, 12346, "bounded"),
    (2**53-2, 2**53-1, "bounded"),
])
def test_explicit_safe_integer_millisecond_bounds(start, end, state):
    result = normalize("https://example.com/Video", start, end)
    assert result.start_ms == start
    assert result.end_ms == end
    assert result.selection_state == state
    assert result.selection_method == (None if start is None else "human-selected")


@pytest.mark.parametrize("start,end", [
    (None, 100), (-1, None), (False, None), (True, 100),
    (1.0, None), (1.5, None), (float("inf"), None),
    (float("nan"), None), ("1", None), (2**53, None),
    (0, False), (0, -1), (100, 100), (100, 99),
    (0, 1.0), (0, 2**53),
])
def test_invalid_or_ambiguous_bounds_fail_closed(start, end):
    with pytest.raises(ManagementError) as caught:
        normalize("https://example.com/Video", start, end)
    assert caught.value.status == 422


@pytest.mark.parametrize("url", [
    "https://youtu.be/Video_Abc-1?t=30&start=31",
    "https://youtu.be/Video_Abc-1?t=30&t=30",
    "https://youtu.be/Video_Abc-1?t=-1",
    "https://youtu.be/Video_Abc-1?t=1.5",
    "https://youtu.be/Video_Abc-1?t=1s2m",
    "https://youtu.be/Video_Abc-1?t=1h1h",
    "https://youtu.be/Video_Abc-1?t=",
    "https://youtu.be/Video_Abc-1?start=1m",
    "https://youtu.be/Video_Abc-1?t=9007199254741",
    "https://youtu.be/Video_Abc-1?v=OtherVideo",
    "https://youtube.com/shorts/Video_Abc-1?v=OtherVideo",
    "https://youtube.com/watch",
    "https://youtube.com/watch?v=",
    "https://youtube.com/watch?v=One&v=Two",
    "https://youtube.com/watch/Video_Abc-1?v=OtherVideo",
    "https://youtu.be/Video_Abc-1/extra",
    "https://youtube.com/shorts/",
    "https://youtube.com/live/Video_Abc-1/extra",
])
def test_ambiguous_video_urls_and_unsupported_timestamps_are_rejected(url):
    with pytest.raises(ManagementError) as caught:
        normalize(url)
    assert caught.value.status == 422


def test_url_and_explicit_timestamp_conflict_is_not_silently_resolved():
    with pytest.raises(ManagementError) as caught:
        normalize("https://youtu.be/Video_Abc-1?t=30", 31000)
    assert caught.value.status == 422


@pytest.mark.parametrize("url", [
    "https://example.com/Case",
    "https://example.com/case",
    "https://www.youtube.com/@HumanTypedChannel",
    "https://www.youtube.com/channel/ChannelFixture",
    "https://www.twitch.tv/videos/123456789",
    "https://new-platform.example/Video_Abc-1",
])
def test_generic_links_never_invent_provider_identities(url):
    result = normalize(url)
    assert result.typed_url == url
    assert result.canonical_identity == url
    assert result.canonical_url == url
    assert result.provider_namespace is None
    assert result.platform_content_id is None


def test_generic_host_normalization_preserves_path_case():
    result = normalize("https://EXAMPLE.com:443/Case")
    assert result.typed_url == "https://EXAMPLE.com:443/Case"
    assert result.canonical_identity == "https://example.com/Case"


@pytest.mark.parametrize("url", [
    "file:///C:/private", "javascript:alert(1)", "http://example.com/Video",
    "https://user:fixture-secret@example.com/Video",
    "https://127.0.0.1/Video", "https://[::1]/Video",
    "https://localhost/Video", "https://foo.internal/Video",
    "https://example.com/?token=fixture-secret",
    "https://example.com/#access_token=fixture-secret",
    "https://youtube.com/watch?v=Video_Abc-1&key=fixture-secret",
    "https://youtube.com/watch?v=Video_Abc-1&list=fixture-secret",
    "https://youtube.com/watch?v=Video_Abc-1#t=30",
    "https://youtube.com/@Channel?t=30",
    "https://youtube.com/unknown?v=Video_Abc-1",
    "https://example.com/password%3Dfixture-secret",
    "https://example.com/Video\n", " https://example.com/Video",
    "https://example.com/" + "a"*2050,
])
def test_unsafe_input_is_rejected_without_echoing_secret(url, caplog):
    with pytest.raises(ManagementError) as caught:
        normalize(url)
    assert caught.value.status == 422
    assert "fixture-secret" not in str(caught.value) + json.dumps(caught.value.detail()) + caplog.text


def test_management_channel_normalization_stays_unchanged():
    from clipintel.adapters.url_rules import normalize_url
    assert normalize_url("https://youtube.com/channel/ChannelFixture/") == "https://www.youtube.com/channel/ChannelFixture"
    # Source management deliberately keeps time query parameters; manual video
    # selection has its own narrower identity contract.
    assert normalize_url("https://youtu.be/Video_Abc-1?t=30") == "https://www.youtube.com/watch?t=30&v=Video_Abc-1"
