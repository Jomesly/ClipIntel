"""Official channels/uploads/video metadata only; no search, scoring or media."""
from datetime import datetime, timezone
import math
import re
from urllib.parse import unquote, urlsplit

from ..discovery.youtube_models import YouTubeChannel, UploadItem, UploadPage, YouTubeVideo
from ..integrations.http import ProviderError
from ..integrations.youtube_http import YouTubeProviderError

UTC = timezone.utc


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', value):
        raise YouTubeProviderError('invalid_response')
    return value


def _object(value):
    if not isinstance(value, dict):
        raise YouTubeProviderError('invalid_response')
    return value


def _text(value, *, optional=False, limit=2000):
    if optional and value is None:
        return None
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 and c not in '\n\t' for c in value):
        raise YouTubeProviderError('invalid_response')
    return value


def _datetime(value):
    if value in (None, ''):
        return None
    try:
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError()
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is None:
            raise ValueError()
        return parsed.astimezone(UTC)
    except (ValueError, TypeError, OverflowError):
        raise YouTubeProviderError('invalid_response') from None


def _duration(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 64:
        raise YouTubeProviderError('invalid_response')
    match = re.fullmatch(r'P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?', value)
    if match is None or not any(match.groups()) or ('T' in value and not any(match.groups()[1:])):
        raise YouTubeProviderError('invalid_response')
    days, hours, minutes, seconds = (float(part) if part is not None else 0. for part in match.groups())
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    if not math.isfinite(total) or total < 0 or total > (2**53 - 1) / 1000:
        raise YouTubeProviderError('invalid_response')
    return total


def _cursor(value, *, error='invalid_response'):
    if value is None:
        return None
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise YouTubeProviderError(error)
    return value


def _selector(source):
    try:
        if not isinstance(source, dict):
            raise ValueError()
        url = source.get('url', '')
        if not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or ord(c) < 32 for c in url) or '\\' in url:
            raise ValueError()
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname not in {'youtube.com', 'www.youtube.com', 'm.youtube.com'}
                or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError()
        path = unquote(parsed.path).rstrip('/')
        if path.startswith('/channel/') and path.count('/') == 2:
            return 'id', _id(path.split('/')[-1])
        if path.startswith('/@') and path.count('/') == 1:
            handle = path[1:]
            if not 2 <= len(handle) <= 101 or any(not (c.isalnum() or c in '@._-') for c in handle) or '@' in handle[1:]:
                raise ValueError()
            return 'forHandle', handle
        if path.startswith('/user/') and path.count('/') == 2:
            user = path.split('/')[-1]
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', user):
                raise ValueError()
            return 'forUsername', user
        raise YouTubeProviderError('source_unresolved')
    except (ValueError, TypeError):
        raise YouTubeProviderError('source_url') from None


class YouTubeAdapter:
    def __init__(self, http, *, clock=None, provenance='provider'):
        if provenance not in ('provider', 'fixture'):
            raise ValueError('Use an explicit provider or fixture provenance.')
        self.http = http
        self.clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self.provenance = provenance

    def capabilities(self):
        return {'namespace': 'youtube', 'strategy': 'uploads-playlist', 'discovery': 'automated',
                'acquisition': 'unavailable', 'credential_type': 'api-key'}

    @staticmethod
    def _rows(response):
        rows = _object(response).get('items')
        if not isinstance(rows, list) or len(rows) > 50 or any(not isinstance(row, dict) for row in rows):
            raise YouTubeProviderError('invalid_response')
        return rows

    def _channels(self, selector, value):
        data = self.http.request('channels', {
            'part': 'snippet,contentDetails', selector: value,
            'fields': 'items(id,snippet(title,customUrl),contentDetails(relatedPlaylists/uploads))',
            'maxResults': 50}).data
        rows = self._rows(data)
        if len(rows) > 1:
            raise YouTubeProviderError('invalid_response')
        return rows

    def resolve(self, source):
        selector, value = _selector(source)
        canonical = source.get('canonical_id')
        if canonical is not None:
            canonical = _id(canonical)
            if selector == 'id' and canonical != value:
                raise YouTubeProviderError('identity_conflict')
        rows = self._channels('id' if canonical else selector, canonical or value)
        if not rows:
            raise YouTubeProviderError('account_unavailable', 404)
        row = rows[0]
        channel_id = _id(row.get('id'))
        if canonical and channel_id != canonical or selector == 'id' and channel_id != value:
            raise YouTubeProviderError('identity_conflict')
        if canonical and selector != 'id':
            try:
                aliases = self._channels(selector, value)
            except ProviderError as error:
                if error.status != 404:
                    raise
                aliases = []
            if aliases and _id(aliases[0].get('id')) != canonical:
                raise YouTubeProviderError('identity_conflict')
        snippet = _object(row.get('snippet'))
        related = _object(_object(row.get('contentDetails')).get('relatedPlaylists'))
        handle = _text(snippet.get('customUrl'), optional=True, limit=200)
        return YouTubeChannel(channel_id, _id(related.get('uploads')), _text(snippet.get('title')),
                              handle, self.clock(), self.provenance)

    def list_uploads(self, channel, page_token=None):
        channel_id, playlist_id = _id(channel.channel_id), _id(channel.uploads_playlist_id)
        params = {'part': 'snippet,contentDetails', 'playlistId': playlist_id, 'maxResults': 50,
            'fields': 'nextPageToken,items(id,snippet(playlistId,channelId,publishedAt,resourceId(kind,videoId)),contentDetails(videoId,videoPublishedAt))'}
        if page_token is not None:
            params['pageToken'] = _cursor(page_token, error='cursor')
        data = self.http.request('playlistItems', params).data
        rows = self._rows(data)
        items = []
        seen = set()
        for row in rows:
            item_id = _id(row.get('id'))
            snippet = _object(row.get('snippet'))
            details = _object(row.get('contentDetails'))
            resource = _object(snippet.get('resourceId'))
            video_id = _id(details.get('videoId'))
            if (_id(snippet.get('playlistId')) != playlist_id or _id(snippet.get('channelId')) != channel_id
                    or _id(resource.get('videoId')) != video_id or resource.get('kind') != 'youtube#video'):
                raise YouTubeProviderError('identity_conflict')
            if item_id in seen:
                raise YouTubeProviderError('invalid_response')
            seen.add(item_id)
            items.append(UploadItem(item_id, video_id, playlist_id, channel_id,
                                    _datetime(snippet.get('publishedAt')), _datetime(details.get('videoPublishedAt'))))
        return UploadPage(tuple(items), _cursor(data.get('nextPageToken')))

    def _video(self, row):
        snippet = _object(row.get('snippet'))
        details = _object(row.get('contentDetails', {}))
        live = _object(row.get('liveStreamingDetails', {}))
        status = _object(row.get('status', {}))
        state = snippet.get('liveBroadcastContent')
        state = state if state in ('none', 'live', 'upcoming') else None
        privacy = status.get('privacyStatus')
        privacy = privacy if privacy in ('public', 'unlisted', 'private') else None
        upload_status = status.get('uploadStatus')
        upload_status = upload_status if upload_status in ('deleted', 'failed', 'processed', 'rejected', 'uploaded') else None
        return YouTubeVideo(_id(row.get('id')), _id(snippet.get('channelId')), _text(snippet.get('title')),
            _datetime(snippet.get('publishedAt')), _duration(details.get('duration')), state,
            _datetime(live.get('actualStartTime')), _datetime(live.get('actualEndTime')),
            privacy, upload_status, 'available', self.clock(), self.provenance)

    def get_videos(self, video_ids):
        if not isinstance(video_ids, (list, tuple)):
            raise YouTubeProviderError('invalid_request')
        identifiers = list(dict.fromkeys(_id(value) for value in video_ids))
        results = []
        for offset in range(0, len(identifiers), 50):
            batch = identifiers[offset:offset + 50]
            data = self.http.request('videos', {'part': 'snippet,contentDetails,liveStreamingDetails,status',
                'id': ','.join(batch), 'fields': 'items(id,snippet(channelId,title,publishedAt,liveBroadcastContent),contentDetails(duration),liveStreamingDetails(actualStartTime,actualEndTime),status(privacyStatus,uploadStatus))'}).data
            seen = set()
            for row in self._rows(data):
                result = self._video(row)
                if result.video_id not in batch:
                    raise YouTubeProviderError('identity_conflict')
                if result.video_id in seen:
                    raise YouTubeProviderError('invalid_response')
                seen.add(result.video_id)
                results.append(result)
        return tuple(results)
