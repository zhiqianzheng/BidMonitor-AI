import threading
import unittest
from unittest.mock import patch

from apps.workbench.bidmonitor_workbench.collectors.feeds import FeedUnavailable, collect_source
from apps.workbench.bidmonitor_workbench.collectors.generic import parse_listing


CHANNEL = {'id': 'works', 'name': '采购中心', 'province': '全国', 'adapter': 'generic',
           'url': 'https://procurement.example/engineering/list.html', 'incremental_listing': True}


class ImmediateStop(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


def paged(number):
    return CHANNEL['url'] if number == 1 else CHANNEL['url'] + f'?page={number}'


def listing(keys, following='', navigation=''):
    body = ''.join(f'<li><a href="/article/{key}">工程设备采购项目{key}</a>'
                   f'<time>2025-11-16 10:30</time></li>' for key in keys)
    next_link = f'<a rel="next" href="{following}">下一页</a>' if following else ''
    return f'<ul>{body}</ul>{navigation}{next_link}'


def poll(pages, checkpoint=None, budget=3, stop=None):
    calls = []
    def fetch(url):
        calls.append(url)
        response = pages[url]
        if isinstance(response, Exception):
            raise response
        return response, url
    result = collect_source(CHANNEL | {'checkpoint': checkpoint or {}}, stop or ImmediateStop(),
                            pages=budget, html_fetch=fetch)
    return result, calls


class IncrementalListingTests(unittest.TestCase):
    def test_engineering_clarification_recognized_without_accepting_news_or_award_amendments(self):
        title = '云南师范大学呈贡校区东区足球场卫生间建设-工程总承包澄清、修改公告'
        html = '<ul>' + ''.join(f'<li><a href="/info/1012/{i}.htm">{text}</a> 2026-11-16</li>'
                                 for i, text in enumerate((title, '该工程成交结果澄清、修改公告',
                                                           '学校工作动态：工程项目延期通知', '校园班车路线修改通知'))) + '</ul>'
        base = dict(CHANNEL, incremental_listing=False)
        rows = list(parse_listing(html, CHANNEL['url'], base))
        self.assertEqual([(r['title'], r['notice_type']) for r in rows], [(title, '变更公告')])

    def test_precise_publication_fields_only_and_date_precision_preserved(self):
        html = '''<ul>
            <li><a href="/1">甲项目设备采购公告</a>发布日期：2025-03-05 10:22:43 报名截止：2025-03-07 17:00</li>
            <li><a href="/2">乙项目设备采购公告</a><time datetime="2025-03-05T03:45:00Z">2025-03-05</time></li>
            <li><a href="/3">丙项目设备采购公告</a><time>2025年3月5日</time></li>
            <li><a href="/4">丁项目设备采购公告</a>报名截止：2025-03-05 17:00</li>
            <li><a href="/6">己项目设备采购公告</a><a href="/col">采购公告</a> 发布时间：2025-03-05 10:03:225</li></ul>
            <table><tr><th>公告标题</th><th>开标时间</th></tr><tr>
            <td><a href="/5">戊项目设备采购公告</a></td><td>2025-03-05 18:00</td></tr></table>'''
        rows = list(parse_listing(html, CHANNEL['url'], CHANNEL))
        self.assertEqual([r['published_at'] for r in rows],
                         ['2025-03-05 10:22:43', '2025-03-05 11:45:00', '2025-03-05', '2025-03-05'])

    def test_additional_bulletin_names_require_a_verified_procurement_channel(self):
        titles = ('复旦大学荧光定量PCR仪（第二次）快速交易公告', '山东大学仪器维保参考单一来源公告',
                  '大学实验室设备快速交易公告成交结果')
        html = ''.join(f'<li><a href="/item/{i}">{t}</a><time>2026-03-01</time></li>'
                       for i, t in enumerate(titles))
        found = [(r['title'], r['notice_type']) for r in parse_listing(html, CHANNEL['url'], CHANNEL)]
        self.assertEqual(found, [(titles[0], '交易公告'), (titles[1], '单一来源')])
        self.assertEqual(list(parse_listing(html, CHANNEL['url'], dict(CHANNEL, incremental_listing=False))), [])

    def test_cold_boot_bounded_and_recent_overlap_leaves_room_for_archive(self):
        pages = {paged(i): listing([i], paged(i+1) if i < 8 else '',
                                   '<a href="/other">货物类</a>') for i in range(1, 9)}
        first, calls = poll(pages)
        self.assertEqual(calls, [paged(i) for i in (1, 2, 3)])
        self.assertEqual(first['coverage'], 'backfill')
        second, calls = poll(pages, first['checkpoint'])
        self.assertEqual(calls, [paged(i) for i in (1, 2, 4, 5)])
        self.assertEqual(second['head_urls'], ['https://procurement.example/article/1',
                                              'https://procurement.example/article/2'])
        self.assertEqual(second['first_page_urls'], ['https://procurement.example/article/1'])
        third, calls = poll(pages, second['checkpoint'])
        self.assertEqual(calls, [paged(i) for i in (1, 2, 6, 7)])
        fourth, calls = poll(pages, third['checkpoint'])
        self.assertEqual(calls, [paged(i) for i in (1, 2, 8)])
        self.assertEqual(fourth['coverage'], 'window')

    def test_static_next_labels_and_literal_beijing_navigation(self):
        for control, following in (
                ('<a class="next" href="list2.htm"><span>下一页&gt;&gt;</span></a>', 'list2.htm'),
                ("""<a href="###" onclick="location.href=encodeURI('index_2.html');">下一页</a>""", 'index_2.html')):
            with self.subTest(control=control):
                next_url = 'https://procurement.example/engineering/' + following
                result, calls = poll({paged(1): listing([1], navigation=control), next_url: listing([2])})
                self.assertEqual(calls, [paged(1), next_url])
                self.assertEqual(result['pagination_scope'], 'linked')
                self.assertEqual(result['checkpoint']['listing_v1']['pagination_scope'], 'linked')
                self.assertEqual(len(result['first_page_urls']), 1)

    def test_unfollowable_controls_do_not_change_success_or_imply_full_coverage(self):
        for control, scope in (
                ("""<input title="下一页" id="nextpage" onclick="submitSplitPage('2')">""", 'head_only'),
                ("""<a href="#" onclick="location.href=encodeURI('../other/index_2.html');">下一页</a>""", 'head_only'),
                ("""<a href="#" onclick="location.href=encodeURI('//other.example/index_2.html');">下一页</a>""", 'head_only'),
                ("""<a href="#" onclick="location.href=encodeURI('index_2.html');doMore()">下一页</a>""", 'head_only'),
                ('<a class="next" href="/another/list2.htm">下一页&gt;&gt;</a>', 'head_only'),
                ('<input title="下一页" class="btn-next-disabled">', 'unknown'),
                ('', 'unknown'),
                ('''<span class="p_pages"><span class="p_first_d">首页</span><span class="p_no_d">1</span>
                    <span class="p_next_d">下页</span><span class="p_last_d">尾页</span></span>''', 'single_page')):
            with self.subTest(control=control):
                result, calls = poll({paged(1): listing([1], navigation=control)})
                self.assertEqual(calls, [paged(1)])
                self.assertFalse(result['warnings'])
                self.assertEqual(result['pagination_scope'], scope)
                self.assertEqual(result['checkpoint']['listing_v1']['pagination_scope'], scope)
        result = collect_source(dict(CHANNEL, pagination_hint='head_only'), ImmediateStop(), pages=3,
                                html_fetch=lambda url: (listing([1], navigation='<div id="pager"></div>'), url))
        self.assertEqual(result['pagination_scope'], 'head_only')

    def test_verified_public_next_page_takes_precedence_over_fallback_scope(self):
        def verified(soup, url):
            return paged(2) if url == paged(1) else ''
        pages = {paged(1): listing([1]), paged(2): listing([2])}
        with patch('apps.workbench.bidmonitor_workbench.collectors.incremental.public_next_page', verified):
            result = collect_source(dict(CHANNEL, pagination_hint='head_only'), ImmediateStop(), pages=3,
                                    html_fetch=lambda url: (pages[url], url))
        self.assertEqual(result['pages_read'], 2)
        self.assertEqual(result['checkpoint']['listing_v1']['pagination_scope'], 'linked')

    def test_periodic_deeper_recheck_finds_a_late_insert_after_stable_head(self):
        pages = {paged(i): listing([i], paged(i+1) if i < 3 else '') for i in (1, 2, 3)}
        with patch('apps.workbench.bidmonitor_workbench.collectors.incremental.time.time', return_value=1000):
            first, _ = poll(pages)
        pages[paged(3)] = listing([3, 99])
        with patch('apps.workbench.bidmonitor_workbench.collectors.incremental.time.time', return_value=1000+86400):
            second, calls = poll(pages, first['checkpoint'])
            self.assertEqual(calls, [paged(1), paged(2)])
            self.assertEqual(second['coverage'], 'backfill')
            third, calls = poll(pages, second['checkpoint'])
            self.assertEqual(calls, [paged(1), paged(2), paged(3)])
            self.assertIn('https://procurement.example/article/99', [r['url'] for r in third['rows']])

    def test_burst_scrolls_past_three_pages_and_preserves_tail_past_hard_budget(self):
        original = {paged(i): listing([i], paged(i+1) if i < 3 else '') for i in (1, 2, 3)}
        first, _ = poll(original)
        burst = {paged(i): listing([i+30], paged(i+1) if i < 12 else '') for i in range(1, 13)}
        second, calls = poll(burst, first['checkpoint'])
        self.assertEqual(calls, [paged(i) for i in range(1, 10)])
        self.assertIn(paged(10), second['checkpoint']['listing_v1']['pending'])
        third, calls = poll(burst, second['checkpoint'])
        self.assertEqual(calls, [paged(i) for i in (1, 2, 10, 11)])
        self.assertNotIn('https://procurement.example/article/40', third['head_urls'])

    def test_duplicate_pinned_rows_and_out_of_order_pages_do_not_end_scan(self):
        original = {paged(i): listing([i], paged(i+1) if i < 3 else '') for i in (1, 2, 3)}
        prior, _ = poll(original)
        pages = {paged(1): listing([1], paged(2)), paged(2): listing([1], paged(3)),
                 paged(3): listing([8], paged(4)), paged(4): listing([9])}
        self.assertEqual(len(poll(pages, prior['checkpoint'])[1]), 4)
        pages[paged(1)] = listing([1], paged(2)).replace('2025-11-16', '2025-11-14')
        pages[paged(2)] = listing([2], paged(3))
        self.assertEqual(len(poll(pages, prior['checkpoint'])[1]), 4)

    def test_limits_partial_failure_retry_and_channel_boundaries(self):
        first, _ = poll({paged(1): listing([1], paged(2)), paged(2): FeedUnavailable('HTTP 429', 'blocked', 7200)})
        self.assertTrue(first['blocked'])
        self.assertEqual(first['retry_after'], 7200)
        self.assertIn(paged(2), first['checkpoint']['listing_v1']['pending'])
        page = listing([1], 'https://external.example/list2',
                       '<a href="/misc">采购公告</a><a href="/other">下一栏目</a>')
        self.assertEqual(poll({paged(1): page})[1], [paged(1)])
        stop = ImmediateStop()
        stop.set()
        result, calls = poll({}, stop=stop)
        self.assertEqual(calls, [])
        self.assertNotIn('checkpoint', result)
