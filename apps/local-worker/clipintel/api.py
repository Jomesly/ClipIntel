"""Loopback API. Every configuration route shares authentication and validation."""
from contextlib import contextmanager, asynccontextmanager
import asyncio
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from .security import LocalSecurity
from .management.errors import ManagementError
from .management.service import ManagementService
from .management.store import open_store
from .management.imports import ConfigurationIO

MAX_BODY = 5_000_000


def create_app(config, *, credential_store=None, youtube_key_store=None, media_runtime=None, media_runtime_factory=None):
    origins = {config['web_origin'],config['api_origin']}
    for origin in origins:
        parsed = urlsplit(origin)
        if parsed.scheme!='http' or parsed.hostname!='127.0.0.1' or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise RuntimeError('Phase 1 requires explicit HTTP IPv4 loopback origins')
    host = urlsplit(config['api_origin']).netloc
    security = LocalSecurity(Path(config['data_dir']),config.get('owner_id'))
    database = security.data_dir/'management.sqlite3'
    if database.is_symlink() or database.is_junction():
        raise RuntimeError('Database cannot be a link')
    open_store(database,security.owner_id).close()
    from .discovery.service import DiscoveryRuntime
    discovery = DiscoveryRuntime(config,database,security.owner_id,credential_store=credential_store,youtube_key_store=youtube_key_store)
    from .synchronization.runtime import SyncRuntime
    synchronization=SyncRuntime(discovery)
    if media_runtime is not None and media_runtime_factory is not None:
        raise RuntimeError('Pass either a media runtime or its factory, not both')
    if media_runtime_factory is not None:
        media_runtime = media_runtime_factory(config, database, security.owner_id)

    @asynccontextmanager
    async def lifespan(app):
        stop=asyncio.Event()
        async def monitor():
            while not stop.is_set():
                await asyncio.to_thread(discovery.tick)
                try: await asyncio.wait_for(stop.wait(),timeout=10)
                except TimeoutError: pass
        async def synchronize():
            while not stop.is_set():
                result=await asyncio.to_thread(synchronization.tick)
                try:await asyncio.wait_for(stop.wait(),timeout=1 if result['state'] in ('partial','pending-config') else 300)
                except TimeoutError:pass
        task=asyncio.create_task(monitor())
        sync_task=asyncio.create_task(synchronize())
        try: yield
        finally:
            discovery.stopping.set()
            stop.set()
            try: await asyncio.gather(task,sync_task)
            finally:
                synchronization.close()
                discovery.close()
                if media_runtime is not None and callable(getattr(media_runtime, 'close', None)):
                    media_runtime.close()

    app = FastAPI(docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
    app.state.security = security
    app.state.config = config
    app.state.discovery = discovery
    app.state.synchronization=synchronization
    if media_runtime is not None and getattr(media_runtime, 'owner_id', security.owner_id) != security.owner_id:
        raise RuntimeError('Media runtime owner does not match the authenticated local owner')
    app.state.media_runtime = media_runtime
    previews = {}

    @contextmanager
    def service():
        store = open_store(database,security.owner_id)
        try:
            yield ManagementService(store)
        finally:
            store.close()

    @app.middleware('http')
    async def guard(request: Request, call_next):
        origin = request.headers.get('origin')
        try:
            if request.headers.get('host') != host:
                raise ManagementError(403,'host','Invalid local host.')
            if origin is not None and origin not in origins:
                raise ManagementError(403,'origin','Origin is not allowed.')
            if request.method == 'OPTIONS':
                if origin not in origins:
                    raise ManagementError(403,'origin','Origin is required.')
                response = Response(status_code=204)
            else:
                mutating = request.method not in ('GET','HEAD')
                if mutating and origin not in origins:
                    raise ManagementError(403,'origin','Origin is required for changes.')
                public = request.url.path in ('/api/v1/session/bootstrap','/api/v1/health')
                if not public:
                    session = security.authenticate(request.cookies.get('clipintel_session'))
                    request.state.session = session
                    if mutating:
                        security.csrf(session,request.headers.get('x-csrf-token'))
                if mutating:
                    length = request.headers.get('content-length')
                    if length and (not length.isdecimal() or int(length)>MAX_BODY):
                        raise ManagementError(413,'body_limit','Request exceeds the 5 MB limit.')
                    chunks, size = [],0
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size>MAX_BODY:
                            raise ManagementError(413,'body_limit','Request exceeds the 5 MB limit.')
                        chunks.append(chunk)
                    request._body = b''.join(chunks)
                response = await call_next(request)
        except ManagementError as err:
            response = JSONResponse({'error':err.detail()},status_code=err.status)
        response.headers.update({'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'none'; frame-ancestors 'none'"})
        if origin in origins:
            response.headers.update({'Access-Control-Allow-Origin':origin,'Access-Control-Allow-Credentials':'true','Vary':'Origin',
                                     'Access-Control-Allow-Methods':'GET,POST,PATCH,OPTIONS','Access-Control-Allow-Headers':'Content-Type,X-CSRF-Token,Idempotency-Key'})
        return response

    @app.exception_handler(ManagementError)
    async def managed_error(request,err):
        return JSONResponse({'error':err.detail()},status_code=err.status)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request,err):
        return JSONResponse({'error':{'code':'validation','message':'Invalid request fields.','fields':[]}},status_code=422)

    async def body(request):
        try:
            value = await request.json()
            if not isinstance(value,dict):
                raise ValueError()
            return value
        except (ValueError,UnicodeError):
            raise ManagementError(422,'json','Provide a JSON object with valid fields.') from None

    def exact(data, allowed, required=()):
        if set(data)-set(allowed) or set(required)-set(data):
            raise ManagementError(422,'validation','Missing or unsupported request fields.')

    @app.get('/api/v1/health')
    async def health():
        return {'status':'ready','phase':1}

    @app.post('/api/v1/session/bootstrap')
    async def bootstrap(request: Request):
        data = await body(request)
        exact(data,['token'],['token'])
        sid,csrf = security.bootstrap(data['token'])
        response = JSONResponse({'csrf_token':csrf,'owner_id':security.owner_id})
        response.set_cookie('clipintel_session',sid,httponly=True,samesite='strict',secure=config.get('secure_cookies',False),max_age=28800,path='/api/v1')
        return response

    @app.get('/api/v1/session')
    async def session(request: Request):
        return {'csrf_token':request.state.session['csrf_token'],'owner_id':security.owner_id}

    @app.post('/api/v1/session/logout')
    async def logout(request: Request):
        security.sessions.pop(security.digest(request.cookies.get('clipintel_session','')),None)
        response = JSONResponse({'signed_out':True})
        response.delete_cookie('clipintel_session',path='/api/v1')
        return response

    @app.post('/api/v1/imports/preview')
    async def import_preview(request: Request, format: str='json', duplicate_policy: str='reject'):
        raw = await request.body()
        with service() as manager:
            return ConfigurationIO(manager,previews).preview_import(raw,format,duplicate_policy)

    @app.post('/api/v1/imports/{preview_id}/confirm')
    async def import_confirm(preview_id: str,request: Request):
        data = await body(request)
        exact(data,['digest'],['digest'])
        with service() as manager:
            return ConfigurationIO(manager,previews).apply_import(preview_id,data['digest'])

    @app.get('/api/v1/exports/configuration')
    async def export(format: str='json'):
        with service() as manager:
            transfer = ConfigurationIO(manager)
            if format=='csv':
                return Response(transfer.export_csv(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="clipintel-configuration.csv"'})
            if format!='json':
                raise ManagementError(422,'format','Choose JSON or CSV.')
            return JSONResponse(transfer.export_configuration(),headers={'Content-Disposition':'attachment; filename="clipintel-configuration.json"'})

    from .discovery.routes import router as discovery_router
    app.include_router(discovery_router(discovery))
    from .discovery.youtube_routes import router as youtube_router
    from .discovery.manual_routes import router as manual_router
    app.include_router(youtube_router(discovery))
    app.include_router(manual_router(discovery))
    from .synchronization.routes import router as synchronization_router
    app.include_router(synchronization_router(synchronization))
    from .acquisition.routes import router as media_router
    app.include_router(media_router(media_runtime))

    @app.get('/api/v1/{kind}')
    async def listing(kind: str, limit: int=100, offset: int=0, query: str='', creator_id: str|None=None, group_id: str|None=None):
        with service() as manager:
            return manager.list_entities(kind,limit,offset,query,creator_id,group_id)

    @app.get('/api/v1/{kind}/{entity_id}')
    async def get(kind: str,entity_id: str):
        with service() as manager:
            return manager.get(kind,entity_id)

    @app.get('/api/v1/{kind}/{entity_id}/history')
    async def history(kind: str,entity_id: str):
        with service() as manager:
            return manager.history(kind,entity_id)

    @app.post('/api/v1/{kind}')
    async def create(kind: str,request: Request):
        data = await body(request)
        with service() as manager:
            if kind=='sources':
                revision = data.pop('expected_revision',None)
                return manager.upsert_source(data,revision)
            return manager.create(kind,data)

    @app.patch('/api/v1/{kind}/{entity_id}')
    async def update(kind: str,entity_id: str,request: Request):
        data = await body(request)
        exact(data,['expected_revision','patch'],['expected_revision','patch'])
        if not isinstance(data['patch'],dict):
            raise ManagementError(422,'validation','Patch must be an object.')
        with service() as manager:
            return manager.update_entity(kind,entity_id,data['patch'],data['expected_revision'])

    @app.patch('/api/v1/{kind}/{entity_id}/state')
    async def state(kind: str,entity_id: str,request: Request):
        data = await body(request)
        exact(data,['expected_revision','state'],['expected_revision','state'])
        if data['state'] not in ('active','paused','deactivated'):
            raise ManagementError(422,'validation','Choose active, paused or deactivated.')
        with service() as manager:
            return manager.set_active(kind,entity_id,data['state']=='active',data['expected_revision'],deactivate=data['state']=='deactivated')

    @app.api_route('/api/v1/sources/{entity_id}/associations',methods=['POST','PATCH'])
    async def associations(entity_id: str,request: Request):
        data = await body(request)
        exact(data,['expected_revision','kind','target_id','active','detach'],['expected_revision','kind','target_id'])
        if type(data.get('detach',False)) is not bool:
            raise ManagementError(422,'validation','Detach must be true or false.')
        with service() as manager:
            return manager.set_association(entity_id,data['kind'],data['target_id'],data.get('active',False if data.get('detach') else True),data['expected_revision'],detach=data.get('detach',False))

    @app.post('/api/v1/sources/{entity_id}/permissions')
    async def permissions(entity_id: str,request: Request):
        data = await body(request)
        exact(data,['expected_revision','evidence'],['expected_revision','evidence'])
        with service() as manager:
            return manager.add_permission(entity_id,data['evidence'],data['expected_revision'])

    @app.patch('/api/v1/creators/{entity_id}/memberships')
    async def membership(entity_id: str,request: Request):
        data = await body(request)
        exact(data,['expected_revision','group_id','active'],['expected_revision','group_id','active'])
        with service() as manager:
            return manager.set_membership(entity_id,data['group_id'],data['active'],data['expected_revision'])

    return app


def create_local_app():
    data = os.environ.get('CLIPINTEL_DATA_DIR')
    if not data:
        raise RuntimeError('Use scripts/start-local.ps1 or set CLIPINTEL_DATA_DIR explicitly.')
    return create_app({'data_dir':Path(data),'web_origin':os.environ.get('CLIPINTEL_WEB_ORIGIN','http://127.0.0.1:3000'),
                       'api_origin':os.environ.get('CLIPINTEL_API_ORIGIN','http://127.0.0.1:8765'),
                       'secure_cookies':os.environ.get('CLIPINTEL_SECURE_COOKIES')=='1'})
