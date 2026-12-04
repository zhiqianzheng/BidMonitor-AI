"""Keep progress polling small and compress public responses."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from apps.workbench.bidmonitor_workbench.api import create_app

SOURCE = dict(id='test', name='测试来源', adapter='crcc', province='全国', channel='企业直采', url='https://example.com', census_page_title='large internal evidence', sectors=['其他行业'])

class NetworkTests(unittest.TestCase):
    def test_progress_has_no_catalogue_and_compact_preserves_ui_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch('apps.workbench.bidmonitor_workbench.collectors.collection.catalogue', return_value=[SOURCE]):
                app = create_app(Path(folder) / 'test.db', security=False)
            with TestClient(app) as client:
                status = client.get('/api/collection/status')
                self.assertEqual(status.status_code, 200)
                self.assertEqual(set(status.json()), {'collection', 'schedule', 'uptime_seconds', 'source_access', 'source_access_revision'})
                self.assertTrue(status.json()['source_access'])
                self.assertLess(len(status.content), 2000)
                response = client.get('/api/meta?compact=true&include_sources=true', headers={'Accept-Encoding':'gzip'})
                self.assertEqual(response.headers.get('content-encoding'), 'gzip')
                source = response.json()['source_configs'][0]
                self.assertEqual(source['name'], SOURCE['name'])
                self.assertIn('enabled', source)
                self.assertNotIn('census_page_title', source)
                full = client.get('/api/meta?include_sources=true').json()['source_configs'][0]
                self.assertIn('census_page_title', full)
