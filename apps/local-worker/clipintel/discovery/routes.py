"""Routes registered before legacy generic CRUD routes; shared security middleware."""
from dataclasses import asdict
from datetime import timedelta
import secrets
from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from uuid import UUID
from clipintel.management.errors import ManagementError
from clipintel.integrations.http import ProviderError
from .models import stamp, utc, CandidateOutput,CandidatePageOutput
from .store import digest
from .access import assert_read_allowed


class Input(BaseModel):
    model_config=ConfigDict(extra='forbid')


class SourceRequest(Input):
    source_id: UUID
    expected_revision: StrictInt=Field(ge=1)


class BindingConfirm(Input):
    preview_id: str=Field(min_length=1,max_length=200)
    digest: str=Field(min_length=64,max_length=64)
    expected_revision: StrictInt=Field(ge=1)
    enabled: StrictBool=False


class RefreshRequest(Input):
    source_id: UUID|None=None
    expected_revision: StrictInt|None=Field(None,ge=1)


class SettingsPatch(Input):
    expected_revision: StrictInt=Field(ge=1)
    patch: dict


def router(runtime):
    routes=APIRouter(prefix='/api/v1')
    previews={}

    def require_ready(namespace='twitch'):
        if not runtime.gate(namespace=namespace).allowed:
            raise ManagementError(409,'live_not_ready','Configure private credentials and resolve the documented provider use, retention and privacy requirements first.')

    def read_access(store):
        return assert_read_allowed(store,runtime.policy()[0],runtime.now(),namespace='twitch')

    def generation(namespace):
        return runtime.authorization_generation() if namespace=='twitch' else runtime.authorization_generation(namespace)

    @routes.get('/integrations')
    def integrations():
        with runtime.store() as store:
            platforms=store.manager.list_entities('platforms',200)['items']
            # Adapter registry is code-owned; platform records remain dynamic.
            namespaces=sorted({p['adapter_key'] for p in platforms if p['adapter_key']}|set(runtime.adapters))
            items=[]
            for ns in namespaces:
                supported=ns in runtime.adapters and ns in ('twitch','youtube')
                decision=runtime.gate(namespace=ns) if supported else None
                reasons=list(decision.reasons) if decision else []
                bindings=[]
                if supported:
                    try:
                        assert_read_allowed(store,runtime.provider_policy(ns)[0],runtime.now(),namespace=ns)
                        bindings=store._all('SELECT b.*,a.provider_account_id,a.adapter_namespace,a.login,a.display_name,s.label AS source_label '
                            'FROM source_bindings b JOIN provider_accounts a ON a.owner_id=b.owner_id AND a.id=b.account_id '
                            'JOIN sources s ON s.owner_id=b.owner_id AND s.id=b.source_id WHERE b.owner_id=? AND a.adapter_namespace=? ORDER BY b.valid_from,b.id',(ns,))
                        for binding in bindings: binding['enabled']=bool(binding['enabled'])
                    except ManagementError:
                        reasons.append('provider_cache_unavailable')
                provider=runtime.youtube_key_store if ns=='youtube' else runtime.secret_store
                present=provider.status().get('configured',False) if supported else False
                fixture=runtime.provider_fixture(ns)
                items.append({'namespace':ns,'capability':'metadata-discovery' if supported else 'manual-only',
                    'credentials_present':present,'status':'blocked' if reasons else 'fixture-ready' if fixture else 'ready' if supported else 'manual-only',
                    'source_bindings':bindings,'gate_reasons':reasons,'fixture_mode':fixture})
        return {'items':items}

    @routes.get('/discovery/settings')
    def settings(): return runtime.status()

    @routes.patch('/discovery/settings')
    def update_settings(data:SettingsPatch):
        with runtime.store() as store: store.update_settings(data.patch,data.expected_revision)
        return runtime.status()

    @routes.post('/discovery/bindings/preview')
    def preview(data:SourceRequest):
        with runtime.store() as store:
            source=store.manager.get('sources',str(data.source_id))
            store.manager._expect(source,data.expected_revision)
            platform=store.manager.get('platforms',source['platform_id'])
            identity=store.identity_digest(source)
        namespace=platform['adapter_key']
        authorization_generation=generation(namespace)
        require_ready(namespace)
        adapter=runtime.adapters.get(namespace)
        if adapter is None: raise ManagementError(409,'manual_only','This configured platform has no automated discovery adapter.')
        try: account=adapter.resolve(source)
        except ProviderError:
            raise ManagementError(409,'provider_identity','The provider could not verify this account. Check integration status and try again.') from None
        require_ready(namespace)
        if authorization_generation!=generation(namespace):
            raise ManagementError(409,'integration_changed','Integration authorization changed. Preview identity again.')
        now=utc(runtime.now())
        for key in list(previews):
            if previews[key]['expiry']<=now: previews.pop(key)
        if len(previews)>=100: raise ManagementError(429,'preview_limit','Too many pending identity previews; wait for expiry.')
        preview_id=secrets.token_urlsafe(24)
        channel=asdict(account) if namespace=='youtube' else None
        if namespace=='youtube':
            channel['observed_at']=stamp(channel['observed_at'])
            from clipintel.adapters.base import ProviderAccount
            account=ProviderAccount(account.channel_id,account.handle or account.channel_id,account.title,'youtube')
        payload={'source_id':source['id'],'source_revision':source['revision'],'identity':identity,'account':asdict(account)}
        if channel is not None:payload['youtube_channel']=channel
        value=digest(payload)
        previews[preview_id]={'payload':payload,'digest':value,'expiry':now+timedelta(minutes=10),'authorization_generation':authorization_generation}
        return {'preview_id':preview_id,'digest':value,'source_id':source['id'],'source_revision':source['revision'],
                'account':{'provider_account_id':account.provider_id,'login':account.login,'display_name':account.display_name},
                'expires_at':stamp(now+timedelta(minutes=10))}

    @routes.post('/discovery/bindings/confirm')
    def confirm(data:BindingConfirm):
        preview=previews.get(data.preview_id)
        if not preview or preview['expiry']<=utc(runtime.now()) or not secrets.compare_digest(preview['digest'],data.digest):
            raise ManagementError(409,'preview','Identity preview expired, changed or was already consumed.')
        payload=preview['payload']
        namespace=payload['account'].get('namespace','twitch')
        require_ready(namespace)
        if preview['authorization_generation']!=generation(namespace):
            raise ManagementError(409,'integration_changed','Integration authorization changed. Preview identity again.')
        if payload['source_revision']!=data.expected_revision:
            raise ManagementError(409,'revision_conflict','Source revision changed; preview identity again.')
        with runtime.authorization_guard(preview['authorization_generation'],namespace):
            with runtime.store() as store:
                source=store.manager.get('sources',payload['source_id'])
                if store.identity_digest(source)!=payload['identity']:
                    raise ManagementError(409,'identity_changed','Source identity changed; preview it again.')
                if namespace=='youtube':
                    from .youtube_models import YouTubeChannel
                    from .youtube_store import YouTubeStore
                    channel={**payload['youtube_channel'],'observed_at':utc(payload['youtube_channel']['observed_at'])}
                    result=YouTubeStore(store).bind_channel(source['id'],YouTubeChannel(**channel),data.expected_revision,runtime.now(),enabled=data.enabled)
                else:
                    result=store.bind_account(source['id'],payload['account'],data.expected_revision,runtime.now(),enabled=data.enabled)
        previews.pop(data.preview_id,None)
        return result

    @routes.post('/discovery/refresh',status_code=202)
    def refresh(data:RefreshRequest):
        require_ready()
        with runtime.store() as store:
            if data.source_id is not None:
                if data.expected_revision is None:raise ManagementError(422,'revision','A source refresh requires its current revision.')
                return store.request_refresh(str(data.source_id),data.expected_revision,runtime.now())
            if data.expected_revision is not None:raise ManagementError(422,'revision','Provide a source when specifying a source revision.')
            jobs={}
            for binding in store.bindings():
                if binding['adapter_namespace']!='twitch':continue
                if binding['valid_to'] or not binding['enabled']:continue
                source=store.manager.get('sources',binding['source_id'])
                if source['effective_enabled'] and store.eligible_bindings(binding['account_id']):
                    job=store.request_refresh(source['id'],source['revision'],runtime.now())
                    jobs[job['id']]=job
            return {'queued':len(jobs),'jobs':list(jobs.values()),'status':'queued' if jobs else 'no-eligible-sources'}

    @routes.get('/discovery/candidates',response_model=CandidatePageOutput)
    def candidates(limit:int=Query(50,ge=1,le=200),cursor:str|None=Query(None,max_length=512),query:str=Query('',max_length=120),
                   source_id:UUID|None=None,creator_id:UUID|None=None,group_id:UUID|None=None,platform_id:UUID|None=None,
                   discovery_date:str|None=Query(None,pattern=r'^\d{4}-\d{2}-\d{2}$'),min_score:float|None=Query(None,ge=0,le=100),
                   sort:str='newest',overnight:bool=False,availability:str|None=None,min_duration:float|None=Query(None,ge=0),max_duration:float|None=Query(None,ge=0)):
        with runtime.store() as store:
            access=read_access(store)
            if access.has_provider_records and not access.ranking_permitted and (sort in ('score','velocity') or min_score is not None):
                raise ManagementError(409,'ranking_not_authorized','Current provider authority does not permit score filters or sorting.')
            result=store.candidates(limit=limit,cursor=cursor,query=query,source_id=str(source_id) if source_id else None,
                creator_id=str(creator_id) if creator_id else None,group_id=str(group_id) if group_id else None,
                platform_id=str(platform_id) if platform_id else None,discovery_date=discovery_date,min_score=min_score,
                sort=sort,overnight=overnight,availability=availability,min_duration=min_duration,max_duration=max_duration,namespace='twitch')
            return access.redact(result)

    @routes.get('/discovery/candidates/{candidate_id}',response_model=CandidateOutput)
    def candidate(candidate_id:UUID):
        with runtime.store() as store:
            access=read_access(store)
            return access.redact(store.candidate(str(candidate_id),namespace='twitch'))

    @routes.get('/discovery/runs')
    def runs(limit:int=Query(50,ge=1,le=200)):
        with runtime.store() as store:
            access=read_access(store)
            return access.redact(store.runs(limit,namespace='twitch'))

    return routes
