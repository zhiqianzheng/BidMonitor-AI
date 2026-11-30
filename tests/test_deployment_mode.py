import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.version import VERSION


class DeploymentModeTests(unittest.TestCase):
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
                            'app':'bidmonitor-workbench','version':VERSION,'deployment':mode,'ready':True})
