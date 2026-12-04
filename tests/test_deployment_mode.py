import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.version import VERSION


class DeploymentModeTests(unittest.TestCase):
    def test_service_uptime_advances_through_cached_metadata_and_resets_for_new_instance(self):
        with tempfile.TemporaryDirectory() as folder, patch(
                'apps.workbench.bidmonitor_workbench.collectors.collection.catalogue', return_value=[]), patch(
                'apps.workbench.bidmonitor_workbench.api.time', wraps=time) as clock:
            db = Path(folder) / 'bids.db'
            clock.monotonic.return_value = 1000
            app = create_app(db, security=False)
            with TestClient(app) as client:
                clock.monotonic.return_value = 1026.7
                self.assertEqual(client.get('/api/meta').json()['uptime_seconds'], 26)
                clock.monotonic.return_value = 1029
                self.assertEqual(client.get('/api/meta').json()['uptime_seconds'], 29)
                self.assertEqual(client.get('/api/collection/status').json()['uptime_seconds'], 29)
            with TestClient(create_app(db, security=False)) as restarted:
                self.assertEqual(restarted.get('/api/collection/status').json()['uptime_seconds'], 0)

    def test_pages_and_health_identify_only_configured_demo(self):
        with tempfile.TemporaryDirectory() as folder, patch(
                'apps.workbench.bidmonitor_workbench.collectors.collection.catalogue', return_value=[]):
            for mode in ('standard', 'demo'):
                with self.subTest(mode=mode), patch.dict(os.environ, {'BIDMONITOR_DEPLOYMENT':mode}):
                    app = create_app(Path(folder)/'bids.db', security=False)
                    with TestClient(app) as client:
                        for page in ('/login', '/'):
                            self.assertEqual('公网体验环境' in client.get(page).text, mode == 'demo')
                        self.assertEqual(client.get('/api/health').json(), {
                            'app':'bidmonitor-workbench','version':VERSION,'deployment':mode,'ready':True,'library_read_only':False})
