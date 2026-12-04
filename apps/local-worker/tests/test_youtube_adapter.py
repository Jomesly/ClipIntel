"""Official public YouTube metadata parsing with explicitly synthetic fixtures."""
from datetime import datetime, timezone
import importlib
import importlib.util
from types import SimpleNamespace

import pytest

from clipintel.integrations.http import ProviderError

NOW = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
CHANNEL, OTHER, PLAYLIST = 'UCfixture_channel', 'UCother_channel', 'UUfixture_playlist'


class Http:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []
    def request(self, endpoint, params):
        self.calls.append((endpoint, params))
        return SimpleNamespace(data=next(self.responses))


def adapter(responses):
    name = 'clipintel.adapters.youtube'
    assert importlib.util.find_spec(name) is not None, 'Phase 3 official YouTube adapter is missing'
    http = Http(responses)
    return importlib.import_module(name).YouTubeAdapter(http, clock=lambda: NOW, provenance='fixture'), http


def channel(channel_id=CHANNEL, playlist=PLAYLIST):
    return {'id': channel_id, 'snippet': {'title': 'Fixture creator', 'customUrl': '@fixture'},
            'contentDetails': {'relatedPlaylists': {'uploads': playlist}}}


def upload(video='video_fixture', channel_id=CHANNEL, playlist=PLAYLIST):
    return {'id': 'playlist_item_' + video,
        'snippet': {'playlistId': playlist, 'channelId': channel_id, 'publishedAt': '2026-11-28T08:00:00Z',
                    'resourceId': {'kind': 'youtube#video', 'videoId': video}},
        'contentDetails': {'videoId': video, 'videoPublishedAt': '2026-11-27T07:00:00Z'}}


def video(video_id='video_fixture', channel_id=CHANNEL, duration='PT1H2M3S'):
    return {'id': video_id, 'snippet': {'channelId': channel_id, 'title': 'Fixture footage',
                'publishedAt': '2026-11-27T07:00:00Z', 'liveBroadcastContent': 'none'},
            'contentDetails': {'duration': duration}, 'status': {'privacyStatus': 'public', 'uploadStatus': 'processed'}}


@pytest.mark.parametrize('url,selector', [('https://www.youtube.com/channel/' + CHANNEL, {'id': CHANNEL}),
    ('https://www.youtube.com/@fixture', {'forHandle': '@fixture'}),
    ('https://www.youtube.com/user/fixture', {'forUsername': 'fixture'})])
def test_resolve_official_selectors_no_search_and_explicit_provenance(url, selector):
    service, http = adapter([{'items': [channel()]}])
    result = service.resolve({'url': url})
    assert result.channel_id == CHANNEL and result.uploads_playlist_id == PLAYLIST
    assert result.title == 'Fixture creator' and result.handle == '@fixture'
    assert result.observed_at == NOW and result.provenance == 'fixture'
    assert http.calls[0][0] == 'channels'
    assert all(http.calls[0][1][key] == value for key, value in selector.items())
    assert 'statistics' not in str(http.calls[0][1])
    assert service.capabilities()['strategy'] == 'uploads-playlist'


@pytest.mark.parametrize('url', ['https://www.youtube.com/c/ambiguous', 'https://www.youtube.com/ambiguous',
    'https://evil.invalid/@fixture', 'http://www.youtube.com/@fixture',
    'https://www.youtube.com/@fixture?key=bad', 'https://user:secret@www.youtube.com/@fixture',
    'https://www.youtube.com:444/@fixture'])
def test_ambiguous_or_unsafe_source_never_fetches_html_or_search(url):
    service, http = adapter([])
    with pytest.raises(ProviderError) as error:
        service.resolve({'url': url})
    assert error.value.code in ('source_url', 'source_unresolved')
    assert not http.calls


def test_confirmed_id_survives_handle_rename_but_conflicting_identity_is_rejected():
    service, _ = adapter([{'items': [channel()]}, {'items': []}])
    assert service.resolve({'url': 'https://www.youtube.com/@old', 'canonical_id': CHANNEL}).channel_id == CHANNEL
    service, _ = adapter([{'items': [channel()]}, {'items': [channel(OTHER)]}])
    with pytest.raises(ProviderError) as error:
        service.resolve({'url': 'https://www.youtube.com/@recycled', 'canonical_id': CHANNEL})
    assert error.value.code == 'identity_conflict'
    service, http = adapter([])
    with pytest.raises(ProviderError) as error:
        service.resolve({'url': 'https://www.youtube.com/channel/' + OTHER, 'canonical_id': CHANNEL})
    assert error.value.code == 'identity_conflict' and not http.calls


def test_uploads_distinguish_playlist_and_video_dates_and_preserve_opaque_cursor():
    service, http = adapter([{'items': [upload()], 'nextPageToken': 'opaque_page_token'}])
    models = importlib.import_module('clipintel.discovery.youtube_models')
    account = models.YouTubeChannel(CHANNEL, PLAYLIST, 'Fixture', None, NOW, 'fixture')
    page = service.list_uploads(account, page_token='prior_token')
    assert isinstance(page.items, tuple) and page.next_page_token == 'opaque_page_token'
    item = page.items[0]
    assert item.channel_id == CHANNEL and item.playlist_id == PLAYLIST
    assert item.added_at == datetime(2026, 11, 28, 8, tzinfo=timezone.utc)
    assert item.video_published_at == datetime(2026, 11, 27, 7, tzinfo=timezone.utc)
    assert http.calls[0][1]['pageToken'] == 'prior_token' and http.calls[0][1]['maxResults'] == 50
    assert 'statistics' not in str(http.calls[0][1])


@pytest.mark.parametrize('row', [upload(channel_id=OTHER), upload(playlist='other_playlist'),
    {**upload(), 'contentDetails': {'videoId': 'conflicting_video'}},
    {**upload(), 'snippet': {'playlistId': PLAYLIST, 'channelId': CHANNEL}},
    {**upload(), 'id': None}])
def test_upload_identity_mismatch_and_missing_required_ids_fail(row):
    service, _ = adapter([{'items': [row]}])
    models = importlib.import_module('clipintel.discovery.youtube_models')
    account = models.YouTubeChannel(CHANNEL, PLAYLIST, 'Fixture', None, NOW, 'fixture')
    with pytest.raises(ProviderError) as error:
        service.list_uploads(account)
    assert error.value.code in ('identity_conflict', 'invalid_response')


@pytest.mark.parametrize('duration,seconds', [('PT1H2M3S', 3723.), ('P1DT2H', 93600.), ('PT0.5S', .5),
    ('PT0S', 0.), (None, None)])
def test_video_duration_source_fields_nullable_status_and_no_scores(duration, seconds):
    row = video(duration=duration)
    row.pop('status')
    row['statistics'] = {'viewCount': '999999'}
    service, http = adapter([{'items': [row]}])
    result = service.get_videos(['video_fixture'])[0]
    assert result.duration_seconds == seconds and result.channel_id == CHANNEL
    assert result.privacy_status is None and result.upload_status is None
    assert result.reported_live_state == 'none' and result.actual_start is None and result.actual_end is None
    assert result.availability == 'available' and result.observed_at == NOW and result.provenance == 'fixture'
    assert not any(hasattr(result, field) for field in ('score', 'views', 'shorts', 'start_ms', 'end_ms'))
    assert 'statistics' not in http.calls[0][1]['part'] and 'statistics' not in http.calls[0][1]['fields']


@pytest.mark.parametrize('duration', ['PT', 'P', 'P-1D', 'PTNaNS', 'P1M', 'PT9999999999999999999999999999999S'])
def test_invalid_or_unbounded_duration_rejected(duration):
    service, _ = adapter([{'items': [video(duration=duration)]}])
    with pytest.raises(ProviderError) as error:
        service.get_videos(['video_fixture'])
    assert error.value.code == 'invalid_response'


def test_null_live_and_unavailable_details_remain_unknown_without_highlight():
    row = video()
    row['snippet'].pop('publishedAt')
    row['snippet'].pop('liveBroadcastContent')
    row.pop('contentDetails')
    row['liveStreamingDetails'] = {'actualStartTime': '2026-11-27T08:00:00+01:00'}
    service, _ = adapter([{'items': [row]}])
    results = service.get_videos(['video_fixture', 'missing_video'])
    assert len(results) == 1  # Missing ID stays unavailable to the coordinator.
    assert results[0].published_at is None and results[0].duration_seconds is None
    assert results[0].reported_live_state is None
    assert results[0].actual_start == datetime(2026, 11, 27, 7, tzinfo=timezone.utc)


def test_detail_batches_deduplicate_at_fifty_and_reject_unrequested_ids():
    ids = ['video_' + str(number) for number in range(51)]
    service, http = adapter([{'items': [video(identifier) for identifier in ids[:50]]},
                             {'items': [video(ids[-1])]}])
    result = service.get_videos(ids + [ids[0]])
    assert len(result) == 51 and len(http.calls) == 2
    assert len(http.calls[0][1]['id'].split(',')) == 50 and http.calls[1][1]['id'] == ids[-1]
    service, _ = adapter([{'items': [video('unrequested')]}])
    with pytest.raises(ProviderError) as error:
        service.get_videos(['video_fixture'])
    assert error.value.code == 'identity_conflict'


@pytest.mark.parametrize('response', [{'items': None}, {'items': [{}]}, {'items': [channel(), channel()]},
    {'items': [{**channel(), 'contentDetails': {}}]}, {'items': [{**channel(), 'id': 123}]}])
def test_malformed_channel_identity_contracts_fail(response):
    service, _ = adapter([response])
    with pytest.raises(ProviderError):
        service.resolve({'url': 'https://www.youtube.com/channel/' + CHANNEL})


def test_channel_numeric_looking_id_stays_string_and_no_unknown_fields_leak():
    service, _ = adapter([{'items': [{**channel('123'), 'malicious': 'execute this'}]}])
    result = service.resolve({'url': 'https://www.youtube.com/channel/123'})
    assert result.channel_id == '123' and isinstance(result.channel_id, str)
    assert not hasattr(result, 'malicious')


def test_confirmed_channel_still_resolves_when_old_handle_returns_not_found():
    service, http = adapter([{'items': [channel()]}])
    original = http.request
    def request(endpoint, params):
        if 'forHandle' in params:
            raise ProviderError('unavailable', 404)
        return original(endpoint, params)
    http.request = request
    result = service.resolve({'url': 'https://www.youtube.com/@old', 'canonical_id': CHANNEL})
    assert result.channel_id == CHANNEL


@pytest.mark.parametrize('payload', [{'items': [upload()] * 51}, {'items': [upload(), upload()]},
    {'items': [upload()], 'nextPageToken': 'bad\nsecret'}])
def test_upload_pages_reject_oversized_duplicate_or_unsafe_token(payload):
    service, _ = adapter([payload])
    models = importlib.import_module('clipintel.discovery.youtube_models')
    account = models.YouTubeChannel(CHANNEL, PLAYLIST, 'Fixture', None, NOW, 'fixture')
    with pytest.raises(ProviderError) as error:
        service.list_uploads(account)
    assert error.value.code == 'invalid_response'
