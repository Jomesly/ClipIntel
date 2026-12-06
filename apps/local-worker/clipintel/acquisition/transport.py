"""Fail-closed HTTPS acquisition transport with DNS pinning, redirect/manifest SSRF defense and caps."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import ipaddress
import math
import os
from pathlib import Path
import re
import socket
import threading
import time
from urllib.parse import urljoin, urlsplit

import httpx

from clipintel.discovery.models import utc
from clipintel.storage.paths import _check_ancestors_no_reparse, verify_regular_file_handle

_CGNAT = ipaddress.IPv4Network('100.64.0.0/10')
_MANIFEST_CONTENT_TYPES = frozenset({
    'application/vnd.apple.mpegurl',
    'application/x-mpegurl',
    'audio/mpegurl',
    'audio/x-mpegurl',
    'application/dash+xml',
})
_SENSITIVE_HEADERS = frozenset({'authorization', 'cookie', 'proxy-authorization', 'x-api-key'})
_DNS_LABEL = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')
_NON_PUBLIC_NETWORKS = tuple(ipaddress.ip_network(value) for value in (
    '0.0.0.0/8', '100.64.0.0/10', '127.0.0.0/8', '169.254.0.0/16',
    '192.0.0.0/24', '192.0.2.0/24', '192.88.99.0/24', '198.18.0.0/15',
    '198.51.100.0/24', '203.0.113.0/24', '224.0.0.0/4', '240.0.0.0/4',
    '::/128', '::1/128', '::ffff:0:0/96', '64:ff9b::/96', '64:ff9b:1::/48',
    '100::/64', '2001::/23', '2001:db8::/32', '2002::/16', '3fff::/20',
    'fc00::/7', 'fe80::/10', 'fec0::/10', 'ff00::/8',
))


class AcquisitionTransportError(RuntimeError):
    def __init__(self, code: str, *, status: int | None = None, retry_at: datetime | None = None, retryable: bool = False):
        self.code = code
        self.status = status
        self.retry_at = retry_at
        self.retryable = retryable
        super().__init__(f'Acquisition transport failed ({code}).')


def _canonical_dns_host(host: str, *, allow_trailing_dot: bool = False) -> str:
    if not isinstance(host, str) or not host or not host.isascii() or any(c.isspace() for c in host):
        raise ValueError('Invalid DNS hostname')
    if host.endswith('.'):
        if not allow_trailing_dot:
            raise ValueError('Trailing-dot host is not accepted')
        host = host[:-1]
    normalized = host.lower()
    if len(normalized) > 253 or '.' not in normalized:
        raise ValueError('A fully qualified DNS hostname is required')
    try:
        ipaddress.ip_address(normalized)
    except ValueError:
        pass
    else:
        raise ValueError('IP literals are not accepted as DNS hostnames')
    labels = normalized.split('.')
    if any(not _DNS_LABEL.fullmatch(label) for label in labels):
        raise ValueError('Invalid DNS hostname')
    return normalized


@dataclass(frozen=True)
class NetworkPolicy:
    # Zero network by default; callers must explicitly opt in with reviewed host allowlists.
    network_enabled: bool = False
    allowed_hosts: frozenset[str] = frozenset()
    max_redirects: int = 3
    max_bytes: int = 150_000_000
    timeout_seconds: float = 30.0
    allow_secondary_manifests: bool = False

    def __post_init__(self):
        if type(self.network_enabled) is not bool or type(self.allow_secondary_manifests) is not bool:
            raise ValueError('Invalid boolean network policy flag')
        if type(self.max_redirects) is not int or not 0 <= self.max_redirects <= 10:
            raise ValueError('Invalid max_redirects')
        if type(self.max_bytes) is not int or self.max_bytes <= 0:
            raise ValueError('Invalid max_bytes')
        if not isinstance(self.timeout_seconds, (int, float)) or isinstance(self.timeout_seconds, bool) or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError('Invalid timeout_seconds')
        if not isinstance(self.allowed_hosts, (set, frozenset)):
            raise ValueError('allowed_hosts must be a set of exact DNS hostnames')
        try:
            normalized_hosts = frozenset(_canonical_dns_host(host, allow_trailing_dot=True) for host in self.allowed_hosts)
        except (TypeError, ValueError):
            raise ValueError('allowed_hosts must contain exact DNS hostnames') from None
        object.__setattr__(self, 'allowed_hosts', normalized_hosts)


@dataclass(frozen=True)
class DownloadedPayload:
    staging_path: Path
    sha256: str
    actual_bytes: int
    final_url: str
    canonical_host: str
    content_type: str
    hops: int
    elapsed_seconds: float


def _default_resolve(host: str, port: int) -> list[str]:
    return list(dict.fromkeys(row[4][0] for row in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))


def validate_public_address(ip_str: str) -> str:
    """Verify a DNS result is globally routable and outside special-purpose ranges."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except (TypeError, ValueError):
        raise AcquisitionTransportError('unsafe_address') from None
    if isinstance(addr, ipaddress.IPv6Address) and (addr.scope_id is not None or addr.ipv4_mapped is not None):
        raise AcquisitionTransportError('unsafe_address')
    candidates = [addr]
    if isinstance(addr, ipaddress.IPv6Address) and addr.teredo is not None:
        candidates.extend(addr.teredo)
    for item in candidates:
        if (
            not item.is_global
            or item.is_private
            or item.is_loopback
            or item.is_link_local
            or item.is_multicast
            or item.is_reserved
            or item.is_unspecified
            or any(item.version == network.version and item in network for network in _NON_PUBLIC_NETWORKS)
        ):
            raise AcquisitionTransportError('unsafe_address')
    return addr.compressed


def validate_url(url: str, policy: NetworkPolicy) -> tuple[str, str]:
    """Validate and canonicalize a strict HTTPS URL to an exact allowed DNS hostname."""
    if not policy.network_enabled:
        raise AcquisitionTransportError('network_disabled')
    if (
        not isinstance(url, str) or not url or len(url) > 4096
        or any(ord(c) < 33 or ord(c) == 127 or c.isspace() for c in url)
        or '\\' in url or '#' in url
    ):
        raise AcquisitionTransportError('unsafe_scheme')
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise AcquisitionTransportError('unsafe_scheme') from None
    if parsed.scheme.lower() != 'https':
        raise AcquisitionTransportError('unsafe_scheme')
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        raise AcquisitionTransportError('unsafe_scheme')
    try:
        port = parsed.port
    except ValueError:
        raise AcquisitionTransportError('unsafe_scheme') from None
    if port not in (None, 443) or parsed.netloc.endswith(':'):
        raise AcquisitionTransportError('unsafe_scheme')
    raw_host = parsed.hostname
    if not raw_host:
        raise AcquisitionTransportError('host_not_allowed')
    try:
        ipaddress.ip_address(raw_host)
    except ValueError:
        pass
    else:
        raise AcquisitionTransportError('host_not_allowed')
    try:
        host = _canonical_dns_host(raw_host)
        normalized_url = str(httpx.URL(url))
    except (TypeError, ValueError):
        raise AcquisitionTransportError('unsafe_scheme') from None
    if host not in policy.allowed_hosts:
        raise AcquisitionTransportError('host_not_allowed')
    return normalized_url, host


def parse_retry_after(header_value: str | None, now: datetime, *, attempt: int = 1) -> datetime:
    current = utc(now)
    fallback = current + timedelta(seconds=min(1800, 30 * (2 ** max(0, attempt - 1))))
    if not header_value:
        return fallback
    raw = header_value.strip()
    if raw.isascii() and raw.isdecimal() and len(raw) <= 12:
        seconds = max(1, min(86400, int(raw)))
        return current + timedelta(seconds=seconds)
    try:
        parsed = parsedate_to_datetime(raw)
        if parsed.utcoffset() is not None:
            delta = int((parsed.astimezone(timezone.utc) - current).total_seconds())
            return current + timedelta(seconds=max(1, min(86400, delta)))
    except (TypeError, ValueError, OverflowError):
        pass
    return fallback


class PinnedAcquisitionTransport(httpx.BaseTransport):
    """Connect ONLY to freshly DNS-validated public IPs for allowed HTTPS hosts, preserving TLS SNI."""

    def __init__(self, policy: NetworkPolicy, *, resolver=None, transport=None):
        self.policy = policy
        self.resolver = resolver or _default_resolve
        self.transport = transport or httpx.HTTPTransport(
            verify=True,
            trust_env=False,
            retries=0,
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=0),
        )

    def resolve_and_pin(self, host: str) -> str:
        try:
            addresses = self.resolver(host, 443)
        except OSError:
            raise AcquisitionTransportError('unsafe_address') from None
        if not addresses:
            raise AcquisitionTransportError('unsafe_address')
        validated = [validate_public_address(addr) for addr in addresses]
        return validated[0]

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        _, host = validate_url(str(request.url), self.policy)
        pinned_ip = self.resolve_and_pin(host)
        headers = dict(request.headers)
        headers['host'] = host
        extensions = dict(request.extensions)
        extensions['sni_hostname'] = host
        pinned = httpx.Request(
            request.method,
            request.url.copy_with(host=pinned_ip),
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return self.transport.handle_request(pinned)

    def close(self):
        self.transport.close()


class BoundedAcquisitionClient:
    """Bounded direct-HTTPS acquisition and secondary URL/manifest SSRF validator."""

    def __init__(self, policy: NetworkPolicy, *, resolver=None, transport=None):
        self.policy = policy
        self.pinned = PinnedAcquisitionTransport(policy, resolver=resolver, transport=transport)
        self.client = httpx.Client(
            transport=self.pinned,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(policy.timeout_seconds, connect=min(10.0, policy.timeout_seconds)),
            limits=httpx.Limits(max_connections=2),
        )

    def close(self):
        self.client.close()

    def validate_url_and_dns(self, url: str) -> tuple[str, str, str]:
        """Validate URL policy + fresh DNS resolution without sending HTTP traffic."""
        clean_url, host = validate_url(url, self.policy)
        pinned_ip = self.pinned.resolve_and_pin(host)
        return clean_url, host, pinned_ip

    def validate_secondary_urls(self, base_url: str, secondary_urls) -> list[tuple[str, str, str]]:
        """Validate every secondary manifest, subtitle, thumbnail or media fragment URL + DNS."""
        if not self.policy.network_enabled:
            raise AcquisitionTransportError('network_disabled')
        resolved_base, _ = validate_url(base_url, self.policy)
        checked = []
        for item in secondary_urls:
            if not isinstance(item, str) or not item.strip():
                raise AcquisitionTransportError('manifest_rejected')
            target = urljoin(resolved_base, item.strip())
            checked.append(self.validate_url_and_dns(target))
        return checked

    def download(
        self,
        url: str,
        staging_path: Path,
        *,
        now: datetime,
        max_bytes: int | None = None,
        headers: dict[str, str] | None = None,
        cancellation: threading.Event | None = None,
        session_validator=None,
        rights_recheck=None,
        attempt: int = 1,
    ) -> DownloadedPayload:
        if not self.policy.network_enabled:
            raise AcquisitionTransportError('network_disabled')
        if cancellation is not None and cancellation.is_set():
            raise AcquisitionTransportError('cancelled')
        if session_validator is not None:
            session_validator()
        if rights_recheck is not None:
            rights_recheck()

        effective_max = self.policy.max_bytes if max_bytes is None else min(self.policy.max_bytes, max_bytes)
        if type(effective_max) is not int or effective_max <= 0:
            raise ValueError('Invalid effective byte ceiling')

        dest = Path(staging_path).absolute()
        if dest.exists() or dest.is_symlink() or dest.is_junction():
            raise ValueError('Staging destination must be a fresh non-linked path')
        _check_ancestors_no_reparse(dest)

        current_url, current_host = validate_url(url, self.policy)
        req_headers = dict(headers or {})
        started = time.monotonic()
        deadline = started + self.policy.timeout_seconds
        hops = 0

        while True:
            if cancellation is not None and cancellation.is_set():
                raise AcquisitionTransportError('cancelled')
            if time.monotonic() >= deadline:
                raise AcquisitionTransportError('timeout', retryable=True)
            if session_validator is not None:
                session_validator()
            if rights_recheck is not None:
                rights_recheck()

            with self.client.stream('GET', current_url, headers=req_headers) as response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    hops += 1
                    if hops > self.policy.max_redirects:
                        raise AcquisitionTransportError('redirect_limit', status=status, retryable=False)
                    location = response.headers.get('location')
                    if not location:
                        raise AcquisitionTransportError('redirect_blocked', status=status, retryable=False)
                    next_url = urljoin(current_url, location.strip())
                    _, next_host = validate_url(next_url, self.policy)
                    if next_host != current_host:
                        req_headers = {k: v for k, v in req_headers.items() if k.lower() not in _SENSITIVE_HEADERS}
                    current_url, current_host = next_url, next_host
                    continue

                if status == 401:
                    raise AcquisitionTransportError('authentication', status=401, retryable=False)
                if status == 403:
                    raise AcquisitionTransportError('forbidden', status=403, retryable=False)
                if status == 429:
                    retry_at = parse_retry_after(response.headers.get('retry-after'), now, attempt=attempt)
                    raise AcquisitionTransportError('rate_limited', status=429, retry_at=retry_at, retryable=True)
                if status >= 500:
                    retry_at = parse_retry_after(response.headers.get('retry-after'), now, attempt=attempt)
                    raise AcquisitionTransportError('unavailable', status=status, retry_at=retry_at, retryable=True)
                if status != 200:
                    raise AcquisitionTransportError('invalid_response', status=status, retryable=False)

                raw_ct = (response.headers.get('content-type') or '').split(';', 1)[0].strip().lower()
                if not self.policy.allow_secondary_manifests and raw_ct in _MANIFEST_CONTENT_TYPES:
                    raise AcquisitionTransportError('manifest_rejected', status=status, retryable=False)

                cl_raw = response.headers.get('content-length')
                if cl_raw and cl_raw.strip().isdecimal() and int(cl_raw.strip()) > effective_max:
                    raise AcquisitionTransportError('byte_limit', status=status, retryable=False)

                hasher = hashlib.sha256()
                total = 0
                first_chunk_checked = False
                with dest.open('xb') as out:
                    for chunk in response.iter_bytes(chunk_size=65536):
                        if cancellation is not None and cancellation.is_set():
                            raise AcquisitionTransportError('cancelled')
                        if time.monotonic() >= deadline:
                            raise AcquisitionTransportError('timeout', retryable=True)
                        if not first_chunk_checked and chunk:
                            first_chunk_checked = True
                            lead = chunk[:16].lstrip()
                            if not self.policy.allow_secondary_manifests and (lead.startswith(b'#EXTM3U') or lead.startswith(b'<MPD')):
                                raise AcquisitionTransportError('manifest_rejected', status=status, retryable=False)
                        total += len(chunk)
                        if total > effective_max:
                            raise AcquisitionTransportError('byte_limit', status=status, retryable=False)
                        hasher.update(chunk)
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())

                if rights_recheck is not None:
                    rights_recheck()
                if session_validator is not None:
                    session_validator()
                if total <= 0:
                    raise AcquisitionTransportError('invalid_response', status=status, retryable=False)
                verify_regular_file_handle(dest)
                return DownloadedPayload(
                    staging_path=dest,
                    sha256=hasher.hexdigest(),
                    actual_bytes=total,
                    final_url=current_url,
                    canonical_host=current_host,
                    content_type=raw_ct,
                    hops=hops,
                    elapsed_seconds=round(time.monotonic() - started, 4),
                )
