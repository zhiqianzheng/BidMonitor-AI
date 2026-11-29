#!/usr/bin/env python3
"""Install a versioned, non-root Linux service. Run only on the target server."""
import argparse
import grp
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def run(*args,env=None):
    subprocess.run(args,check=True,env=env)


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
    sys.path.insert(0,str(ROOT))
    from scripts.ops.verify_release import verify
    verified_version=verify(ROOT)
    from apps.workbench.bidmonitor_workbench.version import VERSION
    if verified_version!=VERSION:raise SystemExit('发布包版本与清单不一致')
    from urllib.parse import urlsplit
    public=urlsplit(args.public_origin)
    if public.scheme!='https' or not public.netloc or public.path or public.username or public.query or public.fragment:
        raise SystemExit('--public-origin 必须是无路径的 HTTPS 源地址')
    os.umask(0o077)
    try:service_group=grp.getgrnam('bidmonitor')
    except KeyError:
        run('groupadd','--system','bidmonitor');service_group=grp.getgrnam('bidmonitor')
    try:user=pwd.getpwnam('bidmonitor')
    except KeyError:
        run('useradd','--system','--gid','bidmonitor','--home-dir','/var/lib/bidmonitor','--shell','/usr/sbin/nologin','bidmonitor')
        user=pwd.getpwnam('bidmonitor')
    if user.pw_uid==0:raise SystemExit('服务账号必须是非 root 用户')
    release=Path('/opt/bidmonitor/releases')/VERSION
    if release.exists():raise SystemExit('这个版本目录已存在；请使用新版本号，禁止覆盖已交付代码')
    release.mkdir(parents=True,mode=0o755)
    for directory in (Path('/opt/bidmonitor'),Path('/opt/bidmonitor/releases'),release):
        os.chmod(directory,0o755)
    for part in ['apps/workbench','deploy','docs','tests','scripts']:
        shutil.copytree(ROOT/part,release/part,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
    (release/'apps'/'__init__.py').write_text((ROOT/'apps'/'__init__.py').read_text())
    shutil.copyfile(ROOT/'run_workbench.py',release/'run_workbench.py')
    for path in release.rglob('*'):
        os.chmod(path,0o755 if path.is_dir() else 0o644)
    run(sys.executable,'-m','venv',str(release/'.venv'))
    python=str(release/'.venv'/'bin'/'python')
    run(python,'-m','pip','install','--require-hashes','-r',str(release/'deploy'/'requirements.lock'))
    for path in release.rglob('*'):
        if not path.is_symlink():
            os.chmod(path,0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
    env=os.environ|{'BIDMONITOR_WORKBENCH_HOME':'/var/lib/bidmonitor','BIDMONITOR_SECURITY_DB':'/var/lib/bidmonitor/data/security.db','PYTHONPATH':str(release)}
    for name in ('/var/lib/bidmonitor','/var/backups/bidmonitor'):
        path=Path(name);path.mkdir(parents=True,exist_ok=True,mode=0o700);os.chown(path,user.pw_uid,service_group.gr_gid)
    config=Path('/etc/bidmonitor');config.mkdir(exist_ok=True,mode=0o750);os.chown(config,0,service_group.gr_gid);os.chmod(config,0o750)
    env_file=config/'workbench.env'
    if not env_file.exists():
        values=(ROOT/'deploy'/'workbench.env.example').read_text().replace('https://bids.example.com',args.public_origin)
        env_file.write_text(values);os.chmod(env_file,0o640);os.chown(env_file,0,service_group.gr_gid)
    current=Path('/opt/bidmonitor/current')
    previous=current.resolve() if current.exists() else None
    run('systemctl','stop','bidmonitor.service','bidmonitor-gateway.service') if previous else None
    try:
        if Path('/var/lib/bidmonitor/data/bids.db').is_file() and Path(env['BIDMONITOR_SECURITY_DB']).is_file():
            run(python,'-m','apps.workbench.bidmonitor_workbench.manage','backup','--destination','/var/backups/bidmonitor',env=env)
        run(python,'-m','apps.workbench.bidmonitor_workbench.manage','migrate',env=env)
        from sqlite3 import connect
        security=Path(env['BIDMONITOR_SECURITY_DB'])
        initialized=False
        if security.exists():
            with connect(security) as db:
                initialized=bool(db.execute('SELECT count(*) FROM users').fetchone()[0])
        if not initialized:
            command=[python,'-m','apps.workbench.bidmonitor_workbench.manage','init-admin','--username',args.admin_username]
            if args.admin_password_file:command+=['--password-file',str(args.admin_password_file.resolve())]
            run(*command,env=env)
        for path in Path('/var/lib/bidmonitor').rglob('*'):
            if path.is_symlink():continue
            os.chown(path,user.pw_uid,service_group.gr_gid);os.chmod(path,0o700 if path.is_dir() else 0o600)
        for path in Path('/var/backups/bidmonitor').rglob('*'):
            if path.is_symlink():continue
            os.chown(path,user.pw_uid,service_group.gr_gid)
        temporary=current.with_name('current.new')
        temporary.symlink_to(release,target_is_directory=True);temporary.replace(current)
        if previous:
            prior=current.with_name('previous')
            if prior.is_symlink():prior.unlink()
            prior.symlink_to(previous,target_is_directory=True)
        for unit in (ROOT/'deploy'/'systemd').iterdir():
            shutil.copyfile(unit,Path('/etc/systemd/system')/unit.name)
        run('systemctl','daemon-reload')
        run('systemctl','enable','--now','bidmonitor.service','bidmonitor-gateway.service','bidmonitor-backup.timer','bidmonitor-monitor.timer')
        run('systemctl','start','bidmonitor-backup.service')
    except Exception:
        if previous:
            if current.is_symlink():current.unlink()
            current.symlink_to(previous,target_is_directory=True)
            run('systemctl','start','bidmonitor.service','bidmonitor-gateway.service')
        raise
    print('安装完成。请配置 HTTPS 入口指向 127.0.0.1:18768，再按交付验收文档验证。')

if __name__=='__main__':main()
