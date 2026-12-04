"""Disabled live construction; bounded fixture synchronization through real SQLite."""
from datetime import timedelta
import hashlib
import threading
import time
from uuid import UUID,uuid5
from clipintel.discovery.models import stamp,utc
from clipintel.discovery.retention import GateDecision
from clipintel.management.errors import ManagementError
from .capture import capture_configuration
from .models import canonical
from .service import SyncService
from .store import SyncStore
from .transport import DurableRetry,SyncTransportError


class FixtureSyncPolicy:
    def authorize_metadata(self,event):return GateDecision(event.provenance=='fixture',())
    def preserve_local_state(self,content_id):return None
    def metrics_permitted(self,event):return event.namespace=='twitch'
    def ranking_permitted(self,event):return event.namespace=='twitch'
    def authorize_gap(self,scope_id):return True


class SyncRuntime:
    def __init__(self,discovery):
        self.discovery=discovery;self.lock=threading.Lock();self.closed=False;self.next_due=None
        config=discovery.config;remote=config.get('sync_fixture_transport')
        self.fixture=config.get('sync_fixture_mode') is True and getattr(remote,'fixture',False) is True
        self.remote=remote if self.fixture else None
        self.connection_id=str(uuid5(UUID(discovery.owner_id),'fixture-sync'))
        if self.fixture:
            with discovery.store() as store,store.store.transaction():
                store.db.execute('INSERT INTO sync_connections(id,owner_id,project_host,subject_reference,enabled) VALUES(?,?,?,?,1) ON CONFLICT DO NOTHING',
                    (self.connection_id,store.owner,'fixture.invalid','fixture-owner'))

    def status(self):
        with self.discovery.store() as store:
            value=SyncStore(store.store).status()
            row=store.db.execute('SELECT remote_epoch FROM sync_connections WHERE owner_id=? AND id=?',(store.owner,self.connection_id)).fetchone()
            extra=store.db.execute("SELECT value FROM settings WHERE owner_id=? AND key='sync-observation'",(store.owner,)).fetchone()
            import json
            extra=json.loads(extra[0]) if extra else {}
        value.update(fixture=self.fixture,live_enabled=False,cloud_last_success=extra.get('cloud_last_success'),coverage=extra.get('coverage'),
            gate_reasons=['cloud_activation_not_approved','session_only_remote_credentials'])
        if self.fixture:
            value['gate_reasons']=['fixture_only_live_unverified']
            if value['state']!='paused':value['state']=extra.get('state') or ('pending-config' if value['pending_config'] else 'fixture')
        else:value['state']='disabled'
        if self.closed:value['state']='disabled'
        return value

    def pause(self,paused,expected_revision):
        with self.discovery.store() as store,store.store.transaction():
            state=SyncStore(store.store).status()
            if expected_revision!=state['revision']:raise ManagementError(409,'revision_conflict','Synchronization changed; reload before retrying.')
            if self.fixture:
                store.db.execute('UPDATE sync_connections SET paused=?,revision=revision+1 WHERE owner_id=? AND id=?',(int(paused),store.owner,self.connection_id))
        return self.status()

    def tick(self,*,force=False):
        if self.closed or not self.fixture:return self.status()
        current=utc(self.discovery.now())
        if self.next_due and current<self.next_due and not force:return self.status()
        if not self.lock.acquire(blocking=False):return {**self.status(),'state':'syncing'}
        try:
            if self.status()['state']=='paused':return self.status()
            self.next_due=current+timedelta(minutes=5)
            budget=20;started=time.monotonic()
            def rpc(name,request):
                nonlocal budget
                if budget<=0 or time.monotonic()-started>=30:raise TimeoutError('Fixture sync turn budget')
                digest=hashlib.sha256(canonical(request)).hexdigest();kind='sync:'+name
                previous=store.db.execute("SELECT id,state FROM sync_operations WHERE owner_id=? AND kind=? AND request_digest=? AND state!='complete' ORDER BY retry_at DESC LIMIT 1",(store.owner,kind,digest)).fetchone()
                if previous and previous['state']=='failed' and not force:raise SyncTransportError('retry_exhausted')
                operation=previous['id'] if previous and previous['state']!='failed' else str(__import__('uuid').uuid4())
                retry=DurableRetry(store.store,clock=self.discovery.now)
                # Only original provider-scoped clocks/references, never request
                # payloads or response text, accompany a durable request digest.
                scope=store.db.execute('SELECT namespace,account_id,acquired_at,expires_at,provenance FROM sync_cursors WHERE owner_id=? AND scope_id=?',(store.owner,request.get('scope_id',''))).fetchone()
                if scope:
                    metadata={**dict(scope),'account_ids':[scope['account_id']],'namespaces':[scope['namespace']]}
                elif name in ('stage_config','commit_config'):
                    accounts=store.db.execute('SELECT id,adapter_namespace,checked_at,observed_at,expires_at,provenance FROM provider_accounts WHERE owner_id=?',(store.owner,)).fetchall()
                    metadata={'account_ids':[a['id'] for a in accounts],'namespaces':sorted({a['adapter_namespace'] for a in accounts}),
                        'acquired_at':min((a['observed_at'] or a['checked_at'] for a in accounts),default=stamp(current)),
                        'expires_at':min((a['expires_at'] or stamp(utc(a['checked_at'])+timedelta(hours=24)) for a in accounts),default=stamp(current+timedelta(hours=24))), 'provenance':'fixture'}
                elif request.get('scope_id'):
                    remote_scope=next((s for s in health.get('scopes',[]) if s['scope_id']==request['scope_id']),{})
                    account=store.db.execute('SELECT * FROM provider_accounts WHERE owner_id=? AND id=?',(store.owner,remote_scope.get('account_id',''))).fetchone()
                    if not account:raise ValueError('Synchronization scope account missing')
                    metadata={'account_ids':[account['id']],'namespaces':[account['adapter_namespace']],'acquired_at':account['observed_at'] or account['checked_at'],
                        'expires_at':account['expires_at'] or stamp(utc(account['checked_at'])+timedelta(hours=24)),'provenance':account['provenance']}
                else:metadata=None
                with store.store.transaction():
                    try:retry.start(operation,kind,request)
                    except ValueError:raise SyncTransportError('retry_exhausted' if previous and previous['state']=='failed' else 'retry_pending') from None
                    if metadata:store.db.execute('UPDATE sync_operations SET result=? WHERE owner_id=? AND id=?',(canonical(metadata).decode(),store.owner,operation))
                budget-=1
                try:value=self.remote.rpc(name,request)
                except (ConnectionError,TimeoutError,SyncTransportError) as error:
                    code=error.code if isinstance(error,SyncTransportError) else 'timeout' if isinstance(error,TimeoutError) else 'network'
                    retry.fail(operation,code,retry_at=getattr(error,'retry_at',None));raise
                retry.complete(operation);return value
            with self.discovery.store() as store:
                state=SyncStore(store.store)
                try:
                    health=rpc('read_health',{})
                    if abs((utc(health['server_time'])-current).total_seconds())>30:raise ValueError('Remote clock')
                    epoch=store.db.execute('SELECT epoch,ack_epoch FROM sync_config_state WHERE owner_id=?',(store.owner,)).fetchone()
                    epoch,acked=tuple(epoch) if epoch else (0,0)
                    if epoch>acked:
                        snapshot=capture_configuration(store.store,epoch,fixture=True,now=current)
                        index=0
                        while index<len(snapshot.chunks) and budget>2:
                            chunk=snapshot.chunks[index]
                            payload=chunk.model_dump(mode='json');payload.pop('owner_id')
                            reply=rpc('stage_config',payload)
                            if reply.get('accepted') is not True:raise ValueError('Configuration stage rejected')
                            next_index=reply.get('next_index',index+1)
                            if type(next_index) is not int or not index<next_index<=len(snapshot.chunks):raise ValueError('Configuration stage progress invalid')
                            index=next_index
                        if index<len(snapshot.chunks):
                            self.next_due=current
                            return {**self.status(),'state':'pending-config'}
                        reply=rpc('commit_config',{'snapshot_id':snapshot.snapshot_id,'expected_epoch':health['config_epoch']})
                        if reply.get('accepted') is not True or reply.get('epoch')!=epoch:raise ValueError('Configuration acknowledgement mismatch')
                        with store.store.transaction():
                            store.db.execute('UPDATE sync_config_state SET ack_epoch=max(ack_epoch,?) WHERE owner_id=?',(epoch,store.owner))
                    service=SyncService(store.store,FixtureSyncPolicy(),self.discovery.now,fixture=True)
                    partial=False;historical_gap=False
                    # Retry durable receipts before reading additional pages.
                    for receipt in store.db.execute('SELECT * FROM sync_inbox WHERE owner_id=? AND acked=0 ORDER BY acquired_at LIMIT 4',(store.owner,)).fetchall():
                        reply=rpc('ack_events',{'scope_id':receipt['scope_id'],'stream_epoch':receipt['stream_epoch'],'cursor':receipt['next_cursor'],'digest':receipt['digest']})
                        if reply.get('accepted') is True:
                            with store.store.transaction():store.db.execute('UPDATE sync_inbox SET acked=1 WHERE owner_id=? AND scope_id=? AND stream_epoch=? AND after_cursor=?',(store.owner,receipt['scope_id'],receipt['stream_epoch'],receipt['after_cursor']))
                    scopes=[scope for scope in health.get('scopes',[]) if state.cursor(scope['scope_id'])[0]!=scope['stream_epoch'] or state.cursor(scope['scope_id'])[1]<scope['upper_watermark']]
                    rotation=store.db.execute("SELECT value FROM settings WHERE owner_id=? AND key='sync-rotation'",(store.owner,)).fetchone()
                    offset=int(rotation[0])%len(scopes) if rotation and scopes else 0
                    # One page plus its durable ACK need two remaining RPCs.
                    # Keep the turn bounded without idling after four small scopes.
                    selected=(scopes[offset:]+scopes[:offset])[:budget//2]
                    for scope in selected:
                        for _ in range(2):
                            if budget<2:partial=True;break
                            epoch,cursor=state.cursor(scope['scope_id'])
                            request={'scope_id':scope['scope_id'],'after_cursor':cursor,'upper_watermark':scope['upper_watermark']}
                            if epoch:request['stream_epoch']=epoch
                            response=rpc('read_events',request)
                            if response.get('status')=='resnapshot_required':
                                pages=[];after=0;upper=None;snapshot_epoch=None;complete=False
                                while budget>1 and sum(len(canonical(p)) for p in pages)<8_000_000:
                                    snapshot_request={'scope_id':scope['scope_id'],'after_cursor':after}
                                    if upper is not None:snapshot_request.update(upper_watermark=upper,stream_epoch=snapshot_epoch)
                                    snapshot_response=rpc('read_snapshot',snapshot_request)
                                    from .models import parse_page
                                    snapshot_page=parse_page(canonical(snapshot_response['page']),store.owner,current)
                                    if snapshot_response.get('coverage')!='historical_gap':raise ValueError('Snapshot gap coverage required')
                                    pages.append(snapshot_page);after=snapshot_page.next_cursor
                                    upper=snapshot_page.upper_watermark;snapshot_epoch=snapshot_page.stream_epoch
                                    if snapshot_response.get('complete') is True:complete=True;break
                                    if after<=snapshot_page.after_cursor:raise ValueError('Snapshot did not progress')
                                if complete:
                                    service.apply_snapshot(pages,scope['scope_id'],expected_epoch=epoch,expected_cursor=cursor)
                                    reply=rpc('ack_events',{'scope_id':scope['scope_id'],'stream_epoch':snapshot_epoch,'cursor':after,'digest':hashlib.sha256(canonical([p.model_dump(mode='json') for p in pages])).hexdigest()})
                                    if reply.get('accepted') is not True:raise ValueError('Snapshot acknowledgement rejected')
                                    with store.store.transaction():
                                        # Snapshot receipts are local replay evidence; remote
                                        # acknowledgement names the published canonical epoch.
                                        store.db.execute("UPDATE sync_inbox SET acked=1 WHERE owner_id=? AND scope_id=? AND stream_epoch LIKE 'snapshot:%'",(store.owner,scope['scope_id']))
                                    historical_gap=True
                                else:partial=True
                                break
                            from .models import parse_page
                            try:
                                page=parse_page(canonical(response),store.owner,current)
                                result=service.apply_page(page)
                            except ValueError:partial=True;break
                            if page.events:
                                reply=rpc('ack_events',{'scope_id':page.scope_id,'stream_epoch':page.stream_epoch,'cursor':page.next_cursor,'digest':hashlib.sha256(canonical(page)).hexdigest()})
                                if reply.get('accepted') is not True:partial=True;break
                                with store.store.transaction():store.db.execute('UPDATE sync_inbox SET acked=1 WHERE owner_id=? AND scope_id=? AND stream_epoch=? AND after_cursor=?',(store.owner,page.scope_id,page.stream_epoch,page.after_cursor))
                            if result.next_cursor>=page.upper_watermark:break
                        else:partial=True
                    if len(selected)<len(scopes):partial=True
                    with store.store.transaction():
                        store.db.execute("INSERT INTO settings(owner_id,key,value) VALUES(?,'sync-rotation',?) ON CONFLICT(owner_id,key) DO UPDATE SET value=excluded.value",(store.owner,str(offset+len(selected))))
                        import json
                        observed={'cloud_last_success':stamp(health['server_time']),'coverage':'historical_gap' if historical_gap else 'partial' if partial else 'complete fixture metadata','state':'partial' if partial or historical_gap else 'fixture'}
                        store.db.execute("INSERT INTO settings(owner_id,key,value) VALUES(?,'sync-observation',?) ON CONFLICT(owner_id,key) DO UPDATE SET value=excluded.value",(store.owner,json.dumps(observed)))
                        store.db.execute('UPDATE sync_connections SET last_success=?,last_error=NULL WHERE owner_id=? AND id=?',(stamp(current),store.owner,self.connection_id))
                    if partial:self.next_due=current
                except (ValueError,ConnectionError,TimeoutError,ManagementError,SyncTransportError) as error:
                    code=error.code if isinstance(error,SyncTransportError) else 'quota_exhausted' if isinstance(error,ManagementError) and error.status==429 else 'remote_unavailable' if isinstance(error,(ConnectionError,TimeoutError)) else 'protocol_conflict'
                    import json
                    with store.store.transaction():
                        store.db.execute('UPDATE sync_connections SET last_error=? WHERE owner_id=? AND id=?',(code,store.owner,self.connection_id))
                        failed_state='offline' if code in ('remote_unavailable','unavailable','network','timeout','retry_pending') else 'quota' if code in ('quota_exhausted','rate_limited') else 'blocked' if code in ('authentication','forbidden') else 'conflict'
                        store.db.execute("INSERT INTO settings(owner_id,key,value) VALUES(?,'sync-observation',?) ON CONFLICT(owner_id,key) DO UPDATE SET value=excluded.value",(store.owner,json.dumps({'state':failed_state,'coverage':'unknown'})))
            return self.status()
        finally:self.lock.release()

    def close(self):self.closed=True
