"""Read-only business acceptance; passwords are read from a file, never printed."""
import argparse
import concurrent.futures
import json
import math
import os
import platform
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit
import httpx


def run(base,username,password_file):
    target=urlsplit(base)
    local=target.scheme=='http' and target.hostname in ('127.0.0.1','::1','localhost')
    if (not local and target.scheme!='https') or not target.hostname or target.username is not None or target.query or target.fragment or target.path not in ('','/'):
        raise ValueError('验收需要 HTTPS 工作台地址或本机 HTTP 地址')
    report={'environment':{'python':platform.python_version(),'sqlite':sqlite3.sqlite_version,'logical_cpus':os.cpu_count()},'checks':[]}
    with httpx.Client(base_url=base,timeout=45,trust_env=False) as client:
        health=client.get('/api/health')
        health.raise_for_status()
        state=health.json()
        if state.get('app')!='bidmonitor-workbench' or state.get('ready') is not True:
            raise RuntimeError('目标工作台未就绪')
        report.update(version=state['version'],deployment=state.get('deployment','unspecified'))
        response=client.get('/api/projects?limit=1')
        if response.status_code != 401:
            raise RuntimeError('Anonymous business access must be denied')
        report['anonymous_business_access']=response.status_code
        response=client.post('/api/auth/login',json={'username':username,'password':Path(password_file).read_text().strip()})
        response.raise_for_status()
        csrf=response.json()['csrf']
        # The optional loopback benchmark is HTTP; keep the production cookie Secure
        # and explicitly attach its token only to this operator-chosen local client.
        if local:
            token=client.cookies.get('bidmonitor_session')
            client.headers['Cookie']='bidmonitor_session='+token
        try:
            for path in ['/api/meta?compact=true&include_sources=false','/api/projects?limit=20','/api/projects?q=服务器&limit=20','/api/sources?summary=true','/api/collection/status','/api/admin/health']:
                started=time.perf_counter();response=client.get(path);response.raise_for_status()
                data=response.json()
                row={'path':path,'status':response.status_code,'seconds':round(time.perf_counter()-started,4),
                     'wire_bytes':int(response.headers.get('content-length','0')),'decoded_bytes':len(response.content)}
                if 'total' in data:row['total']=data['total']
                if 'source_configs' in data:row['embedded_sources']=len(data['source_configs'])
                if path.endswith('status'):
                    row['running']=data['collection']['running'];row['continuous']=data['schedule']['continuous']
                report['checks'].append(row)
            def search(_):
                start=time.perf_counter();result=client.get('/api/projects?limit=20');result.raise_for_status()
                if not result.json()['items']:
                    raise RuntimeError('Search returned no real records')
                return time.perf_counter()-start
            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
                values=sorted(pool.map(search,range(30)))
            report['concurrent_search']={'concurrency':10,'requests':len(values),'p50_seconds':round(values[len(values)//2],4),
                                         'p95_seconds':round(values[math.ceil(.95*len(values))-1],4),'max_seconds':round(max(values),4),'errors':0}
            report['request_limits']='Authenticated admin benchmark; no business writes or source collection requests issued.'
            if report['checks'][0]['seconds'] >= 2:
                raise RuntimeError('Metadata initialization exceeds 2 seconds')
            if report['checks'][1]['seconds'] >= 1:
                raise RuntimeError('Search exceeds 1 second')
            if report['concurrent_search']['p95_seconds'] >= 2:
                raise RuntimeError('Concurrent search P95 exceeds 2 seconds')
            report['performance_gate']='passed'
        finally:
            client.post('/api/auth/logout',headers={'X-CSRF-Token':csrf},json={}).raise_for_status()
    return report

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--base-url',required=True);p.add_argument('--username',default='admin');p.add_argument('--password-file',type=Path,required=True);p.add_argument('--output',type=Path,required=True);args=p.parse_args()
    report=run(args.base_url,args.username,args.password_file)
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False,indent=2))
