import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if sys.platform != 'linux':
    raise unittest.SkipTest('native systemd installation is Linux-only')

from deploy.install_native import (APP_SERVICES, UNIT_NAMES, activate_release, check_native_unit_storage, check_storage_config,
                                   ensure_private_directory, installing_release, prepare_data, prepare_release,
                                   service_uses_release, switch_link)
from scripts.ops.verify_release import MANIFEST, verified_manifest


class NativeReleaseInstallTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        self.release = self.root / 'installed'
        files = {
            'apps/workbench/bidmonitor_workbench/version.py': "VERSION = '1.0.0'\n",
            'deploy/requirements.lock': '',
            **{'deploy/systemd/' + name: '[Unit]\nDescription=Test\n' for name in UNIT_NAMES},
        }
        digests = {}
        for name, data in files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data.encode())
            digests[name] = hashlib.sha256(data.encode()).hexdigest()
        (self.source / MANIFEST).write_text(json.dumps({'version': '1.0.0', 'files': digests}))
        self.manifest = verified_manifest(self.source)

    def test_existing_config_requires_standard_storage_before_upgrade(self):
        path = self.root / 'workbench.env'
        with self.assertRaisesRegex(ValueError, '缺少'):
            check_storage_config(path, True)
        check_storage_config(path, False)
        baseline = "BIDMONITOR_WORKBENCH_HOME='/var/lib/bidmonitor'\n"
        path.write_text(baseline)
        check_storage_config(path, True)
        for key in ('BIDMONITOR_DB', 'BIDMONITOR_SECURITY_DB', 'BIDMONITOR_WORKBENCH_HOME'):
            with self.subTest(key=key):
                path.write_text(baseline + key + '="/custom/data"\n')
                with self.assertRaisesRegex(ValueError, key):
                    check_storage_config(path, True)
        path.write_text(baseline + 'BIDMONITOR_DB="unterminated\n')
        with self.assertRaisesRegex(ValueError, '自定义语法'):
            check_storage_config(path, True)

    def test_existing_units_check_effective_storage_overrides(self):
        env_file = Path('/etc/bidmonitor/workbench.env')
        settings = {
            'LoadState': 'loaded',
            'WorkingDirectory': '/opt/bidmonitor/current',
            'EnvironmentFiles': str(env_file) + ' (ignore_errors=no)',
            'ExecStart': '{ path=/opt/bidmonitor/current/.venv/bin/python ; argv[]=example ; }',
        }
        def check(changes):
            output = '\n'.join(f'{key}={value}' for key, value in (settings | changes).items())
            with patch('deploy.install_native.subprocess.check_output', return_value=output):
                check_native_unit_storage(env_file)
        check({})
        for changes in ({'PassEnvironment': 'BIDMONITOR_DB'}, {'BindPaths': '/custom:/var/lib/bidmonitor'},
                        {'EnvironmentFiles': '/custom/env (ignore_errors=no)'}, {'NeedDaemonReload': 'yes'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                check(changes)

    def test_retry_after_data_failure_only_removes_this_attempt(self):
        current = self.root / 'current'
        previous = self.root / 'historical-release'
        previous.mkdir()
        switch_link(current, previous)
        data = self.root / 'business.db'
        data.write_bytes(b'preserve')
        with patch('deploy.install_native.run'), patch('deploy.install_native.service_uses_release', return_value=False):
            with self.assertRaisesRegex(ValueError, 'password'):
                with installing_release(self.source, self.release, self.manifest, current):
                    raise ValueError('password rejected')
            self.assertFalse(self.release.exists())
            self.assertEqual(current.resolve(), previous)
            self.assertEqual(data.read_bytes(), b'preserve')
            with installing_release(self.source, self.release, self.manifest, current):
                self.assertTrue((self.release / MANIFEST).is_file())

    def test_active_and_rollback_targets_survive_cleanup(self):
        current = self.root / 'current'
        for name in ('current', 'previous'):
            with self.subTest(name=name), patch('deploy.install_native.run'):
                target = self.root / ('install-' + name)
                with self.assertRaises(ValueError):
                    with installing_release(self.source, target, self.manifest, current):
                        switch_link(self.root / name, target)
                        raise ValueError('interrupted')
                self.assertTrue(target.is_dir())

    def test_running_service_is_detected_by_its_actual_working_directory(self):
        self.release.mkdir()
        with subprocess.Popen(['sleep', '10'], cwd=self.release) as child:
            try:
                with patch('deploy.install_native.subprocess.check_output', return_value=f'{child.pid}\n0\n'):
                    self.assertTrue(service_uses_release(self.release))
                    self.assertFalse(service_uses_release(self.source))
            finally:
                child.terminate()

    def test_existing_private_directory_permissions_are_corrected(self):
        runtime = self.root / 'runtime'
        runtime.mkdir()
        runtime.chmod(0o775)
        ensure_private_directory(runtime, os.getuid(), os.getgid())
        self.assertEqual(runtime.stat().st_mode & 0o777, 0o700)

    def test_existing_business_database_requires_backup_even_without_accounts(self):
        runtime = self.root / 'runtime'
        data = runtime / 'data'
        data.mkdir(parents=True)
        (data / 'bids.db').touch()
        env = {'BIDMONITOR_WORKBENCH_HOME': str(runtime), 'BIDMONITOR_SECURITY_DB': str(data / 'security.db')}
        invoked = []

        def reject_backup(*command, **kwargs):
            invoked.append(command[3])
            if command[3] == 'backup':
                raise RuntimeError('backup unavailable')

        with patch('deploy.install_native.run', side_effect=reject_backup):
            with self.assertRaisesRegex(RuntimeError, 'backup unavailable'):
                prepare_data('python', self.release, env, self.root / 'backups', 'admin', None)
        self.assertEqual(invoked, ['init-admin', 'backup'])

    def test_failed_activation_restores_previous_units_and_link(self):
        system = self.root / 'system'
        system.mkdir()
        (system / UNIT_NAMES[0]).write_text('customized prior')
        (system / UNIT_NAMES[1]).symlink_to('/dev/null')
        current = self.root / 'current'
        switch_link(current, self.source)
        calls = []
        def record_systemctl(*command, **kwargs):
            if command[0] == 'systemctl':
                calls.append((command[1:], current.readlink()))

        with patch('deploy.install_native.run', side_effect=record_systemctl), \
                patch('deploy.install_native.wait_until_ready', side_effect=RuntimeError('not ready')), \
                patch('deploy.install_native.service_uses_release', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'not ready'):
                with installing_release(self.source, self.release, self.manifest, current):
                    activate_release(self.release, current, self.source, system, '1.0.0')
            self.assertFalse(self.release.exists())
        self.assertIn((('stop', *APP_SERVICES), self.release), calls)
        self.assertEqual(calls[-1], (('start', *APP_SERVICES), self.source))
        self.assertEqual(current.readlink(), self.source)
        self.assertEqual((system / UNIT_NAMES[0]).read_text(), 'customized prior')
        self.assertEqual((system / UNIT_NAMES[1]).readlink(), Path('/dev/null'))
        self.assertEqual({f.name for f in system.iterdir()}, set(UNIT_NAMES[:2]))

    def test_rejects_extra_unit_and_missing_listed_file(self):
        extra = self.source / 'deploy/systemd/extra.service'
        extra.touch()
        with self.assertRaises(ValueError):
            verified_manifest(self.source)
        extra.unlink()
        (self.source / 'deploy/requirements.lock').unlink()
        with self.assertRaises(ValueError):
            verified_manifest(self.source)

    def test_rejects_linked_directory_even_when_file_hashes_match(self):
        moved = self.root / 'moved'
        (self.source / 'deploy').rename(moved)
        (self.source / 'deploy').symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError):
            verified_manifest(self.source)

    def test_rejects_linked_manifest(self):
        path = self.source / MANIFEST
        moved = path.rename(self.root / MANIFEST)
        path.symlink_to(moved)
        with self.assertRaises(ValueError):
            verified_manifest(self.source)

    def test_rechecks_staged_content_before_executing_or_installing(self):
        (self.source / 'deploy/systemd/bidmonitor.service').write_text('changed\n')
        with patch('deploy.install_native.run') as runner:
            with self.assertRaises(ValueError):
                prepare_release(self.source, self.release, self.manifest)
        runner.assert_not_called()
        self.assertFalse(self.release.exists())

    def test_installs_only_approved_files_and_can_retry_dependency_failure(self):
        with patch('deploy.install_native.run', side_effect=subprocess.CalledProcessError(1, 'venv')):
            with self.assertRaises(subprocess.CalledProcessError):
                prepare_release(self.source, self.release, self.manifest)
        self.assertFalse(self.release.exists())
        # A change in the unpack directory after verification must not extend the install list.
        (self.source / 'deploy/systemd/extra.service').touch()
        with patch.dict(os.environ, {'PIP_NO_INDEX':'1', 'PIP_DISABLE_PIP_VERSION_CHECK':'1'}):
            python = prepare_release(self.source, self.release, self.manifest)
        prefix = subprocess.check_output([python, '-c', 'import sys; print(sys.prefix)'], text=True).strip()
        self.assertEqual(Path(prefix), self.release / '.venv')
        self.assertEqual(json.loads((self.release / MANIFEST).read_text()), self.manifest)
        self.assertFalse((self.release / 'deploy/systemd/extra.service').exists())


if __name__ == '__main__':
    unittest.main()
