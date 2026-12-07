"""Test-only factory: injected provider fixtures and real isolated application DB.

This module is outside the production package. No production environment flag,
HTTP route or credential can activate these fixtures. The browser runner alone
places this directory on PYTHONPATH and selects this explicit factory.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from urllib.parse import urlsplit

from clipintel.adapters.base import ProviderAccount, DiscoveryPage, DiscoveredItem
from clipintel.api import create_app
from clipintel.integrations.http import ProviderError

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / '.local' / 'test-artifacts'
NOW = datetime(2026, 11, 29, 16, 0, tzinfo=timezone.utc)


def _artifact_path(value):
    path = Path(value).absolute()
    if not path.is_relative_to(ARTIFACTS.absolute()):
        raise RuntimeError('Fixture data must stay inside the approved artifact root')
    for current in (path, *path.parents):
        if current.is_symlink() or current.is_junction():
            raise RuntimeError('Fixture paths cannot use links or junctions')
        if current == ROOT:
            break
    return path


class FixtureClock:
    def __init__(self):
        self.started = time.monotonic()
        self.offset = time.time() - float(os.environ['CLIPINTEL_E2E_CLOCK_EPOCH'])

    def __call__(self):
        return NOW + timedelta(seconds=self.offset + time.monotonic() - self.started)


class FixtureTwitchAdapter:
    """Inert public metadata fixtures; this adapter performs no HTTP request."""
    def __init__(self, control, clock):
        self.control, self.clock = control, clock

    def _mode(self):
        if not self.control.exists():
            return {}
        return json.loads(self.control.read_text(encoding='utf-8'))

    def resolve(self, source):
        login = urlsplit(source['url']).path.strip('/').lower()
        identities = {'fixture_alex': '1001', 'fixture_bea': '1002', 'fixture_cai': '1003'}
        if login not in identities:
            raise ProviderError('account_unavailable', status=404)
        return ProviderAccount(identities[login], login, login.replace('_', ' ').title())

    def discover(self, account, start, end, *, cursor=None):
        control = self._mode()
        mode = control.get('mode', 'normal')
        if mode == 'rate_limited':
            raise ProviderError('rate_limited', status=429, retry_at=self.clock()+timedelta(seconds=60), retryable=True)
        if mode == 'failure':
            raise ProviderError('provider_unavailable', status=503, retryable=True)
        if mode == 'empty':
            return DiscoveryPage((), None, start, end)
        account_id = str(account)
        if account_id != '1001':
            return DiscoveryPage((), None, start, end)
        clips = (
            DiscoveredItem('FixtureConversation', account_id,
                'https://clips.twitch.tv/FixtureConversation', 'Fixture shared conversation',
                created_at=NOW-timedelta(minutes=5), duration=30.0, vod_id=None,
                vod_offset=0, view_count=20, language='en'),
            DiscoveredItem('FixtureUnknownOffset', account_id,
                'https://clips.twitch.tv/FixtureUnknownOffset', 'Fixture clip with unknown VOD',
                created_at=None, duration=42.0, vod_id=None, vod_offset=None,
                view_count=None, language='en'),
        )
        if mode == 'partial':
            return DiscoveryPage(clips[:1], 'fixture-repeated-cursor', start, end)
        return DiscoveryPage(clips, None, start, end)

    def refresh(self, ids):
        return ()

    def context(self, account_ids=(), vod_ids=()):
        return {'streams': [], 'videos': []}


def _config():
    data = _artifact_path(os.environ['CLIPINTEL_E2E_DATA_ROOT'])
    control = _artifact_path(os.environ['CLIPINTEL_E2E_CONTROL'])
    web_origin, api_origin = os.environ['CLIPINTEL_E2E_WEB_ORIGIN'], os.environ['CLIPINTEL_E2E_API_ORIGIN']
    for origin in (web_origin, api_origin):
        parsed = urlsplit(origin)
        if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or parsed.port in (3000,8765,None) or parsed.path or parsed.query:
            raise RuntimeError('Fixture factories require dedicated IPv4 loopback ports')
    return {'data_dir': data, 'web_origin': web_origin, 'api_origin': api_origin}, control


def create_fixture_app():
    config, control = _config()
    clock = FixtureClock()
    config.update(discovery_adapters={'twitch': FixtureTwitchAdapter(control,clock)},
                  discovery_clock=clock, discovery_fixture_mode=True)
    return create_app(config)


def create_unconfigured_app():
    config, _ = _config()
    # Keep synthetic cache timestamps on the same clock when exercising the
    # real blocked runtime; no adapter or fixture-mode override is provided.
    config['discovery_clock'] = FixtureClock()
    return create_app(config)


def create_secure_fixture_app():
    config, control = _config()
    clock = FixtureClock()
    config.update(discovery_adapters={'twitch': FixtureTwitchAdapter(control, clock)},
                  discovery_clock=clock, discovery_fixture_mode=True, secure_cookies=True)
    return create_app(config)


class FixtureYouTubeAdapter:
    """Clearly labeled inert playlist/detail pages; no provider request."""
    def __init__(self,control,clock):
        self.control,self.clock=control,clock

    def resolve(self,source):
        from clipintel.discovery.youtube_models import YouTubeChannel
        channel=urlsplit(source['url']).path.rsplit('/',1)[-1]
        if channel not in ('UCfixture1','UCfixture2','UCfixture3'):
            raise ProviderError('account_unavailable',status=404)
        return YouTubeChannel(channel,'UU'+channel[2:],'Fixture channel '+channel[-1],None,self.clock(),'fixture')

    def list_uploads(self,channel,page_token=None):
        from clipintel.discovery.youtube_models import UploadItem,UploadPage
        mode=json.loads(self.control.read_text(encoding='utf-8')).get('mode','normal')
        if mode=='rate_limited':
            raise ProviderError('rate_limited',status=429,retry_at=self.clock()+timedelta(seconds=60),retryable=True)
        if mode=='failure':raise ProviderError('provider_unavailable',status=503,retryable=True)
        letter='B' if page_token else 'A'
        ident='Fix000000'+channel.channel_id[-1]+letter
        item=UploadItem('playlist-'+ident,ident,channel.uploads_playlist_id,channel.channel_id,None,None)
        return UploadPage((item,),None if page_token else 'fixture-page-two')

    def get_videos(self,ids):
        from clipintel.discovery.youtube_models import YouTubeVideo
        return tuple(YouTubeVideo(ident,'UCfixture'+ident[-2],'Fixture upload '+ident[-2]+' '+ident[-1],None,
            None,'none',None,None,None,None,'available',self.clock(),'fixture') for ident in ids)


def create_youtube_fixture_app():
    config,control=_config()
    clock=FixtureClock()
    config.update(discovery_adapters={'youtube':FixtureYouTubeAdapter(control,clock)},
                  discovery_clock=clock,discovery_fixture_mode=True)
    return create_app(config)


def create_media_fixture_app():
    """Isolated import/review fixture; synthetic media and evidence never leave test artifacts."""
    config, _ = _config()
    config.update(discovery_clock=FixtureClock())

    def runtime_factory(app_config, database, authenticated_owner):
        from clipintel.acquisition.service import AcquisitionService, ImportTokenRegistry
        from clipintel.acquisition.store import LocalProfileStore
        from clipintel.acquisition.workspace import MediaWorkspace
        from clipintel.management.service import ManagementService
        from clipintel.management.store import open_store
        from clipintel.media.output_validation import MediaOutputValidator
        from clipintel.storage.journal import MediaJournal
        from clipintel.storage.paths import inspect_root
        from uuid import uuid4

        data = _artifact_path(app_config['data_dir'])
        repository = data / 'fixture-repository'
        visible = data / 'visible-library'
        imports = data / 'authorized-imports'
        staging = data / 'private-staging'
        backing = data / 'private-backing'
        journal_dir = data / 'protected-journal'
        editor = data / 'editor-output'
        for directory in (repository, visible, imports, staging, backing, journal_dir, editor):
            directory.mkdir(parents=True, exist_ok=True)
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            raise RuntimeError('The existing FFmpeg binary is required for media fixtures.')

        def video(path, seconds):
            if path.exists():
                return
            result = subprocess.run([
                ffmpeg, '-hide_banner', '-nostdin', '-y', '-f', 'lavfi', '-i', f'color=c=blue:s=320x180:r=15:d={seconds}',
                '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={seconds}', '-map', '0:v:0', '-map', '1:a:0',
                '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '28', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac', '-b:a', '96k', '-ar', '48000', str(path),
            ], capture_output=True, timeout=30)
            if result.returncode:
                raise RuntimeError('Could not generate isolated synthetic media fixture.')

        video(imports / 'fixture-source.mp4', 2.0)
        video(editor / 'fixture-source_FINAL.mp4', 1.5)
        db = open_store(database, authenticated_owner)
        try:
            root_row = db.conn.execute('SELECT * FROM media_roots WHERE owner_id=? LIMIT 1', (authenticated_owner,)).fetchone()
            if root_row is None:
                manager = ManagementService(db)
                group = manager.create_group({'display_name': 'Synthetic Media Group'})
                creator = manager.create_creator({'display_name': 'Synthetic Media Creator', 'group_ids': [group['id']], 'primary_storage_group_id': group['id']})
                inspected_visible = inspect_root(visible, repository=repository)
                journal = MediaJournal(journal_dir, authenticated_owner, inspected_visible)
                journal.initialize_new(confirmed_new=True)
                root_id = str(uuid4())
                db.conn.execute('INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id,journal_generation) VALUES(?,?,?,?,?,0)',
                                (root_id, authenticated_owner, str(inspected_visible.path), inspected_visible.identity, journal.journal_id))
                profile = LocalProfileStore(db, repository=repository, visible_root=visible).create(
                    label='Synthetic local fixture', import_root_path=imports, entity_kind='group', entity_id=group['id'],
                    creator_ids=[creator['id']], attribution_kind='creator', now=datetime.now(timezone.utc),
                )
                profiles = LocalProfileStore(db, repository=repository, visible_root=visible)
                profile, _ = profiles.add_evidence(profile['id'], {
                    'kind': 'acquisition', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'local-copy',
                    'evidence_reference': 'fixture-only-acquisition', 'checked_at': datetime.now(timezone.utc).isoformat(),
                }, profile['revision'])
                profiles.add_evidence(profile['id'], {
                    'kind': 'usage', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'edit-repost',
                    'evidence_reference': 'fixture-only-usage', 'checked_at': datetime.now(timezone.utc).isoformat(),
                }, profile['revision'])
            else:
                root_id = root_row['id']
                inspected_visible = inspect_root(Path(root_row['root_path']), repository=repository)
                journal = MediaJournal(journal_dir, authenticated_owner, inspected_visible, journal_id=root_row['journal_id'])
        finally:
            db.close()

        tokens = ImportTokenRegistry()
        editor_root = inspect_root(editor, repository=repository)

        def stores():
            return open_store(database, authenticated_owner)

        def services(store):
            return AcquisitionService(
                store, root_id, journal, staging_dir=staging, private_backing_dir=backing,
                token_registry=tokens, repository_root=repository, origin='fixture',
                media_budget_bytes=500_000_000, os_headroom_bytes=100_000,
                free_bytes=lambda _path: 10_000_000_000, allow_staging_cleanup=True,
            )

        class FixtureMediaWorkspace(MediaWorkspace):
            def list_final_files(self, clip_id):
                item = next((row for state in ('Verify', 'Approved')
                             for row in self.list_media(limit=100, offset=0, state=state)['items']
                             if row['clip_id'] == clip_id), None)
                if item is not None and item.get('relative_path'):
                    target = editor / (Path(item['relative_path']).stem + '_FINAL.mp4')
                    if not target.exists():
                        shutil.copyfile(editor / 'fixture-source_FINAL.mp4', target)
                return super().list_final_files(clip_id)

        return FixtureMediaWorkspace(
            owner_id=authenticated_owner, store_factory=stores, service_factory=services,
            root_id=root_id, journal=journal, repository_root=repository, tokens=tokens,
            final_output_root=editor_root, output_validator=MediaOutputValidator(repository_root=repository, max_bytes=50_000_000),
        )

    return create_app(config, media_runtime_factory=runtime_factory)


def create_expired_twitch_fixture_app():
    """Stale provider metadata cannot block independent manual/config UI."""
    config,_=_config()
    clock=FixtureClock();config['discovery_clock']=clock
    app=create_app(config)
    from clipintel.discovery.store import DiscoveryStore
    with app.state.discovery.store() as store:
        if not store.manager.list_entities('platforms',1)['total']:
            manager=store.manager
            group=manager.create_group({'display_name':'Synthetic stale-provider configuration'})
            platform=manager.create_platform({'display_name':'Synthetic Twitch configuration','adapter_key':'twitch'})
            source=manager.upsert_source({'platform_id':platform['id'],'label':'Synthetic stale source',
                'url':'https://www.twitch.tv/stale_fixture','group_ids':[group['id']]})
            fixture=DiscoveryStore(store.store,provenance='fixture')
            fixture.bind_account(source['id'],{'provider_id':'stale1001','namespace':'twitch','login':'ProtectedFixtureLogin',
                'display_name':'ProtectedFixtureName'},source['revision'],clock()-timedelta(days=2))
    return app
