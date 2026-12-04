"""Synthetic credentials and mock HTTP only: no external I/O."""
import json
from datetime import timedelta
import httpx
import pytest
from test_sync_apply import NOW


def transport(handler,**kwargs):
    from clipintel.synchronization.transport import MemorySyncSession,SyncTransport
    credentials=MemorySyncSession();credentials.set_session('synthetic-access-sentinel','synthetic-publishable-sentinel')
    return SyncTransport(credentials,'https://fixture.invalid',transport=httpx.MockTransport(handler),fixture=True,clock=lambda:NOW,**kwargs),credentials


def test_fixed_origin_rpc_allowlist_headers_no_secret_persistence(artifact_dir):
    observed=[]
    def handler(request):observed.append(request);return httpx.Response(200,json={'ok':True})
    client,session=transport(handler)
    assert client.rpc('read_health',{})=={'ok':True}
    request=observed[0]
    assert str(request.url)=='https://fixture.invalid/rest/v1/rpc/read_health'
    assert request.headers['authorization']=='Bearer synthetic-access-sentinel'
    assert json.loads(request.content)=={'request':{}}
    with pytest.raises(ValueError):client.rpc('http://127.0.0.1',{})
    with pytest.raises(ValueError):client.rpc('read_health',{'token':'sentinel'})
    session.clear()
    with pytest.raises(Exception):client.rpc('read_health',{})
    assert len(observed)==1 and not list(artifact_dir.iterdir())


@pytest.mark.parametrize('status,code',[(302,'redirect'),(401,'authentication'),(403,'forbidden'),(429,'rate_limited'),(503,'unavailable')])
def test_errors_redact_body_and_keep_retry_after(status,code):
    client,_=transport(lambda r:httpx.Response(status,headers={'retry-after':'120'},text='synthetic-access-sentinel'))
    from clipintel.synchronization.transport import SyncTransportError
    with pytest.raises(SyncTransportError) as caught:client.rpc('read_health',{})
    assert caught.value.code==code and 'sentinel' not in str(caught.value)
    if status in (429,503):assert caught.value.retry_at==NOW+timedelta(seconds=120)


def test_bounds_malformed_secret_echo_and_session_rotation():
    for raw in (b'x'*262145,b'not-json',b'{"token":"synthetic-access-sentinel"}'):
        client,_=transport(lambda r:httpx.Response(200,content=raw))
        with pytest.raises(Exception):client.rpc('read_health',{})
    holder={}
    def rotate(request):holder['session'].clear();return httpx.Response(200,json={'ok':True})
    client,holder['session']=transport(rotate)
    with pytest.raises(Exception):client.rpc('read_health',{})


def test_pinned_dns_rejects_private_addresses_and_live_fixture_hosts():
    from clipintel.synchronization.transport import PinnedSyncTransport,SyncTransport,MemorySyncSession
    pinned=PinnedSyncTransport('abcdefghijklmnopqrst.supabase.co',resolver=lambda h,p:['127.0.0.1'],transport=httpx.MockTransport(lambda r:httpx.Response(200)))
    with pytest.raises(Exception):pinned.handle_request(httpx.Request('POST','https://abcdefghijklmnopqrst.supabase.co/rest/v1/rpc/read_health',json={}))
    with pytest.raises(ValueError):SyncTransport(MemorySyncSession(),'https://fixture.invalid')


def test_retry_limit_is_durable_across_restarts(store):
    from clipintel.synchronization.transport import DurableRetry
    from uuid import uuid4
    operation=str(uuid4());now=NOW
    for attempt in range(5):
        retry=DurableRetry(store,clock=lambda:now,random=lambda:0)
        assert retry.start(operation,'read_health',{})==attempt+1
        retry.fail(operation,'unavailable');now+=timedelta(hours=1)
    with pytest.raises(ValueError):DurableRetry(store,clock=lambda:now).start(operation,'read_health',{})


def test_retry_backoff_and_crash_retry_lease_are_persisted(store):
    from clipintel.synchronization.transport import DurableRetry
    from clipintel.discovery.models import utc
    from uuid import uuid4
    op=str(uuid4());retry=DurableRetry(store,clock=lambda:NOW,random=lambda:0)
    retry.start(op,'read_health',{});retry.fail(op,'unavailable')
    row=store.conn.execute('SELECT retry_at FROM sync_operations WHERE id=?',(op,)).fetchone()
    assert utc(row[0])==NOW+timedelta(seconds=30)
    crash=str(uuid4());retry.start(crash,'read_health',{})
    with pytest.raises(ValueError):retry.start(crash,'read_health',{})
    assert DurableRetry(store,clock=lambda:NOW+timedelta(seconds=31)).start(crash,'read_health',{})==2


def test_escaped_secret_echo_and_unknown_rpc_fields_are_rejected():
    client,_=transport(lambda r:httpx.Response(200,content=b'{"echo":"synthetic\\u002daccess-sentinel"}'))
    with pytest.raises(Exception):client.rpc('read_health',{})
    with pytest.raises(ValueError):client.rpc('read_health',{'unexpected':True})
