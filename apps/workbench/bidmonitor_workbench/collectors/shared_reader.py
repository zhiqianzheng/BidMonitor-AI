"""Read the catalogue and progress published by an independently running collector."""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

from .collection import filter_source_scope, load_source_catalogue, source_rows


_CGROUP_ROOT = Path('/sys/fs/cgroup')
_PROC_ROOT = Path('/proc')


def _cgroup_uptime(unit):
    try:
        uid = os.getuid()
        group = f'user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{unit}'
        members = _CGROUP_ROOT / group / 'cgroup.procs'
        pids = members.read_text().split()
        if len(pids) != 1 or not pids[0].isdecimal() or int(pids[0]) <= 0:
            return None
        pid = pids[0]
        proc = _PROC_ROOT / pid
        if f'0::/{group}' not in (proc / 'cgroup').read_text().splitlines():
            return None
        # comm may contain spaces and closing parentheses. Field 3 follows its last ')'.
        name, sep, tail = (proc / 'stat').read_text().rpartition(')')
        fields = tail.split()
        if not sep or not name.startswith(pid + ' (') or fields[0] in ('Z', 'X'):
            return None
        start_ticks = int(fields[19])  # field 22 counts ticks since boot
        elapsed = float((_PROC_ROOT / 'uptime').read_text().split()[0]) - start_ticks / os.sysconf('SC_CLK_TCK')
        if start_ticks > 0 and elapsed >= 0 and members.read_text().split() == pids:
            return int(elapsed)
    except (AttributeError, OSError, IndexError, ValueError, OverflowError):
        pass
    return None


class SharedCollectionReader:
    def __init__(self, store, heartbeat_path=None, *, user_unit=None):
        self.store = store
        self.heartbeat_path = Path(heartbeat_path or Path(store.db_path).with_name('health.json'))
        self.user_unit = user_unit
        self._catalogue = ()
        self._catalogue_expires = 0
        self._catalogue_lock = threading.Lock()

    def uptime_seconds(self):
        """Read the current collector process start, including after a service restart."""
        if not self.user_unit or '/' in self.user_unit or not self.user_unit.endswith('.service'):
            return None
        elapsed = _cgroup_uptime(self.user_unit)
        if elapsed is not None:
            return elapsed
        try:
            result = subprocess.run(
                ['systemctl', '--user', 'show', '-p', 'ActiveState', '-p', 'MainPID',
                 '-p', 'ExecMainStartTimestampMonotonic', '--', self.user_unit],
                capture_output=True, text=True, check=True, timeout=1)
            fields = dict(line.split('=', 1) for line in result.stdout.splitlines())
            if fields['ActiveState'] == 'active' and int(fields['MainPID']) > 0:
                start_us = int(fields['ExecMainStartTimestampMonotonic'])
                elapsed = time.monotonic() - start_us / 1_000_000
                if start_us > 0 and elapsed >= 0:
                    return int(elapsed)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            pass
        return None

    def _sources(self):
        # The server may discover channels while this reader stays online. Load its
        # large catalogue only when someone actually browses or filters by source.
        with self._catalogue_lock:
            if time.monotonic() >= self._catalogue_expires:
                catalogue = load_source_catalogue(self.store)
                with self.store.connection() as db:
                    registered = {r[0] for r in db.execute('SELECT id FROM workbench_sources')}
                self._catalogue = tuple(s for key, s in catalogue.items() if key in registered)
                self._catalogue_expires = time.monotonic() + 60
            return self._catalogue

    def sources(self):
        return source_rows(self.store, self._sources())

    def source_scope(self, industry='', sector=''):
        return filter_source_scope(self._sources(), industry, sector)

    def snapshot(self):
        try:
            heartbeat = json.loads(self.heartbeat_path.read_text(encoding='utf-8'))
            job = heartbeat['collection']
            if 0 <= time.time() - heartbeat['at'] <= 120 and isinstance(job.get('running'), bool):
                return job
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass
        return dict(self.store.setting('collection_last_job', {}), running=None,
                    message='暂时无法确认服务器采集状态')

    def schedule_snapshot(self):
        defaults = dict(enabled=False, continuous=False, interval_minutes=None,
                        pages_per_source=None, next_run=None, last_run=None)
        return defaults | self.store.setting('collection_schedule', {})
