import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.workbench.bidmonitor_workbench.customer_preview import create_preview
from apps.workbench.bidmonitor_workbench.customer_receipts import CustomerAccess
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


ORIGIN = 'https://preview.example'
PREFIX = '/notices'
SOURCE_NAME = '亿川项目咨询集团有限公司'
FIRST_URL = 'https://www.0566yc.com/notices/original-one'
PURCHASER = '百川研究院'
PROJECT_NAME = '星桥一期'
FIRST_TITLE = f'{PURCHASER}{PROJECT_NAME}校园设备采购公告'


class CustomerPreviewHTTPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'bids.db'
        self.access = Path(tmp.name) / 'authorization.db'
        self.store = WorkbenchStore(self.db)
        # Exercise the normal persisted catalog while keeping every test fixture local.
        fixed = patch('apps.workbench.bidmonitor_workbench.customer_catalog.catalogue', return_value=[])
        fixed.start()
        self.addCleanup(fixed.stop)
        source = dict(id='agency', name=SOURCE_NAME, url='https://www.0566yc.com/', province='待核实', adapter='generic')
        with self.store.connection() as db:
            db.execute('INSERT INTO workbench_sources(id) VALUES (?)', (source['id'],))
            self.store.set_setting('custom_sources', [source], db=db)
        self.first, _ = self.store.upsert_project({
            'title': FIRST_TITLE, 'url': FIRST_URL, 'source': SOURCE_NAME, 'content': '内部跟进资料',
            'purchaser': PURCHASER,
        }, source_id='agency')
        self.second, _ = self.store.upsert_project({
            'title': f'{PROJECT_NAME}食堂改建招标公告', 'url': 'https://www.0566yc.com/notices/original-two',
        }, source_id='agency')
        self.private, _ = self.store.upsert_project({'title': '手工录入的客户项目', 'url': 'https://offline.example/private'})
        self.notice = f'{PREFIX}/notice/{self.first}'

    def make_app(self, manual=False):
        return create_preview(self.db, public_origin=ORIGIN, prefix=PREFIX,
                              access_path=self.access if manual else None)

    def client(self, app):
        client = TestClient(app, base_url=ORIGIN, follow_redirects=False)
        self.addCleanup(client.close)
        return client

    def assert_locked_response(self, response):
        self.assertNotIn('location', response.headers)
        for private in (PURCHASER, PROJECT_NAME, SOURCE_NAME, '0566yc.com', 'original-one', '内部跟进资料', '手工录入的客户项目'):
            self.assertNotIn(private, response.text)

    def test_list_is_public_projection_and_workbench_endpoints_are_absent(self):
        client = self.client(self.make_app(manual=True))
        page = client.get(PREFIX + '/')
        self.assertEqual(page.status_code, 200)
        self.assertIn('校园设备采购公告', page.text)
        self.assertIn('安徽省池州市', page.text)
        self.assert_locked_response(page)
        listing = client.get(PREFIX + '/api/notices')
        self.assertEqual(listing.status_code, 200)
        items = listing.json()['items']
        self.assertEqual({item['id'] for item in items}, {self.first, self.second})
        self.assertTrue(all(set(item) == {'id', 'title', 'platform_location'} for item in items))
        self.assert_locked_response(listing)
        for word in (PROJECT_NAME, PURCHASER):
            self.assertEqual(client.get(PREFIX + '/api/notices', params={'q': word}).json(),
                             {'items': [], 'has_more': False})
        self.assertEqual(client.get(f'{PREFIX}/notice/{self.private}').status_code, 404)
        for base in ('', PREFIX):
            for path in ('/api/projects', f'/api/projects/{self.first}', '/api/sources', '/api/sources/details',
                         '/api/meta', '/api/admin/users', '/api/leads', '/api/export', '/openapi.json'):
                with self.subTest(base=base, path=path):
                    self.assertEqual(client.get(base + path).status_code, 404)

    def test_default_preview_has_no_unlock_or_original_routes(self):
        client = self.client(self.make_app())
        self.assertEqual(client.get(PREFIX + '/').status_code, 200)
        self.assertEqual(client.get(self.notice).status_code, 404)
        self.assertEqual(client.post(self.notice + '/request', headers={'Origin': ORIGIN}).status_code, 404)
        original = client.get(self.notice + '/original')
        self.assertEqual(original.status_code, 404)
        self.assert_locked_response(original)
        self.assertFalse(self.access.exists())

    def test_manual_confirmation_unlocks_one_notice_for_the_requesting_browser(self):
        app = self.make_app(manual=True)
        buyer, other = self.client(app), self.client(app)
        detail = buyer.get(self.notice)
        self.assertEqual(detail.status_code, 200)
        self.assertIn(self.notice + '/request', detail.text)
        self.assert_locked_response(detail)
        # A first detail visit establishes a browser identity so concurrent requests
        # from that page keep their grants together. No grant is issued by a visit.
        initial_cookie = buyer.cookies.get('bidmonitor_customer_access')
        self.assertTrue(initial_cookie)
        request_path = self.notice + '/request'
        for headers in ({}, {'Origin': 'https://other.example'}):
            denied = buyer.post(request_path, headers=headers)
            self.assertEqual(denied.status_code, 403)
            self.assert_locked_response(denied)
        self.assertEqual(buyer.cookies.get('bidmonitor_customer_access'), initial_cookie)
        self.assertEqual(buyer.get(self.notice + '/original').status_code, 403)
        self.assertEqual(other.post(request_path, headers={'Origin': 'https://other.example'}).status_code, 403)
        self.assertFalse(other.cookies)

        def request_reference(client):
            result = client.post(request_path, headers={'Origin': ORIGIN})
            self.assertEqual(result.status_code, 200)
            self.assert_locked_response(result)
            match = re.search(r'\bBM-[0-9A-F]{32}\b', result.text)
            self.assertIsNotNone(match)
            return match[0]

        first = request_reference(buyer)
        self.assertEqual(request_reference(buyer), first)
        self.assertNotEqual(request_reference(other), first)
        locked = buyer.get(self.notice + '/original')
        self.assertEqual(locked.status_code, 403)
        self.assert_locked_response(locked)

        # Simulate the operator's independent verification in the isolated receipt database.
        operator = CustomerAccess(self.access)
        operator.confirm(first)
        operator.confirm(first)
        confirmed = buyer.get(self.notice)
        self.assertIn(self.notice + '/original', confirmed.text)
        self.assertIn(FIRST_TITLE, confirmed.text)
        self.assertIn(FIRST_TITLE, buyer.get(PREFIX + '/').text)
        for client, expected in ((buyer, [self.first]), (other, [])):
            matches = client.get(PREFIX + '/api/notices', params={'q': PROJECT_NAME}).json()['items']
            self.assertEqual([item['id'] for item in matches], expected)
        self.assert_locked_response(other.get(self.notice))
        self.assert_locked_response(buyer.get(f'{PREFIX}/notice/{self.second}'))
        original = buyer.get(self.notice + '/original')
        self.assertEqual(original.status_code, 303)
        self.assertEqual(original.headers['location'], FIRST_URL)
        self.assertIn('no-store', original.headers['cache-control'])
        again = buyer.post(request_path, headers={'Origin': ORIGIN})
        self.assertEqual(again.status_code, 303)
        self.assertEqual(again.headers['location'], self.notice)
        for client, url in ((other, self.notice), (buyer, f'{PREFIX}/notice/{self.second}')):
            denied = client.get(url + '/original')
            self.assertEqual(denied.status_code, 403)
            self.assert_locked_response(denied)
        with self.store.connection() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='notice_requests'").fetchone())
