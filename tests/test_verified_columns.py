"""Registered first-party publishers can supply new list entries during a normal pass."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from apps.workbench.bidmonitor_workbench.collectors.collection import CollectionService
from apps.workbench.bidmonitor_workbench.collectors.generic import collect_generic
from apps.workbench.bidmonitor_workbench.collectors.registry import normalize_source
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


ROOT = 'https://hospital.example.org/'
SOURCE = normalize_source(dict(name='市中心医院', url=ROOT, kind='医疗卫生', province='湖南'))
COLUMN = ROOT + 'procurement/list.html'
NAV = '<nav><a href="/procurement/list.html">采购公告</a></nav>'
NOTICES = '''<ul>
  <li><a href="/detail/1">医疗器械采购公告</a><time>2021-04-01</time></li>
  <li><a href="/detail/2">污水处理采购公告</a><time>2021-04-02</time></li>
</ul>'''


def collect(source, fixtures, budget):
    fetch = Mock(side_effect=fixtures.__getitem__)
    stop = Mock()
    stop.is_set.return_value = stop.wait.return_value = False
    result = collect_generic(source, stop, budget, fetch)
    return result, [args.args[0] for args in fetch.call_args_list]


class VerifiedColumnTests(unittest.TestCase):
    def test_reuses_fetched_dated_notices_and_obeys_page_budget(self):
        pages = {ROOT: (NAV + NOTICES, ROOT), COLUMN: (NOTICES, COLUMN)}
        limited, calls = collect(SOURCE, pages, 1)
        self.assertEqual((calls, limited['discovered_sources']), ([ROOT], []))
        result, calls = collect(SOURCE, pages, 2)
        self.assertEqual(calls, [ROOT, COLUMN])
        self.assertEqual(len(result['rows']), 2)
        child, = result['discovered_sources']
        self.assertEqual((child['url'], child['evidence_url'], child['discovered_from']),
                         (COLUMN, ROOT, SOURCE['id']))
        self.assertEqual((child['name'], child['kind'], child['province']), ('市中心医院 · 采购公告', '医疗卫生', '湖南'))

        sub = ROOT + 'tenders/'
        nav = '<a href="/tenders/">招标公告</a>'
        nested, _ = collect(child, {COLUMN: (nav, COLUMN), sub: (NOTICES, sub)}, 2)
        second, = nested['discovered_sources']
        self.assertEqual(second['name'], '市中心医院 · 招标公告')
        self.assertEqual(second['discovered_from'], child['id'])

        intentions_url = ROOT + 'cgyx.htm'
        intentions_nav = '<a href="/cgyx.htm">采购意向</a>'
        result, _ = collect(SOURCE, {ROOT: (intentions_nav, ROOT), intentions_url: (NOTICES, intentions_url)}, 2)
        self.assertEqual([row['url'] for row in result['discovered_sources']], [intentions_url])

    def test_excludes_pagination_detail_secrets_redirects_and_weak_evidence(self):
        for relative, final, page in [
                ('procurement/list.html?page=2', None, NOTICES),
                ('procurement/list_2.html', None, NOTICES),
                ('procurement/detail.html', None, NOTICES),
                ('procurement/list.html', None, '<meta property="og:type" content="article">' + NOTICES),
                ('procurement/list.html', 'https://other.example.org/notices/', NOTICES),
                ('procurement/list.html', ROOT, NOTICES),
                ('procurement/list.html', None, NOTICES.replace('2021-04-01', '')),
                ('procurement/list.html', None, NOTICES.replace('/detail/2', '/detail/1')),
                ('procurement/list.html', ROOT + 'list.html?sid=3249812acd32', NOTICES)]:
            with self.subTest(relative=relative, final=final, page=page):
                link = ROOT + relative
                nav = f'<a href="{link}">采购公告</a>'
                result, _ = collect(SOURCE, {ROOT: (NOTICES + nav, ROOT), link: (page, final or link)}, 2)
                self.assertEqual(result['discovered_sources'], [])
        for relative in ('login?redirect=list', 'list.html?access_token=temporary', 'list.html?WebShieldSession=x'):
            with self.subTest(relative=relative):
                html = f'<a href="{relative}">采购公告</a>' + NOTICES
                result, calls = collect(SOURCE, {ROOT: (html, ROOT)}, 2)
                self.assertEqual((calls, result['discovered_sources']), ([ROOT], []))
        for source in (SOURCE | {'kind': '行业平台'}, SOURCE | {'feed_url': 'https://www.yfbzb.com/'}):
            result, _ = collect(source, {ROOT: (NAV, ROOT), COLUMN: (NOTICES, COLUMN)}, 2)
            self.assertEqual(result['discovered_sources'], [])

    def test_deduplicates_existing_list_alias_and_repeated_candidates(self):
        result, _ = collect(SOURCE, {ROOT: (NAV, ROOT), COLUMN: (NOTICES, COLUMN)}, 2)
        child, = result['discovered_sources']
        alias = 'http://www.hospital.example.org/procurement/list.html/'
        with tempfile.TemporaryDirectory() as folder:
            store = WorkbenchStore(Path(folder) / 'registry.db')
            service = CollectionService(store, sources=[SOURCE | {'list_url': alias}])
            counts = service.add_sources([child])
            self.assertEqual((counts['added'], counts['duplicates']), (0, 1))
            service = CollectionService(store, sources=[SOURCE])
            counts = service.add_sources([child, child])
            self.assertEqual((counts['added'], counts['duplicates']), (1, 1))
            restored = CollectionService(store, sources=[SOURCE])
            row = next(s for s in restored.sources() if s['id'] == child['id'])
            self.assertTrue(row['enabled'])
            self.assertEqual(row['evidence_url'], ROOT)
