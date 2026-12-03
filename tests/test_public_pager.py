import unittest
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from apps.workbench.bidmonitor_workbench.collectors.public_pager import public_next_page


SALT = 'https://ecp.chinasalt.com.cn/zbcg/001002/moreinfo.html'
PORT = 'https://e.ytport.com:8000/scxj/market_inquiry.html'
ZAOZHUANG = 'http://ggzy.zaozhuang.gov.cn/jyxx/018003/018003002/about_jyxx.html'


def official_html(home, index, total):
    directory = urlsplit(home).path.rsplit('/', 1)[0]
    detail = directory + '/20261203/6e0b53f1-5876-41de-a92b-74c46cc82552.html'
    if home == SALT:
        selector, ceiling, fallback = '$("#pager")', 20, 'verify(data.pageIndex)'
        items = f'<div class="public-list"><a class="public-list-item" href="{detail}">公告</a></div>'
    elif home == PORT:
        selector, ceiling, fallback = '$("#pager")', 6, 'verify(data.pageIndex)'
        items = f'<ul class="info-list"><li><a class="info-item-main" href="{detail}">询价</a></li></ul>'
    else:
        selector, ceiling, fallback = '$pager', 100, 'window.location.replace("/search")'
        items = f'<ul id="infoContent"><li><h2><a href="{detail}">变更</a></h2></li></ul>'
    return f'''{items}<script>
        var pageIndex = {index}; var total = {total}; var options = {{ pageSize: 10, total: total }};
        {selector}.on("pageClicked", function(event, data) {{
          if(data.pageIndex==0){{ window.location.href="{urlsplit(home).path}"; }}
          else if(data.pageIndex<{ceiling}){{ window.location.href="{directory}/"+(data.pageIndex+1)+".html"; }}
          else{{ {fallback}; }}
        }});
        </script>'''


def next_page(html, url):
    return public_next_page(BeautifulSoup(html, 'lxml'), url)


class PublicPagerTests(unittest.TestCase):
    def test_recognizes_first_and_numbered_pages_on_each_site(self):
        for home in (SALT, PORT, ZAOZHUANG):
            directory = home.rsplit('/', 1)[0]
            with self.subTest(home=home):
                self.assertEqual(next_page(official_html(home, 0, 100), home), directory + '/2.html')
                self.assertEqual(next_page(official_html(home, 1, 100), directory + '/2.html'), directory + '/3.html')

    def test_stops_at_site_limit_and_last_row(self):
        for home, last in ((SALT, 20), (PORT, 6), (ZAOZHUANG, 100)):
            with self.subTest(home=home):
                current = home.rsplit('/', 1)[0] + f'/{last}.html'
                self.assertEqual(next_page(official_html(home, last - 1, 5000), current), '')
                self.assertEqual(next_page(official_html(home, 0, 10), home), '')
                self.assertEqual(next_page(official_html(home, 0, 0), home), '')

    def test_requires_the_verified_origin_directory_page_and_control(self):
        html = official_html(PORT, 0, 125)
        for address in (PORT.replace(':8000', ''), PORT.replace('e.ytport', 'elsewhere'),
                        PORT.replace('/scxj', '/another'), PORT.replace('market_inquiry', '2'),
                        PORT + '?pageIndex=2'):
            with self.subTest(address=address):
                self.assertEqual(next_page(html, address), '')
        for before, after in (
                ('"/scxj/"+', '"/other/"+'), ('pageIndex<6', 'pageIndex<60'),
                ('pageClicked', 'jumpClicked'), ('#pager', '#unrelated'), ('window.location.href', 'verify'),
                ('var total = 125;', 'var total = 125; var total = 35;'),
                ('var pageIndex = 0;', ''), ('pageSize: 10', 'pageSize: 50'),
                ('/20261203/', '/other/'), ('verify(data.pageIndex)', 'download(data.pageIndex)')):
            with self.subTest(before=before):
                self.assertEqual(next_page(html.replace(before, after), PORT), '')
        self.assertEqual(next_page(html + html, PORT), '')
