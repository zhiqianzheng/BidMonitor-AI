from apps.workbench.bidmonitor_workbench.version import VERSION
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
            self.assertEqual(verifier.verify(unpacked),VERSION)
            (unpacked/'run_workbench.py').write_text('# modified')
            with self.assertRaises(ValueError):verifier.verify(unpacked)

    def test_local_untracked_notes_do_not_enter_release(self):
        import subprocess
        from unittest.mock import patch
        from scripts import build_release
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(['git','init','-q',str(root)],check=True)
            for path in ('apps/__init__.py','README.md','run_workbench.py','scripts/build_release.py'):
                dest = root/path
                dest.parent.mkdir(parents=True,exist_ok=True)
                dest.touch()
            subprocess.run(['git','add','.'],cwd=root,check=True)
            (root/'docs').mkdir()
            (root/'docs'/'local-notes.json').write_text('{}')
            with patch.object(build_release,'ROOT',root):
                archive = build_release.build(root/'dist')
            with tarfile.open(archive) as output:
                self.assertFalse(any(n.endswith('local-notes.json') for n in output.getnames()))
