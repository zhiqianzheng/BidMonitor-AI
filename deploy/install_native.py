#!/usr/bin/env python3
"""Install a versioned, non-root Linux service. Run only on the target server."""
import argparse
from contextlib import contextmanager
import fcntl
import grp
from http.client import HTTPConnection, HTTPException
import json
import os
import pwd
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def run(*args, env=None, cwd=None):
    subprocess.run(args, check=True, env=env, cwd=cwd)


def prepare_release(source, release, manifest):
    from scripts.ops.verify_release import MANIFEST, verified_manifest

    # The venv embeds absolute paths. Build it at the final location, while
    # current still points to the old release. Only clean up what we created.
    release.mkdir(mode=0o755)
    try:
        for name in manifest['files']:
            target = release / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / name, target)
        (release / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + '\n',
                                        encoding='utf-8')
        verified_manifest(release)
        version_file = release / 'apps/workbench/bidmonitor_workbench/version.py'
        if runpy.run_path(str(version_file)).get('VERSION') != manifest['version']:
            raise ValueError('发布包版本与清单不一致')
        run(sys.executable, '-m', 'venv', str(release / '.venv'), cwd=release)
        python = str(release / '.venv/bin/python')
        run(python, '-m', 'pip', 'install', '--require-hashes', '-r',
            str(release / 'deploy/requirements.lock'), cwd=release)
        for path in (release, *release.rglob('*')):
            if not path.is_symlink():
                os.chmod(path, 0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
        return python
    except BaseException:
        shutil.rmtree(release)
        raise


UNIT_NAMES = (
    'bidmonitor.service', 'bidmonitor-gateway.service', 'bidmonitor-backup.service',
    'bidmonitor-backup.timer', 'bidmonitor-monitor.service', 'bidmonitor-monitor.timer',
    'bidmonitor-priority.service', 'bidmonitor-priority-audit.service', 'bidmonitor-priority-audit.timer',
)
APP_SERVICES = ('bidmonitor.service', 'bidmonitor-gateway.service')
TIMERS = ('bidmonitor-backup.timer', 'bidmonitor-monitor.timer')


STANDARD_HOME = '/var/lib/bidmonitor'
STANDARD_BIDS = STANDARD_HOME + '/data/bids.db'
STANDARD_SECURITY = STANDARD_HOME + '/data/security.db'


def service_uses_release(release):
    services = (*APP_SERVICES, 'bidmonitor-backup.service', 'bidmonitor-monitor.service')
    output = subprocess.check_output(['systemctl', 'show', '--no-pager', '--property=MainPID,ControlPID',
                                      '--value', *services], text=True)
    if not output.strip():
        raise RuntimeError('无法取得服务进程状态')
    for raw in output.splitlines():
        if not raw.strip() or int(raw) == 0:
            continue
        try:
            # All shipped services run with WorkingDirectory pointing at the release.
            directory = (Path('/proc') / raw.strip() / 'cwd').resolve(strict=True)
        except FileNotFoundError:
            continue  # The sampled process has already exited.
        if directory.is_relative_to(release):
            return True
    return False


@contextmanager
def installing_release(source, release, manifest, current):
    lock = os.open(release.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('另一原生安装正在进行，请在完成后重试。') from None
        pointers = (current, current.with_name('previous'))
        if any(link.resolve().is_relative_to(release) for link in pointers):
            raise ValueError('版本路径已被 current 或 previous 引用，不可覆盖。')
        python = prepare_release(source, release, manifest)
        created = release.lstat()
        try:
            yield python
        except BaseException as error:
            # Never remove a pre-existing release or an active/rollback target.
            try:
                linked = any(link.resolve().is_relative_to(release) for link in pointers)
                if os.path.samestat(created, release.lstat()) and not linked and not service_uses_release(release):
                    shutil.rmtree(release)
                else:
                    error.add_note('未能确认本次版本目录已退出使用，已保留该目录。')
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                error.add_note('无法确认本次版本目录可安全清理，已保留该目录。')
            raise
    finally:
        os.close(lock)


def check_storage_config(path, upgrading):
    if not path.exists() and not path.is_symlink():
        if upgrading:
            raise ValueError('现有实例缺少 workbench.env，无法确认备份和迁移目标。')
        return
    if path.is_symlink() or not path.is_file():
        raise ValueError('现有 workbench.env 不是常规文件，需先核对自定义部署路径。')
    # Accept the single-line EnvironmentFile syntax emitted by this installer.
    # Reject ambiguous custom syntax instead of interpreting it with a shell.
    assignments = {}
    for raw_line in path.read_text(encoding='utf-8').splitlines():
        line = raw_line.strip()
        if not line or line.startswith(('#', ';')):
            continue
        match = re.fullmatch(r"""([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:"([^"\\]*)"|'([^'\\]*)'|([^"'\\]*))""", line)
        if not match:
            raise ValueError('现有 workbench.env 包含自定义语法，无法确认数据路径。')
        name, *parts = match.groups()
        assignments[name] = next(value for value in parts if value is not None)
    paths = {
        'BIDMONITOR_WORKBENCH_HOME': (assignments.get('BIDMONITOR_WORKBENCH_HOME'), STANDARD_HOME),
        'BIDMONITOR_DB': (assignments.get('BIDMONITOR_DB') or STANDARD_BIDS, STANDARD_BIDS),
        'BIDMONITOR_SECURITY_DB': (assignments.get('BIDMONITOR_SECURITY_DB', STANDARD_SECURITY), STANDARD_SECURITY),
    }
    for name, (value, standard) in paths.items():
        if not value or Path(value) != Path(standard):
            raise ValueError(f'现有 {name} 使用非标准数据路径。请按该实例的实际路径备份并迁移；自动安装尚未更改服务。')


def check_native_unit_storage(env_file):
    """Check the manager's effective unit properties, including loaded drop-ins."""
    keys = ('EnvironmentFiles', 'Environment', 'PassEnvironment', 'UnsetEnvironment', 'RootDirectory',
            'RootImage', 'BindPaths', 'BindReadOnlyPaths', 'ExecStart', 'WorkingDirectory', 'LoadState', 'NeedDaemonReload')
    for unit in ('bidmonitor.service', 'bidmonitor-backup.service', 'bidmonitor-monitor.service'):
        output = subprocess.check_output(['systemctl', 'show', '--no-pager', '--property=' + ','.join(keys),
                                          unit], text=True)
        properties = dict(line.split('=', 1) for line in output.splitlines() if '=' in line)
        if properties.get('LoadState') == 'not-found' and unit != 'bidmonitor.service':
            continue
        if properties.get('NeedDaemonReload') == 'yes':
            raise ValueError(f'{unit} 的磁盘配置与已加载配置不同，需先核对后再升级。')
        file_setting = properties.get('EnvironmentFiles', '')
        normal_file = re.fullmatch(re.escape(str(env_file)) + r'(?: \(ignore_errors=(?:yes|no)\))?', file_setting)
        if properties.get('LoadState') != 'loaded' or not normal_file:
            raise ValueError(f'{unit} 有自定义配置文件，无法自动核对数据路径。')
        env_settings = ' '.join(properties.get(key, '') for key in ('Environment', 'PassEnvironment', 'UnsetEnvironment'))
        if re.search(r'\bBIDMONITOR_(?:WORKBENCH_HOME|SECURITY_DB|DB)\b', env_settings):
            raise ValueError(f'{unit} 单独设置了数据位置，需按实际配置迁移。')
        if any(properties.get(key) for key in ('RootImage', 'BindPaths', 'BindReadOnlyPaths')) or properties.get('RootDirectory', '') not in ('', '/'):
            raise ValueError(f'{unit} 有自定义文件系统映射，无法确认数据库位置。')
        if properties.get('WorkingDirectory') != '/opt/bidmonitor/current':
            raise ValueError(f'{unit} 有自定义工作目录，需按实际配置迁移。')
        if 'path=/opt/bidmonitor/current/.venv/bin/python ' not in properties.get('ExecStart', ''):
            raise ValueError(f'{unit} 有自定义启动程序，需按实际配置迁移。')


def ensure_private_directory(path, uid, gid):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchown(fd, uid, gid)
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def prepare_data(python, release, env, backup_root, username, password_file):
    import sqlite3

    def manage(*arguments):
        run(python, '-m', 'apps.workbench.bidmonitor_workbench.manage', *arguments, env=env, cwd=release)

    security = Path(env['BIDMONITOR_SECURITY_DB'])
    initialized = False
    if security.is_file():
        with sqlite3.connect(security) as db:
            initialized = bool(db.execute('SELECT 1 FROM users LIMIT 1').fetchone())
    if not initialized:
        command = ['init-admin', '--username', username]
        if password_file:
            command += ['--password-file', str(password_file.resolve())]
        manage(*command)
    business = Path(env['BIDMONITOR_WORKBENCH_HOME']) / 'data/bids.db'
    if business.exists():
        # Older installations have business records but no account database.
        # Initialize accounts first so this is a normal two-database restore point.
        manage('backup', '--destination', str(backup_root))
    manage('migrate')


def switch_link(link, target):
    with tempfile.TemporaryDirectory(dir=link.parent) as folder:
        new_link = Path(folder) / 'link'
        new_link.symlink_to(target, target_is_directory=True)
        new_link.replace(link)


@contextmanager
def installed_units(source, destination):
    # Keep exact prior unit files (including masks) until activation has succeeded.
    with tempfile.TemporaryDirectory(dir=destination) as folder:
        temporary = Path(folder)
        previous = temporary / 'previous'
        previous.mkdir()
        changed = []
        try:
            for name in UNIT_NAMES:
                unit = destination / name
                if unit.exists() or unit.is_symlink():
                    shutil.copy2(unit, previous / name, follow_symlinks=False)
                staged = temporary / name
                shutil.copyfile(source / name, staged)
                staged.chmod(0o644)
                staged.replace(unit)
                changed.append(name)
            yield
        except BaseException:
            for name in reversed(changed):
                original = previous / name
                if original.exists() or original.is_symlink():
                    original.replace(destination / name)
                else:
                    (destination / name).unlink()
            raise


def wait_until_ready(version):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        connection = HTTPConnection('127.0.0.1', 8765, timeout=2)
        try:
            connection.request('GET', '/api/health')
            response = connection.getresponse()
            if response.status == 200:
                health = json.loads(response.read(4096))
                if health.get('ready') is True and health.get('version') == version:
                    return
        except (OSError, HTTPException, ValueError):
            pass
        finally:
            connection.close()
        time.sleep(.5)
    raise RuntimeError('新版本服务在 60 秒内未通过就绪检查')


def activate_release(release, current, previous, unit_dir, version):
    switched = False
    try:
        with installed_units(release / 'deploy/systemd', unit_dir):
            switch_link(current, release)
            switched = True
            run('systemctl', 'daemon-reload')
            run('systemctl', 'start', *APP_SERVICES)
            wait_until_ready(version)
            run('systemctl', 'start', 'bidmonitor-backup.service')
            run('systemctl', 'enable', '--now', *APP_SERVICES, *TIMERS)
            if previous:
                switch_link(current.with_name('previous'), previous)
    except BaseException:
        if switched:
            # start on an already running unit would leave the failed version in memory.
            run('systemctl', 'stop', *APP_SERVICES)
            if previous:
                switch_link(current, previous)
            else:
                current.unlink()
            run('systemctl', 'daemon-reload')
        if previous:
            run('systemctl', 'start', *APP_SERVICES)
        raise


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--public-origin',required=True)
    parser.add_argument('--admin-username',default='admin')
    parser.add_argument('--admin-password-file',type=Path)
    args=parser.parse_args()
    if os.geteuid()!=0:raise SystemExit('请由目标服务器管理员运行安装器')
    if sys.version_info[:2]!=(3,12):raise SystemExit('请使用 Python 3.12 运行安装器')
    import sqlite3
    with sqlite3.connect(':memory:') as probe:
        probe.execute("CREATE VIRTUAL TABLE probe USING fts5(title,tokenize='trigram')")
    # Imports must not introduce __pycache__ entries into the source inventory.
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    from scripts.ops.verify_release import verified_manifest
    manifest = verified_manifest(ROOT)
    from urllib.parse import urlsplit
    public=urlsplit(args.public_origin)
    if public.scheme!='https' or not public.netloc or public.path or public.username or public.query or public.fragment:
        raise SystemExit('--public-origin 必须是无路径的 HTTPS 源地址')
    config = Path('/etc/bidmonitor')
    env_file = config / 'workbench.env'
    current = Path('/opt/bidmonitor/current')
    upgrading = current.exists() or current.is_symlink()
    check_storage_config(env_file, upgrading)
    if upgrading:
        check_native_unit_storage(env_file)

    os.umask(0o077)
    try:service_group=grp.getgrnam('bidmonitor')
    except KeyError:
        run('groupadd','--system','bidmonitor');service_group=grp.getgrnam('bidmonitor')
    try:user=pwd.getpwnam('bidmonitor')
    except KeyError:
        run('useradd','--system','--gid','bidmonitor','--home-dir','/var/lib/bidmonitor','--shell','/usr/sbin/nologin','bidmonitor')
        user=pwd.getpwnam('bidmonitor')
    if user.pw_uid==0:raise SystemExit('服务账号必须是非 root 用户')
    releases = Path('/opt/bidmonitor/releases')
    release = releases / manifest['version']
    if release.exists():raise SystemExit('这个版本目录已存在；请使用新版本号，禁止覆盖已交付代码')
    releases.mkdir(parents=True, exist_ok=True)
    for directory in (releases.parent, releases):
        os.chmod(directory, 0o755)
    with installing_release(ROOT, release, manifest, current) as python:
        env = {key: value for key, value in os.environ.items() if not key.startswith('BIDMONITOR_')}
        env.update(BIDMONITOR_WORKBENCH_HOME=STANDARD_HOME, BIDMONITOR_DB=STANDARD_BIDS,
                   BIDMONITOR_SECURITY_DB=STANDARD_SECURITY, PYTHONPATH=str(release))
        for name in ('/var/lib/bidmonitor','/var/backups/bidmonitor'):
            ensure_private_directory(Path(name), user.pw_uid, service_group.gr_gid)
        config.mkdir(exist_ok=True,mode=0o750);os.chown(config,0,service_group.gr_gid);os.chmod(config,0o750)
        if not env_file.exists():
            values=(release/'deploy'/'workbench.env.example').read_text().replace('https://bids.example.com',args.public_origin)
            env_file.write_text(values);os.chmod(env_file,0o640);os.chown(env_file,0,service_group.gr_gid)
        previous=current.resolve() if current.exists() else None
        try:
            if previous:
                run('systemctl', 'stop', *APP_SERVICES)
            prepare_data(python, release, env, Path('/var/backups/bidmonitor'),
                         args.admin_username, args.admin_password_file)
            for path in Path('/var/lib/bidmonitor').rglob('*'):
                if path.is_symlink():continue
                os.chown(path,user.pw_uid,service_group.gr_gid);os.chmod(path,0o700 if path.is_dir() else 0o600)
            for path in Path('/var/backups/bidmonitor').rglob('*'):
                if path.is_symlink():continue
                os.chown(path,user.pw_uid,service_group.gr_gid)
        except BaseException:
            if previous:
                run('systemctl', 'start', *APP_SERVICES)
            raise
        activate_release(release, current, previous, Path('/etc/systemd/system'), manifest['version'])
    print('安装完成。请配置 HTTPS 入口指向 127.0.0.1:18768，再按交付验收文档验证。')

if __name__=='__main__':main()
