"""Build a content-addressed source delivery; never include runtime or credentials."""
import hashlib
import json
import os
import subprocess
import gzip
import tarfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]


def build(destination):
    import sys
    sys.path.insert(0,str(ROOT))
    from apps.workbench.bidmonitor_workbench.version import VERSION
    files=[]
    for directory in ('apps/workbench','deploy','docs','tests','scripts','.github'):
        files.extend(p for p in (ROOT/directory).rglob('*') if p.is_file() and not p.is_symlink() and '__pycache__' not in p.parts and (p.suffix in ('.py','.txt','.md','.json','.in','.lock','.service','.timer','.example','.css','.js','.html','.yml','.yaml') or p.name=='Caddyfile'))
    files.extend(ROOT/p for p in ('apps/__init__.py','README.md','run_workbench.py','scripts/build_release.py'))
    manifest_path = ROOT / 'RELEASE-MANIFEST.json'
    if (ROOT / '.git').exists():
        tracked = subprocess.check_output(['git', 'ls-files', '--cached', '-z'], cwd=ROOT)
        included = {os.fsdecode(path) for path in tracked.split(b'\0') if path}
        files = [path for path in files if path.relative_to(ROOT).as_posix() in included]
    elif manifest_path.exists():
        included = json.loads(manifest_path.read_text())['files']
        files = [path for path in files if path.relative_to(ROOT).as_posix() in included]
    files=sorted(set(files))
    manifest={'version':VERSION,'files':{str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files}}
    destination=Path(destination);destination.mkdir(parents=True,exist_ok=True)
    name='BidMonitor-Enterprise-'+VERSION
    archive=destination/(name+'.tar.gz')
    with archive.open('wb') as raw, gzip.GzipFile(filename='',mode='wb',fileobj=raw,mtime=0) as compressed, tarfile.open(fileobj=compressed,mode='w') as out:
        for file in files:
            info=out.gettarinfo(str(file),arcname=name+'/'+str(file.relative_to(ROOT)))
            info.uid=info.gid=0;info.uname=info.gname='';info.mtime=0;info.mode=0o644
            with file.open('rb') as stream:out.addfile(info,stream)
        import io
        content=(json.dumps(manifest,ensure_ascii=False,sort_keys=True,indent=2)+'\n').encode()
        info=tarfile.TarInfo(name+'/RELEASE-MANIFEST.json');info.size=len(content);info.mode=0o644
        out.addfile(info,io.BytesIO(content))
    checksum=hashlib.sha256(archive.read_bytes()).hexdigest()
    (destination/(archive.name+'.sha256')).write_text(checksum+'  '+archive.name+'\n')
    return archive

if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--destination',type=Path,default=ROOT/'dist');args=parser.parse_args()
    print(build(args.destination))
