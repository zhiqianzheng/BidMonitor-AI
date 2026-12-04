import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from apps.workbench.bidmonitor_workbench.customer_catalog import CustomerCatalog
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class PublicCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'data.sqlite'
        self.store = WorkbenchStore(self.path)
        self.sources = [
            dict(id='agency', name='亿川项目咨询集团有限公司', url='https://www.0566yc.com/', province='全国', adapter='generic'),
            dict(id='other', name='武汉市公共资源交易中心', url='https://secondary.example.org/', province='湖北', adapter='generic'),
            dict(id='exchange', name='全国汇聚池州频道', url='https://www.0566yc.com/', province='安徽', adapter='national'),
        ]
        with self.store.connection() as db:
            db.executemany('INSERT INTO workbench_sources(id) VALUES (?)', [(s['id'],) for s in self.sources])
            self.store.set_setting('custom_sources', self.sources, db=db)
        self.catalog = CustomerCatalog(self.path)

    def put(self, title, url, key='agency', day='2026-12-02'):
        notice = dict(title=title, url=url, region='山东省济南市', source='原始来源名称', published_at=day)
        return self.store.upsert_project(notice, source_id=key)[0]

    def test_search_and_detail_show_public_title_and_platform_location_only(self):
        title = '亿川项目咨询集团有限公司／校园变电设备采购公告 https://secret.example.org/bid'
        key = self.put(title, 'https://www.0566yc.com/notice/1')
        with self.store.connection() as db:
            db.execute('INSERT INTO project_sources VALUES (?,?)', ('other', key))
        public = self.catalog.get_notice(key)
        self.assertEqual(set(public), {'id', 'title', 'platform_location'})
        self.assertEqual(public['platform_location'], '安徽省池州市')
        self.assertIn('变电设备采购公告', public['title'])
        for word in ('原始来源名称', '亿川项目', 'secret.example', 'https://', '济南市'):
            self.assertNotIn(word, json.dumps(public, ensure_ascii=False))
            self.assertEqual(self.catalog.list_notices(word)['items'], [])
        self.assertEqual(self.catalog.list_notices('校园 设备')['items'], [public])
        self.assertEqual(self.catalog.original(key), 'https://www.0566yc.com/notice/1')

    def test_only_collected_visible_public_destinations_are_published(self):
        # Manually entered work and excluded/invalid destinations must stay private.
        private = self.put('设备采购公告', 'https://example.com/private', None)
        hidden = self.put('建设工程中标结果公告', 'https://www.0566yc.com/award')
        illegal = [self.put('设备采购公告', url) for url in (
            'javascript:alert(1)', 'https://127.0.0.1/private', 'http://127.1/',
            'https://www.qianlima.com/notice', 'https://name@www.0566yc.com/notice',
            'https://www.0566yc.com/notice?access_token=private',
        )]
        for key in [private, hidden, *illegal]:
            self.assertIsNone(self.catalog.get_notice(key))
            self.assertIsNone(self.catalog.original(key))
        self.assertEqual(self.catalog.list_notices(), {'items': [], 'has_more': False})

    def test_national_channel_does_not_disclose_a_covered_province(self):
        key = self.put('工程招标公告', 'https://www.0566yc.com/notice/8', 'exchange')
        self.assertEqual(self.catalog.get_notice(key)['platform_location'], '')

    def test_search_matches_the_displayed_title_when_terms_are_joined_or_inferred(self):
        key = self.put('星桥一期阻燃胶带年度补充询比采购（二次）', 'https://www.0566yc.com/notice/2')
        inferred = self.put('星桥一期', 'https://www.0566yc.com/notice/3')
        for notice_id in (key, inferred):
            preview = self.catalog.get_notice(notice_id)
            self.assertNotIn('星桥', preview['title'])
            self.assertEqual(self.catalog.list_notices(preview['title'])['items'], [preview])
        self.assertEqual(self.catalog.list_notices('星桥一期')['items'], [])

    def test_location_uses_original_domain_and_does_not_guess_from_the_notice(self):
        key = self.put('安徽省池州市设备采购公告', 'https://other-domain.example.org/p/74', 'agency')
        self.assertEqual(self.catalog.get_notice(key)['platform_location'], '')

    def test_pagination_skips_hidden_criteria_and_does_not_create_databases(self):
        ids = [self.put('校园变电设备采购公告', f'https://0566yc.com/p/{i}', day=f'2026-12-0{i}') for i in (1, 2, 3)]
        for q in ('', '校园 采购公告'):
            first = self.catalog.list_notices(q=q, limit=2)
            self.assertEqual([row['id'] for row in first['items']], [ids[2], ids[1]])
            self.assertTrue(first['has_more'])
            second = self.catalog.list_notices(q=q, offset=2, limit=2)
            self.assertEqual([row['id'] for row in second['items']], [ids[0]])
            self.assertFalse(second['has_more'])
        absent = self.path.parent / 'absent.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            CustomerCatalog(absent).list_notices()
        self.assertFalse(absent.exists())
