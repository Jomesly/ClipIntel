"""Test-only factory: injected provider fixtures and real isolated application DB.

This module is outside the production package. No production environment flag,
HTTP route or credential can activate these fixtures. The browser runner alone
places this directory on PYTHONPATH and selects this explicit factory.
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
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
