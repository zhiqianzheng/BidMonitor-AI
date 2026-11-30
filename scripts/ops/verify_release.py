"""Check the complete file inventory and hashes of an unpacked release."""
import argparse
import hashlib
import json
import os
import re
import stat
from pathlib import Path


MANIFEST = 'RELEASE-MANIFEST.json'


def verified_manifest(root):
    root = Path(root).resolve()
    index = root / MANIFEST
    if not stat.S_ISREG(index.lstat().st_mode):
        raise ValueError('发布清单必须是普通文件')
    manifest = json.loads(index.read_text(encoding='utf-8'))
    version = manifest.get('version')
    files = manifest.get('files')
    if not isinstance(version, str) or not re.fullmatch(r'[0-9][0-9A-Za-z._+-]*', version):
        raise ValueError('发布版本号无效')
    if not isinstance(files, dict) or not files:
        raise ValueError('发布清单缺少文件')
    expected_dirs = {Path('.')}
    for name, digest in files.items():
        relative = Path(name)
        if (relative.is_absolute() or not relative.parts or relative.as_posix() != name
                or '..' in relative.parts or relative.suffix in ('.db', '.log', '.env')
                or 'runtime' in relative.parts or name == MANIFEST):
            raise ValueError('发布清单包含不允许的路径')
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise ValueError('发布清单哈希无效：' + name)
        expected_dirs.update(relative.parents)

    seen = set()
    for directory, dirs, names in os.walk(root):
        parent = Path(directory)
        for entry in dirs:
            path = parent / entry
            if path.is_symlink() or path.relative_to(root) not in expected_dirs:
                raise ValueError('发布目录未通过清单校验：' + str(path.relative_to(root)))
        for entry in names:
            path = parent / entry
            name = path.relative_to(root).as_posix()
            if name == MANIFEST:
                continue
            if name not in files or not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError('发布文件未通过清单校验：' + name)
            with path.open('rb') as source:
                digest = hashlib.file_digest(source, 'sha256').hexdigest()
            if digest != files[name]:
                raise ValueError('发布文件校验失败：' + name)
            seen.add(name)
    missing = files.keys() - seen
    if missing:
        raise ValueError('缺少发布文件：' + min(missing))
    return manifest


def verify(root):
    return verified_manifest(root)['version']


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    print('发布校验通过：' + verify(args.directory))
