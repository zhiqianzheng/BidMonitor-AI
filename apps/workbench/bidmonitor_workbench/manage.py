"""Offline administration. Never print passwords or overwrite an existing restore target."""
import argparse
import getpass
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .paths import database_path, runtime_home
from .security import SecurityStore


BACKUP_TABLES = {
    'bids.db': ('projects', 'leads', 'lead_notes', 'workbench_sources', 'project_sources'),
    'security.db': ('users', 'audit_events'),
    'alerts.db': ('alert_contacts', 'alert_events', 'alert_creations'),
}


def valid_backup_inventory(manifest):
    expected = {1: {'bids.db', 'security.db'}, 2: set(BACKUP_TABLES)}.get(manifest.get('format'))
    return expected is not None and set(manifest.get('files', {})) == expected


def security_path():
    return Path(os.environ.get('BIDMONITOR_SECURITY_DB',runtime_home()/'data'/'security.db'))


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            value.update(chunk)
    return value.hexdigest()


def backup(destination, databases, retention=0):
    version = 2 if 'alerts.db' in databases else 1
    if not valid_backup_inventory({'format': version, 'files': databases}):
        raise ValueError('备份所需的数据库不齐全')
    root=Path(destination);root.mkdir(parents=True,exist_ok=True,mode=0o700)
    os.chmod(root,0o700)
    estimated=0
    for path in databases.values():
        estimated+=Path(path).stat().st_size
        try:estimated+=Path(str(path)+'-wal').stat().st_size
        except FileNotFoundError:pass
    if shutil.disk_usage(root).free < estimated + 1024**3:
        raise ValueError('备份目标磁盘空间不足；现有完整备份保持不变')
    timestamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    work=Path(tempfile.mkdtemp(prefix='.incomplete-',dir=root))
    try:
        files={}
        for name,path in databases.items():
            path=Path(path).resolve()
            if not path.is_file():
                raise ValueError(f'缺少数据库：{name}')
            target=work/name
            with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) as source,sqlite3.connect(target) as output:
                # Pin one WAL read snapshot so live writes cannot restart each backup step.
                source.execute('BEGIN')
                source.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
                source.backup(output,pages=4096,sleep=.01)
                counts={table:source.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in BACKUP_TABLES[name]}
                if output.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                    raise ValueError(f'备份完整性检查失败：{name}')
            os.chmod(target,0o600)
            files[name]={'sha256':digest(target),'bytes':target.stat().st_size,'counts':counts}
        manifest={'format':version,'created_at':datetime.now(timezone.utc).isoformat(),'files':files}
        (work/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
        os.chmod(work/'manifest.json',0o600)
        final=root/('snapshot-'+timestamp);work.rename(final)
        if retention:
            snapshots=sorted(p for p in root.glob('snapshot-*') if (p/'manifest.json').is_file())
            for old in snapshots[:-retention]:
                shutil.rmtree(old)
        return final
    except Exception:
        shutil.rmtree(work,ignore_errors=True)
        raise


def _snapshot_manifest(root):
    manifest=json.loads((root/'manifest.json').read_text())
    if not valid_backup_inventory(manifest):
        raise ValueError('不支持的备份格式')
    return manifest


def _verify_database(path, info):
    if path.is_symlink() or not path.is_file() or digest(path) != info['sha256']:
        raise ValueError(f'备份校验失败：{path.name}')
    # Snapshot files are self-contained. Verification must not create WAL sidecars.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError(f'数据库完整性检查失败：{path.name}')


def verify_snapshot(snapshot):
    root = Path(snapshot).resolve()
    manifest = _snapshot_manifest(root)
    for name, info in manifest['files'].items():
        _verify_database(root / name, info)
    return manifest


def _publish_restore(staged, target):
    """Atomically publish a complete directory, even if an empty target appears concurrently."""
    if os.name == 'nt':
        os.rename(staged, target)  # Windows rename refuses existing destinations.
        return
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    if hasattr(libc, 'renameat2'):
        # AT_FDCWD and RENAME_NOREPLACE on Linux.
        result = libc.renameat2(-100, os.fsencode(staged), -100, os.fsencode(target), 1)
    elif hasattr(libc, 'renamex_np'):
        # RENAME_EXCL on macOS.
        result = libc.renamex_np(os.fsencode(staged), os.fsencode(target), 4)
    else:
        raise OSError('此系统不支持原子发布到未占用的恢复目录')
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def _sync_directory(path):
    if os.name != 'nt':
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def restore(snapshot,destination):
    source = Path(snapshot).resolve()
    manifest = _snapshot_manifest(source)
    destination = Path(destination)
    target = destination.parent.resolve() / destination.name
    occupied = '恢复目录必须不存在，禁止覆盖现有运行数据'
    if os.path.lexists(target):
        raise ValueError(occupied)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix='.restore-', dir=target.parent) as staging:
        staged = Path(staging) / 'workbench'
        staged.mkdir(mode=0o700)
        data = staged / 'data'
        data.mkdir(mode=0o700)
        for name, info in manifest['files'].items():
            origin = source / name
            if origin.is_symlink() or not origin.is_file():
                raise ValueError(f'备份校验失败：{name}')
            copied = data / name
            shutil.copyfile(origin, copied, follow_symlinks=False)
            _verify_database(copied, info)
            os.chmod(copied, 0o600)
        with closing(sqlite3.connect(data / 'security.db')) as db, db:
            db.execute('DELETE FROM sessions')
        if 'alerts.db' in manifest['files']:
            from .alerts import pause_restored_alerts
            with closing(sqlite3.connect(data / 'alerts.db')) as db, db:
                pause_restored_alerts(db)
        for name in manifest['files']:
            with (data / name).open('rb+') as stream:
                os.fsync(stream.fileno())
        _sync_directory(data)
        _sync_directory(staged)
        try:
            _publish_restore(staged, target)
        except FileExistsError as error:
            raise ValueError(occupied) from error
        _sync_directory(target.parent)
    return target


def main():
    parser=argparse.ArgumentParser(description='BidMonitor 管理与灾备工具')
    sub=parser.add_subparsers(dest='command',required=True)
    for name in ('init-admin','create-user','reset-password'):
        p=sub.add_parser(name);p.add_argument('--username',required=True);p.add_argument('--password-file',type=Path)
        if name=='create-user':p.add_argument('--role',choices=('admin','member','viewer'),default='member')
    p=sub.add_parser('backup');p.add_argument('--destination',type=Path,required=True);p.add_argument('--retention',type=int,default=0)
    p=sub.add_parser('verify-backup');p.add_argument('snapshot',type=Path)
    p=sub.add_parser('restore');p.add_argument('snapshot',type=Path);p.add_argument('--destination',type=Path,required=True)
    sub.add_parser('migrate')
    args=parser.parse_args()
    os.umask(0o077)
    if args.command in ('init-admin','create-user','reset-password'):
        password=args.password_file.read_text().rstrip('\r\n') if args.password_file else getpass.getpass('密码（至少 12 字符）: ')
        store=SecurityStore(security_path())
        if args.command=='init-admin' and store.users():raise SystemExit('账号库已初始化；请使用 create-user 或 reset-password')
        if args.command=='reset-password':store.reset_password(args.username,password)
        else:store.create_user(args.username,password,'admin' if args.command=='init-admin' else args.role)
        store.audit(None,'cli_'+args.command,args.username,200)
        print('账号操作完成：'+args.username)
    elif args.command=='backup':
        if args.retention<0:raise SystemExit('retention 不能为负数')
        databases = {'bids.db': database_path(), 'security.db': security_path()}
        alerts_path = databases['security.db'].with_name('alerts.db')
        if alerts_path.is_file():
            databases['alerts.db'] = alerts_path
        print(backup(args.destination, databases, args.retention))
    elif args.command=='verify-backup':
        verify_snapshot(args.snapshot);print('备份校验通过')
    elif args.command=='restore':
        print(restore(args.snapshot,args.destination))
    elif args.command=='migrate':
        from .storage.workbench import WorkbenchStore
        WorkbenchStore(database_path());print('数据库迁移完成')


if __name__=='__main__':
    main()
