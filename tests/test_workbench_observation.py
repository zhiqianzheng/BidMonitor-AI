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
            (history.parent/'commissioning.json').write_text(json.dumps({'version':'2.1.0','started_at':0}))
            rows=[{'at':at,'ok':True} for at in range(0,259201,60)]
            history.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            self.assertEqual(observation(history,now=259200)['status'],'passed')
            record(history,{'at':259200,'ok':False})
            self.assertEqual(observation(history,now=259200)['status'],'attention')

    def test_missing_samples_cannot_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            history=Path(folder)/'monitor-history.jsonl'
            (history.parent/'commissioning.json').write_text(json.dumps({'version':'2.1.0','started_at':0}))
            rows=[{'at':at,'ok':True} for at in range(0,259201,60) if not 10000<at<11000]
            history.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            self.assertEqual(observation(history,now=259200)['status'],'observing')

    def test_maintenance_logs_are_preserved_outside_acceptance_window(self):
        with tempfile.TemporaryDirectory() as folder:
            history=Path(folder)/'monitor-history.jsonl'
            record(history,{'at':100,'ok':False})
            record(history,{'at':200,'ok':True})
            (history.parent/'commissioning.json').write_text(json.dumps({'version':'2.1.0','started_at':200}))
            result=observation(history,now=260)
            self.assertEqual(result['status'],'observing')
            self.assertEqual(result['failed_samples'],0)
            self.assertEqual(len(history.read_text().splitlines()),2)
