"""Bounded official public-metadata requests with a header-only session key.

One call makes one quota-charged attempt. The durable scheduler owns bounded
retries; this transport returns retry timestamps without sleeping. Network
workers never write to storage, including after a caller's total deadline.
"""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import ipaddress
import json
import queue
import socket
import threading
import time
from zoneinfo import ZoneInfo
import zlib

import httpx

from .http import ProviderError, ProviderResponse
from .secrets import CredentialError

UTC = timezone.utc
HOST = 'www.googleapis.com'
PREFIX = '/youtube/v3/'
LIMIT = 2 * 1024 * 1024
PARAMETERS = {
    'channels': frozenset(('part', 'fields', 'id', 'forHandle', 'forUsername', 'maxResults')),
    'playlistItems': frozenset(('part', 'fields', 'playlistId', 'pageToken', 'maxResults')),
    'videos': frozenset(('part', 'fields', 'id', 'maxResults')),
}


def utcnow():
    return datetime.now(UTC)


class YouTubeProviderError(ProviderError):
    def __init__(self, code, status=None, retry_at=None, retryable=False):
        self.code, self.status, self.retry_at, self.retryable = code, status, retry_at, retryable
        RuntimeError.__init__(self, 'YouTube request could not complete (' + code + ').')


def _resolve(host, port):
    return list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))


class PinnedYouTubeTransport(httpx.BaseTransport):
    """Pin a validated public numeric destination while retaining TLS hostname."""
    def __init__(self, resolver=None, transport=None):
        self.resolver = resolver if resolver is not None else _resolve
        self.transport = transport if transport is not None else httpx.HTTPTransport(
            verify=True, trust_env=False, retries=0,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=0))

    def handle_request(self, request):
        if (request.method != 'GET' or request.url.scheme != 'https' or request.url.host != HOST
                or request.url.port not in (None, 443) or request.url.username or request.url.password
                or request.url.path not in {PREFIX + endpoint for endpoint in PARAMETERS}
                or any(name.lower() in ('key', 'access_token', 'oauth_token') for name in request.url.params)):
            raise YouTubeProviderError('endpoint')
        try:
            addresses = self.resolver(HOST, 443)
            if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
                raise YouTubeProviderError('unsafe_address')
        except (ValueError, OSError, TypeError):
            raise YouTubeProviderError('unsafe_address') from None
        headers = dict(request.headers)
        headers['host'] = HOST
        extensions = dict(request.extensions)
        extensions['sni_hostname'] = HOST
        pinned = httpx.Request('GET', request.url.copy_with(host=addresses[0]), headers=headers,
                               stream=request.stream, extensions=extensions)
        return self.transport.handle_request(pinned)

    def close(self):
        self.transport.close()


def _query(endpoint, params, api_key):
    if not isinstance(endpoint, str) or endpoint not in PARAMETERS:
        raise YouTubeProviderError('endpoint')
    if params is None:
        return {}
    if not isinstance(params, dict) or len(params) > len(PARAMETERS[endpoint]):
        raise YouTubeProviderError('invalid_request')
    copied = {}
    for name, value in params.items():
        if name not in PARAMETERS[endpoint]:
            raise YouTubeProviderError('invalid_request')
        if name == 'maxResults':
            if type(value) is not int or not 1 <= value <= 50:
                raise YouTubeProviderError('invalid_request')
        elif (not isinstance(value, str) or not 1 <= len(value) <= 4096
              or any(ord(c) < 32 or ord(c) == 127 for c in value) or api_key in value):
            raise YouTubeProviderError('invalid_request')
        copied[name] = value
    return copied


def _retry_headers(response, now):
    raw = response.headers.get('retry-after', '')
    seconds = None
    if raw.isascii() and raw.isdecimal() and len(raw) <= 12:
        seconds = max(1, min(86400, int(raw)))
    else:
        try:
            date = parsedate_to_datetime(raw)
            if date.utcoffset() is not None:
                seconds = max(1, min(86400, int((date.astimezone(UTC) - now).total_seconds())))
        except (ValueError, TypeError, OverflowError):
            pass
    return ({'retry-after': str(seconds)}, now + timedelta(seconds=seconds)) if seconds is not None else ({}, None)


def _quota_reset(now):
    pacific = now.astimezone(ZoneInfo('America/Los_Angeles'))
    tomorrow = pacific.date() + timedelta(days=1)
    return datetime.combine(tomorrow, datetime.min.time(), tzinfo=pacific.tzinfo).astimezone(UTC)


def _contains_secret(value, secret):
    if isinstance(value, str):
        return secret in value
    if isinstance(value, dict):
        return any(secret in key or _contains_secret(item, secret) for key, item in value.items())
    if isinstance(value, list):
        return any(_contains_secret(item, secret) for item in value)
    return False


class YouTubeHttp:
    def __init__(self, key_store, quota, *, transport=None, clock=None):
        self.key_store = key_store
        self.quota = quota
        self.clock = clock if clock is not None else utcnow
        self.client = httpx.Client(transport=transport if transport is not None else PinnedYouTubeTransport(),
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(10, connect=5, pool=5, write=10),
            limits=httpx.Limits(max_connections=2))
        self._workers = threading.BoundedSemaphore(2)
        self._lock = threading.RLock()
        self._closed = False
        self.request_count = 0

    def status(self):
        with self._lock:
            return {'request_count': self.request_count, 'state': 'closed' if self._closed else 'ready'}

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.client.close()

    def _current(self, generation):
        if self.key_store.status().get('generation') != generation:
            raise YouTubeProviderError('credentials_changed')
        with self._lock:
            if self._closed:
                raise YouTubeProviderError('worker_stopping')

    def request(self, endpoint, params=None, *, deadline=None):
        started = time.monotonic()
        with self._lock:
            if self._closed:
                raise YouTubeProviderError('worker_stopping')
        seconds = min(20., (deadline - self.clock()).total_seconds()) if deadline is not None else 20.
        if seconds <= 0:
            raise YouTubeProviderError('timeout', retryable=True)
        try:
            credentials = self.key_store.load_key()
        except CredentialError:
            raise YouTubeProviderError('credentials_missing') from None
        query = _query(endpoint, params, credentials.api_key)
        if not self._workers.acquire(blocking=False):
            raise YouTubeProviderError('transport_busy', retry_at=self.clock() + timedelta(seconds=1), retryable=True)
        reservation = None
        handed_off = False
        try:
            # Reserve and record on the calling thread. Background DNS/TLS/body
            # workers have no store handle and cannot persist after a timeout.
            self._current(credentials.generation)
            reservation = self.quota.reserve(endpoint, self.clock())
            if getattr(reservation, 'project_reference', credentials.project_reference) != credentials.project_reference:
                raise YouTubeProviderError('project_mismatch')
            self._current(credentials.generation)
            if time.monotonic() - started >= seconds:
                raise YouTubeProviderError('timeout', retryable=True)
            self.quota.record_attempt(reservation)
            with self._lock:
                self.request_count += 1
            result = queue.Queue(maxsize=1)
            def run():
                try:
                    value = self._perform(endpoint, query, credentials, started, seconds)
                    result.put((True, value))
                except ProviderError as error:
                    result.put((False, error))
                except Exception:
                    result.put((False, YouTubeProviderError('network', retryable=True)))
                finally:
                    self._workers.release()
            threading.Thread(target=run, name='clipintel-youtube-io', daemon=True).start()
            handed_off = True
            try:
                successful, value = result.get(timeout=max(0., seconds - (time.monotonic() - started)))
            except queue.Empty:
                self.quota.finish(reservation, 'timeout')
                reservation = None
                raise YouTubeProviderError('timeout', retryable=True) from None
            # Old failures must neither affect replacement credentials nor be
            # returned as the new session's result. Quota still charges its
            # original project/day reservation.
            with self.key_store.generation_guard():
                try:
                    self._current(credentials.generation)
                except ProviderError:
                    self.quota.finish(reservation, 'credentials_changed')
                    reservation = None
                    raise
                self.quota.finish(reservation, 'success' if successful else value.code)
                reservation = None
                self._current(credentials.generation)
                if not successful:
                    raise value
                return value
        except ProviderError:
            if reservation is not None:
                self.quota.finish(reservation, 'cancelled-before-attempt')
            raise
        finally:
            if not handed_off:
                self._workers.release()

    def _perform(self, endpoint, params, credentials, started, seconds):
        headers = {'Accept': 'application/json', 'Accept-Encoding': 'gzip, deflate',
                   'x-goog-api-key': credentials.api_key}
        try:
            self._current(credentials.generation)
            remaining = seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise YouTubeProviderError('timeout', retryable=True)
            with self.client.stream('GET', 'https://' + HOST + PREFIX + endpoint, params=params,
                    headers=headers, timeout=httpx.Timeout(min(10, remaining), connect=min(5, remaining),
                                                          pool=min(5, remaining))) as response:
                safe_headers, retry_at = _retry_headers(response, self.clock())
                if 300 <= response.status_code < 400:
                    raise YouTubeProviderError('redirect', response.status_code)
                body = self._body(response, started, seconds)
                if response.status_code >= 400:
                    code = {400: 'invalid_request', 401: 'authentication', 403: 'forbidden', 404: 'unavailable',
                            429: 'rate_limited'}.get(response.status_code, 'provider_error')
                    if response.status_code == 403:
                        try:
                            error_body = json.loads(body)
                            reasons = {item.get('reason') for item in error_body.get('error', {}).get('errors', []) if isinstance(item, dict)}
                            if 'quotaExceeded' in reasons or 'dailyLimitExceeded' in reasons:
                                code, retry_at = 'quota_exceeded', _quota_reset(self.clock())
                        except (ValueError, TypeError, AttributeError):
                            pass
                    retryable = response.status_code == 429 or response.status_code >= 500 or code == 'quota_exceeded'
                    if retryable and retry_at is None:
                        retry_at = self.clock() + timedelta(seconds=60 if response.status_code == 429 else 1)
                    raise YouTubeProviderError(code, response.status_code, retry_at, retryable)
                if credentials.api_key.encode() in body:
                    raise YouTubeProviderError('invalid_response')
                value = json.loads(body, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                if not isinstance(value, dict) or _contains_secret(value, credentials.api_key):
                    raise YouTubeProviderError('invalid_response')
                return ProviderResponse(value, safe_headers, response.status_code)
        except ProviderError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise YouTubeProviderError('timeout', retryable=True) from None
        except (httpx.HTTPError, OSError):
            raise YouTubeProviderError('network', retryable=True) from None
        except (ValueError, UnicodeError, RecursionError, zlib.error):
            raise YouTubeProviderError('invalid_response') from None

    @staticmethod
    def _body(response, started, seconds):
        decoder = None
        encoding = response.headers.get('content-encoding', 'identity').lower()
        if encoding not in ('identity', '', 'gzip', 'x-gzip', 'deflate'):
            raise YouTubeProviderError('invalid_response')
        if not response.is_stream_consumed:
            if encoding in ('gzip', 'x-gzip'):
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            elif encoding == 'deflate':
                decoder = zlib.decompressobj()
        chunks = (response.content,) if response.is_stream_consumed else response.iter_raw(chunk_size=65536)
        body = bytearray()
        wire_bytes = 0
        for chunk in chunks:
            if time.monotonic() - started >= seconds:
                raise YouTubeProviderError('timeout', retryable=True)
            wire_bytes += len(chunk)
            if wire_bytes > LIMIT:
                raise YouTubeProviderError('response_limit')
            expanded = decoder.decompress(chunk, LIMIT - len(body) + 1) if decoder else chunk
            if len(body) + len(expanded) > LIMIT or (decoder and decoder.unconsumed_tail):
                raise YouTubeProviderError('response_limit')
            body.extend(expanded)
        if decoder and (not decoder.eof or decoder.unused_data):
            raise YouTubeProviderError('invalid_response')
        return bytes(body)
