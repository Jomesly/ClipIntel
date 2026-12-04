"""Bounded session-only PostgREST transport. No secrets, URLs or bodies logged."""
from dataclasses import dataclass,field
from datetime import datetime,timedelta,timezone
import hashlib
import ipaddress
import json
import queue
import random
import re
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4
import zlib
import httpx
from clipintel.integrations.youtube_http import _resolve,_retry_headers
from clipintel.integrations.youtube_http import _contains_secret
from clipintel.discovery.models import stamp,utc
from .models import canonical

RPC_NAMES=frozenset(('stage_config','commit_config','transfer_authority','transfer_quota','claim_due','reserve_quota','record_attempt','commit_discovery','record_failure','read_events','ack_events','read_snapshot','read_health'))
RPC_FIELDS={
    'read_health':set(),
    'stage_config':{'snapshot_id','epoch','index','total','digest','records'},
    'commit_config':{'snapshot_id','expected_epoch'},
    'transfer_authority':{'account_id','target','expected_generation','operation_id','drain_until','checkpoint_digest'},
    'transfer_quota':{'project_reference','mode','expected_generation','operation_id','quota_day','spent_watermark','limit_units'},
    'read_events':{'scope_id','stream_epoch','after_cursor','upper_watermark'},
    'read_snapshot':{'scope_id','stream_epoch','after_cursor','upper_watermark'},
    'ack_events':{'scope_id','stream_epoch','cursor','digest'},
    'reserve_quota':{'project_reference','endpoint','operation_id','limit_units','work_id','lease_id','fence'},
    'record_attempt':{'reservation_id','operation_id','project_reference','outcome','work_id','lease_id','fence'},
    'claim_due':{'operation_id','limit'},
    'commit_discovery':{'operation_id','work_id','lease_id','fence','authority_generation','config_generation','items','checkpoint','complete','rate_limit'},
    'record_failure':{'operation_id','work_id','lease_id','fence','authority_generation','config_generation','error_code','retry_at','permanent'},
}
LIMIT=262144


class SyncTransportError(RuntimeError):
    def __init__(self,code,*,retry_at=None):
        self.code,self.retry_at=code,retry_at
        super().__init__('Synchronization request failed ('+code+').')


@dataclass(frozen=True)
class SyncCredentials:
    access_token: str=field(repr=False)
    publishable_key: str=field(repr=False)
    generation: str


class MemorySyncSession:
    def __init__(self):self._lock=threading.RLock();self._value=None
    def set_session(self,access_token,publishable_key):
        if any(not isinstance(v,str) or not 16<=len(v)<=8192 or any(ord(c)<33 or ord(c)>126 for c in v) for v in (access_token,publishable_key)):
            raise ValueError('Invalid session credentials')
        # Real service-role/secret keys must never enter runtime transport.
        if publishable_key.startswith(('sb_secret_','service_role')):raise ValueError('Publishable application key required')
        with self._lock:self._value=SyncCredentials(access_token,publishable_key,uuid4().hex)
    def load(self):
        with self._lock:
            if not self._value:raise SyncTransportError('credentials_missing')
            return self._value
    def clear(self):
        with self._lock:self._value=None
    def current(self,generation):
        with self._lock:
            if not self._value or self._value.generation!=generation:raise SyncTransportError('credentials_changed')


class PinnedSyncTransport(httpx.BaseTransport):
    def __init__(self,host,*,resolver=None,transport=None):
        if not re.fullmatch(r'[a-z0-9]{20}\.supabase\.co',host):raise ValueError('Approved Supabase project host required')
        self.host,self.resolver=host,resolver or _resolve
        self.transport=transport or httpx.HTTPTransport(verify=True,trust_env=False,retries=0,limits=httpx.Limits(max_connections=2,max_keepalive_connections=0))
    def handle_request(self,request):
        if request.method!='POST' or request.url.scheme!='https' or request.url.host!=self.host or request.url.port not in (None,443) or request.url.username or request.url.password or request.url.query or request.url.path not in {'/rest/v1/rpc/'+n for n in RPC_NAMES}:
            raise SyncTransportError('endpoint')
        try:
            addresses=self.resolver(self.host,443)
            if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):raise ValueError()
        except (ValueError,TypeError,OSError):raise SyncTransportError('unsafe_address') from None
        headers=dict(request.headers);headers['host']=self.host
        extensions={**request.extensions,'sni_hostname':self.host}
        pinned=httpx.Request('POST',request.url.copy_with(host=addresses[0]),headers=headers,stream=request.stream,extensions=extensions)
        return self.transport.handle_request(pinned)
    def close(self):self.transport.close()


class SyncTransport:
    def __init__(self,session_credentials,origin,*,transport=None,fixture=False,clock=None):
        parsed=urlsplit(origin)
        if parsed.scheme!='https' or parsed.path or parsed.query or parsed.fragment or parsed.port not in (None,443) or parsed.username or parsed.password:raise ValueError('Fixed HTTPS origin required')
        if fixture:
            if not parsed.hostname or not parsed.hostname.endswith('.invalid') or not isinstance(transport,httpx.MockTransport):raise ValueError('Isolated mock transport required')
        elif not re.fullmatch(r'[a-z0-9]{20}\.supabase\.co',parsed.hostname or '') or transport is not None:
            raise ValueError('Approved project origin required')
        self.session,self.origin,self.clock=session_credentials,origin,clock or (lambda:datetime.now(timezone.utc))
        self.client=httpx.Client(transport=transport or PinnedSyncTransport(parsed.hostname),trust_env=False,follow_redirects=False,timeout=10)
        self._workers=threading.BoundedSemaphore(2)

    def close(self):self.session.clear();self.client.close()

    def rpc(self,name,request,*,deadline=None):
        if name not in RPC_NAMES or not isinstance(request,dict):raise ValueError('Unknown synchronization RPC')
        if set(request)-RPC_FIELDS[name]:raise ValueError('Unexpected synchronization RPC fields')
        def inspect(value):
            if isinstance(value,dict):
                if any(re.search(r'(token|password|secret|api_key|local_path)',str(k),re.I) for k in value):raise ValueError('Forbidden RPC data')
                for v in value.values():inspect(v)
            elif isinstance(value,list):
                for v in value:inspect(v)
        inspect(request)
        body=canonical({'request':request})
        if len(body)>LIMIT:raise ValueError('RPC request too large')
        credentials=self.session.load()
        if any(v.encode() in body for v in (credentials.access_token,credentials.publishable_key)):raise ValueError('Forbidden RPC data')
        seconds=min(20.,(utc(deadline)-utc(self.clock())).total_seconds()) if deadline else 20.
        if seconds<=0:raise SyncTransportError('timeout')
        if not self._workers.acquire(blocking=False):raise SyncTransportError('busy')
        result=queue.Queue(maxsize=1);started=time.monotonic()
        def perform():
            try:result.put((True,self._perform(name,body,credentials,started,seconds)))
            except SyncTransportError as error:result.put((False,error))
            except Exception:result.put((False,SyncTransportError('network')))
            finally:self._workers.release()
        threading.Thread(target=perform,daemon=True,name='clipintel-sync-io').start()
        try:ok,value=result.get(timeout=seconds)
        except queue.Empty:raise SyncTransportError('timeout') from None
        with self.session._lock:
            self.session.current(credentials.generation)
            if not ok:raise value
            return value

    def _perform(self,name,body,credentials,started,seconds):
        self.session.current(credentials.generation)
        with self.client.stream('POST',self.origin+'/rest/v1/rpc/'+name,content=body,headers={
                'authorization':'Bearer '+credentials.access_token,'apikey':credentials.publishable_key,
                'content-type':'application/json','accept-encoding':'gzip, deflate'}) as response:
            if 300<=response.status_code<400:raise SyncTransportError('redirect')
            if response.status_code>=400:
                _,retry_at=_retry_headers(response,self.clock())
                code={401:'authentication',403:'forbidden',429:'rate_limited'}.get(response.status_code,'unavailable' if response.status_code>=500 else 'invalid_request')
                raise SyncTransportError(code,retry_at=retry_at)
            encoding=response.headers.get('content-encoding','identity').lower();decoder=None
            if encoding not in ('identity','','gzip','deflate'):raise SyncTransportError('invalid_response')
            if not response.is_stream_consumed and encoding in ('gzip','deflate'):decoder=zlib.decompressobj(16+zlib.MAX_WBITS if encoding=='gzip' else zlib.MAX_WBITS)
            chunks=(response.content,) if response.is_stream_consumed else response.iter_raw(chunk_size=16384)
            received=bytearray();wire=0
            for chunk in chunks:
                if time.monotonic()-started>=seconds:raise SyncTransportError('timeout')
                wire+=len(chunk)
                if wire>LIMIT:raise SyncTransportError('response_limit')
                expanded=decoder.decompress(chunk,LIMIT-len(received)+1) if decoder else chunk
                if len(received)+len(expanded)>LIMIT or decoder and decoder.unconsumed_tail:raise SyncTransportError('response_limit')
                received.extend(expanded)
            if decoder and (not decoder.eof or decoder.unused_data):raise SyncTransportError('invalid_response')
            if any(s.encode() in received for s in (credentials.access_token,credentials.publishable_key)):raise SyncTransportError('invalid_response')
            try:value=json.loads(received,parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            except (ValueError,UnicodeError,RecursionError):raise SyncTransportError('invalid_response') from None
            if not isinstance(value,dict):raise SyncTransportError('invalid_response')
            if any(_contains_secret(value,s) for s in (credentials.access_token,credentials.publishable_key)):raise SyncTransportError('invalid_response')
            return value


class DurableRetry:
    def __init__(self,store,*,clock=None,random=None):self.store=store;self.clock=clock or (lambda:datetime.now(timezone.utc));self.random=random or __import__('random').random
    def start(self,operation_id,kind,request):
        digest=hashlib.sha256(canonical(request)).hexdigest();now=stamp(self.clock())
        from .store import SyncStore
        with self.store.transaction():
            SyncStore(self.store).capacity(8192)
            self.store.conn.execute('INSERT INTO sync_operations(owner_id,id,kind,request_digest,retry_at) VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING',(self.store.owner_id,operation_id,kind,digest,now))
            row=self.store.conn.execute('SELECT * FROM sync_operations WHERE owner_id=? AND id=?',(self.store.owner_id,operation_id)).fetchone()
            if row['request_digest']!=digest or row['kind']!=kind or row['attempts']>=5 or row['retry_at']>now or row['state'] in ('complete','failed'):raise ValueError('Operation unavailable or retry exhausted')
            self.store.conn.execute("UPDATE sync_operations SET attempts=attempts+1,state='running',retry_at=? WHERE owner_id=? AND id=?",(stamp(utc(self.clock())+timedelta(seconds=30)),self.store.owner_id,operation_id))
            return row['attempts']+1
    def fail(self,operation_id,code,*,retry_at=None):
        if code not in ('unavailable','network','timeout','rate_limited','authentication','forbidden'):code='invalid_response'
        row=self.store.conn.execute('SELECT attempts FROM sync_operations WHERE owner_id=? AND id=?',(self.store.owner_id,operation_id)).fetchone()
        if not row:raise ValueError('Unknown operation')
        base=min(1800,30*2**(row['attempts']-1))
        retry=utc(self.clock())+timedelta(seconds=base*(1+.2*self.random()))
        if retry_at:retry=max(retry,utc(retry_at))
        state='failed' if row['attempts']>=5 or code in ('authentication','forbidden','invalid_response') else 'pending'
        with self.store.transaction():self.store.conn.execute('UPDATE sync_operations SET state=?,retry_at=?,error_code=? WHERE owner_id=? AND id=?',(state,stamp(retry),code,self.store.owner_id,operation_id))
    def complete(self,operation_id):
        with self.store.transaction():self.store.conn.execute("UPDATE sync_operations SET state='complete',error_code=NULL WHERE owner_id=? AND id=?",(self.store.owner_id,operation_id))
