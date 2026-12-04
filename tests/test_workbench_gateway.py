import unittest
import httpx
from starlette.testclient import TestClient
from apps.workbench.bidmonitor_workbench.gateway import create_gateway

class GatewayTests(unittest.TestCase):
    def client(self,handler):
        return TestClient(create_gateway('https://demo.example',transport=httpx.MockTransport(handler)),base_url='https://demo.example')

    def test_origin_host_and_cookie_roundtrip(self):
        captured=[]
        def handler(request):
            captured.append(request)
            return httpx.Response(200,json={'ok':True},headers={'Set-Cookie':'bidmonitor_session=secret; Secure; HttpOnly; SameSite=Strict'})
        with self.client(handler) as client:
            result=client.post('/api/auth/login',json={},headers={'Origin':'https://demo.example','X-CSRF-Token':'csrf'})
            self.assertEqual(result.status_code,200)
            self.assertIn('httponly',result.headers['set-cookie'].lower())
            self.assertEqual(captured[0].headers['origin'],'http://127.0.0.1:8765')
            self.assertEqual(captured[0].headers['x-csrf-token'],'csrf')
            self.assertEqual(client.get('/api/projects',headers={'Host':'evil.example'}).status_code,400)
            self.assertEqual(client.post('/api/projects',headers={'Origin':'https://evil.example'}).status_code,403)
            self.assertEqual(len(captured),1)
            client.cookies.clear()
            self.assertEqual(client.get('/login').status_code, 200)
            self.assertEqual(captured[-1].headers.get('cookie', ''), '')

    def test_no_proxy_escape_and_body_limit(self):
        urls=[]
        def handler(request):
            urls.append(str(request.url));return httpx.Response(200,text='ok')
        with self.client(handler) as client:
            self.assertEqual(client.get('/%2f%2fevil.example/x').status_code,400)
            self.assertEqual(client.post('/api/auth/login',content=b'x'*2_100_001).status_code,413)
            result=client.get('/api/projects?q=%23x')
            self.assertEqual(result.status_code,200)
            self.assertTrue(urls[0].startswith('http://127.0.0.1:8765/'))

    def test_upstream_failure_becomes_502(self):
        def handler(request):raise httpx.ConnectError('offline')
        with self.client(handler) as client:self.assertEqual(client.get('/').status_code,502)

    def test_model_review_has_its_own_upstream_read_timeout(self):
        timeouts = []
        def handler(request):
            timeouts.append(request.extensions['timeout']['read'])
            return httpx.Response(200, json={})
        with self.client(handler) as client:
            client.post('/api/admin/alerts/review', json={})
            client.post('/api/admin/alerts/preview', json={})
        self.assertEqual(timeouts, [100, 30])

    def test_split_gateway_preserves_browser_credentials_and_routes_only_collector_commands(self):
        seen = []
        def handler(request):
            seen.append(request)
            return httpx.Response(200)
        main = 'http://127.0.0.1:18770'
        collector = 'http://localhost:8765'
        app = create_gateway('https://demo.example', main, transport=httpx.MockTransport(handler),
                             collection_upstream=collector)
        commands = [('POST', p) for p in ('/api/collect', '/api/collect/provincial', '/api/collect/stop',
                                           '/api/sources/import', '/api/sources/site-a/collect')]
        commands += [('PATCH', '/api/sources/site-a'), ('PUT', '/api/schedule')]
        web = [('GET', p) for p in ('/api/health', '/api/schedule', '/api/sources', '/api/collection/status',
                                    '/api/projects', '/login')]
        web += [('POST', '/api/collect/new'), ('POST', '/api/sources/site-a'), ('PATCH', '/api/sources/site-a/collect'),
                ('POST', '/api/projects'), ('POST', '/api/auth/login'), ('PUT', '/api/admin/source-requests/BM')]
        headers = {'Origin':'https://demo.example','Cookie':'bidmonitor_session=browser-token','X-CSRF-Token':'browser-csrf'}
        with TestClient(app, base_url='https://demo.example') as client:
            for method, path in commands + web:
                with self.subTest(method=method, path=path):
                    expected = collector if (method, path) in commands else main
                    result = client.request(method, path + '?source=test', headers=headers, content=b'{}')
                    self.assertEqual(result.status_code, 200)
                    forwarded = seen[-1]
                    self.assertEqual(str(forwarded.url), expected + path + '?source=test')
                    self.assertEqual(forwarded.headers['host'], expected.removeprefix('http://'))
                    self.assertEqual(forwarded.headers['origin'], expected)
                    self.assertEqual(forwarded.headers['cookie'], headers['Cookie'])
                    self.assertEqual(forwarded.headers['x-csrf-token'], 'browser-csrf')
                    self.assertEqual(forwarded.content, b'{}')
            self.assertEqual(client.post('/api/collect', headers={'Origin':'https://other.example'}).status_code, 403)
            self.assertEqual(len(seen), len(commands + web))

    def test_split_upstream_accepts_only_loopback_http_origins(self):
        for url in ('http://example.org', 'https://127.0.0.1', 'http://localhost/private',
                    'http://user@localhost', 'http://127.0.0.1#part', 'http://localhost?type=all',
                    'http://localhost:0', 'http://localhost:65536'):
            for arg in ('upstream', 'collection_upstream'):
                with self.subTest(url=url, arg=arg), self.assertRaises(ValueError):
                    create_gateway('https://demo.example', **{arg:url})

    def test_demo_gateway_marks_older_and_newer_pages_once(self):
        from unittest.mock import patch
        with patch.dict('os.environ', {'BIDMONITOR_DEPLOYMENT':'demo'}):
            for body in ('<main class="login-card">登录</main>', '<main><p data-bidmonitor-demo>登录</p></main>'):
                with self.client(lambda req:httpx.Response(200,html=body)) as client:
                    self.assertEqual(client.get('/login').text.count('data-bidmonitor-demo'),1)
                    self.assertEqual(client.get('/api/projects').text,body)
