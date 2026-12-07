"""Same-title search pagination and per-notice entitlement boundaries over the real HTTP API."""
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.security import SecurityStore
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class NoticeGroupingTests(unittest.TestCase):
    title = '北岭实业有限公司服务器采购公告'
    password = 'fixture-password-grouping'

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.library = WorkbenchStore(root / 'bids.db')
        self.accounts = SecurityStore(root / 'security.db')
        self.app = create_app(self.library.db_path, security=self.accounts, library_read_only=True)

    def sign_in(self, name, role):
        self.accounts.create_user(name, self.password, role)
        client = TestClient(self.app, base_url='https://testserver')
        self.addCleanup(client.close)
        result = client.post('/api/auth/login', json={'username': name, 'password': self.password})
        result.raise_for_status()
        client.headers['X-CSRF-Token'] = result.json()['csrf']
        return client

    def add(self, slug, **fields):
        return self.library.upsert_project({
            'title': self.title, 'notice_type': '招标公告', 'region': '新疆',
            'source': '第一采购平台', 'purchaser': '北岭实业有限公司',
            'published_at': '2026-12-07T19:52:20+08:00',
            'url': 'https://notices.example.org/' + slug,
        } | fields)[0]

    def grouped(self, client, **filters):
        response = client.get('/api/projects', params={'group_titles': 'true'} | filters)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_continuing_collection_does_not_move_a_group_to_the_next_page(self):
        client = self.sign_in('reader', 'admin')
        self.add('first')
        second = self.add('second', title='第二个设备采购公告', published_at='2026-12-06')
        first_page = self.grouped(client, limit=1)
        self.add('new', title='最新设备采购公告', published_at='2026-12-08')
        self.add('new-member')
        pinned = {'group_snapshot': first_page['group_snapshot']}
        page = self.grouped(client, limit=1, offset=1, **pinned)
        self.assertEqual((page['total'], page['has_more'], page['items'][0]['id']), (2, False, second))
        members = self.grouped(client, group_member_of=first_page['items'][0]['id'], **pinned)
        self.assertEqual(members['total'], 1)
        self.assertEqual(self.grouped(client)['total'], 4)

    def assert_no_group_members(self, client, anchor, **filters):
        response = client.get('/api/projects', params={'group_titles': 'true', 'group_member_of': anchor} | filters)
        if response.status_code == 404:
            return
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['items'], [])
        self.assertEqual(response.json()['total'], 0)

    def test_page_offsets_count_groups_and_group_members_page_over_originals(self):
        admin = self.sign_in('operator', 'admin')
        copies = [self.add(f'copy-{n}', published_at=f'2026-12-07T19:52:{20+n:02}+08:00') for n in range(8)]
        other_day = self.add('old', published_at='2026-12-06')
        other_region = self.add('shanghai', region='上海', published_at='2026-12-07T15:00:00+08:00')
        other_type = self.add('correction', notice_type='变更公告', published_at='2026-12-07T15:01:00+08:00')
        hidden = self.add('excluded', url='https://www.yfbzb.com/notice/excluded')

        # Historical callers that need the individual rows still get all originals.
        ungrouped = admin.get('/api/projects', params={'limit': 30}).json()
        self.assertEqual({p['id'] for p in ungrouped['items']}, {*copies, other_day, other_region, other_type})
        first = self.grouped(admin, limit=2)
        second = self.grouped(admin, offset=2, limit=2)
        self.assertEqual((first['total'], second['total']), (11, 11))
        self.assertTrue(first['has_more'])
        self.assertFalse(second['has_more'])
        cards = first['items'] + second['items']
        self.assertEqual(sorted(p['record_count'] for p in cards), [1, 1, 1, 8])
        self.assertEqual({p['id'] for p in cards if p['record_count'] == 1}, {other_region, other_day, other_type})
        representative = next(p['id'] for p in cards if p['record_count'] == 8)
        pages = [self.grouped(admin, group_member_of=representative, limit=3, offset=n) for n in (0, 3, 6)]
        self.assertEqual([p['total'] for p in pages], [8, 8, 8])
        self.assertEqual([len(p['items']) for p in pages], [3, 3, 2])
        self.assertEqual({item['id'] for p in pages for item in p['items']}, set(copies))
        self.assert_no_group_members(admin, hidden)

    def test_filters_apply_before_grouping_and_to_the_group_anchor(self):
        admin = self.sign_in('operator', 'admin')
        earlier = self.add('early', source='第二采购平台', published_at='2026-12-07T19:51:58+08:00')
        latest = self.add('latest')
        self.add('other-title', title='北岭实业有限公司打印机采购公告', source='第二采购平台')
        filters = {'q': '服务器', 'source': '第二采购平台'}
        matched = self.grouped(admin, **filters)
        self.assertEqual((matched['total'], [p['id'] for p in matched['items']]), (1, [earlier]))
        self.assertEqual(matched['items'][0]['record_count'], 1)
        expanded = self.grouped(admin, group_member_of=earlier, **filters)
        self.assertEqual([p['id'] for p in expanded['items']], [earlier])
        self.assert_no_group_members(admin, latest, **filters)

    def test_local_publication_day_and_missing_metadata(self):
        admin = self.sign_in('operator', 'admin')
        utc = self.add('utc', published_at='2026-12-06T16:15:00Z', region='')
        local = self.add('local', published_at='2026-12-07T00:16:00+08:00', region='')
        distinct_publisher = self.add('other-source', region='', source='另一采购平台')
        undated = {self.add('undated-a', published_at=''), self.add('undated-b', published_at='')}
        paged = self.grouped(admin)
        self.assertEqual(sorted(p['record_count'] for p in paged['items']), [1, 1, 1, 2])
        self.assertEqual({p['id'] for p in paged['items'] if p['record_count'] == 1}, {distinct_publisher, *undated})
        self.assertEqual({p['id'] for p in self.grouped(admin, group_member_of=local)['items']}, {utc, local})

    def test_locked_group_does_not_inherit_a_siblings_unlock_or_merge_distinct_raw_titles(self):
        admin = self.sign_in('operator', 'admin')
        viewer = self.sign_in('viewer', 'viewer')
        originals = {self.add('first'), self.add('second'), self.add('third')}
        unrelated = self.add('other-unit', title='南渚实业有限公司服务器采购公告', purchaser='南渚实业有限公司')
        locked = self.grouped(viewer)
        self.assertEqual(sorted(p['record_count'] for p in locked['items']), [1, 3])
        approved = next(iter(originals))
        receipt = viewer.post('/api/auth/source-requests', json={'project_id': approved})
        receipt.raise_for_status()
        admin.put('/api/admin/source-requests/' + receipt.json()['id'], json={'status': 'approved'}).raise_for_status()

        results = self.grouped(viewer)
        self.assertEqual(results['total'], 4)
        self.assertEqual(sorted(p['record_count'] for p in results['items']), [1, 1, 2])
        unlocked = next(p for p in results['items'] if p['id'] == approved)
        self.assertFalse(unlocked['source_locked'])
        self.assertEqual(unlocked['record_count'], 1)
        siblings = self.grouped(viewer, group_member_of=approved)
        self.assertEqual([p['id'] for p in siblings['items']], [approved])
        remaining = next(p for p in results['items'] if p['record_count'] == 2)
        locked_members = self.grouped(viewer, group_member_of=remaining['id'])
        self.assertEqual({p['id'] for p in locked_members['items']}, originals - {approved})
        unrelated_card = next(p for p in results['items'] if p['id'] == unrelated)
        for item in [remaining, unrelated_card, *locked_members['items']]:
            self.assertTrue(item['source_locked'])
            self.assertFalse(item.get('url'))
            self.assertNotIn('实业有限公司', str(item))
            self.assertNotIn('notices.example.org', str(item))
