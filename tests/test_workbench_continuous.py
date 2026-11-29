"""Continuous collection resumes after completion and survives service recreation."""
import tempfile
import unittest
from pathlib import Path

from apps.workbench.bidmonitor_workbench.collectors.collection import CollectionService
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore

SOURCE = dict(id='test', name='测试来源', adapter='crcc', province='全国', channel='企业直采', url='https://example.com')

class ContinuousTests(unittest.TestCase):
    def test_repeats_without_interval_and_persists(self):
        with tempfile.TemporaryDirectory() as folder:
            store = WorkbenchStore(Path(folder) / 'test.db')
            calls = []
            def runner(*args):
                calls.append(1)
                return dict(rows=[], empty_ok=True, warnings=[], message='没有新公告')
            service = CollectionService(store, runner=runner, sources=[SOURCE])
            service.configure(True, 60, 3, continuous=True)
            for _ in range(2):
                service.tick()
                service.worker.join(timeout=5)
                self.assertFalse(service.worker.is_alive())
            self.assertEqual(len(calls), 2)
            restored = CollectionService(store, runner=runner, sources=[SOURCE])
            self.assertTrue(restored.schedule_snapshot()['continuous'])
            restored.configure(False, 60, 3, continuous=True)
            restored.tick()
            self.assertEqual(len(calls), 2)

    def test_timed_mode_still_waits(self):
        with tempfile.TemporaryDirectory() as folder:
            service = CollectionService(WorkbenchStore(Path(folder) / 'test.db'), sources=[SOURCE])
            service.configure(True, 60, 3)
            service.tick()
            self.assertIsNone(service.worker)

    def test_continuous_honors_retry_cooldown(self):
        with tempfile.TemporaryDirectory() as folder:
            store = WorkbenchStore(Path(folder) / 'test.db')
            service = CollectionService(store, sources=[SOURCE])
            with store.connection() as db:
                db.execute("UPDATE workbench_sources SET retry_at='2099-01-01T00:00:00+00:00'")
            service.configure(True, 60, 3, continuous=True)
            service.tick()
            self.assertIsNone(service.worker)

    def test_unsupported_sources_require_explicit_manual_retry(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as folder:
            store=WorkbenchStore(Path(folder)/'test.db')
            runner=Mock(return_value=dict(rows=[],empty_ok=True,warnings=[],message='窗口内无公告'))
            service=CollectionService(store,runner=runner,sources=[SOURCE])
            with store.connection() as db:
                db.execute("UPDATE workbench_sources SET status='needs_adapter'")
            service.configure(True,60,3,continuous=True)
            service.tick()
            self.assertIsNone(service.worker)
            service.start('test');service.worker.join(timeout=5)
            runner.assert_called_once()

    def test_disk_pressure_blocks_new_round(self):
        from unittest.mock import Mock,patch
        from apps.workbench.bidmonitor_workbench.storage.workbench import ConflictError
        with tempfile.TemporaryDirectory() as folder:
            service=CollectionService(WorkbenchStore(Path(folder)/'test.db'),sources=[SOURCE])
            with patch('apps.workbench.bidmonitor_workbench.collectors.collection.shutil.disk_usage',return_value=Mock(free=0)):
                with self.assertRaises(ConflictError):service.start()
