import importlib.util
import hashlib
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

class ReleaseTests(unittest.TestCase):
    def test_release_reproducible_and_private_data_excluded(self):
        spec=importlib.util.spec_from_file_location('build_release',ROOT/'scripts'/'build_release.py')
        builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            first=builder.build(root/'one');second=builder.build(root/'two')
            self.assertEqual(hashlib.sha256(first.read_bytes()).digest(),hashlib.sha256(second.read_bytes()).digest())
            with tarfile.open(first) as archive:
                names=archive.getnames()
                self.assertTrue(any(n.endswith('/RELEASE-MANIFEST.json') for n in names))
                self.assertFalse(any('/runtime/' in n or n.endswith(('.db','.log','.pyc')) or '/.venv/' in n for n in names))
                archive.extractall(root/'unpacked',filter='data')
            spec=importlib.util.spec_from_file_location('verify_release',ROOT/'scripts'/'ops'/'verify_release.py')
            verifier=importlib.util.module_from_spec(spec);spec.loader.exec_module(verifier)
            unpacked=next((root/'unpacked').iterdir())
            self.assertEqual(verifier.verify(unpacked),'2.1.0')
            (unpacked/'run_workbench.py').write_text('# modified')
            with self.assertRaises(ValueError):verifier.verify(unpacked)
