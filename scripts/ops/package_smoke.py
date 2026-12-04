"""Exercise an unpacked delivery in an isolated empty instance, never production data."""
import argparse
import json
import os
import secrets
import socket
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
import httpx


def run(archive,python):
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix='bidmonitor-package-smoke-') as temporary:
        root=Path(temporary)
        with tarfile.open(archive) as package:package.extractall(root/'unpacked',filter='data')
        release=next((root/'unpacked').iterdir())
        subprocess.run([str(python),str(release/'scripts/ops/verify_release.py'),str(release)],check=True,capture_output=True,text=True)
        env={k:v for k,v in os.environ.items() if not k.startswith('BIDMONITOR_')}
        env.update(BIDMONITOR_WORKBENCH_HOME=str(root/'private'),BIDMONITOR_SECURITY_DB=str(root/'private/data/security.db'),BIDMONITOR_COOKIE_SECURE='0',PYTHONPATH=str(release),PYTHONDONTWRITEBYTECODE='1')
        password=secrets.token_urlsafe(24);secret=root/'password.txt';secret.write_text(password)
        def manage(*args):subprocess.run([str(python),'-m','apps.workbench.bidmonitor_workbench.manage',*args],cwd=release,env=env,check=True,capture_output=True,text=True)
        manage('migrate');manage('init-admin','--username','smokeadmin','--password-file',str(secret))
        with socket.socket() as port_socket:
            port_socket.bind(('127.0.0.1',0));port=port_socket.getsockname()[1]
        with (root/'server.log').open('w') as log:
            process=subprocess.Popen([str(python),'run_workbench.py','--no-browser','--port',str(port)],cwd=release,env=env,stdout=log,stderr=log)
            try:
                with httpx.Client(base_url=f'http://127.0.0.1:{port}',timeout=10,trust_env=False) as client:
                    for _ in range(40):
                        try:
                            response=client.get('/api/health')
                            if response.status_code==200:break
                        except httpx.HTTPError:pass
                        if process.poll() is not None:raise RuntimeError('Packaged server exited')
                        time.sleep(.25)
                    else:raise RuntimeError('Packaged server did not become ready')
                    assert client.get('/api/projects').status_code==401
                    result=client.post('/api/auth/login',json={'username':'smokeadmin','password':password});result.raise_for_status()
                    csrf=result.json()['csrf']
                    metadata=client.get('/api/meta?include_sources=false');metadata.raise_for_status()
                    assert metadata.json()['projects']==0
                    assert not metadata.json()['source_configs']
                    assert client.get('/api/admin/users').status_code==200
                    alerts = client.get('/api/admin/alerts')
                    alerts.raise_for_status()
                    assert alerts.json()['contacts'] == [] and alerts.json()['outbound_enabled'] is False
                    assert client.post('/api/auth/logout',headers={'X-CSRF-Token':csrf}).status_code==200
                    assert client.get('/api/projects').status_code==401
                    return {'unpacked_manifest':True,'fresh_database':True,'anonymous_denied':True,'login':True,'metadata':True,'accounts':True,'alerts':True,'logout':True,'business_records_inserted':0}
            finally:
                process.terminate()
                try:process.wait(timeout=15)
                except subprocess.TimeoutExpired:process.kill();process.wait()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--archive',type=Path,required=True);parser.add_argument('--python',type=Path,required=True);parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    result=run(args.archive.resolve(),args.python.absolute());args.output.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
