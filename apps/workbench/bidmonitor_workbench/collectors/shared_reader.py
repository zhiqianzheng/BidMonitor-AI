"""Read the catalogue and progress published by an independently running collector."""
import json
import threading
import time
from pathlib import Path

from .collection import filter_source_scope, load_source_catalogue, source_rows


class SharedCollectionReader:
    def __init__(self, store, heartbeat_path=None):
        self.store = store
        self.heartbeat_path = Path(heartbeat_path or Path(store.db_path).with_name('health.json'))
        self._catalogue = ()
        self._catalogue_expires = 0
        self._catalogue_lock = threading.Lock()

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
