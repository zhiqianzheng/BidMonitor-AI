import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from apps.workbench.bidmonitor_workbench.collectors.feeds import FeedUnavailable
from apps.workbench.bidmonitor_workbench.priority_collector import (PriorityCollector, configure_channels, iso,
                                                                   publication_clock, report)
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class OfflineCache:
    def for_listing(self, url):
        return lambda address: ('official page', address)


class PriorityCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / 'bids.db'
        self.state = Path(self.temp.name) / 'pilot.db'
        self.store = WorkbenchStore(self.database)
        self.sites = {
            'college': dict(id='college', name='采购中心', adapter='generic',url='https://school.example.cn/',province='云南'),
            'sibling': dict(id='sibling', name='其他栏目', adapter='generic',url='https://school.example.cn/news/',province='云南'),
        }
        with self.store.connection() as db:
            db.executemany('INSERT INTO workbench_sources(id) VALUES(?)', [(k,) for k in self.sites])
        self.store.set_setting('collection_schedule', {'enabled':True, 'continuous':True})
        self.url = 'https://school.example.cn/purchase/'
        self.config = dict(channels=[dict(source_id='college', name='采购', url=self.url)])
        self.now = int(time.time()//60)*60
        self.stop = threading.Event()
        self.results = []
        self.requests = []
        clock_patch = patch('apps.workbench.bidmonitor_workbench.storage.workbench.now',
                            side_effect=lambda:iso(self.now))
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.worker = self.start_worker()

    def start_worker(self):
        def run(source, stop, pages, html_fetch):
            self.requests.append((source['id'],source['list_url'],source['checkpoint']))
            html_fetch(source['list_url'])
            value = self.results.pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        w = PriorityCollector(self.database,self.state,self.config,sources=self.sites,runner=run,
                              clock=lambda:self.now,cache=OfflineCache())
        self.addCleanup(w.db.close)
        return w

    def row(self, suffix, minutes=0, date_only=False):
        stamp=datetime.fromtimestamp(self.now-minutes*60,timezone(timedelta(hours=8)))
        return dict(url='https://school.example.cn/notices/'+suffix,source='采购中心',region='云南省',
                    published_at=stamp.strftime('%Y-%m-%d' if date_only else '%Y-%m-%d %H:%M'),
                    title=f'设备供应项目采购公告 {suffix}',notice_type='招标公告')

    def payload(self, rows, heads=None, cursor=None):
        return dict(rows=rows, head_urls=[r['url'] for r in (rows if heads is None else heads)],
                    checkpoint={'last':cursor}, warnings=[])

    def channel(self):
        return self.worker.db.execute('SELECT * FROM channels WHERE url=?',(self.url,)).fetchone()

    def due(self):
        self.now = int(self.channel()['due'])+1

    def test_independent_cadence_and_real_delay_only(self):
        first = self.row('baseline',3*1440)
        self.results.append(self.payload([first],cursor='one'))
        self.assertTrue(self.worker.step(self.stop))
        self.assertFalse(self.worker.step(self.stop))
        self.assertEqual(report(self.state)['delay_samples'],0)
        self.due()
        live = self.row('new',2)
        coarse = self.row('date',date_only=True)
        archive = self.row('archive',3*1440)
        self.results.append(self.payload([live,coarse,archive],[live,coarse],cursor='two'))
        self.worker.step(self.stop)
        self.assertEqual(self.requests[-1][2], {'last':'one'})
        snap=report(self.state)
        self.assertEqual(snap['new_announcements'],4)
        self.assertEqual(snap['observation_kinds'],dict(baseline=1,live=1,backfill=1,date_only=1))
        self.assertEqual(snap['delay_samples'],1)
        self.assertAlmostEqual(snap['p50_delay_minutes'],2,delta=.1)
        recent = snap['items'][0]['last_check_metrics']
        self.assertEqual((recent['rows_seen'],recent['observed_channel_projects'],recent['delay_samples']),(3,3,1))
        self.assertEqual(snap['items'][0]['interval_minutes'],5)
        for _ in range(4):
            self.due()
            self.results.append(self.payload([live,coarse],cursor='two'))
            self.worker.step(self.stop)
        self.assertEqual(self.channel()['interval'],15)
        self.assertEqual(report(self.state)['new_announcements'],4)
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM project_sources WHERE source_id='college'").fetchone()[0],4)
            self.assertEqual(db.execute("SELECT status,last_attempt FROM workbench_sources WHERE id='college'").fetchone()[:],('pending',None))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM collection_runs").fetchone()[0],0)

    def test_interrupted_batch_replays_without_new_http_or_duplicate_records(self):
        rows=[self.row('one'),self.row('two')]
        self.results.append(self.payload(rows,cursor='committed'))
        write=self.worker.store.upsert_project
        def fail_second(row, **kwargs):
            if row['url'].endswith('two'):
                raise sqlite3.OperationalError('database is locked')
            return write(row,**kwargs)
        with patch.object(self.worker.store, 'upsert_project', side_effect=fail_second):
            self.worker.step(self.stop)
        self.assertIsNotNone(self.channel()['pending'])
        self.assertEqual(self.channel()['checkpoint'],'{}')
        self.assertEqual(self.channel()['status'],'write_retry')
        self.due()
        self.worker.db.close()
        self.worker=self.start_worker()
        self.worker.step(self.stop)
        self.assertEqual(len(self.requests),1)
        self.assertIsNone(self.channel()['pending'])
        self.assertEqual(report(self.state)['new_announcements'],2)
        with self.store.connection() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM project_sources').fetchone()[0],2)
            self.assertEqual(db.execute('SELECT count(*) FROM projects').fetchone()[0],2)

    def test_pause_running_sibling_retry_and_disabled_prevent_network(self):
        self.store.set_setting('collection_schedule',{'enabled':False,'continuous':True})
        self.worker.step(self.stop)
        self.assertEqual(self.requests,[])
        self.store.set_setting('collection_schedule',{'enabled':True,'continuous':True})
        self.due()
        with self.store.connection() as db:
            db.execute("UPDATE workbench_sources SET status='running' WHERE id='sibling'")
        self.worker.step(self.stop)
        self.assertEqual(self.requests,[])
        with self.store.connection() as db:
            db.execute("UPDATE workbench_sources SET status='error',last_error='HTTP 429',retry_at=? WHERE id='sibling'",
                       (iso(self.now+4500),))
        self.due()
        self.worker.step(self.stop)
        self.assertEqual(self.requests,[])
        self.assertGreater(self.channel()['due']-self.now,4000)
        self.due()
        with self.store.connection() as db:
            db.execute("UPDATE workbench_sources SET enabled=0 WHERE id='college'")
        self.worker.step(self.stop)
        self.assertEqual(self.requests,[])

    def test_site_retry_after_survives_restart_and_defers_other_columns(self):
        self.config['channels'].append(dict(source_id='sibling', name='另一栏目', url='https://school.example.cn/extra/'))
        self.worker.db.close()
        self.worker=self.start_worker()
        self.results.append(FeedUnavailable('HTTP 429','blocked',8700))
        self.worker.step(self.stop)
        self.now+=180
        self.worker.db.close()
        self.worker=self.start_worker()
        self.worker.step(self.stop)
        snap=report(self.state)
        self.assertEqual(snap['checks'],1)
        self.assertEqual(len(self.requests),1)
        self.assertTrue(all(r['next_due']>=iso(self.now+8500) for r in snap['items']))

    def test_reject_duplicate_columns_and_foreign_hosts(self):
        base=self.config['channels'][0]
        for url in (self.url,'https://other.example.cn/ch/','https://www.qianlima.com/'):
            with self.assertRaises(ValueError):
                configure_channels({'channels':[base,base|{'url':url}]},self.sites)

    def test_state_cannot_be_reused_with_other_business_data(self):
        unrelated = Path(self.temp.name) / 'unrelated.db'
        WorkbenchStore(unrelated)
        with self.assertRaisesRegex(ValueError, '身份不符'):
            PriorityCollector(unrelated,self.state,self.config,sources=self.sites,cache=OfflineCache())
        self.assertEqual(self.channel()['status'], 'pending')

    def enable_detail_clocks(self):
        self.now = int(datetime(2026,12,3,6,tzinfo=timezone.utc).timestamp())
        self.worker.db.execute('UPDATE channels SET due=?', (self.now,))
        self.worker.db.commit()
        self.config['channels'][0].update(detail_publication_clock=True,detail_publication_selector='.meta .entry')
        self.worker.db.close()
        self.worker = self.start_worker()

    @patch('apps.workbench.bidmonitor_workbench.priority_collector.fetch_page_response')
    def test_one_new_first_page_clock_leaves_business_record_and_archive_untouched(self, detail):
        self.enable_detail_clocks()
        baseline = self.row('baseline', date_only=True)
        self.results.append(self.payload([baseline]) | {'first_page_urls':[baseline['url']]})
        self.worker.step(self.stop)
        detail.assert_not_called()
        self.due()
        archive = self.row('page2',date_only=True)
        previous = self.row('yesterday',1440,date_only=True)
        live = self.row('today',date_only=True)
        other = self.row('additional',date_only=True)
        precise = self.row('today',2)['published_at']
        other_host = self.row('another-host',date_only=True) | {'url':'https://other.example.cn/123.html'}
        rows = [archive,baseline,previous,other_host,live,other]
        result = self.payload(rows) | {'first_page_urls':[r['url'] for r in rows[1:]]}
        detail.return_value = (f'<div class="meta"><div class="entry"><span>发布时间：</span>'
                               f'<span>{precise}</span></div></div>unpersisted body',live['url'],{})
        self.results.append(result)
        self.worker.step(self.stop)
        detail.assert_called_once_with(live['url'], reject_redirect=True)
        snap = report(self.state)
        self.assertEqual(snap['delay_samples'],1)
        self.assertAlmostEqual(snap['p50_delay_minutes'],2,delta=.1)
        with self.store.connection() as db:
            p = db.execute('SELECT * FROM projects WHERE url=?', (live['url'],)).fetchone()
            self.assertEqual(p['published_at'],live['published_at'])
            self.assertNotIn('unpersisted body',str(dict(p)))
        self.due()
        self.results.append(result)
        self.worker.step(self.stop)
        self.assertEqual(detail.call_count,1)

    @patch('apps.workbench.bidmonitor_workbench.priority_collector.fetch_page_response')
    def test_detail_rate_limit_keeps_checkpoint_and_list_rows_with_persistent_cooldown(self, detail):
        self.enable_detail_clocks()
        self.results.append(self.payload([self.row('baseline')]))
        self.worker.step(self.stop)
        self.due()
        row = self.row('new',date_only=True)
        self.results.append(self.payload([row],cursor='valid') | {'first_page_urls':[row['url']]})
        detail.side_effect = FeedUnavailable('HTTP 429','blocked',7000)
        self.worker.step(self.stop)
        detail.assert_called_once()
        self.assertIn('valid',self.channel()['checkpoint'])
        self.assertEqual(self.channel()['status'],'success')
        self.assertIn('429',self.channel()['message'])
        self.worker.db.close()
        self.worker = self.start_worker()
        self.assertGreaterEqual(self.channel()['due'],self.now+7000)
        self.assertGreaterEqual(self.worker._host_wait(self.channel()['host']),7000)
        snap = report(self.state)
        self.assertEqual(snap['new_announcements'],2)
        self.assertEqual(snap['observation_kinds']['date_only'],1)

    def test_strict_publication_label_date_and_clock_in_publisher_metadata(self):
        day = '2026-12-03'
        def parse(text):
            return publication_clock(f'<p class="meta">{text}</p>', '.meta', day)
        self.assertEqual(parse('发布日期：2026-12-03 10:59:37'),day+' 10:59:37')
        self.assertEqual(parse('<span>发布时间：</span><span>2026-12-03 09:00</span>'),day+' 09:00')
        for text in ('开标时间：2026-12-03 21:00','发布时间：2026-12-03','发布时间：2026-12-02 12:00',
                     '发布日期：2026-12-03 25:00','发布时间：2026-12-03 12:30Z',
                     '发布时间：2026-12-03 09:00</p><p class="meta">发布日期：2026-12-03 10:00'):
            with self.subTest(text=text):
                self.assertEqual(parse(text),'')
