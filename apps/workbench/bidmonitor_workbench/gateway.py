"""Host-validated public gateway for one workbench origin.

TLS terminates at the configured HTTPS ingress (for example Caddy or Funnel).
This gateway does not expose files or shell commands.
"""
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, quote
import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from .deployment import collection_command, deployment_mode, workspace_markup

HOP={'host','connection','keep-alive','transfer-encoding','content-length','accept-encoding',
     'forwarded','x-forwarded-host','x-forwarded-proto','x-forwarded-for','server','date','content-encoding'}


def _loopback_origin(value):
    if not re.fullmatch(r'http://(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?', value, flags=re.I | re.ASCII):
        raise ValueError('上游必须是本机 HTTP 服务')
    parsed = urlsplit(value)
    port = parsed.port
    if port == 0:
        raise ValueError('本机上游端口无效')
    return 'http://' + parsed.hostname + (f':{port}' if port not in (None, 80) else '')


def create_gateway(public_origin,upstream='http://127.0.0.1:8765',transport=None, *, collection_upstream=None):
    deployment = deployment_mode()
    public=urlsplit(public_origin)
    if public.scheme!='https' or not public.netloc or public.path or public.query or public.fragment or public.username:
        raise ValueError('PUBLIC_ORIGIN 必须是无路径的 HTTPS 源地址')
    upstream = _loopback_origin(upstream)
    if collection_upstream is not None:
        collection_upstream = _loopback_origin(collection_upstream)
    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=httpx.Timeout(30,connect=3),trust_env=False,transport=transport,
                                     limits=httpx.Limits(max_connections=100,max_keepalive_connections=20)) as client:
            app.state.client=client
            yield
    async def proxy(request:Request):
        if request.headers.get('host')!=public.netloc:
            return Response('Invalid host',status_code=400)
        headers={k:v for k,v in request.headers.items() if k.lower() not in HOP}
        # Override the pooled client's cookie jar even when the browser has no session.
        headers.setdefault('cookie', '')
        path=request.scope['path']
        if path.startswith('//'):
            return Response('Invalid path',status_code=400)
        target = collection_upstream if collection_upstream and collection_command(request.method, path) else upstream
        origin=headers.get('origin')
        if origin==public_origin:headers['origin']=target
        elif origin:return Response('Cross-origin request rejected',status_code=403)
        url=target+quote(path,safe='/@:+')
        if request.scope['query_string']:url+='?'+request.scope['query_string'].decode('ascii')
        chunks=[];size=0
        async for chunk in request.stream():
            size+=len(chunk)
            if size>2_100_000:return Response('Request too large',status_code=413)
            chunks.append(chunk)
        try:
            client = request.app.state.client
            # A manual model review can first retrieve a missing public article.
            timeout = httpx.Timeout(100, connect=3) if path == '/api/admin/alerts/review' and request.method == 'POST' else client.timeout
            result=await client.request(request.method,url,headers=headers,content=b''.join(chunks),timeout=timeout)
        except httpx.HTTPError:
            return Response('Workbench temporarily unavailable',status_code=502,headers={'Retry-After':'5'})
        response_headers={k:v for k,v in result.headers.items() if k.lower() not in HOP}
        response_headers['Strict-Transport-Security']='max-age=15552000'
        response_headers['Permissions-Policy']='camera=(), microphone=(), geolocation=()'
        content = result.content
        if (deployment == 'demo' and request.method == 'GET' and path in ('/', '/login')
                and result.status_code == 200 and result.headers.get('content-type','').startswith('text/html')):
            content = workspace_markup(result.text, deployment).encode('utf-8')
            response_headers.pop('etag', None)
            response_headers.pop('last-modified', None)
            response_headers['cache-control'] = 'no-store'
        return Response(content,status_code=result.status_code,headers=response_headers)
    app=Starlette(routes=[Route('/{path:path}',proxy,methods=['GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS'])],lifespan=lifespan)
    app.add_middleware(GZipMiddleware,minimum_size=1000,compresslevel=3)
    return app


def main():
    app=create_gateway(os.environ['BIDMONITOR_PUBLIC_ORIGIN'],os.environ.get('BIDMONITOR_UPSTREAM','http://127.0.0.1:8765'),
                       collection_upstream=os.environ.get('BIDMONITOR_COLLECTION_UPSTREAM'))
    uvicorn.run(app,host='127.0.0.1',port=int(os.environ.get('BIDMONITOR_GATEWAY_PORT','18768')),proxy_headers=False,access_log=False)

if __name__=='__main__':main()
