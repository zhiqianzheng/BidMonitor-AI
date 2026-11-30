import tempfile
import unittest
from pathlib import Path
from apps.workbench.bidmonitor_workbench.manage import backup,restore,verify_snapshot
from apps.workbench.bidmonitor_workbench.security import SecurityStore
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore

class OperationsTests(unittest.TestCase):
    def test_backup_restore_preserves_records_and_revokes_sessions(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            store=WorkbenchStore(root/'bids.db')
            key,_=store.upsert_project({'title':'设备采购公告','url':'https://official.example/1'})
            security=SecurityStore(root/'security.db');security.create_user('admin','long-test-password-123','admin')
            session,_=security.authenticate('admin','long-test-password-123','test')
            snapshot=backup(root/'backups',{'bids.db':root/'bids.db','security.db':root/'security.db'})
            verify_snapshot(snapshot)
            restored=restore(snapshot,root/'restored')
            self.assertEqual(WorkbenchStore(restored/'data'/'bids.db').project(key)['title'],'设备采购公告')
            self.assertIsNone(SecurityStore(restored/'data'/'security.db').session(session['token']))
            with self.assertRaises(ValueError):restore(snapshot,root/'restored')

    def test_corrupt_snapshot_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            WorkbenchStore(root/'bids.db');SecurityStore(root/'security.db')
            snapshot=backup(root/'backups',{'bids.db':root/'bids.db','security.db':root/'security.db'})
            with (snapshot/'bids.db').open('ab') as stream:stream.write(b'corruption')
            with self.assertRaisesRegex(ValueError,'校验失败'):restore(snapshot,root/'should-not-exist')
            self.assertFalse((root/'should-not-exist').exists())

    def test_restore_rejects_damaged_copy_without_publishing(self):
        import shutil
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            WorkbenchStore(root/'bids.db')
            SecurityStore(root/'security.db')
            snapshot = backup(root/'backups', {name: root/name for name in ('bids.db', 'security.db')})
            destination = root/'restored'
            copyfile = shutil.copyfile

            def damaged_copy(origin, copy, **kwargs):
                self.assertFalse(destination.exists())
                copyfile(origin, copy, **kwargs)
                if origin.name == 'security.db':
                    with copy.open('ab') as stream:
                        stream.write(b'interrupted copy')

            with patch('apps.workbench.bidmonitor_workbench.manage.shutil.copyfile', side_effect=damaged_copy):
                with self.assertRaisesRegex(ValueError, '校验失败'):
                    restore(snapshot, destination)
            self.assertFalse(destination.exists())
            self.assertEqual(list(root.glob('.restore-*')), [])
            verify_snapshot(snapshot)

    def test_restore_preserves_competing_empty_directory_and_dangling_link(self):
        from unittest.mock import patch
        from apps.workbench.bidmonitor_workbench.manage import _publish_restore
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            WorkbenchStore(root/'bids.db')
            SecurityStore(root/'security.db')
            snapshot = backup(root/'backups', {name: root/name for name in ('bids.db', 'security.db')})
            destination = root/'recovered'

            def claim_then_publish(staged, target):
                target.mkdir()
                _publish_restore(staged, target)

            with patch('apps.workbench.bidmonitor_workbench.manage._publish_restore', side_effect=claim_then_publish):
                with self.assertRaisesRegex(ValueError, '禁止覆盖'):
                    restore(snapshot, destination)
            self.assertEqual(list(destination.iterdir()), [])
            self.assertEqual(list(root.glob('.restore-*')), [])
            link = root/'reserved-link'
            link.symlink_to(root/'missing-target', target_is_directory=True)
            with self.assertRaisesRegex(ValueError, '禁止覆盖'):
                restore(snapshot, link)
            self.assertTrue(link.is_symlink())
            self.assertFalse((root/'missing-target').exists())

    def test_search_index_tracks_edits_and_policy_visibility(self):
        with tempfile.TemporaryDirectory() as folder:
            store=WorkbenchStore(Path(folder)/'bids.db')
            key,_=store.upsert_project({'title':'服务器维护采购公告','url':'https://official.example/1'})
            self.assertEqual(store.search(q='服务器')['total'],1)
            store.edit_project(key,{'title':'空调设备采购公告'})
            self.assertEqual(store.search(q='服务器')['total'],0)
            self.assertEqual(store.search(q='空调设备')['total'],1)
            store.edit_project(key,{'notice_type':'中标结果'})
            self.assertEqual(store.search(q='空调设备')['total'],0)

    def test_source_counts_follow_visibility_without_losing_associations(self):
        with tempfile.TemporaryDirectory() as folder:
            store=WorkbenchStore(Path(folder)/'bids.db')
            key,_=store.upsert_project({'title':'设备采购公告','url':'https://official.example/1'})
            with store.connection() as db:
                db.execute("INSERT INTO workbench_sources(id) VALUES ('official')")
                db.execute("INSERT INTO project_sources VALUES ('official',?)",(key,))
                self.assertEqual(db.execute('SELECT stored_count FROM workbench_sources').fetchone()[0],1)
            store.edit_project(key,{'notice_type':'中标结果'})
            with store.connection() as db:
                self.assertEqual(db.execute('SELECT stored_count FROM workbench_sources').fetchone()[0],0)
                self.assertEqual(db.execute('SELECT count(*) FROM project_sources').fetchone()[0],1)

    def test_concurrent_lead_edits_do_not_overwrite_each_other(self):
        from concurrent.futures import ThreadPoolExecutor
        from apps.workbench.bidmonitor_workbench.storage.workbench import ConflictError
        with tempfile.TemporaryDirectory() as folder:
            store=WorkbenchStore(Path(folder)/'bids.db')
            key,_=store.upsert_project({'title':'设备采购公告','url':'https://official.example/1'})
            lead,_=store.create_lead(key)
            def update(stage):
                try:store.update_lead(lead,{'stage':stage},1);return 'saved'
                except ConflictError:return 'conflict'
            with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(update,['已联系','准备投标']))
            self.assertEqual(sorted(results),['conflict','saved'])
            self.assertEqual(store.project(key)['lead']['version'],2)

    def test_backup_disk_pressure_preserves_previous_snapshots(self):
        from unittest.mock import Mock,patch
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);WorkbenchStore(root/'bids.db');SecurityStore(root/'security.db')
            snapshots=root/'backups';snapshots.mkdir();marker=snapshots/'existing.txt';marker.write_text('preserve')
            with patch('apps.workbench.bidmonitor_workbench.manage.shutil.disk_usage',return_value=Mock(free=0)):
                with self.assertRaisesRegex(ValueError,'磁盘空间不足'):
                    backup(snapshots,{'bids.db':root/'bids.db','security.db':root/'security.db'})
            self.assertEqual(marker.read_text(),'preserve')
