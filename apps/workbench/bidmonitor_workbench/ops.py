"""Local liveness, heartbeat and backup monitoring; no external messages sent."""
import argparse
import json
import math
from datetime import datetime
import os
import time
import urllib.request
from pathlib import Path
from .paths import runtime_home
from .manage import valid_backup_inventory
from .version import VERSION


def recent_backup(root, now):
    """Check completion metadata and sizes without rehashing large databases every minute."""
    for snapshot in sorted(Path(root).glob('snapshot-*'), reverse=True):
        try:
            manifest_path = snapshot / 'manifest.json'
            if snapshot.is_symlink() or manifest_path.is_symlink():
                continue
            manifest = json.loads(manifest_path.read_text())
            created = datetime.fromisoformat(manifest['created_at'])
            if created.tzinfo is None or not 0 <= now - created.timestamp() <= 26 * 3600:
                continue
            files = manifest['files']
            if not valid_backup_inventory(manifest):
                continue
            if all(not (snapshot / name).is_symlink() and (snapshot / name).is_file()
                   and (snapshot / name).stat().st_size == info['bytes'] > 0
                   for name, info in files.items()):
                return True
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            continue
    return False


def inspect(heartbeat, backup_root=None, url='http://127.0.0.1:8765/api/health'):
    problems = []
    now = time.time()
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            status = json.load(response)
        if (status.get('app') != 'bidmonitor-workbench' or status.get('ready') is not True
                or status.get('version') != VERSION):
            problems.append('工作台未就绪或运行版本与监控不一致')
    except (OSError, ValueError, AttributeError):
        problems.append('健康接口无法访问或返回异常')
    try:
        data = json.loads(Path(heartbeat).read_text())
        if not 0 <= time.time() - data['at'] <= 120:
            problems.append('后台心跳时间异常或超过 120 秒未更新')
        if data['disk_free_bytes'] < 1024**3:
            problems.append('剩余磁盘不足 1 GB')
        if data.get('scheduler_alive') is not True:
            problems.append('采集调度线程未就绪')
        if os.environ.get('BIDMONITOR_REQUIRE_CONTINUOUS') == '1' and data.get('continuous_enabled') is not True:
            problems.append('此实例要求的连续采集未启用')
        if data.get('collection_stalled'):
            problems.append('采集进度超过 20 分钟未推进')
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        problems.append('后台心跳缺失或损坏')
    if backup_root and not recent_backup(backup_root, now):
        problems.append('没有 26 小时内文件齐全且大小匹配的备份')
    return {'ok': not problems, 'problems': problems, 'at': now, 'version': VERSION}


def observation(history, hours=72, now=None):
    now = time.time() if now is None else now
    path = Path(history)
    duration = hours * 3600
    cutoff = now - duration
    marker_path = path.parent / f'commissioning-{VERSION}.json'
    legacy = not marker_path.exists()
    start = None
    try:
        marker = json.loads(((path.parent / 'commissioning.json') if legacy else marker_path).read_text())
        value = float(marker['started_at'])
        if marker['version'] == VERSION and math.isfinite(value) and 0 <= value <= now:
            start = value
            cutoff = max(cutoff, start)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    rows = []
    for candidate in (path.with_suffix('.jsonl.1'), path):
        try:
            with candidate.open() as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if cutoff <= row['at'] <= now and row.get('version', VERSION if legacy else None) == VERSION:
                            rows.append(row)
                    except (KeyError, ValueError, TypeError):
                        continue
        except OSError:
            continue
    rows.sort(key=lambda row: row['at'])
    times = [cutoff, *(row['at'] for row in rows), now]
    gap = max(b-a for a, b in zip(times, times[1:])) if rows else 0
    minutes = len({int(row['at'] // 60) for row in rows})
    errors = sum(row.get('ok') is not True for row in rows)
    complete = start is not None and now-start >= duration and minutes >= hours*60*.9 and gap <= 180
    span = now-rows[0]['at'] if rows else 0
    return {'status':'pending' if start is None else 'attention' if errors else 'passed' if complete else 'observing',
            'started':start is not None,'window_hours':hours,'observed_hours':round(span/3600,2),
            'samples':len(rows),'sampled_minutes':minutes,'failed_samples':errors,'max_gap_seconds':round(gap,1),
            'scope':'服务、调度线程、心跳、磁盘和本机备份。来源覆盖和生产环境需另行验收。'}


def record(history,result):
    path=Path(history);path.parent.mkdir(parents=True,exist_ok=True)
    os.umask(0o077)
    if path.exists() and path.stat().st_size>5*1024*1024:
        path.replace(path.with_suffix('.jsonl.1'))
    with path.open('a') as stream:stream.write(json.dumps(result,ensure_ascii=False)+'\n')


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser();parser.add_argument('--backup-root',type=Path);parser.add_argument('--url',default='http://127.0.0.1:8765/api/health');parser.add_argument('--report-only',action='store_true');parser.add_argument('--begin-observation',action='store_true');args=parser.parse_args()
    history=runtime_home()/'data'/'monitor-history.jsonl'
    if args.begin_observation:
        result=inspect(runtime_home()/'data'/'health.json',args.backup_root,args.url)
        if not result['ok']:raise SystemExit(json.dumps(result,ensure_ascii=False))
        marker=history.parent/f'commissioning-{VERSION}.json'
        with marker.open('x') as stream:json.dump({'version':VERSION,'started_at':time.time()},stream)
        print('72 小时观察期已开始，之前的维护日志保留。');return
    if args.report_only:
        print(json.dumps(observation(history),ensure_ascii=False));return
    result=inspect(runtime_home()/'data'/'health.json',args.backup_root,args.url)
    record(history,result)
    print(json.dumps(result,ensure_ascii=False))
    raise SystemExit(0 if result['ok'] else 1)

if __name__=='__main__':main()
