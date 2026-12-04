import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.security import SecurityStore
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class SharedLibraryTests(unittest.TestCase):
    def test_live_reader_sees_other_writers_and_does_not_start_or_modify_collection(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '采集 #1.db'
            writer = WorkbenchStore(path)
            old, _ = writer.upsert_project({'title': '历史设备采购公告', 'url': 'https://example.org/before'})
            with writer.connection() as db:
                db.execute('DROP TABLE collection_queue')  # A library from an earlier release.
            auth = SecurityStore(Path(folder) / 'accounts.db')
            password = 'local-test-password'
            auth.create_user('owner', password, 'admin')
            auth.create_user('customer', password, 'viewer')
            with patch('apps.workbench.bidmonitor_workbench.api.CollectionService') as collector:
                app = create_app(path, security=auth, library_read_only=True)
                with TestClient(app, base_url='https://testserver') as client:
                    def login(username):
                        response = client.post('/api/auth/login', json={'username': username, 'password': password})
                        self.assertEqual(response.status_code, 200)
                        return {'X-CSRF-Token': response.json()['csrf']}

                    headers = login('customer')
                    self.assertTrue(client.get('/api/meta').json()['library_read_only'])
                    self.assertEqual(client.get('/api/projects').json()['total'], 1)
                    self.assertTrue(client.get('/api/projects/' + old).json()['source_locked'])
                    created, _ = writer.upsert_project({'title': '新增物资采购公告', 'url': 'https://example.org/after'})
                    results = client.get('/api/projects').json()
                    self.assertEqual({item['id'] for item in results['items']}, {old, created})
                    self.assertEqual(results['total'], 2)
                    request = client.post('/api/auth/source-requests', headers=headers, json={'project_id': old})
                    self.assertEqual(request.status_code, 200)
                    headers = login('owner')
                    self.assertEqual(client.post('/api/collect', headers=headers).status_code, 403)
                    self.assertEqual(client.post('/api/projects', headers=headers, json={'title':'额外采购公告'}).status_code, 403)
                    approval = client.put('/api/admin/source-requests/' + request.json()['id'], headers=headers,
                                          json={'status': 'approved'})
                    self.assertEqual(approval.status_code, 200)
                    login('customer')
                    self.assertEqual(client.get('/api/projects/' + old).json()['url'], 'https://example.org/before')
                    self.assertTrue(client.get('/api/projects/' + created).json()['source_locked'])
                collector.assert_not_called()
            self.assertFalse(path.with_name('health.json').exists())
            with app.state.store.connection() as db:
                self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='collection_queue'").fetchone())
                db.execute('CREATE TEMP TABLE filter_ids(id)')
                with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                    db.execute("INSERT INTO workbench_settings(key,value) VALUES('unexpected','null')")

    def test_missing_library_and_overlapping_account_store_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'missing.db'
            with self.assertRaises(FileNotFoundError):
                create_app(path, library_read_only=True)
            self.assertFalse(path.exists())
            WorkbenchStore(path)
            with patch.dict(os.environ, {'BIDMONITOR_SECURITY_DB': str(path)}):
                with self.assertRaisesRegex(ValueError, '账号库'):
                    create_app(path, library_read_only=True)
