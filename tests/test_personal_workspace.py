import tempfile
import unittest
import csv
import io
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.security import SecurityStore
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class PersonalWorkspaceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.library = WorkbenchStore(self.root / 'bids.db')
        self.auth = SecurityStore(self.root / 'security.db')
        self.password = 'fixture-local-password'
        for name in ('customer-a', 'customer-b'):
            self.auth.create_user(name, self.password, 'viewer')
        self.app = create_app(self.library.db_path, security=self.auth, library_read_only=True)
        self.a, self.b = (self.client(name) for name in ('customer-a', 'customer-b'))

    def client(self, name, app=None):
        client = TestClient(app or self.app, base_url='https://testserver')
        self.addCleanup(client.close)
        login = client.post('/api/auth/login', json={'username': name, 'password': self.password})
        self.assertEqual(login.status_code, 200, login.text)
        client.headers['X-CSRF-Token'] = login.json()['csrf']
        return client

    def add_project(self, key, label='服务器采购公告'):
        return self.library.upsert_project({'title': '演示采购单位有限公司' + label,
                                            'url': 'https://notices.example/' + key,
                                            'source': '内部来源样例', 'purchaser': '演示采购单位有限公司',
                                            'region': '广东省', 'published_at': '2026-11-11'})[0]

    def test_personal_favorites_are_private_idempotent_and_follow_current_entitlement(self):
        project = self.add_project('one')
        base = '/api/personal/favorites'
        anon = TestClient(self.app, base_url='https://testserver')
        self.addCleanup(anon.close)
        self.assertEqual(anon.get(base).status_code, 401)
        self.assertTrue(self.a.get('/api/auth/me').json()['personal_enabled'])
        path = base + '/' + project
        self.assertEqual(self.a.put(path, headers={'X-CSRF-Token': 'invalid'}).status_code, 403)
        self.assertEqual(self.a.put(base + '/missing').status_code, 404)
        for _ in range(2):
            self.assertEqual(self.a.put(path).status_code, 200)
        results = self.a.get(base).json()
        self.assertEqual(results['total'], 1)
        self.assertTrue(results['items'][0]['source_locked'])
        self.assertNotIn('演示采购单位', results['items'][0]['title'])
        self.assertFalse(results['items'][0].get('url'))
        self.assertEqual(self.a.get(base+'/status', params=[('ids', project), ('ids', 'missing')]).json(), {'ids':[project]})
        self.assertEqual(self.b.get(base+'/status', params={'ids': project}).json(), {'ids':[]})
        self.b.delete(path)
        self.assertEqual(self.b.get(base).json()['total'], 0)
        self.auth.create_user('operator', self.password, 'admin')
        operator = self.client('operator')
        receipt = self.a.post('/api/auth/source-requests', json={'project_id': project}).json()
        response = operator.put('/api/admin/source-requests/'+receipt['id'], json={'status':'approved'})
        self.assertEqual(response.status_code, 200, response.text)
        unlocked = self.a.get(base).json()['items'][0]
        self.assertEqual(unlocked['url'], 'https://notices.example/one')
        self.assertIn('演示采购单位', unlocked['title'])
        self.assertEqual(self.a.delete(path).status_code, 200)
        self.assertEqual(self.a.get(base).json()['total'], 0)

    def test_subscriptions_track_ingestion_with_stable_upper_bound_and_private_filters(self):
        base = '/api/personal/subscriptions'
        original = self.add_project('one')
        params = {'name':'广东设备', 'filters': {'q':'服务器', 'region':'广东省', 'exclude':'打印机'}}
        response = self.a.post(base, json=params)
        self.assertEqual(response.status_code, 201, response.text)
        sub = response.json()
        path = base + '/' + str(sub['id'])
        old = self.a.get(path+'/projects', params={'new_only': False}).json()
        self.assertEqual([p['id'] for p in old['items']], [original])
        self.assertEqual(self.a.get(path+'/projects').json()['total'], 0)
        first = self.add_project('two')
        self.add_project('excluded', '服务器打印机采购公告')
        first_page = self.a.get(path+'/projects', params={'limit': 1}).json()
        self.assertEqual(first_page['total'], 1)
        self.assertEqual(first_page['items'][0]['id'], first)
        self.assertTrue(first_page['items'][0]['source_locked'])
        second = self.add_project('three')
        pinned = self.a.get(path+'/projects', params={'snapshot': first_page['snapshot']}).json()
        self.assertEqual({p['id'] for p in pinned['items']}, {first})
        # A retry of the original create must not reset the unread progress.
        self.assertEqual(self.a.post(base, json=params).json()['id'], sub['id'])
        self.assertEqual(self.a.get(path+'/projects').json()['total'], 2)
        self.assertEqual(self.b.get(base).json()['items'], [])
        self.assertEqual(self.b.get(path+'/projects').status_code, 404)
        self.assertEqual(self.b.post(path+'/read', json={'snapshot':first_page['snapshot']}).status_code, 404)
        self.assertEqual(self.b.delete(path).status_code, 404)
        self.assertEqual(self.a.post(path+'/read', json={'snapshot':first_page['snapshot']}).status_code, 200)
        self.a.post(path+'/read', json={'snapshot':old['snapshot']})
        self.assertEqual([p['id'] for p in self.a.get(path+'/projects').json()['items']], [second])
        reopened = create_app(self.library.db_path, security=SecurityStore(self.auth.path), library_read_only=True)
        self.assertEqual(self.client('customer-a', reopened).get(base).json()['items'][0]['id'], sub['id'])
        self.assertEqual(self.a.delete(path).status_code, 200)
        self.assertEqual(self.a.get(path+'/projects').status_code, 404)

    def test_rejects_future_cursor_and_unavailable_or_conflicting_filters(self):
        base = '/api/personal/subscriptions'
        def save(filters):
            return self.a.post(base, json={'name':'广东', 'filters':filters})
        self.assertEqual(save({'source':'未知来源'}).status_code, 403)
        self.assertEqual(save({'source_sector':'未知行业'}).status_code, 403)
        self.assertEqual(save({'recent_days':7,'date_from':'2026-01-01'}).status_code, 422)
        self.assertEqual(save({'date_from':'2026-11-01','date_to':'2026-01-01'}).status_code, 422)
        self.assertEqual(save({'recent_days':2}).status_code, 422)
        self.assertEqual(save({'exclude':' '.join(str(i) for i in range(13))}).status_code, 422)
        self.assertEqual(save({'user_id':2}).status_code, 422)
        sub = save({'recent_days':7}).json()
        self.assertEqual(sub['filters'], {'recent_days':7})
        self.assertEqual(save({'recent_days':30}).status_code, 409)
        self.assertEqual(self.a.post(f"{base}/{sub['id']}/read", json={'snapshot':99999}).status_code, 400)

    def test_rolling_beijing_dates_and_exclusion_apply_to_visible_titles_and_export(self):
        def project(key, title, publication):
            return self.library.upsert_project({
                'title': '北岭公司' + title, 'purchaser': '北岭公司', 'published_at': publication,
                'url': 'https://notices.example/' + key,
            })[0]

        first = project('first', '服务器采购公告', '2026-11-05')
        today = project('today', '测量仪采购公告', '2026-11-10T18:30:00Z')
        project('excluded', '打印机采购公告', '2026-11-11')
        project('expired', '服务器采购公告', '2026-11-04')
        project('future', '服务器采购公告', '2026-11-12')
        project('undated', '服务器采购公告', '')
        filters = {'exclude':'打印机、北岭公司', 'recent_days':7}
        with patch('apps.workbench.bidmonitor_workbench.storage.workbench.datetime', wraps=datetime) as clock:
            # November 11 in Beijing while UTC is still November 10.
            clock.now.return_value = datetime(2026,11,10,17,0,tzinfo=timezone.utc)
            result = self.a.get('/api/projects', params=filters).json()
            self.assertEqual([r['id'] for r in result['items']], [today, first])
            rows = list(csv.DictReader(io.StringIO(self.a.get('/api/export', params=filters).text.lstrip('\ufeff'))))
            self.assertEqual([r['标题'] for r in rows], [r['title'] for r in result['items']])
            self.assertNotIn('原始URL', rows[0])
            self.assertEqual(self.a.get('/api/projects', params=filters | {'recent_days':1}).json()['total'], 1)
            self.assertEqual(self.a.get('/api/projects', params=filters | {'date_from':'2026-11-01'}).status_code, 400)
            sub = self.a.post('/api/personal/subscriptions', json={'name':'北京自然日', 'filters':filters}).json()
            all_results = f"/api/personal/subscriptions/{sub['id']}/projects?new_only=false"
            self.assertEqual(self.a.get(all_results).json()['total'], 2)
            clock.now.return_value = datetime(2026,11,11,17,0,tzinfo=timezone.utc)
            next_day = self.a.get(all_results).json()['items']
            self.assertNotIn(first, [r['id'] for r in next_day])
            self.assertEqual(len(next_day), 2)

        self.auth.create_user('operator', self.password, 'admin')
        operator = self.client('operator')
        receipt = self.a.post('/api/auth/source-requests', json={'project_id':first}).json()
        operator.put('/api/admin/source-requests/'+receipt['id'], json={'status':'approved'}).raise_for_status()
        results = self.a.get('/api/projects', params={'exclude':'北岭公司'}).json()
        self.assertNotIn(first, [r['id'] for r in results['items']])
        self.assertIn(today, [r['id'] for r in results['items']])

    def test_subscriptions_observe_current_role_after_account_downgrade(self):
        self.auth.create_user('owner', self.password, 'admin')
        user_id = self.a.get('/api/auth/me').json()['user']['id']
        self.auth.update_user(user_id, True, 'admin')
        admin = self.client('customer-a')
        base = '/api/personal/subscriptions'
        filters = {'source':'仅管理员可见的网站', 'source_sector':'医疗卫生'}
        registered = admin.post(base, json={'name':'采购来源', 'filters':filters}).json()
        self.assertEqual(registered['filters'], filters)
        self.auth.update_user(user_id, True, 'viewer')
        viewer = self.client('customer-a')
        saved = viewer.get(base).json()['items'][0]
        self.assertTrue(saved['restricted'])
        self.assertEqual(saved['filters'], {})
        self.assertEqual(viewer.get(f"{base}/{saved['id']}/projects").status_code, 403)
