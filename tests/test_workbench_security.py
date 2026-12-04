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

    def test_password_change_preserves_a_newer_reset(self):
        from apps.workbench.bidmonitor_workbench.security import password_hash
        user = self.security.users()[0]
        user_password = 'member-choice-password'
        reset_password = 'new-reset-test-password'

        def finish_hash_after_reset(value):
            if value == user_password:
                self.security.reset_password(user['username'], reset_password)
            return password_hash(value)

        with patch('apps.workbench.bidmonitor_workbench.security.password_hash', side_effect=finish_hash_after_reset):
            with self.assertRaisesRegex(ValueError, '已更新'):
                self.security.change_password(user['id'], PASSWORD, user_password)
        authenticated, error = self.security.authenticate(user['username'], reset_password, 'local-test')
        self.assertIsNone(error)
        self.assertEqual(authenticated['user']['id'], user['id'])

    def test_business_edits_preserve_omitted_fields_and_reject_stale_form(self):
        headers = self.login('member')
        original = dict(title='设备维修服务采购公告', content='原公告正文', budget='50 万元',
                        deadline='2027-02-10', purchaser='采购单位', project_no='P-001', url='https://example.org/service',
                        published_at='2027-01-02T15:22:48+08:00')
        created = self.client.post('/api/projects', json=original, headers=headers)
        self.assertEqual(created.status_code, 201)
        project = created.json()['project']
        path = '/api/projects/' + project['id']
        self.assertNotIn('purchaser', project)
        for field in ('title', 'purchaser', 'agency', 'project_no', 'source', 'content'):
            denied = self.client.patch(path, json={field:'未经解锁的更改'}, headers=headers)
            self.assertEqual(denied.status_code, 403, field)
        duplicate = self.client.post('/api/projects', json={'url':original['url'], 'title':'另一单位采购公告'}, headers=headers)
        self.assertFalse(duplicate.json()['created'])
        self.assertEqual(self.app.state.store.project(project['id'])['title'], original['title'])
        users = {user['username']: user['id'] for user in self.security.users()}
        receipt = self.security.request_notice_access(users['member'], project['id'], original['title'])
        self.security.review_notice_request(users['admin'], receipt['id'], 'approved')
        update = {'title': '设备维护服务采购公告', 'expected_revision': project['edit_revision']}
        saved = self.client.patch(path, json=update, headers=headers)
        self.assertEqual(saved.status_code, 200)
        result = saved.json()['project']
        for field in original.keys() - {'title'}:
            self.assertEqual(result[field], original[field])
        self.assertEqual(result['detail_status'], 'ready')
        self.assertNotEqual(result['edit_revision'], project['edit_revision'])
        stale = self.client.patch(path, json={**update, 'title': '旧表单修改采购公告'}, headers=headers)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(path).json()['title'], update['title'])
        other_field = self.client.patch(path, json={'budget': '80 万元'}, headers=headers)
        self.assertEqual(other_field.status_code, 200)
        self.assertEqual(other_field.json()['project']['title'], update['title'])
        self.assertEqual(other_field.json()['project']['budget'], '80 万元')
        for invalid_title in (None, '', '短'):
            self.assertEqual(self.client.patch(path, json={'title': invalid_title}, headers=headers).status_code, 422)

        lead = self.client.post(path + '/lead', json={}, headers=headers).json()['project']['lead']
        lead_path = '/api/leads/' + lead['id']
        new_lead = self.client.patch(lead_path, json={'stage': '已联系', 'version': lead['version'],
                                     'contact_name': '采购联系人', 'priority': '重要'}, headers=headers)
        self.assertEqual(new_lead.status_code, 200)
        followup = self.client.patch(lead_path, json={'stage': '准备投标', 'version': new_lead.json()['lead']['version']},
                                     headers=headers)
        self.assertEqual(followup.status_code, 200)
        self.assertEqual(followup.json()['lead']['contact_name'], '采购联系人')
        self.assertEqual(followup.json()['lead']['priority'], '重要')

    def test_last_admin_and_account_revocation(self):
        csrf=self.login()
        user=self.security.users()[0]
        result=self.client.patch('/api/admin/users/'+str(user['id']),headers=csrf,json={'role':'viewer','active':False})
        self.assertEqual(result.status_code,400)
        member=self.security.users()[1]
        session,_=self.security.authenticate('member',PASSWORD,'other')
        self.assertEqual(self.client.patch('/api/admin/users/'+str(member['id']),headers=csrf,json={'role':'member','active':False}).status_code,200)
        self.assertIsNone(self.security.session(session['token']))

    def test_existing_accounts_and_sessions_start_with_role_defaults(self):
        signed_in, _ = self.security.authenticate('viewer', PASSWORD, 'local-test')
        with self.security.connection() as db:
            db.execute('DROP TABLE account_notice_requests')
        upgraded = SecurityStore(self.security.path)
        self.assertIs(upgraded.session(signed_in['token'])['source_access'], False)
        flags = {u['username']:u['source_access'] for u in upgraded.users()}
        self.assertEqual(flags, {'admin': True, 'member': False, 'viewer': False})

    def test_notice_unlock_is_bound_to_account_and_project(self):
        store = self.app.state.store
        first, _ = store.upsert_project({'title':'道路工程招标公告','url':'https://example.org/tenders/first'})
        second, _ = store.upsert_project({'title':'设备采购公告','url':'https://example.org/tenders/second'})
        admin = self.login()
        queue = '/api/admin/source-requests'
        customer = TestClient(self.app, base_url='https://testserver')
        self.addCleanup(customer.close)
        login = customer.post('/api/auth/login', json={'username':'viewer','password':PASSWORD}).json()
        viewer = login['user']['id']
        headers = {'X-CSRF-Token':login['csrf']}
        apply = '/api/auth/source-requests'
        self.assertEqual(customer.post(apply, json={'project_id':first}).status_code, 403)
        self.assertEqual(customer.post(apply, json={'project_id':first,'status':'approved'}, headers=headers).status_code, 422)
        self.assertEqual(customer.post(apply, json={'project_id':'missing'}, headers=headers).status_code, 404)
        no_link, _ = store.upsert_project({'title':'尚无原文网址的采购公告'})
        self.assertEqual(customer.post(apply, json={'project_id':no_link}, headers=headers).status_code, 404)
        receipt = customer.post(apply, json={'project_id':first}, headers=headers).json()
        self.assertEqual(receipt['status'], 'pending')
        self.assertEqual(customer.get(apply + '/' + first).json(), receipt)
        self.assertIsNone(self.client.get(apply + '/' + first).json())
        self.assertEqual(customer.post(apply, json={'project_id':first}, headers=headers).json(), receipt)
        self.assertEqual(customer.get(queue).status_code, 403)
        review = queue + '/' + receipt['id']
        self.assertEqual(customer.put(review, json={'status':'approved'}, headers=headers).status_code, 403)
        rows = self.client.get(queue).json()
        self.assertEqual(rows['total'], 1)
        self.assertEqual((rows['items'][0]['title'], rows['items'][0]['username']), ('道路工程招标公告','viewer'))
        rev = customer.get('/api/auth/me').json()['user']['source_access_revision']
        self.assertEqual(self.client.put(review, json={'status':'approved'}, headers=admin).status_code, 200)
        self.assertEqual(self.client.put(review, json={'status':'approved'}, headers=admin).status_code, 200)
        updated = customer.get('/api/auth/me').json()['user']
        self.assertNotEqual(updated['source_access_revision'], rev)
        self.assertFalse(updated['source_access'])
        other_browser = TestClient(self.app, base_url='https://testserver')
        member = TestClient(self.app, base_url='https://testserver')
        for client, username in ((other_browser, 'viewer'), (member, 'member')):
            self.addCleanup(client.close)
            response = client.post('/api/auth/login', json={'username':username,'password':PASSWORD})
            self.assertEqual(response.status_code, 200)
        detail = '/api/projects/' + first
        self.assertEqual(other_browser.get(detail).json()['url'], 'https://example.org/tenders/first')
        self.assertTrue(other_browser.get('/api/projects/' + second).json()['source_locked'])
        self.assertTrue(member.get(detail).json()['source_locked'])
        self.assertEqual(self.client.put(review, json={'status':'revoked'}, headers=admin).status_code, 200)
        for client in (customer, other_browser):
            revoked = client.get(detail).json()
            self.assertTrue(revoked['source_locked'])
            self.assertEqual(revoked['source_access_status'], 'revoked')
            self.assertFalse(revoked.get('url'))
        self.assertEqual(self.client.put(review, json={'status':'approved'}, headers=admin).status_code, 400)
        renewed = customer.post(apply, json={'project_id':first}, headers=headers).json()
        self.assertNotEqual(renewed['id'], receipt['id'])
        self.assertEqual(renewed['status'], 'pending')
        self.assertEqual(self.client.put(review, json={'status':'approved'}, headers=admin).status_code, 404)
        self.assertEqual(self.security.notice_access_states(viewer), {first:'pending'})
        target = f"{receipt['id']} user:{viewer} project:{first}"
        recorded = [event['action'] for event in self.security.audit_events() if event['target'] == target]
        self.assertEqual(recorded, ['notice_revoked','notice_approved','notice_requested'])

    def test_pending_request_limit_and_simultaneous_retries(self):
        from concurrent.futures import ThreadPoolExecutor
        from apps.workbench.bidmonitor_workbench.security import NoticeRequestLimitError
        users = {u['username']:u['id'] for u in self.security.users()}
        request = self.security.request_notice_access
        with patch('apps.workbench.bidmonitor_workbench.security.MAX_PENDING_NOTICE_REQUESTS', 1):
            with ThreadPoolExecutor(max_workers=4) as pool:
                attempts = [pool.submit(request, users['member'], 'same', '采购公告') for _ in range(5)]
                ids = {attempt.result()['id'] for attempt in attempts}
            self.assertEqual(len(ids), 1)
            with self.assertRaises(NoticeRequestLimitError):
                request(users['member'], 'second', '采购公告')
            self.assertNotIn(request(users['viewer'], 'same', '采购公告')['id'], ids)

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
