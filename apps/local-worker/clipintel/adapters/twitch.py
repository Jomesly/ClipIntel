"""Official Twitch metadata adapter. Acquisition is deliberately unavailable."""
from datetime import datetime, timezone
import math
import re
from urllib.parse import urlsplit
from .base import ProviderAccount, DiscoveredItem, DiscoveryPage, adapter_capability
from ..integrations.http import ProviderError

UTC = timezone.utc


def _id(value, clip=False):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}' if clip else r'[0-9]{1,30}', value):
        raise ProviderError('invalid_response')
    return value


def _datetime(value):
    if value in (None, ''):
        return None
    try:
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError()
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.utcoffset() is None:
            raise ValueError()
        return result.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        raise ProviderError('invalid_response') from None


def _number(value, integer=False):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or (integer and type(value) is not int):
        raise ProviderError('invalid_response')
    return value


class TwitchAdapter:
    def __init__(self, http, token_provider):
        self.http, self.tokens = http, token_provider

    def capabilities(self):
        return adapter_capability('twitch')

    def _request(self, endpoint, params):
        for attempt in range(2):
            token = self.tokens.get_token()
            try:
                return self.http.request(endpoint, params, token=token.access_token, client_id=token.client_id).data
            except ProviderError as error:
                if error.status != 401:
                    raise
                self.tokens.invalidate()
                if attempt:
                    self.tokens.block('authentication')
                    raise
        raise ProviderError('authentication', 401)

    @staticmethod
    def _rows(response):
        rows = response.get('data')
        if not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(row, dict) for row in rows):
            raise ProviderError('invalid_response')
        return rows

    def resolve(self, source):
        try:
            parsed = urlsplit(source.get('url', ''))
            login = parsed.path.strip('/')
            if parsed.scheme != 'https' or parsed.hostname not in {'www.twitch.tv', 'twitch.tv'} or parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.query or parsed.fragment or not re.fullmatch(r'[A-Za-z0-9_]{1,25}', login):
                raise ValueError()
        except (TypeError, ValueError):
            raise ProviderError('source_url') from None
        canonical = source.get('canonical_id')
        if canonical is not None:
            _id(canonical)
        # Look up both selectors in one official request. A renamed account is
        # still found by ID if its old login no longer exists; an edited or
        # recycled login resolving elsewhere is an explicit identity conflict.
        params = {'id': canonical, 'login': login.lower()} if canonical else {'login': login.lower()}
        rows = self._rows(self._request('users', params))
        if not rows:
            raise ProviderError('account_unavailable', 404)
        if canonical and {_id(row.get('id')) for row in rows} != {canonical}:
            raise ProviderError('identity_conflict')
        if len(rows) != 1:
            raise ProviderError('invalid_response')
        row = rows[0]
        provider_id = _id(row.get('id'))
        if canonical and provider_id != canonical:
            raise ProviderError('identity_conflict')
        actual_login, display_name = row.get('login'), row.get('display_name')
        if not isinstance(actual_login, str) or not re.fullmatch(r'[a-z0-9_]{1,25}', actual_login) or not isinstance(display_name, str) or not 1 <= len(display_name) <= 120:
            raise ProviderError('invalid_response')
        return ProviderAccount(provider_id, actual_login, display_name)

    @staticmethod
    def _item(row, requested_account=None):
        provider_id, account_id = _id(row.get('id'), clip=True), _id(row.get('broadcaster_id'))
        if requested_account is not None and account_id != requested_account:
            raise ProviderError('identity_conflict')
        title = row.get('title')
        if not isinstance(title, str) or len(title) > 2000 or any(ord(c) < 32 and c not in '\n\t' for c in title):
            raise ProviderError('invalid_response')
        vod = row.get('video_id')
        vod = None if vod in (None, '') else _id(vod)
        language = row.get('language')
        if language is not None and (not isinstance(language, str) or len(language) > 40):
            raise ProviderError('invalid_response')
        thumbnail = row.get('thumbnail_url')
        if isinstance(thumbnail, str) and len(thumbnail) <= 2048:
            try:
                parsed = urlsplit(thumbnail)
                if parsed.scheme != 'https' or not parsed.hostname or not (parsed.hostname == 'twitch.tv' or parsed.hostname.endswith('.twitch.tv') or parsed.hostname.endswith('.jtvnw.net')) or parsed.username or parsed.password or parsed.port not in (None, 443):
                    thumbnail = None
            except ValueError:
                thumbnail = None
        else:
            thumbnail = None
        return DiscoveredItem(provider_id, account_id, 'https://clips.twitch.tv/' + provider_id, title,
                              _datetime(row.get('created_at')), _number(row.get('duration')), vod,
                              _number(row.get('vod_offset')), _number(row.get('view_count'), integer=True),
                              language, thumbnail)

    def discover(self, account, start, end, *, cursor=None):
        account_id = _id(account.provider_id if isinstance(account, ProviderAccount) else account)
        if not isinstance(start, datetime) or not isinstance(end, datetime) or start.utcoffset() is None or end.utcoffset() is None or end <= start:
            raise ProviderError('window')
        # Provider truncates seconds; keep minute coverage explicit to callers.
        if start.second or start.microsecond or end.second or end.microsecond:
            raise ProviderError('window_alignment')
        params = {'broadcaster_id': account_id, 'started_at': start.astimezone(UTC).isoformat().replace('+00:00', 'Z'),
                  'ended_at': end.astimezone(UTC).isoformat().replace('+00:00', 'Z'), 'first': 100}
        if cursor is not None:
            if not isinstance(cursor, str) or not 1 <= len(cursor) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in cursor):
                raise ProviderError('cursor')
            params['after'] = cursor
        data = self._request('clips', params)
        rows = self._rows(data)
        pagination = data.get('pagination', {})
        if not isinstance(pagination, dict):
            raise ProviderError('invalid_response')
        next_cursor = pagination.get('cursor') or None
        if next_cursor is not None and (not isinstance(next_cursor, str) or len(next_cursor) > 2048 or any(ord(c) < 33 or ord(c) > 126 for c in next_cursor)):
            raise ProviderError('invalid_response')
        return DiscoveryPage(tuple(self._item(row, account_id) for row in rows), next_cursor, start, end)

    def refresh(self, ids):
        identifiers = list(dict.fromkeys(_id(value, clip=True) for value in ids))
        found = []
        for index in range(0, len(identifiers), 100):
            batch = identifiers[index:index + 100]
            rows = self._rows(self._request('clips', [('id', value) for value in batch]))
            for row in rows:
                item = self._item(row)
                if item.provider_id not in batch:
                    raise ProviderError('identity_conflict')
                found.append(item)
        return tuple(found)

    def context(self, account_ids=(), vod_ids=()):
        result = {'streams': {}, 'videos': {}}
        for endpoint, values, parameter, label in [('streams', account_ids, 'user_id', 'streams'), ('videos', vod_ids, 'id', 'videos')]:
            identifiers = list(dict.fromkeys(_id(value) for value in values))
            for index in range(0, len(identifiers), 100):
                batch = identifiers[index:index + 100]
                rows = self._rows(self._request(endpoint, [(parameter, value) for value in batch]))
                for identifier in batch:
                    result[label][identifier] = {'state': 'offline' if label == 'streams' else 'unavailable'}
                for row in rows:
                    identifier = _id(row.get('user_id') if label == 'streams' else row.get('id'))
                    if identifier not in batch:
                        raise ProviderError('identity_conflict')
                    title = row.get('title')
                    if title is not None and (not isinstance(title, str) or len(title) > 2000):
                        raise ProviderError('invalid_response')
                    result[label][identifier] = {'state': 'live' if label == 'streams' else 'available', 'title': title,
                                                'game_id': row.get('game_id') if label == 'streams' else None,
                                                'created_at': _datetime(row.get('started_at') if label == 'streams' else row.get('created_at'))}
        return result
