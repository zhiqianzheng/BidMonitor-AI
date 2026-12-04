"""Customer-facing notice previews. The service only reads the collector's database."""
import os
import re
import secrets
import sqlite3
from html import escape
from pathlib import Path
from string import Template
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .customer_catalog import CustomerCatalog
from .customer_receipts import AccessRequestLimitError, CustomerAccess
from .paths import database_path


WEB = Path(__file__).with_name('web')
PAGE_SIZE = 20
COOKIE = 'bidmonitor_customer_access'
NOTICE_KEY = re.compile(r'[a-f0-9]{64}\Z')


def create_preview(db_path, *, public_origin='', prefix='', access_path=None):
    if prefix not in ('', '/notices'):
        raise ValueError('客户页路径无效')
    allowed_hosts = {'127.0.0.1', 'localhost', '[::1]'}
    if public_origin:
        origin = urlsplit(public_origin)
        if origin.scheme != 'https' or not origin.hostname or origin.username is not None or origin.password is not None or origin.path or origin.query or origin.fragment:
            raise ValueError('公网入口须为独立的 HTTPS 源地址')
        allowed_hosts.add(origin.netloc.lower())
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    catalog = CustomerCatalog(db_path)
    if access_path and Path(access_path).resolve() == Path(db_path).resolve():
        raise ValueError('客户授权库须使用独立文件')
    access = CustomerAccess(access_path) if access_path else None
    template = Template((WEB / 'customer.html').read_text(encoding='utf-8'))
    style = (WEB / 'assets/customer.css').read_bytes()

    @app.middleware('http')
    async def restrict_request(request: Request, call_next):
        host = request.headers.get('host', '').lower()
        local = host.rpartition(':')[0] if host.rpartition(':')[2].isdigit() else host
        if host not in allowed_hosts and local not in {'127.0.0.1', 'localhost', '[::1]'}:
            return Response(status_code=400)
        response = await call_next(request)
        response.headers.update({
            'Cache-Control': 'private, no-store',
            'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'same-origin',
            'Content-Security-Policy': "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        })
        return response

    @app.exception_handler(sqlite3.Error)
    async def storage_unavailable(request, error):
        return JSONResponse({'detail': '公告库暂时不可用，请稍后重试'}, status_code=503)

    def page_data(request, q, page):
        if len(q.split()) > 12:
            raise HTTPException(422, '最多输入 12 个关键词')
        authorized_ids = access.confirmed_ids(token_in(request)) if access else frozenset()
        return catalog.list_notices(q=q, offset=(page-1)*PAGE_SIZE, limit=PAGE_SIZE, authorized_ids=authorized_ids)

    def page(request: Request, q: str = Query('', max_length=100), page: int = Query(1, ge=1, le=1000)):
        data = page_data(request, q, page)
        rows = []
        for notice in data['items']:
            action = (f'<a href="{prefix}/notice/{escape(notice["id"], quote=True)}">查看原文权限</a>'
                      if access else '<span class="muted">待解锁</span>')
            rows.append('<tr><td>' + escape(notice['title']) + '</td><td>'
                        + escape(notice['platform_location'] or '待核实')
                        + '</td><td>' + action + '</td></tr>')
        if not rows:
            rows.append('<tr><td colspan="3">没有找到符合条件的公告</td></tr>')
        navigation = [f'<span>第 {page} 页</span>']
        for enabled, number, label in ((page > 1, page - 1, '上一页'), (data['has_more'] and page < 1000, page + 1, '下一页')):
            if enabled:
                params = escape(urlencode({'q': q, 'page': number}), quote=True)
                navigation.append(f'<a href="{prefix}/?{params}">{label}</a>')
        return HTMLResponse(template.substitute(base=prefix, query=escape(q, quote=True),
                            rows=''.join(rows), navigation=''.join(navigation)))

    def notices(request: Request, q: str = Query('', max_length=100), page: int = Query(1, ge=1, le=1000)):
        return page_data(request, q, page)

    def css():
        return Response(style, media_type='text/css')

    def get_visible(key, *, authorized=False):
        item = catalog.get_notice(key, authorized=authorized) if NOTICE_KEY.fullmatch(key) else None
        if not item:
            raise HTTPException(404, '公告不存在')
        return item

    def token_in(request):
        value = request.cookies.get(COOKIE, '')
        return value if re.fullmatch(r'[A-Za-z0-9_-]{43}', value) else ''

    def bind_browser(response, request, token):
        secure = bool(public_origin and request.headers['host'] == urlsplit(public_origin).netloc)
        response.set_cookie(COOKIE, token, max_age=365*86400, httponly=True,
                            secure=secure, samesite='strict', path=prefix + '/')
        return response

    def notice_page(item, section):
        return HTMLResponse(f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                            f'<meta name="viewport" content="width=device-width, initial-scale=1">'
                            f'<title>公告原文 · BidMonitor</title><link rel="stylesheet" href="{prefix}/customer.css">'
                            f'</head><body><main class="wrap"><a href="{prefix}/">返回公告列表</a>'
                            f'<h1>{escape(item["title"])}</h1><p>平台所在地　{escape(item["platform_location"] or "待核实")}</p>'
                            + section + '</main></body></html>')

    def detail(request: Request, key: str):
        token = token_in(request)
        authorized = bool(token and access.authorized(token, key))
        item = get_visible(key, authorized=authorized)
        if authorized:
            section = f'<a href="{prefix}/notice/{key}/original" rel="noreferrer">打开公告原文 ↗</a>'
        else:
            section = (f'<p>付款经工作人员核实后，可在此浏览器查看本条公告原文。</p>'
                       f'<form action="{prefix}/notice/{key}/request" method="post"><button>取得解锁申请号</button></form>')
        response = notice_page(item, section)
        return response if token else bind_browser(response, request, secrets.token_urlsafe(32))

    def request_access(request: Request, key: str):
        host = request.headers['host']
        secure = public_origin and host == urlsplit(public_origin).netloc
        expected = public_origin if secure else 'http://' + host
        if request.headers.get('origin') != expected:
            raise HTTPException(403, '请从本页面提交申请')
        item = get_visible(key)
        token = token_in(request) or secrets.token_urlsafe(32)
        try:
            claim = access.request(token, key)
        except AccessRequestLimitError as error:
            raise HTTPException(429, str(error)) from None
        if claim['granted']:
            return RedirectResponse(f'{prefix}/notice/{key}', status_code=303)
        reference = escape(claim['reference'])
        response = notice_page(item, f'<p>解锁申请号　<strong>{reference}</strong></p>'
                               f'<p>请把申请号交给工作人员核款。核实后，用此浏览器打开本条公告。</p>'
                               f'<a href="{prefix}/notice/{key}">查看解锁状态</a>')
        return bind_browser(response, request, token)

    def open_original(request: Request, key: str):
        token = token_in(request)
        if not NOTICE_KEY.fullmatch(key) or not token or not access.authorized(token, key):
            raise HTTPException(403, '本条公告尚未解锁')
        url = catalog.original(key)
        if not url:
            raise HTTPException(404, '公告原文暂不可用')
        return RedirectResponse(url, status_code=303)

    # Serve the same allowlisted routes when an ingress strips a path prefix.
    for mount in dict.fromkeys(('', prefix)):
        app.add_api_route(mount + '/', page, methods=['GET'])
        app.add_api_route(mount + '/customer.css', css, methods=['GET'])
        app.add_api_route(mount + '/api/notices', notices, methods=['GET'])
        if access:
            app.add_api_route(mount + '/notice/{key}', detail, methods=['GET'])
            app.add_api_route(mount + '/notice/{key}/request', request_access, methods=['POST'])
            app.add_api_route(mount + '/notice/{key}/original', open_original, methods=['GET'])
    return app


def main():
    import uvicorn
    app = create_preview(database_path(), public_origin=os.environ.get('BIDMONITOR_PUBLIC_ORIGIN', ''),
                         prefix=os.environ.get('BIDMONITOR_CUSTOMER_PREFIX', ''),
                         access_path=os.environ.get('BIDMONITOR_CUSTOMER_ACCESS_DB'))
    uvicorn.run(app, host='127.0.0.1', port=int(os.environ.get('BIDMONITOR_CUSTOMER_PORT', '18771')),
                proxy_headers=False, access_log=False, limit_concurrency=12)


if __name__ == '__main__':
    main()
