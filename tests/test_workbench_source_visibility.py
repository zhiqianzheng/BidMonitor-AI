"""Exercise source unlocks through workbench HTTP reads, edits and exports."""
import csv
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.security import SecurityStore
from apps.workbench.bidmonitor_workbench.storage.source_visibility import SourceAccess
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class NoticeVisibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name)
        auth = SecurityStore(path / 'security.db')
        password = 'private-integration-test-2026'
        self.admin = auth.create_user('owner', password, 'admin')['id']
        self.member = auth.create_user('reader', password, 'member')['id']
        self.source = dict(id='trade', name='样例电子交易平台', adapter='generic', url='https://trade.example.com/',
                           province='全国', channel='网站直采', kind='行业平台')
        with patch('apps.workbench.bidmonitor_workbench.collectors.collection.catalogue', return_value=[self.source]):
            self.app = create_app(path / 'bids.db', security=auth)
        self.auth = auth
        self.store = self.app.state.store
        self.purchaser = '北岭实业有限公司'
        self.agency = '浦宁招标代理中心'
        self.project_prefix = '白榆新城四期'
        self.project_no = 'QJ-478920'
        collector = self.app.state.collector
        collector.configure(False, 60, 1)
        collector.job.update(message='样例电子交易平台 https://trade.example.com', scope_label='样例电子交易平台',
                             source_id='trade', explicit_sources=[self.source['url']])
        self.store.record_run(self.source['name'], 'success', 1, self.source['url'])
        self.first, self.second = (self.notice(slug, i) for i, slug in enumerate(('first', 'second')))
        self.manual = self.store.upsert_project({'title':'没有网址的手工采购公告'})[0]
        self.client = TestClient(self.app, base_url='https://testserver')
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        result = self.client.post('/api/auth/login', json={'username':'reader', 'password':password})
        self.csrf = {'X-CSRF-Token':result.json()['csrf']}

    def notice(self, slug, i):
        source = self.source['name'] if not i else '另外一座交易平台'
        host = 'trade.example.com' if not i else 'elsewhere.example.org'
        url = f'https://{host}/{slug}'
        title = f'{source}　{self.purchaser}{self.project_prefix}设备采购{i}公告 {host}'
        key, _ = self.store.upsert_project(dict(title=title, source=source, url=url, agency=self.agency,
                                               purchaser=self.purchaser, project_no=self.project_no, published_at=f'2026-10-0{1+i}'),
                                           source_id=self.source['id'])
        self.store.set_detail(key, {'content': f'<p>{title} 技术要求符合现行标准，请联系{self.agency}</p><a href="{url}">{source}</a>',
                                    'attachments':[{'title': '投标文件', 'url': url+'/file.pdf'}]})
        return key

    def assert_private(self, value):
        for token in ('trade.example.com', '样例电子交易平台', 'elsewhere.example.org', '另外一座交易平台',
                      self.purchaser, self.agency, self.project_prefix, self.project_no):
            self.assertNotIn(token, str(value))

    def test_new_accounts_browse_the_existing_shared_archive_and_later_additions(self):
        title = 'École 测量仪采购公告（允许误差 < 3 微米）'
        project = dict(title=title, source=self.source['name'], url=self.source['url']+'instrument',
                       region='四川省', category='货物', notice_type='招标公告', published_at='2026-10-03',
                       content='<p>提交检测报告</p>环境温度 < 35℃，提供三年质保')
        historical, _ = self.store.upsert_project(project)
        password = 'private-integration-test-2026'
        roles = ('member', 'viewer')
        for role in roles:
            self.auth.create_user('new-'+role, password, role)
        latest, _ = self.store.upsert_project(project | {'url':self.source['url']+'instrument-2',
                                                         'published_at':'2026-10-04'})
        expected = {self.first, self.second, self.manual, historical, latest}
        with TestClient(self.app, base_url='https://testserver') as owner:
            owner.post('/api/auth/login', json={'username':'owner', 'password':password}).raise_for_status()
            for role in roles:
                with self.subTest(role=role):
                    self.client.cookies.clear()
                    self.client.post('/api/auth/login', json={'username':'new-'+role, 'password':password}).raise_for_status()
                    self.assertEqual(self.client.get('/api/meta').json()['projects'], len(expected))
                    seen = []
                    for offset in range(0, len(expected), 2):
                        page = {'limit':2, 'offset':offset}
                        result = self.client.get('/api/projects', params=page).json()
                        self.assertEqual(result['total'], len(expected))
                        ids = [item['id'] for item in result['items']]
                        self.assertEqual(ids, [item['id'] for item in owner.get('/api/projects', params=page).json()['items']])
                        seen.extend(ids)
                    self.assertCountEqual(seen, expected)
                    filters = dict(q='测量仪', refine='采购公告', region='四川省', category='货物', notice_type='招标公告',
                                   date_from='2026-10-03', date_to='2026-10-04')
                    for client in (owner, self.client):
                        result = client.get('/api/projects', params=filters).json()
                        self.assertEqual(result['total'], 2)
                        self.assertEqual([item['id'] for item in result['items']], [latest, historical])
                    detail = self.client.get('/api/projects/'+historical).json()
                    self.assertEqual(detail['title'], '测量仪采购公告')
                    self.assertNotIn('content', detail)
                    private_filters = filters | {'q':'école 测量仪', 'refine':'微米'}
                    self.assertEqual(self.client.get('/api/projects', params=private_filters).json()['total'], 0)
                    self.assertEqual(owner.get('/api/projects', params=private_filters).json()['total'], 2)
                    self.assertEqual(owner.get('/api/projects/'+historical).json()['title'], title)
                    self.assert_private(detail)
                    rows = list(csv.reader(io.StringIO(self.client.get('/api/export', params=filters).text.lstrip('\ufeff'))))
                    self.assertEqual(rows[1:], [['测量仪采购公告', '2026-10-04'], ['测量仪采购公告', '2026-10-03']])

    def test_unpaid_reads_writes_and_search_use_the_same_projection(self):
        key = self.first
        project_url = '/api/projects/' + key
        for path in ('/api/projects', project_url, '/api/meta?include_sources=true', '/api/meta?include_sources=true&compact=true',
                     '/api/sources', '/api/sources/details?ids=trade', '/api/collection/status', '/api/schedule', '/api/export'):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assert_private(response.text)
        detail = self.client.get(project_url).json()
        self.assertTrue(detail['source_locked'])
        self.assertTrue(detail['has_original'])
        self.assertFalse(self.client.get('/api/projects/'+self.manual).json()['has_original'])
        self.assertNotIn('attachments', detail)
        self.assertNotIn('url', detail)
        self.assertEqual(detail['title'], '设备采购公告')
        self.assertEqual([r['title'] for r in detail['related']], ['设备采购公告'])
        for field in ('purchaser', 'agency', 'project_no', 'content'):
            self.assertNotIn(field, detail)
        for row in self.client.get('/api/projects').json()['items']:
            self.assertNotIn('excerpt', row)
        self.assertEqual(self.client.get('/api/projects',params={'q':'交易平台'}).json()['total'], 0)
        self.assertEqual(self.client.get('/api/projects',params={'refine':'trade.example.com'}).json()['total'], 0)
        for key_word in (self.purchaser, '北岭', self.agency, self.project_prefix, self.project_no):
            self.assertEqual(self.client.get('/api/projects',params={'q':key_word}).json()['total'], 0)
            self.assertEqual(self.client.get('/api/projects',params={'q':'设备','refine':key_word}).json()['total'], 0)
        # Both original titles have a digit between "采购" and "公告".
        self.assertEqual(self.client.get('/api/projects',params={'q':'设备采购公告','limit':1,'offset':1}).json()['total'], 2)
        self.assertEqual(self.client.get('/api/projects',params={'source':self.source['name']}).status_code,403)
        converted = self.client.post(project_url+'/lead', json={}, headers=self.csrf).json()['project']
        self.assert_private(converted)
        lead = converted['lead']
        self.store.add_note(lead['id'], '请查看 https://trade.example.com/other')
        self.store.add_note(lead['id'], self.purchaser + self.project_prefix + '本周跟进。请转给' + self.project_prefix)
        self.store.add_note(lead['id'], '周五复盘')
        notes = self.client.get(project_url).json()['notes']
        self.assert_private(notes)
        self.assertIn('周五复盘', [note['body'] for note in notes])
        self.assert_private(self.client.get('/api/leads').json())
        self.assertEqual(self.client.get('/api/leads', params={'q':self.project_prefix}).json()['total'], 0)
        self.assertEqual(self.client.get('/api/leads', params={'q':'设备采购公告'}).json()['items'][0]['title'], detail['title'])
        updated = self.client.patch('/api/leads/'+lead['id'], json={'version':lead['version'],'stage':'已联系'},headers=self.csrf)
        self.assert_private(updated.json())
        reply = self.client.patch(project_url,json={'budget':'10 万元'}, headers=self.csrf)
        self.assertEqual(reply.status_code, 200)
        self.assert_private(reply.json())
        rows = list(csv.reader(io.StringIO(self.client.get('/api/export').text.lstrip('\ufeff'))))
        self.assertEqual(rows[0], ['标题', '公告发布时间'])

    def test_legacy_imports_cannot_use_a_classification_or_owner_as_a_hidden_name_filter(self):
        private = self.purchaser
        key, _ = self.store.upsert_project(dict(title=private + '设备采购公告', purchaser=private, region=private,
                                                industry=private, budget=private, category=private, notice_type=private))
        self.store.add_member(private)
        self.store.create_lead(key, private)
        detail = self.client.get('/api/projects/' + key).json()
        self.assertNotIn(private, str(detail))
        for field in ('region', 'industry', 'notice_type', 'category'):
            self.assertEqual(self.client.get('/api/projects', params={field:private}).json()['total'], 0)
        self.assertEqual(self.client.get('/api/leads', params={'owner':private}).json()['total'], 0)

    def test_readonly_search_sees_collector_changes_and_source_alias_invalidation(self):
        key, _ = self.store.upsert_project(dict(title='服务器蓝桥学校挖掘机配件采购公告'))
        reader = WorkbenchStore(self.store.db_path, read_only=True)
        access = SourceAccess()

        def lookup(store, word):
            return [r['id'] for r in store.search(q=word, source_access=access)['items']]

        self.assertEqual(lookup(self.store, '挖掘机'), [key])  # materialize the initial title
        with self.store.connection() as db:
            db.execute("INSERT INTO workbench_sources(id,search_name) VALUES('alias','挖掘机')")
            db.execute("INSERT INTO project_sources VALUES('alias',?)", (key,))
        self.assertEqual(lookup(reader, '挖掘机'), [])
        self.assertEqual(lookup(self.store, '配件'), [key])
        with self.store.connection() as db:
            db.execute("UPDATE workbench_sources SET search_name='配件' WHERE id='alias'")
        self.assertEqual(lookup(reader, '配件'), [])
        self.assertEqual(lookup(self.store, '挖掘机'), [key])
        with self.store.connection() as db:
            db.execute("DELETE FROM project_sources WHERE source_id='alias'")
        self.assertEqual(lookup(reader, '配件'), [key])
        self.assertEqual(lookup(self.store, '挖掘机'), [key])
        self.store.set_detail(key, {'purchaser': '挖掘机'})
        self.assertEqual(lookup(reader, '挖掘机'), [])
        self.store.edit_project(key, {'title': '配件采购项目中标结果公告'})
        self.assertEqual(lookup(reader, '配件'), [])

    def test_cached_admin_data_and_another_users_approval_stay_private(self):
        with TestClient(self.app, base_url='https://testserver') as other:
            password = 'private-integration-test-2026'
            other.post('/api/auth/login', json={'username':'owner', 'password':password}).raise_for_status()
            self.assertIn(self.source['name'], str(other.get('/api/meta?include_sources=true').json()))
            self.assertEqual(other.get('/api/projects/'+self.first).json()['url'], self.source['url']+'first')
            self.assert_private(self.client.get('/api/meta?include_sources=true').json())
            request = self.auth.request_notice_access(self.member,self.first,'设备采购')
            self.auth.review_notice_request(self.admin,request['id'],'approved')
            other.cookies.clear()
            self.auth.create_user('readonly',password,'viewer')
            other.post('/api/auth/login',json={'username':'readonly','password':password}).raise_for_status()
            self.assert_private(other.get('/api/projects/'+self.first).json())
            self.assertEqual(other.get('/api/projects/'+self.first).json()['source_access_status'],'locked')

    def test_one_approval_covers_only_its_notice_for_the_same_session(self):
        request = self.auth.request_notice_access(self.member,self.first,'设备采购')
        self.assertEqual(self.client.get('/api/projects/'+self.first).json()['source_access_status'],'pending')
        self.auth.review_notice_request(self.admin,request['id'],'approved')
        paid = self.client.get('/api/projects/'+self.first).json()
        self.assertEqual(paid['url'], self.source['url']+'first')
        self.assertFalse(paid['source_locked'])
        self.assertIn(self.project_prefix, paid['title'])
        self.assertEqual(paid['purchaser'], self.purchaser)
        self.assertIn(self.agency, paid['content'])
        self.assertEqual(paid['related'][0]['title'], '设备采购公告')
        self.assertNotIn('elsewhere.example.org', str(paid['related']))
        self.assertNotIn('另外一座交易平台', str(paid['related']))
        other = self.client.get('/api/projects/'+self.second).json()
        self.assertTrue(other['source_locked'])
        self.assertNotIn('elsewhere.example.org',str(other))
        items = self.client.get('/api/projects').json()['items']
        self.assertEqual({r['id'] for r in items if 'url' in r}, {self.first})
        filtered = self.client.get('/api/projects',params={'q':'交易平台'}).json()
        self.assertEqual([r['id'] for r in filtered['items']], [self.first])
        filtered = self.client.get('/api/projects',params={'q':self.project_prefix}).json()
        self.assertEqual([r['id'] for r in filtered['items']], [self.first])
        rows = list(csv.reader(io.StringIO(self.client.get('/api/export').text.lstrip('\ufeff'))))
        self.assertEqual(rows[0], ['标题','原始URL','公告发布时间'])
        self.assertEqual([r[1] for r in rows[1:] if r[1]], [paid['url']])
        self.auth.review_notice_request(self.admin,request['id'],'revoked')
        result = self.client.get('/api/projects/'+self.first).json()
        self.assertTrue(result['source_locked'])
        self.assertEqual(result['source_access_status'],'revoked')
        self.assert_private(result)
