import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from unittest.mock import Mock

from apps.workbench.bidmonitor_workbench import priority_audit
from apps.workbench.bidmonitor_workbench.collectors import listing_cache
from apps.workbench.bidmonitor_workbench.collectors.detail import fetch_page_response
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class PriorityCoverageTests(unittest.TestCase):
    def test_validator_only_goes_to_its_previous_final_url(self):
        start = 'https://public.example/list'
        final = 'https://public.example/list.htm'
        moved = Mock(is_redirect=True, headers={'Location': final})
        unchanged = Mock(is_redirect=False, status_code=304, headers={'ETag': '"v1"'})
        session = Mock()
        session.get.side_effect = [nullcontext(moved), nullcontext(unchanged)]
        with patch('apps.workbench.bidmonitor_workbench.collectors.detail.public_url', side_effect=lambda url: url):
            body, url, _ = fetch_page_response(start, session=session, validator_url=final, etag='"v1"')
        self.assertEqual((body, url), (None, final))
        first, second = session.get.call_args_list
        self.assertNotIn('If-None-Match', first.kwargs['headers'])
        self.assertEqual(second.kwargs['headers']['If-None-Match'], '"v1"')

    def test_conditional_first_page_replays_original_body_and_refreshes_daily(self):
        url = 'https://public.example/list.htm'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'state.pages'
            fetch = listing_cache.ListingCache(path).for_listing(url)
            with patch.object(listing_cache, 'fetch_page_response') as network, patch.object(listing_cache.time, 'time') as clock:
                clock.return_value = 100
                network.return_value = ('<html>first</html>', url, {'ETag': '"v1"'})
                self.assertEqual(fetch(url), ('<html>first</html>', url))
                network.return_value = (None, url, {})
                clock.return_value = 200
                self.assertEqual(fetch(url), ('<html>first</html>', url))
                network.assert_called_with(url, validator_url=url, etag='"v1"', modified='')
                self.assertEqual(listing_cache.read_snapshot(path, url), (url, '<html>first</html>', 200))
                network.return_value = ('<html>private</html>', url, {'Cache-Control': 'no-store'})
                clock.return_value = 86500
                fetch(url)
                network.assert_called_with(url)
                self.assertIsNone(listing_cache.read_snapshot(path, url))
            with patch.object(listing_cache, 'fetch_page', return_value=('second', url + '?p=2')) as other:
                fetch(url + '?p=2')
                other.assert_called_once_with(url + '?p=2')

    def test_official_denominator_includes_unrecognized_titles_and_reports_stale_snapshot(self):
        url = 'https://public.example/list.htm'
        rule = dict(items='ul > li', link='a', date='time')
        items = [dict(name='工程', url=url, audit=rule), dict(name='货物', url=url+'?category=2', audit=rule)]
        html = """<ul><li><time>2026-11-16</time><a href="/1">工程总承包澄清、修改公告</a></li>
                  <li><time>2026-11-16</time><a href="/2">官网自定义标题</a></li>
                  <li><time>2026-11-16</time><a href="/3">设备中标公告</a></li></ul>"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / 'config.json'
            config.write_text(json.dumps({'channels': items}))
            store = WorkbenchStore(root / 'bids.db')
            store.upsert_project({'title': '工程总承包澄清、修改公告', 'url': 'http://public.example/1'})
            cache = listing_cache.ListingCache(root / 'state.pages', audit_channels=items)
            with patch.object(listing_cache, 'fetch_page_response', return_value=(html, url, {'Cache-Control':'no-store'})):
                cache.for_listing(url)(url)
            self.assertIsNone(listing_cache.read_snapshot(root / 'state.pages', url))
            self.assertEqual(len(listing_cache.read_official_sample(root / 'state.pages', url)[1]), 3)
            result = priority_audit.audit(root / 'bids.db', root / 'out', config=config, state=root/'state')
            self.assertEqual((result['sample'], result['eligible'], result['confirmed'], result['missing']), (3,2,1,1))
            self.assertEqual(result['issues'][0]['channel'], '货物')
            self.assertTrue((root / 'out' / result['csv']).is_file())
