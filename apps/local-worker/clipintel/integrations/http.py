"""Bounded Twitch requests with fixed endpoints, DNS pinning and shared quota."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import ipaddress
import json
import math
import queue
import socket
import threading
import time
import zlib
import httpx

UTC = timezone.utc
ENDPOINTS = {'token': ('id.twitch.tv', '/oauth2/token', 'POST'),
             'validate': ('id.twitch.tv', '/oauth2/validate', 'GET'),
             'users': ('api.twitch.tv', '/helix/users', 'GET'),
             'clips': ('api.twitch.tv', '/helix/clips', 'GET'),
             'streams': ('api.twitch.tv', '/helix/streams', 'GET'),
             'videos': ('api.twitch.tv', '/helix/videos', 'GET')}


def utcnow():
    return datetime.now(UTC)


class ProviderError(RuntimeError):
    def __init__(self, code, status=None, retry_at=None, retryable=False):
        self.code, self.status, self.retry_at, self.retryable = code, status, retry_at, retryable
        super().__init__('Twitch request could not complete (' + code + ').')


@dataclass(frozen=True)
class ProviderResponse:
    data: dict = field(repr=False)
    headers: dict
    status_code: int


def _resolve(host, port):
    return list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))


class PinnedTwitchTransport(httpx.BaseTransport):
    """Connect to a validated numeric address, preserving TLS SNI/certificate host.

    HTTPcore's sni_hostname request extension is pinned by our installed HTTPX
    lock. No mutation of its private connection pool or resolver is required.
    """
    def __init__(self, resolver=None, transport=None):
        self.resolver = resolver or _resolve
        self.transport = transport or httpx.HTTPTransport(verify=True, trust_env=False, retries=0,
                                                       limits=httpx.Limits(max_connections=2, max_keepalive_connections=0))

    def handle_request(self, request):
        host = request.url.host
        if request.url.scheme != 'https' or host not in {'api.twitch.tv', 'id.twitch.tv'} or request.url.port not in (None, 443):
            raise ProviderError('endpoint')
        try:
            addresses = self.resolver(host, 443)
            if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
                raise ProviderError('unsafe_address')
        except (ValueError, OSError):
            raise ProviderError('unsafe_address') from None
        headers = dict(request.headers)
        headers['host'] = host
        extensions = dict(request.extensions)
        extensions['sni_hostname'] = host
        pinned = httpx.Request(request.method, request.url.copy_with(host=addresses[0]),
                               headers=headers, stream=request.stream, extensions=extensions)
        return self.transport.handle_request(pinned)

    def close(self):
        self.transport.close()


class TwitchHttp:
    def __init__(self, *, transport=None, clock=None, pace=True):
        self.clock = clock or utcnow
        self.client = httpx.Client(transport=transport or PinnedTwitchTransport(), trust_env=False,
                                  follow_redirects=False, timeout=httpx.Timeout(10, connect=5, pool=5, write=10),
                                  limits=httpx.Limits(max_connections=2))
        self.pace = pace
        self._lock = threading.RLock()
        self._blocked_until = {}
        self._next_call = {}
        self._headers = {}
        self.request_count = 0
        # Resolver and TLS libraries cannot always be interrupted safely.
        # Bound unresolved I/O to two daemon workers; callers still return by
        # the total deadline, and timed-out results can never reach the store.
        self._workers = threading.BoundedSemaphore(2)

    def close(self):
        self.client.close()

    def status(self):
        with self._lock:
            return {'request_count': self.request_count,
                    'rate_headers': {host: dict(headers) for host, headers in self._headers.items()},
                    'retry_at': {host: value.isoformat() for host, value in self._blocked_until.items()}}

    def _reserve(self, host):
        now = self.clock()
        with self._lock:
            retry = max(self._blocked_until.get(host, now), self._next_call.get(host, now))
            if retry > now:
                raise ProviderError('rate_limited', 429, retry, True)
            # Identity endpoints have a different OAuth quota. Helix calls are
            # conservatively paced without a blocking sleep or guessed bucket.
            if self.pace and host == 'api.twitch.tv':
                self._next_call[host] = now + timedelta(milliseconds=500)
            self.request_count += 1

    def _observe(self, host, response):
        now = self.clock()
        headers = {}
        for name in ('Ratelimit-Limit', 'Ratelimit-Remaining', 'Ratelimit-Reset', 'Retry-After'):
            raw = response.headers.get(name, '')
            if raw.isascii() and raw.isdecimal() and len(raw) <= 12:
                headers[name.lower()] = raw
            elif name == 'Retry-After':
                try:
                    parsed = parsedate_to_datetime(raw)
                    if parsed.utcoffset() is not None:
                        headers['retry-after'] = str(max(1, min(86400, int((parsed.astimezone(UTC) - now).total_seconds()))))
                except (TypeError, ValueError, OverflowError):
                    pass
        retry = None
        try:
            reset = float(headers.get('ratelimit-reset', 'nan'))
            if math.isfinite(reset) and 0 <= reset <= 253402300799:
                retry = datetime.fromtimestamp(reset, UTC)
            remaining = int(headers.get('ratelimit-remaining', '-1'))
            limit = int(headers.get('ratelimit-limit', '0'))
            exhausted = remaining >= 0 and remaining <= math.ceil(max(limit, 0) * .1)
        except (ValueError, OverflowError):
            exhausted = False
        if response.status_code == 429:
            header = headers.get('retry-after')
            try:
                after = now + timedelta(seconds=max(1, min(86400, float(header))))
            except (TypeError, ValueError, OverflowError):
                try:
                    after = parsedate_to_datetime(header).astimezone(UTC)
                except (TypeError, ValueError, OverflowError):
                    after = now + timedelta(seconds=60)
            retry = max(retry or now, after)
            exhausted = True
        with self._lock:
            self._headers[host] = headers
            if exhausted:
                self._blocked_until[host] = max(retry or (now + timedelta(seconds=60)), now + timedelta(seconds=1))
        return self._blocked_until.get(host) if exhausted else None

    def request(self, endpoint, params=None, *, method=None, form=None, token=None, client_id=None, deadline=None):
        seconds = min(20.0, (deadline - self.clock()).total_seconds()) if deadline else 20.0
        if seconds <= 0:
            raise ProviderError('timeout', retryable=True)
        if endpoint not in ENDPOINTS:
            raise ProviderError('endpoint')
        if not self._workers.acquire(blocking=False):
            raise ProviderError('transport_busy', retry_at=self.clock() + timedelta(seconds=1), retryable=True)
        result = queue.Queue(maxsize=1)
        def run():
            try:
                value = self._perform(endpoint, params, method=method, form=form, token=token,
                                      client_id=client_id, deadline=deadline)
                result.put((True, value))
            except ProviderError as error:
                result.put((False, error))
            except Exception:
                result.put((False, ProviderError('network', retryable=True)))
            finally:
                self._workers.release()
        threading.Thread(target=run, name='clipintel-twitch-io', daemon=True).start()
        try:
            successful, value = result.get(timeout=seconds)
        except queue.Empty:
            raise ProviderError('timeout', retryable=True) from None
        if not successful:
            raise value
        return value

    def _perform(self, endpoint, params=None, *, method=None, form=None, token=None, client_id=None, deadline=None):
        if endpoint not in ENDPOINTS:
            raise ProviderError('endpoint')
        host, path, required_method = ENDPOINTS[endpoint]
        if method is not None and method != required_method:
            raise ProviderError('endpoint')
        if endpoint != 'token' and form is not None:
            raise ProviderError('endpoint')
        headers = {'Accept': 'application/json'}
        if token is not None:
            if not isinstance(token, str) or not token or len(token) > 8192 or any(ord(c) < 33 or ord(c) > 126 for c in token):
                raise ProviderError('authentication', 401)
            headers['Authorization'] = ('OAuth ' if endpoint == 'validate' else 'Bearer ') + token
        if client_id is not None:
            if not isinstance(client_id, str) or not client_id.isascii() or not client_id.isalnum() or len(client_id) > 200:
                raise ProviderError('authentication', 401)
            headers['Client-Id'] = client_id
        now = self.clock()
        seconds = min(20.0, (deadline - now).total_seconds()) if deadline else 20.0
        if seconds <= 0:
            raise ProviderError('timeout', retryable=True)
        self._reserve(host)
        started = time.monotonic()
        try:
            with self.client.stream(required_method, 'https://' + host + path, params=params,
                                    data=form, headers=headers,
                                    timeout=httpx.Timeout(min(10, seconds), connect=min(5, seconds), pool=min(5, seconds))) as response:
                retry_at = self._observe(host, response)
                if 300 <= response.status_code < 400:
                    raise ProviderError('redirect', response.status_code)
                if response.status_code >= 400:
                    code = {400: 'invalid_request', 401: 'authentication', 403: 'forbidden', 404: 'unavailable', 429: 'rate_limited'}.get(response.status_code, 'provider_error')
                    raise ProviderError(code, response.status_code, retry_at, response.status_code == 429 or response.status_code >= 500)
                body = bytearray()
                limit = 2 * 1024 * 1024
                # Decompress incrementally ourselves. HTTPX iter_bytes decodes
                # before its chunker, allowing a tiny gzip input to allocate an
                # unbounded expanded chunk before an application size check.
                encoding = response.headers.get('content-encoding', 'identity').lower()
                decoder = None
                if not response.is_stream_consumed:
                    if encoding in ('gzip', 'x-gzip'):
                        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    elif encoding == 'deflate':
                        decoder = zlib.decompressobj()
                    elif encoding not in ('identity', ''):
                        raise ProviderError('invalid_response')
                chunks = (response.content,) if response.is_stream_consumed else response.iter_raw(chunk_size=65536)
                wire_bytes = 0
                for chunk in chunks:
                    if time.monotonic() - started > seconds:
                        raise ProviderError('timeout', retryable=True)
                    wire_bytes += len(chunk)
                    if wire_bytes > limit:
                        raise ProviderError('response_limit')
                    expanded = decoder.decompress(chunk, limit - len(body) + 1) if decoder else chunk
                    if len(body) + len(expanded) > limit or (decoder and decoder.unconsumed_tail):
                        raise ProviderError('response_limit')
                    body.extend(expanded)
                if decoder and (not decoder.eof or decoder.unused_data):
                    raise ProviderError('invalid_response')
                value = json.loads(body, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
                if not isinstance(value, dict):
                    raise ProviderError('invalid_response')
                safe_headers = dict(self._headers.get(host, {}))
                return ProviderResponse(value, safe_headers, response.status_code)
        except ProviderError:
            raise
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderError('timeout', retryable=True) from None
        except (httpx.HTTPError, OSError):
            raise ProviderError('network', retryable=True) from None
        except (ValueError, UnicodeError, RecursionError, zlib.error):
            raise ProviderError('invalid_response') from None
