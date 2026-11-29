"""Offline administration. Never print passwords or overwrite an existing restore target."""
import argparse
import getpass
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .paths import database_path, runtime_home
from .security import SecurityStore


def security_path():
    return Path(os.environ.get('BIDMONITOR_SECURITY_DB',runtime_home()/'data'/'security.db'))


def digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):
            value.update(chunk)
    return value.hexdigest()


def backup(destination, databases, retention=0):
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
            with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as source,sqlite3.connect(target) as output:
                # Pin one WAL read snapshot so live writes cannot restart each backup step.
                source.execute('BEGIN')
                source.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone()
                source.backup(output,pages=4096,sleep=.01)
                tables=('projects','leads','lead_notes','workbench_sources','project_sources') if name=='bids.db' else ('users','audit_events')
                counts={table:source.execute('SELECT count(*) FROM '+table).fetchone()[0] for table in tables}
                if output.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                    raise ValueError(f'备份完整性检查失败：{name}')
            os.chmod(target,0o600)
            files[name]={'sha256':digest(target),'bytes':target.stat().st_size,'counts':counts}
        manifest={'format':1,'created_at':datetime.now(timezone.utc).isoformat(),'files':files}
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


def verify_snapshot(snapshot):
    root=Path(snapshot).resolve()
    manifest=json.loads((root/'manifest.json').read_text())
    if manifest.get('format')!=1 or set(manifest.get('files',{}))!={'bids.db','security.db'}:
        raise ValueError('不支持的备份格式')
    for name,info in manifest['files'].items():
        target=root/name
        if target.is_symlink() or not target.is_file() or digest(target)!=info['sha256']:
            raise ValueError(f'备份校验失败：{name}')
        with sqlite3.connect('file:'+str(target)+'?mode=ro',uri=True) as db:
            if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                raise ValueError(f'数据库完整性检查失败：{name}')
    return manifest


def restore(snapshot,destination):
    verify_snapshot(snapshot)
    target=Path(destination).resolve()
    if target.exists():
        raise ValueError('恢复目录必须不存在，禁止覆盖现有运行数据')
    target.mkdir(parents=True,mode=0o700)
    try:
        data=target/'data';data.mkdir(mode=0o700)
        for name in ('bids.db','security.db'):
            shutil.copyfile(Path(snapshot)/name,data/name);os.chmod(data/name,0o600)
        with sqlite3.connect(data/'security.db') as db:
            db.execute('DELETE FROM sessions')
        return target
    except Exception:
        # Only remove the new directory created by this operation.
        shutil.rmtree(target)
        raise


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
        print(backup(args.destination,{'bids.db':database_path(),'security.db':security_path()},args.retention))
    elif args.command=='verify-backup':
        verify_snapshot(args.snapshot);print('备份校验通过')
    elif args.command=='restore':
        print(restore(args.snapshot,args.destination))
    elif args.command=='migrate':
        from .storage.workbench import WorkbenchStore
        WorkbenchStore(database_path());print('数据库迁移完成')


if __name__=='__main__':
    main()
