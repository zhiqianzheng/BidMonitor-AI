"""Local team workbench. Run through run_workbench.py on the loopback interface."""
import csv
import asyncio
import io
import os
import time
import uuid
import logging
import json
import shutil
import threading
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, Response, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.concurrency import run_in_threadpool

from .storage.workbench import WorkbenchStore, ConflictError, STAGES, NOTICE_TYPES
from .collectors.detail import fetch_page
from .collectors.ceec import parse_announcements
from .collectors.government import SOURCE as GOVERNMENT_SOURCE, parse_announcements as parse_government
from .storage.taxonomy import INDUSTRIES, CATEGORIES
from .storage.source_visibility import FULL_ACCESS, SourceAccess, locked_label, public_text
from .collectors.sectors import SECTORS, INDUSTRY_SOURCE_SECTORS, matches_industry
from .collectors.collection import CollectionService
from .collectors.shared_reader import SharedCollectionReader
from .collectors.feeds import collect_source

from .deployment import collection_command, deployment_mode, workspace_markup
from .alert_api import alert_router
from .alerts import AlertService
from .alerts_providers import AlertProviders
from .original_url import public_original_host
from .personal_api import personal_router
from .version import VERSION
from .security import SecurityStore, COOKIE, SESSION_SECONDS, RequestBodyLimitMiddleware, NoticeRequestLimitError
from .paths import database_path, runtime_home

WEB = Path(__file__).resolve().parent / "web"
SOURCE = {"name": "中国能建电子采购平台", "url": "https://ec.ceec.net.cn/"}


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ProjectInput(Input):
    title: str = Field(min_length=4, max_length=500)
    url: str = Field(default="", max_length=2000)
    source: str = Field(default="手动录入", max_length=100)
    region: str = Field(default="", max_length=100)
    industry: str = Field(default="待分类", max_length=60)
    category: Literal["工程", "货物", "服务", "待分类"] = "待分类"
    notice_type: str = "其他"
    published_at: str = ""
    deadline: str = ""
    budget: str = Field(default="", max_length=100)
    purchaser: str = Field(default="", max_length=200)
    agency: str = Field(default="", max_length=200)
    project_no: str = Field(default="", max_length=150)
    content: str = Field(default="", max_length=200000)

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        if value:
            parsed = urlsplit(value)
            if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("请输入 HTTP/HTTPS 原文链接")
        return value

    @field_validator("notice_type")
    @classmethod
    def valid_type(cls, value):
        if value not in NOTICE_TYPES:
            raise ValueError("未知公告类型")
        return value

    @field_validator("published_at", "deadline")
    @classmethod
    def valid_date(cls, value):
        if value:
            datetime.fromisoformat(value)
        return value


class ProjectEditInput(ProjectInput):
    title: str | None = Field(default=None, min_length=4, max_length=500)
    expected_revision: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")

    @field_validator("title")
    @classmethod
    def valid_edit_title(cls, value):
        if value is None:
            raise ValueError("项目标题不可清空")
        return value


class OwnerInput(Input):
    owner: str = Field(default="", max_length=50)


class MemberInput(Input):
    name: str = Field(min_length=1, max_length=50)


class LeadInput(OwnerInput):
    version: int = Field(ge=1)
    stage: str
    priority: Literal["普通", "重要", "紧急"] = "普通"
    next_followup: str = ""
    contact_name: str = Field(default="", max_length=100)
    contact_info: str = Field(default="", max_length=300)

    @field_validator("stage")
    @classmethod
    def valid_stage(cls, value):
        if value not in STAGES:
            raise ValueError("未知跟进阶段")
        return value

    @field_validator("next_followup")
    @classmethod
    def valid_followup(cls, value):
        if value:
            parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M")
            return parsed.strftime("%Y-%m-%dT%H:%M")
        return value


class NoteInput(Input):
    body: str = Field(min_length=1, max_length=10000)


class CollectionScopeInput(Input):
    source_ids: list[str] | None = Field(default=None, max_length=100000)


class SourceImportInput(Input):
    csv: str = Field(min_length=1, max_length=2000000)


class ScheduleInput(Input):
    enabled: bool
    continuous: bool = False
    interval_minutes: int = Field(ge=15, le=1440)
    pages_per_source: int = Field(ge=1, le=20)


class SourceInput(Input):
    enabled: bool


class LoginInput(Input):
    model_config = ConfigDict(extra='forbid')
    username: str = Field(min_length=2,max_length=60)
    password: str = Field(min_length=1,max_length=256)


class PasswordInput(Input):
    model_config = ConfigDict(extra='forbid')
    old_password: str = Field(min_length=1,max_length=256)
    new_password: str = Field(min_length=12,max_length=256)


class UserCreateInput(Input):
    model_config = ConfigDict(extra='forbid')
    username: str = Field(min_length=2,max_length=60)
    password: str = Field(min_length=12,max_length=256)
    role: Literal['admin','member','viewer'] = 'member'


class UserUpdateInput(Input):
    active: bool
    role: Literal['admin','member','viewer']


class NoticeRequestInput(Input):
    project_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')


class NoticeReviewInput(Input):
    status: Literal['approved', 'revoked']


def create_app(db_path=None, security=None, *, library_read_only=False, external_collector=False):
    started_at = time.monotonic()
    deployment = deployment_mode()
    if library_read_only and external_collector:
        raise ValueError('共享只读库与独立采集进程模式不可同时启用')
    owns_collector = not (library_read_only or external_collector)

    def workspace_page(filename):
        markup = (WEB / filename).read_text(encoding="utf-8")
        return HTMLResponse(workspace_markup(markup, deployment), headers={"Cache-Control": "no-store"})

    @asynccontextmanager
    async def collection_lifespan():
        if not owns_collector:
            yield
            return
        collector.open()
        monitor_stop = threading.Event()
        def heartbeat():
            previous, advanced = None, time.monotonic()
            directory = Path(store.db_path).parent
            while not monitor_stop.is_set():
                job = collector.snapshot()
                schedule = collector.schedule_snapshot()
                progress = (job.get('started_at'), job.get('completed'))
                if progress != previous or not job['running']:
                    previous, advanced = progress, time.monotonic()
                payload = {'at':time.time(),'disk_free_bytes':shutil.disk_usage(directory).free,
                           'scheduler_alive':bool(collector.scheduler and collector.scheduler.is_alive()),
                           'continuous_enabled':bool(schedule['enabled'] and schedule['continuous']),
                           'collection':job,'collection_stalled':job['running'] and time.monotonic()-advanced>1200}
                try:
                    temporary = directory / 'health.json.tmp'
                    temporary.write_text(json.dumps(payload,ensure_ascii=False))
                    temporary.replace(directory / 'health.json')
                except OSError:
                    logging.getLogger('bidmonitor.ops').exception('heartbeat_write_failed')
                monitor_stop.wait(30)
        monitor = threading.Thread(target=heartbeat,daemon=True,name='workbench-health')
        monitor.start()
        try:
            yield
        finally:
            monitor_stop.set()
            monitor.join(timeout=3)
            collector.close()

    @asynccontextmanager
    async def lifespan(app):
        async with collection_lifespan():
            if alerts is None:
                yield
                return
            alerts.start()
            try:
                yield
            finally:
                await run_in_threadpool(alerts.stop)

    app = FastAPI(title="BidMonitor 团队工作台", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=3)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
    store_path = db_path or database_path()
    if external_collector:
        store_path = Path(store_path).resolve(strict=True)
    security_path = Path(os.environ.get('BIDMONITOR_SECURITY_DB', runtime_home() / 'data' / 'security.db'))
    if not owns_collector and security is not False:
        account_path = Path(security.path) if security is not None else security_path
        if account_path.exists() and Path(store_path).exists() and account_path.samefile(store_path):
            raise ValueError('账号库与共享公告库必须是不同文件')
    store = WorkbenchStore(store_path, read_only=library_read_only)
    if owns_collector:
        store.import_legacy()
    app.state.store = store
    auth = None if security is False else (security or SecurityStore(security_path))
    app.state.security = auth
    alerts = None
    if auth is not None:
        alerts_path = Path(auth.path).with_name('alerts.db')
        if alerts_path.exists() and any(alerts_path.samefile(path) for path in (store.db_path, auth.path)):
            raise ValueError('预警库须与公告库和账号库分别存放')
        providers = AlertProviders()
        alerts = AlertService(WorkbenchStore(store.db_path, read_only=True), alerts_path, providers)
        app.include_router(alert_router(alerts, providers))
    password_gate = asyncio.Semaphore(2)
    app.state.request_stats = {'requests': 0, 'errors': 0, 'slow_requests': 0}
    rate_lock, rates = threading.Lock(), {}
    cache_lock, meta_cache = threading.Lock(), {}
    def cached(key, ttl, compute):
        with cache_lock:
            entry = meta_cache.get(key)
            if entry and time.monotonic() - entry[0] < ttl:
                return entry[1]
            value = compute()
            meta_cache[key] = (time.monotonic(), value)
            return value

    if not owns_collector:
        collector = SharedCollectionReader(store, user_unit=os.environ.get('BIDMONITOR_COLLECTOR_USER_UNIT') if external_collector else None)
    else:
        collector = CollectionService(store, runner=lambda source, stop, pages: collect_source(source, stop, pages, html_fetch=fetch_page))
    app.state.collector = collector

    @app.middleware("http")
    async def access_control(request: Request, call_next):
        started = time.monotonic()
        request_id = uuid.uuid4().hex
        path, method = request.url.path, request.method
        personal = path.startswith('/api/personal/')
        user = auth.session(request.cookies.get(COOKIE)) if auth else {'id':0,'username':'local','role':'admin','source_access':True,'source_access_revision':'0','csrf':''}
        request.state.user = user
        if auth and (path.startswith('/api/') and path not in ('/api/health','/api/auth/login')):
            if not user:
                return JSONResponse({'detail':'请先登录'},status_code=401)
            admin_path = path.startswith('/api/admin/') or (method not in ('GET','HEAD') and path.startswith(('/api/sources','/api/collect','/api/schedule','/api/members')))
            if admin_path and user['role'] != 'admin':
                await run_in_threadpool(auth.audit,user['id'],'permission_denied',path,403)
                return JSONResponse({'detail':'需要管理员权限'},status_code=403)
            if method not in ('GET','HEAD','OPTIONS'):
                if not personal and path not in ('/api/auth/logout','/api/auth/password','/api/auth/source-requests') and user['role'] == 'viewer':
                    await run_in_threadpool(auth.audit,user['id'],'permission_denied',path,403)
                    return JSONResponse({'detail':'只读账号不能修改数据'},status_code=403)
                import hmac
                if not hmac.compare_digest(request.headers.get('x-csrf-token',''),user['csrf']):
                    return JSONResponse({'detail':'请求验证失败，请刷新页面'},status_code=403)
            if True:
                with rate_lock:
                    tick = time.monotonic()
                    for key in list(rates):
                        if not rates[key] or rates[key][-1] < tick - 60:
                            rates.pop(key, None)
                    timestamps = rates.setdefault(user['id'], deque())
                    while timestamps and timestamps[0] < tick - 60:
                        timestamps.popleft()
                    if len(timestamps) >= (600 if user['role']=='admin' else 120):
                        return JSONResponse({'detail':'请求过于频繁，请稍后再试'},status_code=429,headers={'Retry-After':'60'})
                    timestamps.append(tick)
        if auth and path == '/' and not user:
            return RedirectResponse('/login',status_code=303)
        if external_collector and collection_command(method, path):
            return JSONResponse({'detail': '采集由独立进程运行，请通过已连接采集进程的网关操作'}, status_code=503)
        if library_read_only and method not in ('GET', 'HEAD', 'OPTIONS') and path.startswith('/api/'):
            separate_store_operation = personal or path.startswith(('/api/auth/', '/api/admin/users', '/api/admin/source-requests/', '/api/admin/alerts/'))
            if not separate_store_operation:
                return JSONResponse({'detail': '此入口以只读方式连接服务器公告库'}, status_code=403)
        response = await call_next(request)
        if not personal and method not in ('GET','HEAD','OPTIONS') and response.status_code < 400:
            with cache_lock:
                meta_cache.clear()
        elapsed = time.monotonic() - started
        stats = app.state.request_stats
        stats['requests'] += 1
        stats['errors'] += int(response.status_code >= 500)
        stats['slow_requests'] += int(elapsed > 2)
        response.headers['X-Request-ID'] = request_id
        if auth and user and not personal and method not in ('GET','HEAD','OPTIONS') and not path.startswith('/api/auth/'):
            await run_in_threadpool(auth.audit,user['id'],method,path,response.status_code)
        logging.getLogger('bidmonitor.access').info('request id=%s method=%s path=%s status=%s seconds=%.3f',request_id,method,path,response.status_code,elapsed)
        return response

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        origin = request.headers.get("origin")
        expected = str(request.base_url).rstrip("/")
        if request.method not in ("GET", "HEAD", "OPTIONS") and (
            (origin and origin != expected) or request.headers.get("sec-fetch-site") == "cross-site"
        ):
            return JSONResponse({"detail": "请在工作台页面内操作"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error):
        # Pydantic's default response includes rejected inputs, including passwords.
        return JSONResponse({'detail':[{k:item[k] for k in ('loc','msg','type') if k in item} for item in error.errors()]},status_code=422)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, error):
        logging.getLogger('bidmonitor.error').exception('unhandled_request_error')
        return JSONResponse({'detail':'服务暂时异常，请稍后重试或联系管理员'},status_code=500)

    @app.exception_handler(KeyError)
    async def not_found(request, error):
        return JSONResponse({"detail": "记录不存在"}, status_code=404)

    @app.exception_handler(ConflictError)
    async def conflict(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(request, error):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.get('/login')
    def login_page():
        return workspace_page("login.html")

    @app.post('/api/auth/login')
    async def login(request: Request, body: LoginInput):
        if not auth:
            raise HTTPException(404, '未启用账号服务')
        username, password = body.username.strip(), body.password
        if not isinstance(username,str) or not isinstance(password,str) or len(username)>60 or len(password)>256:
            raise HTTPException(400, '账号或密码格式错误')
        async with password_gate:
            result, error = await run_in_threadpool(auth.authenticate,username,password,request.client.host if request.client else 'unknown')
        if error:
            await run_in_threadpool(auth.audit,None,'login_failed','',429 if error=='rate_limited' else 401)
            raise HTTPException(429 if error=='rate_limited' else 401, '尝试次数过多，请 15 分钟后重试' if error=='rate_limited' else '账号或密码错误')
        response = JSONResponse({'user':result['user'],'csrf':result['csrf']})
        response.set_cookie(COOKIE,result['token'],httponly=True,secure=os.environ.get('BIDMONITOR_COOKIE_SECURE','1')=='1',samesite='strict',max_age=SESSION_SECONDS,path='/')
        await run_in_threadpool(auth.audit,result['user']['id'],'login','',200)
        return response

    @app.get('/api/auth/me')
    def current_user(request: Request):
        fields = ('id', 'username', 'role', 'source_access', 'source_access_revision')
        return {'user':{k:request.state.user[k] for k in fields},'csrf':request.state.user['csrf'],
                'personal_enabled': auth is not None}

    @app.get('/api/auth/source-requests/{project_id}')
    def notice_receipt(project_id: str, request: Request):
        return auth.notice_receipt(request.state.user['id'], project_id) if auth else None

    @app.post('/api/auth/source-requests')
    def request_notice_access(body: NoticeRequestInput, request: Request):
        if not auth:
            raise HTTPException(400, '未启用账号服务')
        with store.connection() as db:
            notice = db.execute('SELECT title,url FROM projects WHERE id=? AND search_visible=1', (body.project_id,)).fetchone()
        if not notice or not public_original_host(notice['url']):
            raise HTTPException(404, '没有可解锁的公告原文')
        try:
            return auth.request_notice_access(request.state.user['id'], body.project_id, notice['title'])
        except NoticeRequestLimitError as exc:
            raise HTTPException(429, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc

    @app.post('/api/auth/logout')
    def logout(request: Request):
        if auth:
            auth.logout(request.cookies.get(COOKIE))
            auth.audit(request.state.user['id'],'logout','',200)
        response = JSONResponse({'saved':True})
        response.delete_cookie(COOKIE,path='/')
        return response

    @app.post('/api/auth/password')
    async def change_password(request: Request, body: PasswordInput):
        if auth:
            async with password_gate:
                await run_in_threadpool(auth.change_password,request.state.user['id'],body.old_password,body.new_password)
            await run_in_threadpool(auth.audit,request.state.user['id'],'password_changed','',200)
        response = JSONResponse({'saved':True})
        response.delete_cookie(COOKIE,path='/')
        return response

    @app.get('/api/admin/users')
    def users():
        return {'items':auth.users() if auth else []}

    @app.post('/api/admin/users',status_code=201)
    async def add_user(body: UserCreateInput):
        if not auth:
            raise HTTPException(400,'未启用账号服务')
        async with password_gate:
            return await run_in_threadpool(auth.create_user,body.username,body.password,body.role)

    @app.patch('/api/admin/users/{key}')
    async def update_user(key: int,body: UserUpdateInput):
        if not auth:
            raise HTTPException(400,'请提供账号启用状态')
        await run_in_threadpool(auth.update_user,key,body.active,body.role)
        return {'saved':True}

    @app.get('/api/admin/audit')
    def audit_events(limit: int = Query(100,ge=1,le=500)):
        return {'items':auth.audit_events(limit) if auth else []}

    @app.get('/api/admin/source-requests')
    def notice_requests(status: Literal['pending','approved','revoked'] = 'pending',
                        limit: int = Query(50,ge=1,le=100), offset: int = Query(0,ge=0)):
        return auth.notice_requests(status, limit, offset) if auth else {'items': [], 'total': 0}

    @app.put('/api/admin/source-requests/{reference}')
    def review_notice_request(reference: str, body: NoticeReviewInput, request: Request):
        if not auth:
            raise HTTPException(400, '未启用账号服务')
        try:
            auth.review_notice_request(request.state.user['id'], reference, body.status)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        return {'saved': True, 'id': reference, 'status': body.status}

    @app.get('/api/admin/health')
    def admin_health():
        import shutil
        free = shutil.disk_usage(Path(store.db_path).parent).free
        with store.connection() as db:
            health = [dict(r) for r in db.execute('SELECT status,enabled,count(*) AS count FROM workbench_sources GROUP BY status,enabled')]
            recent = [dict(r) for r in db.execute('SELECT status,count(*) AS count FROM (SELECT status FROM collection_runs ORDER BY id DESC LIMIT 200) GROUP BY status')]
        from .ops import observation
        return {'observation':observation(Path(store.db_path).parent/'monitor-history.jsonl'), 'requests':dict(app.state.request_stats),'disk_free_bytes':free,
                'database_bytes':Path(store.db_path).stat().st_size,'collection':collector.snapshot(),
                'source_health':health,'recent_runs':recent,
                'schedule':collector.schedule_snapshot(),'ready':free>1024**3}

    @app.get("/")
    def index():
        return workspace_page("index.html")

    @app.get("/api/health")
    def health():
        try:
            with store.connection() as db:
                db.execute('SELECT key FROM workbench_settings LIMIT 1').fetchone()
        except Exception:
            return JSONResponse({'app':'bidmonitor-workbench','ready':False},status_code=503)
        return {"app": "bidmonitor-workbench", "version": VERSION, "deployment": deployment,
                "ready": True, "library_read_only": library_read_only, **({'external_collector': True} if external_collector else {})}

    def notice_access(request):
        user = request.state.user
        if user['source_access']:
            return FULL_ACCESS
        return SourceAccess(states=auth.notice_access_states(user['id']))

    @app.get("/api/collection/status")
    def collection_status(request: Request):
        access = request.state.user['source_access']
        job = collector.snapshot()
        if not access:
            job = {k: job[k] for k in ('running', 'count', 'completed', 'total', 'failures', 'started_at', 'finished_at') if k in job}
            if job['running'] is None:
                job['message'] = '暂时无法确认服务器采集状态'
            else:
                job['message'] = '正在采集' if job['running'] else '等待采集'
        return {"collection": job, "schedule": schedule(request), "source_access": access,
                "source_access_revision": request.state.user.get('source_access_revision', '0'),
                "uptime_seconds": int(time.monotonic() - started_at) if owns_collector else collector.uptime_seconds()}

    @app.get("/api/meta")
    def meta(request: Request, compact: bool = False, include_sources: bool = False):
        access = request.state.user['source_access']
        sources = cached('sources',30,collector.sources) if access and include_sources else []
        if compact:
            fields = {'id', 'name', 'search_name', 'sectors', 'province', 'kind', 'channel',
                      'status', 'enabled', 'stored_count', 'coverage', 'url', 'scope',
                      'message', 'last_attempt', 'last_success', 'retry_at', 'evidence_url', 'feed_url'}
            sources = [{k: v for k, v in source.items() if k in fields} for source in sources]
        summary = cached('meta',15,store.meta)
        if not access:
            private_names = set(summary['sources'])
            summary = summary | {'sources': [], 'runs': []}
            for field, label in (('regions', 'region'), ('industries', 'industry')):
                summary[field] = [value for value in summary[field] if locked_label(label, value)]
            summary['members'] = [value for value in summary['members']
                                  if value not in private_names and public_text(value) == value]
        return summary | collection_status(request) | {"library_read_only": library_read_only, "source_config": SOURCE if access else {},
                               "source_configs": sources, "source_sectors": SECTORS, "source_industry_sectors": INDUSTRY_SOURCE_SECTORS, "scope": "all_industries",
                               "timezone": str(datetime.now().astimezone().tzinfo)}

    def get_project(request, key):
        item = store.project(key, source_access=notice_access(request))
        if not item:
            raise KeyError(key)
        return item

    def query_source_scope(industry, sector=''):
        if not industry and not sector:
            return None
        return collector.source_scope(industry, sector)

    if auth is not None:
        app.include_router(personal_router(auth, store, notice_access, query_source_scope))

    @app.get("/api/projects")
    def search(request: Request, q: str = Query("", max_length=300), region: str = "", notice_type: list[str] | None = Query(None, max_length=100),
               source: str = "", date_from: date | None = None, date_to: date | None = None,
               scope: Literal["all", "title"] = "all", limit: int = Query(20, ge=1, le=100),
               offset: int = Query(0, ge=0), tracked: bool = False, industry: str = "", category: str = "",
               availability: Literal["active", "open", "unknown", "closed", "all"] = "all",
               refine: str = Query("", max_length=300), source_sector: str = "",
               exclude: str = Query("", max_length=300), recent_days: int = 0,
               group_titles: bool = False, group_member_of: str = Query("", max_length=128),
               group_snapshot: int | None = Query(None, ge=0, le=2**63-1)):
        if date_from and date_to and date_from > date_to:
            raise ValueError("开始日期不能晚于结束日期")
        access = notice_access(request)
        if source and not access.all_sources:
            raise HTTPException(403, '解锁后可按网站来源筛选')
        sources = query_source_scope(industry, source_sector)
        return store.search(q, region, notice_type, source, str(date_from or ""), str(date_to or ""),
                            scope, limit, offset, tracked, industry, category, availability, refine,
                            source_ids=sources['ids'] if sources is not None else None,
                            source_names=sources['names'] if sources is not None else (), source_access=access,
                            exclude=exclude, recent_days=recent_days, group_titles=group_titles, group_member_of=group_member_of,
                            through_rowid=group_snapshot if group_titles else None)

    @app.get("/api/export")
    def export(request: Request, q: str = "", region: str = "", notice_type: list[str] | None = Query(None, max_length=100), source: str = "",
               date_from: date | None = None, date_to: date | None = None,
               scope: Literal["all", "title"] = "all", tracked: bool = False, industry: str = "", category: str = "",
               availability: Literal["active", "open", "unknown", "closed", "all"] = "all",
               refine: str = Query("", max_length=300), source_sector: str = "",
               exclude: str = Query("", max_length=300), recent_days: int = 0):
        if date_from and date_to and date_from > date_to:
            raise ValueError("开始日期不能晚于结束日期")
        access = notice_access(request)
        if source and not access.all_sources:
            raise HTTPException(403, '解锁后可按网站来源筛选')
        sources = query_source_scope(industry, source_sector)
        rows = store.search(q, region, notice_type, source, str(date_from or ""), str(date_to or ""),
                            scope, 10000, 0, tracked, industry, category, availability, refine,
                            source_ids=sources['ids'] if sources is not None else None,
                            source_names=sources['names'] if sources is not None else (), source_access=access,
                            exclude=exclude, recent_days=recent_days)["items"]
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        columns = {"title": "标题", "url": "原始URL", "published_at": "公告发布时间"}
        if not access.all_sources and not any(row.get('source_access') for row in rows):
            del columns["url"]
        writer.writerow(columns.values())
        for row in rows:
            values = [str(row.get(k) or "") for k in columns]
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in values])
        return Response("\ufeff" + stream.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": "attachment; filename=bidmonitor-projects.csv"})

    @app.post("/api/projects", status_code=201)
    def add_project(request: Request, body: ProjectInput):
        key, created = store.upsert_project(body.model_dump(), source_access=notice_access(request))
        return {"project": get_project(request, key), "created": created}

    @app.get("/api/projects/{key}")
    def detail(request: Request, key: str):
        return get_project(request, key)

    @app.patch("/api/projects/{key}")
    def edit_project(request: Request, key: str, body: ProjectEditInput):
        changes = body.model_dump(exclude_unset=True, exclude={"expected_revision"})
        access = notice_access(request)
        if not access.allows(key) and changes.keys() & {'url', 'source', 'title', 'purchaser', 'agency', 'project_no', 'content'}:
            raise HTTPException(403, '解锁后可编辑完整标题、单位及原文信息')
        return {"project": store.edit_project(key, changes, body.expected_revision, source_access=access), "created": False}

    @app.post("/api/projects/{key}/detail")
    def refresh_detail(request: Request, key: str):
        get_project(request, key)
        raise HTTPException(410, "工作台仅收录标题、原始链接和发布时间，请打开原始链接查看公告")

    @app.post("/api/projects/{key}/lead")
    def convert(request: Request, key: str, body: OwnerInput):
        lead, created = store.create_lead(key, body.owner)
        return {"id": lead, "created": created, "project": get_project(request, key)}

    @app.get("/api/leads")
    def leads(request: Request, owner: str = "", stage: str = "", q: str = "", due: bool = False):
        rows = store.leads(owner, stage, q, due, source_access=notice_access(request))
        return {"items": rows, "total": len(rows)}

    @app.patch("/api/leads/{key}")
    def edit_lead(request: Request, key: str, body: LeadInput):
        return store.update_lead(key, body.model_dump(exclude_unset=True, exclude={"version"}), body.version,
                                 source_access=notice_access(request))

    @app.post("/api/leads/{key}/notes", status_code=201)
    def add_note(key: str, body: NoteInput):
        store.add_note(key, body.body)
        return {"saved": True}

    @app.post("/api/members", status_code=201)
    def add_member(body: MemberInput):
        store.add_member(body.name)
        return {"members": store.meta()["members"]}

    @app.post("/api/sources/import")
    def import_sources(body: SourceImportInput):
        return collector.import_sources(body.csv)

    @app.get("/api/sources")
    def sources(request: Request, industry: str = "", sector: str = "", summary: bool = False):
        if not request.state.user['source_access']:
            return {"items": []}
        rows = [s for s in cached('sources',30,collector.sources) if matches_industry(s, industry) and matches_industry(s, sector)]
        if summary:
            fields = {'id','name','search_name','sectors','province','kind','channel','status','enabled','stored_count','coverage','url'}
            rows = [{k:v for k,v in s.items() if k in fields} for s in rows]
        return {"items": rows}

    @app.get('/api/sources/details')
    def source_details(request: Request, ids: list[str] = Query(min_length=1,max_length=100)):
        if not request.state.user['source_access']:
            return {"items": []}
        if any(len(key)>100 for key in ids):
            raise ValueError('来源编号过长')
        wanted=set(ids)
        return {'items':[s for s in cached('sources',30,collector.sources) if s['id'] in wanted]}

    @app.patch("/api/sources/{key}")
    def configure_source(key: str, body: SourceInput):
        return collector.enable(key, body.enabled)

    @app.post("/api/sources/{key}/collect")
    def collect_one(key: str, industry: str = "", sector: str = ""):
        return collector.start(key, industry=industry, sector=sector)

    @app.get("/api/schedule")
    def schedule(request: Request):
        schedule_data = collector.schedule_snapshot()
        if request.state.user['source_access']:
            return schedule_data
        return {k: schedule_data[k] for k in ('enabled', 'continuous', 'interval_minutes', 'pages_per_source', 'next_run', 'last_run')}

    @app.put("/api/schedule")
    def configure_schedule(body: ScheduleInput):
        return collector.configure(**body.model_dump())

    @app.post("/api/collect")
    def start_collection(pending_only: bool = False, industry: str = "", sector: str = "", source: str = "", body: CollectionScopeInput | None = None):
        return collector.start(pending_only=pending_only, industry=industry, sector=sector, source_name=source,
                               source_ids=body.source_ids if body is not None else None)

    @app.post("/api/collect/provincial")
    def collect_provincial(industry: str = "", sector: str = "", body: CollectionScopeInput | None = None):
        return collector.start(provincial=True, industry=industry, sector=sector,
                               source_ids=body.source_ids if body is not None else None)

    @app.post("/api/collect/stop")
    def stop_collection():
        with collector.lock:
            if collector.schedule['continuous']:
                collector.configure(False, collector.schedule['interval_minutes'], collector.schedule['pages_per_source'], continuous=True)
            collector.stop.set()
        return {"message": "已请求停止，当前网页请求结束后生效"}

    app.mount("/assets", StaticFiles(directory=WEB / "assets"), name="assets")
    app.add_middleware(RequestBodyLimitMiddleware)
    return app


def __getattr__(name):
    if name == 'app':
        app = create_app()
        globals()['app'] = app
        return app
    raise AttributeError(name)
