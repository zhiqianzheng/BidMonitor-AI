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

    def test_demo_gateway_marks_older_and_newer_pages_once(self):
        from unittest.mock import patch
        with patch.dict('os.environ', {'BIDMONITOR_DEPLOYMENT':'demo'}):
            for body in ('<main class="login-card">登录</main>', '<main><p data-bidmonitor-demo>登录</p></main>'):
                with self.client(lambda req:httpx.Response(200,html=body)) as client:
                    self.assertEqual(client.get('/login').text.count('data-bidmonitor-demo'),1)
                    self.assertEqual(client.get('/api/projects').text,body)
