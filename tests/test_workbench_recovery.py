"""Crash the collector in a temporary workspace and restart its normal scheduler."""
import json
import multiprocessing
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from apps.workbench.bidmonitor_workbench.collectors.collection import CollectionService
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


def sources():
    return [dict(id=str(i), name=f'测试来源{i}', url=f'https://s{i}.invalid/list',
                 adapter='crcc', province='全国', channel='企业直采') for i in range(8)]


def notice(key):
    return dict(title=f'实验设备公开采购项目{key}招标公告', url=f'https://notices.invalid/{key}')


def result(key, revision=1):
    return dict(rows=[notice(key)], warnings=[], message='完成', checkpoint={'revision': revision})


def run_until_killed(db_path, ready):
    partial_saved = threading.Event()

    def runner(source, stop, pages):
        key = source['id']
        if key == '0':
            return result(key)
        if key == '1':
            def rows():
                yield notice(key)
                partial_saved.set()
                stop.wait()
            return dict(result(key), rows=rows())
        stop.wait()
        return result(key)

    service = CollectionService(WorkbenchStore(db_path), runner=runner, sources=sources())
    service.configure(True, 60, 3, continuous=True)
    service.open()
    while True:
        job = service.snapshot()
        if job['completed'] == 1 and partial_saved.is_set():
            ready.send(job)
            ready.close()
            service.stop.wait()
            return
        time.sleep(0.01)


class CollectorRecoveryTests(unittest.TestCase):
    def test_failed_queue_creation_can_be_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            store = WorkbenchStore(Path(folder) / 'bids.db')
            service = CollectionService(store, runner=lambda source, stop, pages: result(source['id']),
                                        sources=sources()[:1])
            service.configure(True, 60, 3, continuous=True)
            with store.connection() as db:
                db.execute("""CREATE TRIGGER fail_queue BEFORE INSERT ON collection_queue
                              BEGIN SELECT RAISE(ABORT, 'test write failure'); END""")
            with self.assertRaises(sqlite3.Error):
                service.start(automatic=True)
            self.assertFalse(service.snapshot()['running'])
            self.assertIsNone(service.worker)
            self.assertIsNone(store.setting('collection_active_round'))
            with store.connection() as db:
                db.execute('DROP TRIGGER fail_queue')
            service.tick()
            service.worker.join(15)
            self.assertFalse(service.worker.is_alive())
            self.assertEqual(service.snapshot()['completed'], 1)

    def test_user_stop_in_timed_mode_waits_for_next_due_time(self):
        from fastapi.testclient import TestClient
        from apps.workbench.bidmonitor_workbench.api import create_app

        with tempfile.TemporaryDirectory() as folder:
            with patch('apps.workbench.bidmonitor_workbench.collectors.collection.catalogue', return_value=sources()[:1]):
                app = create_app(Path(folder) / 'bids.db', security=False)
            service = app.state.collector
            calls = []
            started = threading.Event()

            def runner(source, stop, pages):
                calls.append(source['id'])
                if len(calls) == 1:
                    started.set()
                    stop.wait(15)
                return result(source['id'])

            service.runner = runner
            service.configure(True, 60, 3, continuous=False)
            clock = 'apps.workbench.bidmonitor_workbench.collectors.collection.now'
            # Drive the normal scheduler tick at the due time without advancing the machine clock.
            with patch(clock, return_value=service.schedule_snapshot()['next_run']):
                service.tick()
            first_worker = service.worker
            client = TestClient(app)
            try:
                self.assertTrue(started.wait(15))
                self.assertEqual(client.post('/api/collect/stop').status_code, 200)
                first_worker.join(15)
                self.assertFalse(first_worker.is_alive())
                service.tick()
                self.assertIs(service.worker, first_worker)
                with patch(clock, return_value=service.schedule_snapshot()['next_run']):
                    service.tick()
                service.worker.join(15)
                self.assertFalse(service.worker.is_alive())
                self.assertEqual(calls, ['0', '0'])
                self.assertEqual(service.snapshot()['completed'], 1)
            finally:
                service.close()
                if service.worker:
                    service.worker.join(15)
                client.close()

    def test_upgrade_from_legacy_health_only_skips_provably_finished_sources(self):
        started = '2025-12-31T23:59:59+00:00'
        scheduled = '2026-01-01T00:00:00+00:00'
        later = '2026-01-01T00:00:01+00:00'
        # The old service timestamped job start and schedule.last_run separately.
        # An attempt in the boundary second can belong to the preceding round.
        health = [
            ('0', 'success', later, 1),
            ('1', 'success', scheduled, 1),
            ('2', 'interrupted', later, 1),
            ('3', 'success', started, 1),
            ('4', 'pending', None, 1),
            ('5', 'pending', None, 0),
        ]
        catalogue = sources()[:len(health)]
        cases = [
            ('自动更新', True, ['1', '2', '3', '4']),
            ('手动采集', True, ['0', '1', '2', '3', '4']),
            ('自动更新', False, ['0', '1', '2', '3', '4']),
        ]
        for trigger, enabled, expected in cases:
            with self.subTest(trigger=trigger, enabled=enabled), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'bids.db'
                store = WorkbenchStore(path)
                with store.connection() as db:
                    db.executemany('INSERT INTO workbench_sources(id,status,last_attempt,enabled) VALUES (?,?,?,?)',
                                   health)
                store.set_setting('collection_schedule', {'enabled': enabled, 'continuous': True,
                                                          'last_run': scheduled})
                Path(folder, 'health.json').write_text(json.dumps({'collection': {
                    'running': True, 'started_at': started, 'trigger': trigger, 'total': 5, 'completed': 1,
                }}), encoding='utf-8')
                calls = []

                def runner(source, stop, pages):
                    calls.append(source['id'])
                    return result(source['id'])

                service = CollectionService(store, runner=runner, sources=catalogue)
                if not enabled:
                    service.tick()
                    self.assertIsNone(service.worker)
                    service.configure(True, 60, 3, continuous=True)
                service.tick()
                service.worker.join(15)
                self.assertFalse(service.worker.is_alive())
                self.assertCountEqual(calls, expected)
                self.assertEqual(service.snapshot()['completed'], 5)

    def test_normal_shutdown_preserves_queue_and_respects_paused_schedule(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'bids.db'
            catalogue = sources()[:2]
            in_progress = threading.Event()

            def before_shutdown(source, stop, pages):
                if source['id'] == '1':
                    in_progress.set()
                    stop.wait()
                return result(source['id'])

            service = CollectionService(WorkbenchStore(path), runner=before_shutdown, sources=catalogue)
            service.configure(True, 60, 3, continuous=True)
            service.open()
            try:
                self.assertTrue(in_progress.wait(15))
                deadline = time.monotonic() + 15
                while service.snapshot()['completed'] == 0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(service.snapshot()['completed'], 1)
                service.configure(False, 60, 3, continuous=True)
            finally:
                service.close()
                if service.worker:
                    service.worker.join(15)
            self.assertFalse(service.worker.is_alive())

            calls = []

            def after_startup(source, stop, pages):
                calls.append(source['id'])
                return result(source['id'])

            restored = CollectionService(WorkbenchStore(path), runner=after_startup, sources=catalogue)
            restored.tick()
            self.assertIsNone(restored.worker)
            restored.configure(True, 60, 3, continuous=True)
            restored.tick()
            restored.worker.join(15)
            self.assertFalse(restored.worker.is_alive())
            self.assertEqual(calls, ['1'])
            self.assertEqual(restored.snapshot()['completed'], len(catalogue))

    def test_killed_process_resumes_only_unfinished_sources_then_continues(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / 'bids.db'
            old_store = WorkbenchStore(db_path)
            old_project, _ = old_store.upsert_project(notice('historical'))
            lead_id, _ = old_store.create_lead(old_project)
            old_store.add_note(lead_id, '已联系采购人')

            context = multiprocessing.get_context('spawn')
            reader, writer = context.Pipe(duplex=False)
            child = context.Process(target=run_until_killed, args=(db_path, writer))
            child.start()
            writer.close()
            try:
                self.assertTrue(reader.poll(15), 'Collector did not reach its interruption point')
                interrupted = reader.recv()
            finally:
                child.kill()
                child.join(10)
                reader.close()
            self.assertFalse(child.is_alive())
            self.assertNotEqual(child.exitcode, 0)

            store = WorkbenchStore(db_path)
            with store.connection() as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            old = store.project(old_project)
            self.assertEqual(old['lead']['id'], lead_id)
            self.assertIn('已联系采购人', [note['body'] for note in old['notes']])
            self.assertCountEqual([p['url'] for p in store.search()['items']],
                                  [notice(key)['url'] for key in ('historical', '0', '1')])

            # A cursor is written only once a source finishes. On the next full
            # round every source has one, so separate barriers expose both rounds.
            resumed, next_round = [], []
            resuming, continuing = threading.Event(), threading.Event()
            finish_resumed, finish_next = threading.Event(), threading.Event()

            def runner(source, stop, pages):
                key = source['id']
                revision = source['checkpoint'].get('revision', 0)
                if revision:
                    next_round.append((key, revision))
                    continuing.set()
                    finish_next.wait(15)
                else:
                    resumed.append(key)
                    resuming.set()
                    finish_resumed.wait(15)
                return result(key, revision + 1)

            service = CollectionService(store, runner=runner, sources=sources())
            service.open()
            try:
                self.assertTrue(resuming.wait(15), 'Persisted schedule did not resume')
                job = service.snapshot()
                for field in ('started_at', 'total', 'completed', 'count', 'failures'):
                    self.assertEqual(job[field], interrupted[field], field)
                finish_resumed.set()
                self.assertTrue(continuing.wait(15), 'Next continuous round did not start')
                self.assertCountEqual(resumed, [s['id'] for s in sources() if s['id'] != '0'])
                self.assertEqual(service.snapshot()['completed'], 0)
                self.assertCountEqual([(run['source'], run['count']) for run in store.meta()['runs']],
                                      [(s['name'], 1) for s in sources()])
                # Pause future rounds so the current full round can finish and be inspected.
                service.configure(False, 60, 3, continuous=True)
                finish_next.set()
                service.worker.join(15)
                self.assertFalse(service.worker.is_alive())
                self.assertCountEqual(next_round, [(s['id'], 1) for s in sources()])
                self.assertEqual(service.snapshot()['completed'], len(sources()))
                self.assertEqual(service.snapshot()['count'], 0)
                self.assertEqual(service.snapshot()['failures'], 0)
                self.assertEqual(store.search()['total'], len(sources()) + 1)
            finally:
                service.close()
                finish_resumed.set()
                finish_next.set()
                if service.worker:
                    service.worker.join(15)
