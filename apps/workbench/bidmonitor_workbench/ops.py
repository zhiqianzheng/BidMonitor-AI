"""Local liveness, heartbeat and backup monitoring; no external messages sent."""
import argparse
import json
import os
import time
import urllib.request
from pathlib import Path
from .paths import runtime_home


def inspect(heartbeat,backup_root=None,url='http://127.0.0.1:8765/api/health'):
    problems=[]
    try:
        with urllib.request.urlopen(url,timeout=5) as response:
            if json.load(response).get('app')!='bidmonitor-workbench':problems.append('健康接口应用标识错误')
    except Exception:problems.append('健康接口无法访问')
    data={}
    try:
        data=json.loads(Path(heartbeat).read_text())
        if time.time()-data['at']>120:problems.append('后台心跳超过 120 秒未更新')
        if data['disk_free_bytes']<1024**3:problems.append('剩余磁盘不足 1 GB')
        if data.get('collection_stalled'):problems.append('采集进度超过 20 分钟未推进')
    except (OSError,ValueError,KeyError):problems.append('后台心跳缺失或损坏')
    if backup_root:
        manifests=list(Path(backup_root).glob('snapshot-*/manifest.json'))
        if not manifests or time.time()-max(p.stat().st_mtime for p in manifests)>26*3600:
            problems.append('没有 26 小时内的完整备份')
    return {'ok':not problems,'problems':problems,'at':time.time()}


def observation(history,hours=72,now=None):
    now=time.time() if now is None else now
    rows=[]
    path=Path(history)
    cutoff=now-hours*3600
    started=False
    try:
        from .version import VERSION
        marker=json.loads((path.parent/'commissioning.json').read_text())
        started=marker['version']==VERSION
        if started:cutoff=max(cutoff,float(marker['started_at']))
    except (OSError,ValueError,KeyError,TypeError):pass
    for candidate in (path.with_suffix('.jsonl.1'),path):
        try:
            for line in candidate.read_text().splitlines():
                try:
                    row=json.loads(line)
                    if cutoff<=row['at']<=now:rows.append(row)
                except (ValueError,KeyError,TypeError):continue
        except OSError:pass
    rows.sort(key=lambda row:row['at'])
    span=now-rows[0]['at'] if rows else 0
    gaps=[b['at']-a['at'] for a,b in zip(rows,rows[1:])]
    if rows:gaps.append(now-rows[-1]['at'])
    errors=sum(not row.get('ok',False) for row in rows)
    complete=started and span>=hours*3600-120 and len(rows)>=hours*60*.9 and max(gaps,default=0)<=180
    return {'status':'pending' if not started else 'attention' if errors else 'passed' if complete else 'observing','started':started,
            'window_hours':hours,'observed_hours':round(span/3600,2),'samples':len(rows),
            'failed_samples':errors,'max_gap_seconds':round(max(gaps,default=0),1),
            'scope':'服务、心跳、磁盘和备份；来源数据质量需单独验收'}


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
        from .version import VERSION
        marker=history.parent/'commissioning.json'
        with marker.open('x') as stream:json.dump({'version':VERSION,'started_at':time.time()},stream)
        print('72 小时观察期已开始，之前的维护日志保留。');return
    if args.report_only:
        print(json.dumps(observation(history),ensure_ascii=False));return
    result=inspect(runtime_home()/'data'/'health.json',args.backup_root,args.url)
    record(history,result)
    print(json.dumps(result,ensure_ascii=False))
    raise SystemExit(0 if result['ok'] else 1)

if __name__=='__main__':main()
