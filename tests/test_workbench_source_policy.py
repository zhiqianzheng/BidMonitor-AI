"""Aggregator removal applies to aliases, discovery and archived search data."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from apps.workbench.bidmonitor_workbench.source_policy import excluded_aggregator_url
from apps.workbench.bidmonitor_workbench.collectors.collection import CollectionService
from apps.workbench.bidmonitor_workbench.collectors.discovery import discover_links
from apps.workbench.bidmonitor_workbench.collectors.registry import normalize_source
from apps.workbench.bidmonitor_workbench.collectors.detail import public_url
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore

class SourcePolicyTests(unittest.TestCase):
    def test_domain_boundaries_and_official_sites(self):
        for url in ['https://wap.qianlima.com/1', 'https://INDUSTRY.QIANLIMA.COM./', 'https://www.bidcenter.com.cn/']:
            self.assertTrue(excluded_aggregator_url(url))
        for url in ['https://qianlima.com.example.org/', 'https://example.org/?q=qianlima.com', 'https://b2b.10086.cn/', 'https://ggzy.gov.cn/']:
            self.assertFalse(excluded_aggregator_url(url))

    def test_import_discovery_and_redirect_guard(self):
        with self.assertRaisesRegex(ValueError, '第三方'):
            normalize_source(dict(name='某市政府采购网',url='https://wap.qianlima.com/'))
        with patch('apps.workbench.bidmonitor_workbench.collectors.detail.socket.getaddrinfo') as dns:
            with self.assertRaisesRegex(ValueError, '第三方'):
                public_url('https://www.qianlima.com/')
            dns.assert_not_called()
        rows = discover_links('<a href="https://wap.qianlima.com/">某市采购网</a><a href="https://example.edu.cn/">某大学采购网</a>', 'https://official.example.org/', {'id':'test'})
        self.assertEqual(len(rows), 1)
        self.assertIn('example.edu.cn', rows[0]['url'])

    def test_archived_records_preserved_but_not_searchable(self):
        with tempfile.TemporaryDirectory() as folder:
            store=WorkbenchStore(Path(folder)/'test.db')
            store.upsert_project(dict(title='官方设备采购公告',url='https://official.example.org/1',source='官方'))
            store.upsert_project(dict(title='聚合设备采购公告',url='https://www.qianlima.com/1',source='某市政府采购网'))
            self.assertEqual(store.search()['total'],1)
            self.assertEqual(store.search(q='聚合')['total'],0)
            self.assertEqual(store.meta()['projects'],1)
            self.assertNotIn('某市政府采购网',store.meta()['sources'])
            with store.connection() as db:
                self.assertEqual(db.execute('SELECT count(*) FROM projects').fetchone()[0],2)

    def test_persisted_and_new_source_aliases_cannot_rejoin(self):
        with tempfile.TemporaryDirectory() as folder:
            store=WorkbenchStore(Path(folder)/'test.db')
            bad=dict(id='alias',name='某市招标网',url='https://wap.qianlima.com/',adapter='generic')
            store.set_setting('custom_sources',[bad])
            collector=CollectionService(store,sources=[])
            self.assertEqual(collector.sources(),[])
            self.assertEqual(collector.add_sources([bad])['added'],0)
