from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from apps.workbench.bidmonitor_workbench.collectors.generic import parse_listing
from apps.workbench.bidmonitor_workbench.collectors.notice_identity import notice_identity_url
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class NoticeIdentityTests(unittest.TestCase):
    hospital = 'https://www.bjhmoh.cn/index.php?r=archives/information/new&id=30896'
    article = '/jiaoyxx/020002/020002003/20261207/100d6dc9-6c51-4fa0-aab0-65224628ae61.html'

    def test_hospital_timestamp_only_on_the_known_route(self):
        for url in (self.hospital, self.hospital + '&t=1796646181',
                    'https://www.bjhmoh.cn:443/index.php?id=30896&t=1796635275&r=archives%2Finformation%2Fnew'):
            self.assertEqual(notice_identity_url(url), self.hospital)
        for other in (self.hospital.replace('30896', '30897'), self.hospital + '&revision=2&t=1796646181',
                      self.hospital + '&id=30897&t=1796646181', self.hospital + '&t=stamp',
                      self.hospital.replace('/new', '/older') + '&t=1796646181',
                      self.hospital.replace('www.bjhmoh.cn', 'other.example') + '&t=1796646181'):
            self.assertEqual(notice_identity_url(other), other)

    def test_distinct_article_ids_ports_lots_and_hash_routes_stay_distinct(self):
        url = 'https://www.ccgp-xinjiang.gov.cn/site/detail?articleId=one'
        self.assertEqual(notice_identity_url(url.replace('.cn/', '.cn:443/')), url)
        for other in (url.replace('=one', '=two'), url.replace('.cn/', '.cn:8443/'),
                      url.replace('https:', 'http:'), url + '#/detail/1', url + '&lot=2'):
            self.assertEqual(notice_identity_url(other), other)

    def test_anhui_mirror_is_limited_to_identical_public_article_paths(self):
        original = 'https://www.ggzyjt.com' + self.article
        mirror = original.replace('.ggzyjt.', '.ahggzyjt.')
        self.assertEqual(notice_identity_url(mirror), original)
        for other in (mirror + '?lot=2', mirror + '#/detail/1', mirror.replace('jiaoyxx', 'another'),
                      mirror.replace('www.', 'unverified.'), mirror.replace('.com/', '.com:8443/')):
            self.assertEqual(notice_identity_url(other), other)
        municipal = mirror.replace('.html', '_municipal.html')
        self.assertEqual(notice_identity_url(municipal), original.replace('.html', '_municipal.html'))

    def test_listing_returns_real_links_and_preserves_distinct_ids_with_same_title(self):
        first = self.hospital + '&t=1796646181'
        other = first.replace('30896', '30897')
        links = [first, self.hospital + '&t=1796635275', other]
        html = ''.join(f'<li><a href="{u.replace("&", "&amp;")}">北京医院医用快速风干柜采购公告</a>2025-11-25</li>'
                       for u in links)
        rows = list(parse_listing(html, 'https://www.bjhmoh.cn/', {'name':'北京医院', 'province':'北京'}))
        self.assertEqual([r['url'] for r in rows], [first, other])

    def test_concurrent_recrawls_keep_one_real_link_and_count_distinct_sources(self):
        with TemporaryDirectory() as folder:
            store = WorkbenchStore(Path(folder) / 'bids.db')
            with store.connection() as db:
                for source in ('a', 'b'):
                    db.execute('INSERT INTO workbench_sources(id) VALUES (?)', (source,))
                    db.execute("INSERT INTO collection_queue(round_id,source_id,wave,status) VALUES ('r',?,0,'running')", (source,))
            def ingest(pair):
                source, stamp = pair
                row = {'title':'医用快速风干柜采购公告', 'url':self.hospital + '&t=' + stamp}
                return store.upsert_project(row, preserve_source=True, source_id=source, round_id='r')
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(ingest, [('a','1796646180'), ('b','1796646181')]))
            self.assertEqual(len({key for key, _ in results}), 1)
            self.assertEqual(sum(created for _, created in results), 1)
            key = results[0][0]
            with store.connection() as db:
                original = db.execute('SELECT url FROM projects WHERE id=?', (key,)).fetchone()[0]
                self.assertIn(original, [self.hospital + '&t=1796646180', self.hospital + '&t=1796646181'])
                self.assertEqual(hashlib.sha256(original.encode()).hexdigest(), key)
                self.assertEqual(db.execute('SELECT count(*) FROM project_sources').fetchone()[0], 2)
                self.assertEqual(tuple(r[0] for r in db.execute('SELECT stored_count FROM workbench_sources ORDER BY id')), (1,1))
                self.assertEqual(db.execute('SELECT sum(added) FROM collection_queue').fetchone()[0], 1)
            distinct, created = store.upsert_project({'title':'医用快速风干柜采购公告',
                                                      'url':self.hospital.replace('30896','30897')})
            self.assertNotEqual(distinct, key)
            self.assertTrue(created)

    def test_migration_recovers_legacy_aliases_with_different_titles_without_deleting_them(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'bids.db'
            legacy = WorkbenchStore(path)
            records = []
            with legacy.connection() as db:
                db.execute("DELETE FROM schema_migrations WHERE version='project-url-aliases-v1'")
                db.execute('DROP TABLE project_url_aliases')
                for stamp, title in [('1796646180','原始的医疗采购公告'), ('1796646181','采购公告由运营手工更正')]:
                    original = self.hospital + '&t=' + stamp
                    key = hashlib.sha256(original.encode()).hexdigest()
                    db.execute("INSERT INTO projects(id,title,url,created_at,updated_at) VALUES (?,?,?,'2025','2025')",
                               (key,title,original))
                    records.append((key,original))
                db.execute("INSERT INTO leads(id,project_id,created_at,updated_at) VALUES ('prior-lead',?,'2025','2025')",
                           (records[1][0],))
            upgraded = WorkbenchStore(path)
            for url in (self.hospital + '&t=1796646742', self.hospital):
                self.assertEqual(upgraded.upsert_project({'url':url, 'title':'再次更名的医疗采购公告'}), (records[0][0], False))
            with upgraded.connection() as db:
                self.assertEqual([tuple(r) for r in db.execute('SELECT id,url FROM projects ORDER BY rowid')], records)
                self.assertEqual(db.execute("SELECT project_id FROM leads WHERE id='prior-lead'").fetchone()[0], records[1][0])

    def test_recrawl_of_mirror_or_default_port_uses_original_id(self):
        with TemporaryDirectory() as folder:
            store = WorkbenchStore(Path(folder) / 'bids.db')
            original = 'https://www.ahggzyjt.com:443' + self.article
            key, created = store.upsert_project({'url':original, 'title':'安徽公共资源采购公告'})
            self.assertTrue(created)
            updated, created = store.upsert_project({'url':'https://www.ggzyjt.com' + self.article, 'title':'公告修订'})
            self.assertEqual((updated,created), (key,False))
            with store.connection() as db:
                self.assertEqual(db.execute('SELECT url FROM projects WHERE id=?', (key,)).fetchone()[0], original)
