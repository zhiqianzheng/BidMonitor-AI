import os
import json
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.collectors import shared_reader
from apps.workbench.bidmonitor_workbench.security import SecurityStore
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class SharedLibraryTests(unittest.TestCase):
    def test_external_uptime_reads_the_live_collector_through_kernel_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            unit = 'bidmonitor-fixture.service'
            group = 'user.slice/user-1000.slice/user@1000.service/app.slice/' + unit
            members = root / 'cgroup' / group / 'cgroup.procs'
            members.parent.mkdir(parents=True)
            proc = root / 'proc'
            for pid, start in [('123', 10000), ('456', 49900)]:
                directory = proc / pid
                directory.mkdir(parents=True)
                (directory / 'stat').write_text(f'{pid} (test ) collector) S ' + '0 ' * 18 + str(start))
                (directory / 'cgroup').write_text('0::/' + group + '\n')
            (proc / 'uptime').write_text('500.50 1200.00\n')
            with patch.object(shared_reader, '_CGROUP_ROOT', root / 'cgroup'), \
                 patch.object(shared_reader, '_PROC_ROOT', proc), \
                 patch.object(os, 'getuid', return_value=1000, create=True), \
                 patch.object(os, 'sysconf', return_value=100, create=True), \
                 patch.object(subprocess, 'run', side_effect=OSError) as systemctl:
                reader = shared_reader.SharedCollectionReader(None, root / 'health.json', user_unit=unit)
                for pid, expected in [('123', 400), ('456', 1)]:
                    members.write_text(pid)
                    self.assertEqual(reader.uptime_seconds(), expected)
                systemctl.assert_not_called()
                members.write_text('123\n456\n')
                self.assertIsNone(reader.uptime_seconds())
                members.write_text('123')
                (proc / '123' / 'cgroup').write_text('0::/other.service\n')
                self.assertIsNone(reader.uptime_seconds())
                (proc / '123' / 'cgroup').write_text('0::/' + group + '\n')
                # A restart between reading stat and rechecking the group invalidates the sample.
                read_text = Path.read_text
                snapshots = iter(['123', '456'])
                def restart(path):
                    return next(snapshots) if path == members else read_text(path)
                with patch.object(Path, 'read_text', restart):
                    self.assertIsNone(reader.uptime_seconds())

    def test_external_uptime_follows_the_collector_unit_when_it_restarts(self):
        unit = 'bidmonitor-fixture.service'
        reader = 'apps.workbench.bidmonitor_workbench.collectors.shared_reader'
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'BIDMONITOR_COLLECTOR_USER_UNIT':unit}), \
             patch(reader + '.subprocess.run') as systemctl, patch(reader + '.time', wraps=time) as clock:
            path = Path(folder) / 'bids.db'
            WorkbenchStore(path)
            clock.monotonic.return_value = 500
            with TestClient(create_app(path, security=False, external_collector=True)) as client:
                for endpoint, fields, expected in [
                        ('/api/collection/status', 'active\nMainPID=123\nExecMainStartTimestampMonotonic=100000000', 400),
                        ('/api/meta', 'active\nMainPID=456\nExecMainStartTimestampMonotonic=499000000', 1),
                        ('/api/collection/status', 'inactive\nMainPID=0\nExecMainStartTimestampMonotonic=0', None)]:
                    systemctl.return_value.stdout = 'ActiveState=' + fields
                    self.assertEqual(client.get(endpoint).json()['uptime_seconds'], expected)
                    self.assertEqual(systemctl.call_args.args[0][-2:], ['--', unit])
                systemctl.side_effect = subprocess.TimeoutExpired('systemctl', 1)
                self.assertIsNone(client.get('/api/collection/status').json()['uptime_seconds'])

    def test_external_collector_keeps_team_writes_and_admin_auth_without_owning_the_collector(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'bids.db'
            writer = WorkbenchStore(path)
            auth = SecurityStore(root / 'accounts.db')
            password = 'local-test-password'
            auth.create_user('owner', password, 'admin')
            auth.create_user('teammate', password, 'member')
            snapshot = {'running': True, 'count': 12, 'completed': 3}
            heartbeat = json.dumps({'at':time.time(), 'collection':snapshot})
            (root / 'health.json').write_text(heartbeat)
            with patch('apps.workbench.bidmonitor_workbench.api.CollectionService') as collector, \
                 patch.object(WorkbenchStore, 'import_legacy') as import_legacy:
                app = create_app(path, security=auth, external_collector=True)
                with TestClient(app, base_url='https://testserver') as client:
                    def login(username):
                        response = client.post('/api/auth/login', json={'username':username, 'password':password})
                        self.assertEqual(response.status_code, 200)
                        return {'X-CSRF-Token':response.json()['csrf']}

                    self.assertTrue(client.get('/api/health').json()['external_collector'])
                    self.assertEqual(client.post('/api/collect').status_code, 401)
                    member = login('teammate')
                    self.assertEqual(client.post('/api/collect', headers=member).status_code, 403)
                    project = client.post('/api/projects', json={'title':'团队设备采购公告'}, headers=member)
                    self.assertEqual(project.status_code, 201)
                    key = project.json()['project']['id']
                    lead = client.post(f'/api/projects/{key}/lead', json={}, headers=member)
                    self.assertEqual(lead.status_code, 200)
                    self.assertTrue(lead.json()['created'])
                    self.assertIsNotNone(writer.project(key)['lead'])
                    admin = login('owner')
                    self.assertEqual(client.post('/api/collect').status_code, 403)
                    self.assertEqual(client.get('/api/collection/status').json()['collection'], snapshot)
                    for method, route in [('PUT', 'schedule'), ('POST', 'collect'), ('POST', 'collect/provincial'),
                                          ('POST', 'collect/stop'), ('POST', 'sources/import'), ('PATCH', 'sources/site-a'),
                                          ('POST', 'sources/site-a/collect')]:
                        with self.subTest(route=route):
                            response = client.request(method, '/api/' + route, headers=admin)
                            self.assertEqual(response.status_code, 503)
                            self.assertIn('独立进程', response.json()['detail'])
                collector.assert_not_called()
                import_legacy.assert_not_called()
            self.assertEqual((root / 'health.json').read_text(), heartbeat)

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
