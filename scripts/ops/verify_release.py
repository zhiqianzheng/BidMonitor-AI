"""Verify the per-file manifest of an unpacked delivery before installation."""
import argparse
import hashlib
import json
from pathlib import Path


def verify(root):
    root=Path(root).resolve()
    manifest=json.loads((root/'RELEASE-MANIFEST.json').read_text())
    for name,expected in manifest['files'].items():
        relative=Path(name)
        if relative.is_absolute() or '..' in relative.parts or relative.suffix in ('.db','.log','.env') or 'runtime' in relative.parts:
            raise ValueError('发布清单包含不允许的路径')
        target=root/relative
        if target.is_symlink() or not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest()!=expected:
            raise ValueError('发布文件校验失败：'+name)
    return manifest['version']

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('directory',type=Path);args=parser.parse_args()
    print('发布校验通过：'+verify(args.directory))
