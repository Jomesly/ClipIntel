"""Fail-closed restricted yt-dlp fixture adapter tests (zero installs, zero live network)."""
from datetime import timedelta
import hashlib
from pathlib import Path
import threading
from uuid import uuid4

import httpx
import pytest

from media_fixtures import NOW, component, grant, source_fixture


def setup_ytdlp_fixture(store, artifact_dir, *, policy_overrides=None):
    paths = component('storage.paths')
    journal_cls = component('storage.journal').MediaJournal
    transport_mod = component('acquisition.transport')
    adapter_mod = component('acquisition.yt_dlp_adapter')
    store_mod = component('acquisition.store')

    repo = artifact_dir / 'separate-repo'
    vis_root = artifact_dir / 'visible-library'
    staging = artifact_dir / 'private-staging'
    journal_dir = artifact_dir / 'protected-journal'
    for d in (vis_root, staging):
        d.mkdir(parents=True, exist_ok=True)

    inspected_vis = paths.inspect_root(vis_root, repository=repo)
    journal = journal_cls(journal_dir, store.owner_id, inspected_vis)
    journal.initialize_new(confirmed_new=True)
    root_id = str(uuid4())
    store.conn.execute(
        'INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id,journal_generation) VALUES(?,?,?,?,?,0)',
        (root_id, store.owner_id, str(inspected_vis.path), inspected_vis.identity, journal.journal_id),
    )

    manager, source, creator, group = source_fixture(store, group=True)
    source, acq_id = grant(manager, source, kind='acquisition', mechanism='authorized-direct-download', scope='campaign-download')
    source, use_id = grant(manager, source, kind='usage', mechanism='authorized-direct-download', scope='edit-repost')
    req = component('acquisition.models').AcquisitionRequest(
        source_id=source['id'], expected_revision=source['revision'],
        mechanism='authorized-direct-download',
        acquisition_scope='campaign-download', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )

    job_id = str(uuid4())
    store.conn.execute(
        'INSERT INTO media_jobs(id,owner_id,source_id,mechanism,usage_scope,operation_key,payload_digest,created_at,origin) '
        'VALUES(?,?,?,?,?,?,?,?,?)',
        (job_id, store.owner_id, source['id'], 'authorized-direct-download', 'edit-repost', job_id, 'a' * 64, NOW.isoformat(), 'fixture'),
    )
    media_store = store_mod.MediaStore(store, root_id, media_budget_bytes=50_000_000, os_headroom_bytes=1000, free_bytes=lambda p: 1_000_000_000)
    reservation = media_store.reserve(job_id, 50_000, 1)

    pol_kwargs = dict(
        enabled=True,
        transport_containment_proven=False,  # Fixture mode uses fake executor; live stays disabled!
        allowed_mechanisms=frozenset({'authorized-direct-download'}),
        allowed_extractors=frozenset({'generic'}),
        allowed_hosts=frozenset({'files.partner.invalid', 'cdn.partner.invalid'}),
        max_bytes=50_000,
    )
    if policy_overrides:
        pol_kwargs.update(policy_overrides)
    policy = adapter_mod.YtDlpPolicy(**pol_kwargs)
    net_policy = transport_mod.NetworkPolicy(
        network_enabled=True,
        allowed_hosts=policy.allowed_hosts,
        max_bytes=policy.max_bytes,
    )
    transport = transport_mod.BoundedAcquisitionClient(
        net_policy,
        resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'fixture-video')),
    )
    return {
        'adapter_mod': adapter_mod, 'transport_mod': transport_mod,
        'manager': manager, 'source': source, 'req': req, 'reservation': reservation,
        'policy': policy, 'transport': transport, 'staging': staging,
        'vis_root': vis_root, 'repo': repo, 'root_id': root_id, 'journal': journal,
    }


def test_default_policy_is_disabled_and_live_requires_proven_transport_containment(store, artifact_dir):
    env = setup_ytdlp_fixture(store, artifact_dir)
    mod = env['adapter_mod']
    default_policy = mod.YtDlpPolicy()
    assert default_policy.enabled is False
    assert default_policy.transport_containment_proven is False

    called = []
    adapter_disabled = mod.RestrictedYtDlpAdapter(
        store, default_policy, staging_dir=env['staging'], repository_root=env['repo'],
        transport=env['transport_mod'].BoundedAcquisitionClient(env['transport_mod'].NetworkPolicy()),
        executor=lambda *a, **kw: called.append(1), fixture_mode=True,
    )
    with pytest.raises(ValueError, match='disabled'):
        adapter_disabled.acquire(env['req'], env['reservation'], source_url='https://files.partner.invalid/clip.mp4', now=NOW)
    assert called == []

    # Even with enabled=True, LIVE mode (fixture_mode=False) MUST fail closed if transport_containment_proven=False!
    adapter_live_unproven = mod.RestrictedYtDlpAdapter(
        store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'],
        transport=env['transport'], fixture_mode=False,
    )
    with pytest.raises(ValueError, match='containment'):
        adapter_live_unproven.acquire(env['req'], env['reservation'], source_url='https://files.partner.invalid/clip.mp4', now=NOW)


def test_unauthorized_youtube_twitch_playlist_and_live_urls_blocked_before_launch(store, artifact_dir):
    env = setup_ytdlp_fixture(store, artifact_dir)
    mod = env['adapter_mod']
    launched = []

    def fake_exec(cmd, env_vars, staging_path, cancellation):
        launched.append(cmd)
        staging_path.write_bytes(b'should-not-run')
        return {'extractor': 'generic', 'secondary_urls': [], 'is_live': False}

    adapter = mod.RestrictedYtDlpAdapter(
        store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'],
        transport=env['transport'], executor=fake_exec, fixture_mode=True,
    )

    # 1. Unauthorized (UNKNOWN) request never launches executor!
    bad_req = env['req'].model_copy(update={'acquisition_evidence_id': None})
    with pytest.raises(ValueError, match='rights|PASS'):
        adapter.acquire(bad_req, env['reservation'], source_url='https://files.partner.invalid/clip.mp4', now=NOW)

    # 2. YouTube audiovisual download is ALWAYS disabled by default (even if youtube.com were added to hosts)!
    yt_policy = mod.YtDlpPolicy(
        enabled=True,
        allowed_mechanisms=frozenset({'authorized-direct-download'}),
        allowed_extractors=frozenset({'generic'}),
        allowed_hosts=frozenset({'www.youtube.com', 'youtu.be', 'www.twitch.tv', 'clips.twitch.tv', 'files.partner.invalid'}),
        max_bytes=50_000,
    )
    yt_transport = env['transport_mod'].BoundedAcquisitionClient(
        env['transport_mod'].NetworkPolicy(network_enabled=True, allowed_hosts=yt_policy.allowed_hosts, max_bytes=50_000),
        resolver=lambda h, p: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b'no')),
    )
    yt_adapter = mod.RestrictedYtDlpAdapter(
        store, yt_policy, staging_dir=env['staging'], repository_root=env['repo'],
        transport=yt_transport, executor=fake_exec, fixture_mode=True,
    )
    for blocked_url in (
        'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
        'https://youtu.be/dQw4w9WgXcQ',
        'https://clips.twitch.tv/SomeClip',
        'https://www.twitch.tv/channel/clip/SomeClip',
        'https://files.partner.invalid/watch?list=PL12345',
    ):
        with pytest.raises(ValueError):
            yt_adapter.acquire(env['req'], env['reservation'], source_url=blocked_url, now=NOW)
    assert launched == []


def test_command_config_plugin_env_allowlist_and_clean_fixture_acquisition(store, artifact_dir):
    env = setup_ytdlp_fixture(store, artifact_dir)
    mod = env['adapter_mod']
    captured = {}

    def fake_exec(cmd, env_vars, staging_path, cancellation):
        captured['cmd'] = list(cmd)
        captured['env'] = dict(env_vars)
        captured['staging_path'] = staging_path
        payload = b'synthetic-acquired-bytes-1234567890'
        staging_path.write_bytes(payload)
        return {
            'extractor': 'generic',
            'secondary_urls': ['https://cdn.partner.invalid/media/part1.mp4'],
            'is_live': False,
            'duration': 12.5,
        }

    adapter = mod.RestrictedYtDlpAdapter(
        store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'],
        transport=env['transport'], executor=fake_exec, fixture_mode=True,
        pinned_python=Path(r'C:\Python312\python.exe'),
        pinned_ffmpeg_dir=Path(r'C:\ProgramData\chocolatey\bin'),
    )
    acquired = adapter.acquire(
        env['req'], env['reservation'],
        source_url='https://files.partner.invalid/authorized/clip1.mp4',
        now=NOW,
    )

    # Assert exact security flags present in command array and NO arbitrary option passthrough!
    cmd = captured['cmd']
    for required_flag in (
        '--ignore-config', '--no-config-locations', '--no-plugin-dirs', '--no-js-runtimes',
        '--no-remote-components',
        '--no-cookies', '--no-cookies-from-browser', '--no-update', '--no-playlist',
        '--no-exec', '--no-write-subs', '--no-write-auto-subs', '--no-write-thumbnail',
        '--no-write-info-json', '--use-extractors', '--max-filesize', '--ffmpeg-location',
    ):
        assert required_flag in cmd, f'Missing mandatory hardening flag: {required_flag}'
    assert '--remote-components' not in cmd
    assert '--cookies-from-browser' not in cmd
    assert '--no-netrc' not in cmd  # Not a supported option; --ignore-config keeps default netrc off.

    # Assert sanitized environment strips proxies, user site, and credentials.
    clean_env = captured['env']
    for forbidden_key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'PYTHONPATH', 'PYTHONUSERBASE', 'TWITCH_CLIENT_SECRET', 'YOUTUBE_API_KEY'):
        assert forbidden_key not in clean_env
    assert clean_env.get('PYTHONNOUSERSITE') == '1'
    assert clean_env.get('HOME') == str(env['staging'])

    # Result includes provenance, SHA-256, actual bytes, staged path inside staging ONLY — never a visible destination!
    assert acquired.provenance == 'fixture'
    assert acquired.actual_bytes == len(b'synthetic-acquired-bytes-1234567890')
    assert acquired.sha256 == hashlib.sha256(b'synthetic-acquired-bytes-1234567890').hexdigest()
    assert acquired.staging_path.resolve().is_relative_to(env['staging'].resolve())
    assert not hasattr(acquired, 'final_path')
    assert list(env['vis_root'].rglob('*')) == []


def test_command_uses_valid_pinned_ytdlp_options_and_disables_runtime_extension_points(store, artifact_dir):
    env = setup_ytdlp_fixture(store, artifact_dir)
    mod = env['adapter_mod']
    command = mod.build_restricted_ytdlp_command(
        python_exe=Path(r'C:\Python312\python.exe'),
        ffmpeg_dir=Path(r'C:\ProgramData\ffmpeg'),
        staging_dir=env['staging'],
        staged_filename='fixture-output.bin',
        validated_url='https://files.partner.invalid/clip.mp4',
        policy=env['policy'],
        max_bytes=env['policy'].max_bytes,
    )

    for required_flag in (
        '--no-plugin-dirs', '--no-js-runtimes', '--no-remote-components',
        '--use-extractors', '--match-filters', '--max-downloads', '--no-overwrites',
    ):
        assert required_flag in command
    for unsupported_or_unsafe_flag in ('--no-plugins', '--no-netrc', '--allowed-extractors', '--match-filter'):
        assert unsupported_or_unsafe_flag not in command


def test_transport_secondary_host_allowlist_cannot_exceed_adapter_policy(store, artifact_dir):
    env = setup_ytdlp_fixture(store, artifact_dir)
    transport_mod = env['transport_mod']
    wider_transport = transport_mod.BoundedAcquisitionClient(
        transport_mod.NetworkPolicy(
            network_enabled=True,
            allowed_hosts=frozenset({'files.partner.invalid', 'cdn.partner.invalid', 'extra.partner.invalid'}),
        ),
        resolver=lambda host, port: ['93.184.216.34'],
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b'fixture')),
    )
    with pytest.raises(ValueError, match='subset|allowlist'):
        env['adapter_mod'].RestrictedYtDlpAdapter(
            store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'],
            transport=wider_transport, fixture_mode=True,
        )


def test_yt_dlp_policy_accepts_only_exact_extractor_names_and_canonical_hosts(store, artifact_dir):
    env = setup_ytdlp_fixture(store, artifact_dir)
    mod = env['adapter_mod']
    with pytest.raises(ValueError, match='exact extractor'):
        mod.YtDlpPolicy(
            enabled=True,
            allowed_extractors=frozenset({'default,-generic'}),
            allowed_hosts=frozenset({'files.partner.invalid'}),
        )
    with pytest.raises(ValueError, match='host allowlist'):
        mod.YtDlpPolicy(
            enabled=True,
            allowed_extractors=frozenset({'generic'}),
            allowed_hosts=frozenset({'*.partner.invalid'}),
        )

    normalized = mod.YtDlpPolicy(
        enabled=True,
        allowed_extractors=frozenset({'Generic'}),
        allowed_hosts=frozenset({'FILES.PARTNER.INVALID.'}),
    )
    assert normalized.allowed_extractors == frozenset({'Generic'})
    assert normalized.allowed_hosts == frozenset({'files.partner.invalid'})


def test_secondary_ssrf_live_stream_byte_overflow_mid_job_withdrawal_403_429_and_cancel(store, artifact_dir):
    env = setup_ytdlp_fixture(store, artifact_dir)
    mod = env['adapter_mod']
    tmod = env['transport_mod']

    # 1. Secondary fragment/manifest URL to unapproved host -> rejected!
    def exec_ssrf(cmd, env_vars, staging_path, cancellation):
        staging_path.write_bytes(b'abc')
        return {'extractor': 'generic', 'secondary_urls': ['https://evil.invalid/leak.ts'], 'is_live': False}

    a_ssrf = mod.RestrictedYtDlpAdapter(store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'], transport=env['transport'], executor=exec_ssrf, fixture_mode=True)
    with pytest.raises(tmod.AcquisitionTransportError) as e_ssrf:
        a_ssrf.acquire(env['req'], env['reservation'], source_url='https://files.partner.invalid/a.mp4', now=NOW)
    assert e_ssrf.value.code == 'host_not_allowed'

    # 2. Live/full-stream reported by extractor -> rejected!
    def exec_live(cmd, env_vars, staging_path, cancellation):
        staging_path.write_bytes(b'abc')
        return {'extractor': 'generic', 'secondary_urls': [], 'is_live': True}

    a_live = mod.RestrictedYtDlpAdapter(store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'], transport=env['transport'], executor=exec_live, fixture_mode=True)
    with pytest.raises(ValueError, match='live'):
        a_live.acquire(env['req'], env['reservation'], source_url='https://files.partner.invalid/live.mp4', now=NOW)

    # 3. Actual bytes exceeding reservation/policy max_bytes -> rejected!
    def exec_huge(cmd, env_vars, staging_path, cancellation):
        staging_path.write_bytes(b'Z' * 60_000)  # > 50_000 cap
        return {'extractor': 'generic', 'secondary_urls': [], 'is_live': False}

    a_huge = mod.RestrictedYtDlpAdapter(store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'], transport=env['transport'], executor=exec_huge, fixture_mode=True)
    with pytest.raises(ValueError, match='cap|bytes|exceeds'):
        a_huge.acquire(env['req'], env['reservation'], source_url='https://files.partner.invalid/huge.mp4', now=NOW)

    # 4. Source withdrawn/paused MID-JOB -> fails closed!
    def exec_withdraw(cmd, env_vars, staging_path, cancellation):
        env['manager'].set_active('sources', env['source']['id'], False, env['source']['revision'])
        staging_path.write_bytes(b'valid-size')
        return {'extractor': 'generic', 'secondary_urls': [], 'is_live': False}

    a_wd = mod.RestrictedYtDlpAdapter(store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'], transport=env['transport'], executor=exec_withdraw, fixture_mode=True)
    with pytest.raises(ValueError, match='withdrawn|rights|changed'):
        a_wd.acquire(env['req'], env['reservation'], source_url='https://files.partner.invalid/wd.mp4', now=NOW)

    # Re-enable source for remaining 429/403/cancel checks.
    env['manager'].set_active('sources', env['source']['id'], True, env['source']['revision'] + 1)
    req_next = env['req'].model_copy(update={'expected_revision': env['source']['revision'] + 2})

    # 5. 429 Retry-After and 403 permanent stop propagated cleanly.
    def exec_429(cmd, env_vars, staging_path, cancellation):
        raise tmod.AcquisitionTransportError('rate_limited', status=429, retry_at=NOW + timedelta(seconds=90), retryable=True)

    a_429 = mod.RestrictedYtDlpAdapter(store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'], transport=env['transport'], executor=exec_429, fixture_mode=True)
    with pytest.raises(tmod.AcquisitionTransportError) as e_429:
        a_429.acquire(req_next, env['reservation'], source_url='https://files.partner.invalid/rl.mp4', now=NOW)
    assert e_429.value.code == 'rate_limited' and e_429.value.retry_at == NOW + timedelta(seconds=90)

    def exec_403(cmd, env_vars, staging_path, cancellation):
        raise tmod.AcquisitionTransportError('forbidden', status=403, retryable=False)

    a_403 = mod.RestrictedYtDlpAdapter(store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'], transport=env['transport'], executor=exec_403, fixture_mode=True)
    with pytest.raises(tmod.AcquisitionTransportError) as e_403:
        a_403.acquire(req_next, env['reservation'], source_url='https://files.partner.invalid/f.mp4', now=NOW)
    assert e_403.value.code == 'forbidden' and e_403.value.retryable is False

    # 6. Pre-cancelled event aborts BEFORE executor launches!
    cancel = threading.Event()
    cancel.set()
    launched = []
    a_can = mod.RestrictedYtDlpAdapter(
        store, env['policy'], staging_dir=env['staging'], repository_root=env['repo'],
        transport=env['transport'], executor=lambda *a, **kw: launched.append(1), fixture_mode=True,
    )
    with pytest.raises(ValueError, match='cancel'):
        a_can.acquire(req_next, env['reservation'], cancellation=cancel, source_url='https://files.partner.invalid/c.mp4', now=NOW)
    assert launched == []
