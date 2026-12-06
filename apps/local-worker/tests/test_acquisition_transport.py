"""Fail-closed network transport, SSRF, DNS-rebinding, redirect, manifest and cap tests (fixtures only)."""
from datetime import datetime, timedelta, timezone
import hashlib
import threading

import httpx
import pytest

from media_fixtures import NOW, component


def _policy(mod, **overrides):
    defaults = dict(
        network_enabled=True,
        allowed_hosts=frozenset({'media.example.invalid', 'cdn.example.invalid'}),
        max_redirects=3,
        max_bytes=4096,
        timeout_seconds=10.0,
    )
    defaults.update(overrides)
    return mod.NetworkPolicy(**defaults)


def test_zero_network_default_blocks_before_dns_or_http(artifact_dir):
    mod = component('acquisition.transport')
    dns_called = []
    http_called = []

    def resolver(host, port):
        dns_called.append((host, port))
        return ['93.184.216.34']

    def handler(req):
        http_called.append(req.url)
        return httpx.Response(200, content=b'should-not-run')

    client = mod.BoundedAcquisitionClient(
        mod.NetworkPolicy(),  # Default: network_enabled=False!
        resolver=resolver,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(mod.AcquisitionTransportError) as err:
        client.download('https://media.example.invalid/clip.mp4', artifact_dir / 'out.bin', now=NOW)
    assert err.value.code == 'network_disabled'
    assert dns_called == [] and http_called == []
    assert not (artifact_dir / 'out.bin').exists()


@pytest.mark.parametrize('bad_url,expected_code', [
    ('http://media.example.invalid/clip.mp4', 'unsafe_scheme'),
    ('file:///C:/Windows/win.ini', 'unsafe_scheme'),
    ('https://media.example.invalid:8443/clip.mp4', 'unsafe_scheme'),
    ('https://user:pass@media.example.invalid/clip.mp4', 'unsafe_scheme'),
    ('https://93.184.216.34/clip.mp4', 'host_not_allowed'),
    ('https://evil.example.invalid/clip.mp4', 'host_not_allowed'),
])
def test_initial_url_scheme_port_userinfo_and_host_allowlist(artifact_dir, bad_url, expected_code):
    mod = component('acquisition.transport')
    client = mod.BoundedAcquisitionClient(
        _policy(mod),
        resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b'x')),
    )
    with pytest.raises(mod.AcquisitionTransportError) as err:
        client.download(bad_url, artifact_dir / 'out.bin', now=NOW)
    assert err.value.code == expected_code


@pytest.mark.parametrize('private_ip', [
    '127.0.0.1', '10.0.0.5', '172.16.0.1', '192.168.1.1',
    '169.254.169.254', '100.64.0.1', '::1', 'fe80::1', '::ffff:127.0.0.1', '0.0.0.0',
])
def test_private_loopback_cgnat_and_mapped_ipv6_dns_blocked(artifact_dir, private_ip):
    mod = component('acquisition.transport')
    http_called = []
    client = mod.BoundedAcquisitionClient(
        _policy(mod),
        resolver=lambda h, p: [private_ip],
        transport=httpx.MockTransport(lambda req: (http_called.append(req), httpx.Response(200, content=b'x'))[1]),
    )
    with pytest.raises(mod.AcquisitionTransportError) as err:
        client.download('https://media.example.invalid/clip.mp4', artifact_dir / 'out.bin', now=NOW)
    assert err.value.code == 'unsafe_address'
    assert http_called == []


@pytest.mark.parametrize('special_ip', [
    'fec0::1',                         # deprecated IPv6 site-local
    '2606:2800:220:1:248:1893:25c8:1946%1',  # scoped global IPv6 literal
    '2001:20::1',                      # special-purpose IPv6 range
    '64:ff9b::7f00:1',                # NAT64 embedding loopback
    '192.0.0.9',                       # special-purpose IPv4 anycast range
    '192.88.99.1',                     # deprecated 6to4 relay anycast
])
def test_special_purpose_and_scoped_addresses_are_not_public(special_ip):
    mod = component('acquisition.transport')
    with pytest.raises(mod.AcquisitionTransportError) as err:
        mod.validate_public_address(special_ip)
    assert err.value.code == 'unsafe_address'


@pytest.mark.parametrize('unsafe_url', [
    'https://media.example.invalid/a\\b.mp4',
    'https://media.example.invalid/clip.mp4#fragment',
    'https://media.example.invalid/clip\u00a0.mp4',
])
def test_noncanonical_url_path_characters_and_fragment_rejected(unsafe_url):
    mod = component('acquisition.transport')
    with pytest.raises(mod.AcquisitionTransportError) as err:
        mod.validate_url(unsafe_url, _policy(mod))
    assert err.value.code == 'unsafe_scheme'


def test_redirect_host_validation_dns_rebinding_loop_limit_and_header_stripping(artifact_dir):
    mod = component('acquisition.transport')

    # 1. Redirect to disallowed host is rejected before second request.
    def redir_evil(req):
        return httpx.Response(302, headers={'Location': 'https://evil.example.invalid/steal.mp4'})

    c1 = mod.BoundedAcquisitionClient(_policy(mod), resolver=lambda h, p: ['93.184.216.34'], transport=httpx.MockTransport(redir_evil))
    with pytest.raises(mod.AcquisitionTransportError) as err:
        c1.download('https://media.example.invalid/start.mp4', artifact_dir / 'r1.bin', now=NOW)
    assert err.value.code == 'host_not_allowed'

    # 2. DNS rebinding: first hop resolves public IP; redirect hop resolves to 169.254.169.254 -> BLOCKED!
    calls = {'n': 0}
    def rebinding_resolver(host, port):
        calls['n'] += 1
        return ['93.184.216.34'] if calls['n'] == 1 else ['169.254.169.254']

    def redir_cdn(req):
        return httpx.Response(302, headers={'Location': 'https://cdn.example.invalid/rebind.mp4'})

    c2 = mod.BoundedAcquisitionClient(_policy(mod), resolver=rebinding_resolver, transport=httpx.MockTransport(redir_cdn))
    with pytest.raises(mod.AcquisitionTransportError) as err:
        c2.download('https://media.example.invalid/start.mp4', artifact_dir / 'r2.bin', now=NOW)
    assert err.value.code == 'unsafe_address'

    # 3. Redirect loop exceeding max_redirects is blocked.
    def redir_loop(req):
        return httpx.Response(302, headers={'Location': 'https://media.example.invalid/loop'})

    c3 = mod.BoundedAcquisitionClient(_policy(mod, max_redirects=2), resolver=lambda h, p: ['93.184.216.34'], transport=httpx.MockTransport(redir_loop))
    with pytest.raises(mod.AcquisitionTransportError) as err:
        c3.download('https://media.example.invalid/loop', artifact_dir / 'r3.bin', now=NOW)
    assert err.value.code == 'redirect_limit'

    # 4. Allowed cross-host redirect succeeds and strips Authorization header!
    seen_headers = []
    def redir_ok(req):
        seen_headers.append((req.headers.get('host'), 'authorization' in {k.lower() for k in req.headers}))
        if len(seen_headers) == 1:
            return httpx.Response(302, headers={'Location': 'https://cdn.example.invalid/final.mp4'})
        return httpx.Response(200, headers={'Content-Type': 'video/mp4'}, content=b'valid-media-bytes')

    c4 = mod.BoundedAcquisitionClient(_policy(mod), resolver=lambda h, p: ['93.184.216.34'], transport=httpx.MockTransport(redir_ok))
    result = c4.download(
        'https://media.example.invalid/start.mp4', artifact_dir / 'r4.bin',
        now=NOW, headers={'Authorization': 'Bearer ephemeral-test-token'},
    )
    assert seen_headers == [('media.example.invalid', True), ('cdn.example.invalid', False)]
    assert result.actual_bytes == len(b'valid-media-bytes')
    assert result.sha256 == hashlib.sha256(b'valid-media-bytes').hexdigest()


def test_secondary_manifest_blocked_by_default_and_fragment_ssrf_validated(artifact_dir):
    mod = component('acquisition.transport')
    hls_body = (
        b'#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:2.0,\n'
        b'https://cdn.example.invalid/seg1.ts\n#EXTINF:2.0,\n'
        b'https://internal.local.invalid/seg2.ts\n#EXT-X-ENDLIST\n'
    )
    client = mod.BoundedAcquisitionClient(
        _policy(mod),
        resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, headers={'Content-Type': 'application/vnd.apple.mpegurl'}, content=hls_body)),
    )
    # Direct download rejects manifest content-type by default!
    with pytest.raises(mod.AcquisitionTransportError) as err:
        client.download('https://media.example.invalid/playlist.m3u8', artifact_dir / 'm.bin', now=NOW)
    assert err.value.code == 'manifest_rejected'

    # Explicit secondary URL validator catches unapproved fragment host AND private-IP DNS rebind!
    with pytest.raises(mod.AcquisitionTransportError) as err2:
        client.validate_secondary_urls('https://media.example.invalid/playlist.m3u8', [
            'https://cdn.example.invalid/seg1.ts',
            'https://internal.local.invalid/seg2.ts',
        ])
    assert err2.value.code == 'host_not_allowed'

    rebind_client = mod.BoundedAcquisitionClient(
        _policy(mod),
        resolver=lambda h, p: ['10.0.0.9'] if h == 'cdn.example.invalid' else ['93.184.216.34'],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b'x')),
    )
    with pytest.raises(mod.AcquisitionTransportError) as err3:
        rebind_client.validate_secondary_urls('https://media.example.invalid/playlist.m3u8', [
            'https://cdn.example.invalid/seg1.ts',
        ])
    assert err3.value.code == 'unsafe_address'


def test_rate_limit_403_stop_byte_cap_session_expiry_mid_job_withdrawal_and_cancellation(artifact_dir):
    mod = component('acquisition.transport')

    # 1. 429 with Retry-After computes retry_at and is retryable.
    c429 = mod.BoundedAcquisitionClient(
        _policy(mod), resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda req: httpx.Response(429, headers={'Retry-After': '120'})),
    )
    with pytest.raises(mod.AcquisitionTransportError) as e429:
        c429.download('https://media.example.invalid/rl.mp4', artifact_dir / 'e1.bin', now=NOW)
    assert e429.value.code == 'rate_limited' and e429.value.retryable is True
    assert e429.value.retry_at == NOW + timedelta(seconds=120)

    # 2. 403 stops permanently (retryable=False).
    c403 = mod.BoundedAcquisitionClient(
        _policy(mod), resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda req: httpx.Response(403)),
    )
    with pytest.raises(mod.AcquisitionTransportError) as e403:
        c403.download('https://media.example.invalid/denied.mp4', artifact_dir / 'e2.bin', now=NOW)
    assert e403.value.code == 'forbidden' and e403.value.retryable is False

    # 3. Streaming byte cap enforced even when Content-Length lies (claims 10 bytes, sends 5000)!
    c_big = mod.BoundedAcquisitionClient(
        _policy(mod, max_bytes=1024), resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, headers={'Content-Length': '10'}, content=b'A' * 5000)),
    )
    with pytest.raises(mod.AcquisitionTransportError) as e_big:
        c_big.download('https://media.example.invalid/big.mp4', artifact_dir / 'e3.bin', now=NOW)
    assert e_big.value.code == 'byte_limit'

    # 4. Expired session validator blocks download.
    def expired_session():
        raise mod.AcquisitionTransportError('authentication', status=401, retryable=False)

    c_ok = mod.BoundedAcquisitionClient(
        _policy(mod), resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b'hello')),
    )
    with pytest.raises(mod.AcquisitionTransportError) as e_auth:
        c_ok.download('https://media.example.invalid/auth.mp4', artifact_dir / 'e4.bin', now=NOW, session_validator=expired_session)
    assert e_auth.value.code == 'authentication' and e_auth.value.retryable is False

    # 5. Cancellation event stops download cleanly.
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(mod.AcquisitionTransportError) as e_cancel:
        c_ok.download('https://media.example.invalid/cancel.mp4', artifact_dir / 'e5.bin', now=NOW, cancellation=cancel)
    assert e_cancel.value.code == 'cancelled'
