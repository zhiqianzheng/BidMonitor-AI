from apps.workbench.bidmonitor_workbench.version import VERSION
import json
import tempfile
import unittest
from pathlib import Path
from apps.workbench.bidmonitor_workbench.ops import observation,record

class ObservationTests(unittest.TestCase):
    def test_requires_full_observation_and_detects_failures(self):
        with tempfile.TemporaryDirectory() as folder:
            history=Path(folder)/'monitor-history.jsonl'
            self.assertEqual(observation(history,now=259200)['status'],'pending')
            (history.parent/'commissioning.json').write_text(json.dumps({'version':VERSION,'started_at':0}))
            rows=[{'at':at,'ok':True} for at in range(0,259201,60)]
            history.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            self.assertEqual(observation(history,now=259200)['status'],'passed')
            record(history,{'at':259200,'ok':False})
            self.assertEqual(observation(history,now=259200)['status'],'attention')

    def test_missing_samples_cannot_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            history=Path(folder)/'monitor-history.jsonl'
            (history.parent/'commissioning.json').write_text(json.dumps({'version':VERSION,'started_at':0}))
            rows=[{'at':at,'ok':True} for at in range(0,259201,60) if not 10000<at<11000]
            history.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            self.assertEqual(observation(history,now=259200)['status'],'observing')

    def test_maintenance_logs_are_preserved_outside_acceptance_window(self):
        with tempfile.TemporaryDirectory() as folder:
            history=Path(folder)/'monitor-history.jsonl'
            record(history,{'at':100,'ok':False})
            record(history,{'at':200,'ok':True})
            (history.parent/'commissioning.json').write_text(json.dumps({'version':VERSION,'started_at':200}))
            result=observation(history,now=260)
            self.assertEqual(result['status'],'observing')
            self.assertEqual(result['failed_samples'],0)
            self.assertEqual(len(history.read_text().splitlines()),2)


    def test_versioned_window_requires_elapsed_time_and_distinct_minutes(self):
        with tempfile.TemporaryDirectory() as folder:
            history = Path(folder)/'monitor-history.jsonl'
            (history.parent/f'commissioning-{VERSION}.json').write_text(json.dumps({'version':VERSION,'started_at':0}))
            def fill(times, version=VERSION, copies=1):
                history.write_text(''.join((json.dumps({'version':version,'at':at,'ok':True})+'\n')*copies for at in times))
            fill(range(0, 3601, 60))
            self.assertEqual(observation(history,hours=1,now=3550)['status'],'observing')
            self.assertEqual(observation(history,hours=1,now=3600)['status'],'passed')
            fill(range(0,3601,120),copies=4)
            self.assertEqual(observation(history,hours=1,now=3600)['status'],'observing')
            fill(range(0,3601,60),version='previous')
            self.assertEqual(observation(history,hours=1,now=3600)['samples'],0)

    def test_backup_monitor_uses_manifest_time_and_real_file_sizes(self):
        from datetime import datetime, timezone
        from apps.workbench.bidmonitor_workbench.ops import recent_backup
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            snap=root/'snapshot-001'
            snap.mkdir()
            for name in ('bids.db','security.db'):
                (snap/name).write_bytes(b'abc')
            manifest={'format':1,'created_at':datetime.fromtimestamp(1000,timezone.utc).isoformat(),
                      'files':{name:{'bytes':3} for name in ('bids.db','security.db')}}
            (snap/'manifest.json').write_text(json.dumps(manifest))
            self.assertTrue(recent_backup(root,1001))
            self.assertFalse(recent_backup(root,1000+27*3600))
            (snap/'security.db').write_bytes(b'a')
            self.assertFalse(recent_backup(root,1001))
            (snap/'security.db').unlink()
            self.assertFalse(recent_backup(root,1001))

    def test_readiness_requires_ready_version_and_scheduler(self):
        from io import BytesIO
        from unittest.mock import patch
        from apps.workbench.bidmonitor_workbench.ops import inspect
        with tempfile.TemporaryDirectory() as folder:
            beat=Path(folder)/'health.json'
            beat.write_text(json.dumps({'at':99,'disk_free_bytes':2**31,'scheduler_alive':False, 'continuous_enabled':False}))
            reply=BytesIO(json.dumps({'app':'bidmonitor-workbench','version':VERSION,'ready':False}).encode())
            with patch('urllib.request.urlopen',return_value=reply),patch('time.time',return_value=100), \
                    patch.dict('os.environ',{'BIDMONITOR_REQUIRE_CONTINUOUS':'1'}):
                result=inspect(beat)
            self.assertFalse(result['ok'])
            self.assertEqual(len(result['problems']),3)
