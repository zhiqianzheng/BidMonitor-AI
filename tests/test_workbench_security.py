"""Security integration checks use isolated databases and no live collectors."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.security import SecurityStore, COOKIE

PASSWORD='test-Only-long-password-42'
SOURCE=dict(id='test',name='测试来源',adapter='generic',url='https://example.org/',province='全国',channel='网站直采',kind='行业平台')

class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.security=SecurityStore(Path(self.tmp.name)/'security.db')
        for name,role in [('admin','admin'),('member','member'),('viewer','viewer')]:
            self.security.create_user(name,PASSWORD,role)
        with patch('apps.workbench.bidmonitor_workbench.collectors.collection.catalogue',return_value=[SOURCE]):
            self.app=create_app(Path(self.tmp.name)/'bids.db',security=self.security)
        self.app.state.collector.configure(False,60,3)
        self.client=TestClient(self.app,base_url='https://testserver')
        self.client.__enter__()

    def tearDown(self):
        self.client.__exit__(None,None,None)
        self.tmp.cleanup()

    def login(self,name='admin'):
        response=self.client.post('/api/auth/login',json={'username':name,'password':PASSWORD})
        self.assertEqual(response.status_code,200,response.text)
        return {'X-CSRF-Token':response.json()['csrf']}

    def test_anonymous_cannot_access_business_or_write(self):
        self.assertEqual(self.client.get('/api/projects').status_code,401)
        self.assertEqual(self.client.post('/api/collect/stop').status_code,401)
        self.assertEqual(self.client.get('/',follow_redirects=False).status_code,303)
        self.assertEqual(self.client.get('/api/health').status_code,200)

    def test_session_cookie_and_csrf(self):
        response=self.client.post('/api/auth/login',json={'username':'admin','password':PASSWORD})
        self.assertEqual(response.status_code,200)
        cookie=response.headers['set-cookie'].lower()
        for flag in ['secure','httponly','samesite=strict']:
            self.assertIn(flag,cookie)
        body={'enabled':False,'continuous':False,'interval_minutes':60,'pages_per_source':3}
        self.assertEqual(self.client.put('/api/schedule',json=body).status_code,403)
        self.assertEqual(self.client.put('/api/schedule',json=body,headers={'X-CSRF-Token':response.json()['csrf']}).status_code,200)

    def test_viewer_and_member_permissions(self):
        csrf=self.login('viewer')
        self.assertEqual(self.client.get('/api/projects').status_code,200)
        self.assertEqual(self.client.post('/api/projects',json={'title':'设备采购公告'},headers=csrf).status_code,403)
        self.assertEqual(self.client.get('/api/admin/users').status_code,403)
        self.client.cookies.clear();csrf=self.login('member')
        self.assertEqual(self.client.post('/api/projects',json={'title':'设备采购公告'},headers=csrf).status_code,201)
        self.assertEqual(self.client.post('/api/collect/stop',headers=csrf).status_code,403)
        self.assertEqual(self.client.post('/api/admin/users',json={'username':'other','password':PASSWORD,'role':'admin'},headers=csrf).status_code,403)

    def test_logout_revokes_session(self):
        csrf=self.login();token=self.client.cookies.get(COOKIE)
        self.assertEqual(self.client.post('/api/auth/logout',headers=csrf).status_code,200)
        self.assertIsNone(self.security.session(token))
        self.assertEqual(self.client.get('/api/auth/me').status_code,401)

    def test_password_change_revokes_all_sessions(self):
        csrf=self.login()
        other,_=self.security.authenticate('admin',PASSWORD,'other')
        result=self.client.post('/api/auth/password',headers=csrf,json={'old_password':PASSWORD,'new_password':'new-test-password-12345'})
        self.assertEqual(result.status_code,200,result.text)
        self.assertIsNone(self.security.session(other['token']))
        self.assertEqual(self.client.get('/api/auth/me').status_code,401)
        self.assertEqual(self.client.post('/api/auth/login',json={'username':'admin','password':PASSWORD}).status_code,401)

    def test_last_admin_and_account_revocation(self):
        csrf=self.login()
        user=self.security.users()[0]
        result=self.client.patch('/api/admin/users/'+str(user['id']),headers=csrf,json={'role':'viewer','active':False})
        self.assertEqual(result.status_code,400)
        member=self.security.users()[1]
        session,_=self.security.authenticate('member',PASSWORD,'other')
        self.assertEqual(self.client.patch('/api/admin/users/'+str(member['id']),headers=csrf,json={'role':'member','active':False}).status_code,200)
        self.assertIsNone(self.security.session(session['token']))

    def test_login_rate_limit_and_cross_origin(self):
        self.assertEqual(self.client.post('/api/auth/login',json={'username':'admin','password':PASSWORD},headers={'Origin':'https://evil.example'}).status_code,403)
        for _ in range(10):
            result=self.client.post('/api/auth/login',json={'username':'admin','password':'wrong'})
            self.assertEqual(result.status_code,401)
        self.assertEqual(self.client.post('/api/auth/login',json={'username':'admin','password':PASSWORD}).status_code,429)

    def test_audit_does_not_contain_passwords_or_tokens(self):
        csrf=self.login();token=self.client.cookies.get(COOKIE)
        self.client.post('/api/members',json={'name':'测试成员'},headers=csrf)
        result=self.client.get('/api/admin/audit').json()['items']
        self.assertTrue(any(r['target']=='/api/members' for r in result))
        self.assertNotIn(PASSWORD,str(result));self.assertNotIn(token,str(result))
        with self.security.connection() as db:
            value=db.execute("SELECT password_hash FROM users WHERE username='admin'").fetchone()[0]
            self.assertNotIn(PASSWORD,value)

    def test_request_body_limit_and_malformed_auth(self):
        self.assertEqual(self.client.post('/api/auth/login',json=[]).status_code,422)
        self.assertEqual(self.client.post('/api/auth/login',content=b'x'*2_100_001).status_code,413)

    def test_expired_session_rejected(self):
        self.login()
        with self.security.connection() as db:db.execute('UPDATE sessions SET expires_at=0')
        self.assertEqual(self.client.get('/api/projects').status_code,401)

    def test_validation_never_echoes_passwords(self):
        secret='do-not-echo-this-secret-'*20
        response=self.client.post('/api/auth/login',json={'username':'admin','password':secret})
        self.assertEqual(response.status_code,422)
        self.assertNotIn(secret,response.text)
        self.assertNotIn('input',response.json()['detail'][0])
