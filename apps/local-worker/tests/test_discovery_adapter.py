"""Official API contract fixtures; no credentials or live calls."""
from datetime import datetime, timezone
import importlib
import httpx
import pytest

START = datetime(2026,11,29,0,0,tzinfo=timezone.utc)
END = datetime(2026,11,29,1,0,tzinfo=timezone.utc)


def modules():
    return (importlib.import_module('clipintel.adapters.twitch'), importlib.import_module('clipintel.integrations.http'))


def adapter_for(handler):
    twitch, transport = modules()
    class Tokens:
        def get_token(self):
            from clipintel.integrations.twitch_auth import AppToken
            return AppToken('fixtureclient','dummy-token',END,'generation')
        def invalidate(self):
            pass
        def block(self, code):
            self.blocked = code
    http = transport.TwitchHttp(transport=httpx.MockTransport(handler),pace=False)
    return twitch.TwitchAdapter(http,Tokens())


def clip(**changes):
    value = {'id':'FixtureClip-123','url':'https://clips.twitch.tv/FixtureClip-123','embed_url':'https://clips.twitch.tv/embed?clip=FixtureClip-123','broadcaster_id':'123','broadcaster_name':'Fixture','creator_id':'999','creator_name':'Viewer','video_id':'','game_id':'1','language':'en','title':'Fixture title','view_count':10,'created_at':'2026-11-29T00:10:00Z','thumbnail_url':'https://clips-media-assets2.twitch.tv/fixture.jpg','duration':30.5,'vod_offset':None,'is_featured':False}
    value.update(changes)
    return value


def test_get_users_preserves_numeric_id_on_rename():
    seen = []
    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200,json={'data':[{'id':'123','login':'renamed','display_name':'Renamed','type':'','broadcaster_type':'','description':'untrusted','profile_image_url':'https://example.com/avatar','offline_image_url':'','view_count':0,'created_at':'2020-01-01T00:00:00Z'}]})
    adapter = adapter_for(handler)
    account = adapter.resolve({'url':'https://www.twitch.tv/oldlogin','canonical_id':'123'})
    assert account.provider_id == '123' and account.login == 'renamed'
    assert 'id=123' in seen[0] and 'login=oldlogin' in seen[0]


def test_manual_id_conflict_needs_confirmation():
    adapter = adapter_for(lambda request: httpx.Response(200,json={'data':[{'id':'456','login':'fixture','display_name':'Fixture'}]}))
    with pytest.raises(modules()[1].ProviderError) as error:
        adapter.resolve({'url':'https://www.twitch.tv/fixture','canonical_id':'123'})
    assert error.value.code == 'identity_conflict'


def test_changed_url_cannot_silently_keep_different_canonical_account():
    def handler(request):
        # The URL's login is now a different extant Twitch identity. Querying
        # only the old numeric ID hides the conflict and must fail this test.
        data = [{'id':'123','login':'original','display_name':'Original'}]
        if request.url.params.get('login') == 'different':
            data.append({'id':'456','login':'different','display_name':'Different'})
        return httpx.Response(200,json={'data':data})
    adapter = adapter_for(handler)
    with pytest.raises(modules()[1].ProviderError) as error:
        adapter.resolve({'url':'https://www.twitch.tv/different','canonical_id':'123'})
    assert error.value.code == 'identity_conflict'


def test_unknown_adapter_no_network():
    base = importlib.import_module('clipintel.adapters.base')
    assert base.adapter_capability('unregistered-provider')['discovery'] == 'manual-only'
    assert base.adapter_capability('twitch')['acquisition'] == 'unavailable'


def test_popularity_order_all_pages_and_missing_fields():
    requests = []
    def handler(request):
        requests.append(request)
        if request.url.params.get('after') == 'next-page':
            return httpx.Response(200,json={'data':[clip(id='LessPopular',view_count=0,video_id=None,vod_offset=None,created_at=None)],'pagination':{}})
        return httpx.Response(200,json={'data':[clip()],'pagination':{'cursor':'next-page'}})
    adapter = adapter_for(handler)
    first = adapter.discover('123',START,END)
    second = adapter.discover('123',START,END,cursor=first.next_cursor)
    assert first.next_cursor == 'next-page' and second.next_cursor is None
    assert len(first.items) == len(second.items) == 1
    assert second.items[0].created_at is None and second.items[0].view_count == 0
    assert second.items[0].vod_id is None and second.items[0].vod_offset is None
    assert first.window_start == START and first.window_end == END
    assert all(request.url.params['first'] == '100' for request in requests)


def test_clip_author_is_not_broadcaster_and_zero_offset_known():
    adapter = adapter_for(lambda request: httpx.Response(200,json={'data':[clip(video_id='888',vod_offset=0)],'pagination':{}}))
    item = adapter.discover('123',START,END).items[0]
    assert item.account_id == '123' and item.account_id != '999'
    assert item.vod_offset == 0 and item.vod_id == '888'
    assert item.url == 'https://clips.twitch.tv/FixtureClip-123'


def test_wrong_broadcaster_cannot_enter_requested_source():
    adapter = adapter_for(lambda request: httpx.Response(200,json={'data':[clip(broadcaster_id='456')],'pagination':{}}))
    with pytest.raises(modules()[1].ProviderError) as error:
        adapter.discover('123',START,END)
    assert error.value.code == 'identity_conflict'


@pytest.mark.parametrize('url',['http://www.twitch.tv/fixture','https://twitch.tv.evil.example/fixture','https://user:pass@www.twitch.tv/fixture','https://www.twitch.tv/fixture?token=secret','https://www.twitch.tv/videos/123'])
def test_unsafe_or_nonchannel_source_never_requested(url):
    adapter = adapter_for(lambda request: pytest.fail('Unsafe source made a request'))
    with pytest.raises(modules()[1].ProviderError):
        adapter.resolve({'url':url})


@pytest.mark.parametrize('changes',[{'duration':-1},{'view_count':-1},{'id':'bad/slash'},{'title':'x'*5000},{'created_at':'yesterday'},{'vod_offset':-1},{'duration':float('inf')}])
def test_malformed_clip_fields_fail_without_fake_metadata(changes):
    adapter = adapter_for(lambda request: httpx.Response(200,json={'data':[clip(**changes)],'pagination':{}}))
    with pytest.raises(modules()[1].ProviderError):
        adapter.discover('123',START,END)


def test_offline_unavailable_region_empty_distinct():
    def handler(request):
        return httpx.Response(200,json={'data':[],'pagination':{}})
    adapter = adapter_for(handler)
    context = adapter.context(account_ids=['123'],vod_ids=['888'])
    assert context['streams']['123']['state'] == 'offline'
    assert context['videos']['888']['state'] == 'unavailable'
    assert adapter.discover('123',START,END).items == ()
    with pytest.raises(modules()[1].ProviderError) as error:
        adapter.resolve({'url':'https://www.twitch.tv/fixture'})
    assert error.value.code == 'account_unavailable'


def test_context_batched_and_refresh_never_downloads():
    paths = []
    def handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith('/clips'):
            return httpx.Response(200,json={'data':[clip()],'pagination':{}})
        return httpx.Response(200,json={'data':[],'pagination':{}})
    adapter = adapter_for(handler)
    assert adapter.refresh(['FixtureClip-123'])[0].provider_id == 'FixtureClip-123'
    adapter.context(account_ids=[str(i) for i in range(101)],vod_ids=[str(i) for i in range(101)])
    assert paths == ['/helix/clips','/helix/streams','/helix/streams','/helix/videos','/helix/videos']


def test_repeated_401_only_renews_once_and_blocks():
    calls = []
    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(401,json={'message':'dummy-token'})
    adapter = adapter_for(handler)
    with pytest.raises(modules()[1].ProviderError) as error:
        adapter.discover('123',START,END)
    assert len(calls) == 2 and error.value.code == 'authentication'
    assert adapter.tokens.blocked == 'authentication'
