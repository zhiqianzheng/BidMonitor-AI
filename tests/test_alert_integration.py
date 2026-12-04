import os
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.workbench.bidmonitor_workbench.alerts import AlertService
from apps.workbench.bidmonitor_workbench.alert_api import alert_router
from apps.workbench.bidmonitor_workbench.alerts_providers import AlertProviderError
from apps.workbench.bidmonitor_workbench.alert_evidence import additional_ai_content
from apps.workbench.bidmonitor_workbench.collectors.feeds import FeedUnavailable
from apps.workbench.bidmonitor_workbench.api import create_app
from apps.workbench.bidmonitor_workbench.manage import backup, restore, verify_snapshot
from apps.workbench.bidmonitor_workbench.ops import recent_backup
from apps.workbench.bidmonitor_workbench.security import SecurityStore
from apps.workbench.bidmonitor_workbench.storage.workbench import WorkbenchStore


class AlertIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = WorkbenchStore(self.root / 'bids.db')
        self.accounts = SecurityStore(self.root / 'security.db')

    def test_admin_can_preview_and_manage_contacts_on_a_read_only_library(self):
        password = 'integration-test-password'
        for name, role in [('owner', 'admin'), ('reader', 'viewer'), ('staff', 'member')]:
            self.accounts.create_user(name, password, role)
        self.store.upsert_project({'title': '测试园区设备采购公告', 'source': '样例采购平台',
                                   'url': 'https://source.example.org/bid/1'})
        secret_site = 'source.example.org'
        with patch.dict(os.environ, {'BIDMONITOR_ALERTS_OUTBOUND':'0'}):
            app = create_app(self.store.db_path, security=self.accounts, library_read_only=True)
        base = '/api/admin/alerts'
        with TestClient(app, base_url='https://testserver') as client:
            def login(username):
                reply = client.post('/api/auth/login', json={'username':username, 'password':password})
                self.assertEqual(reply.status_code, 200)
                return {'X-CSRF-Token':reply.json()['csrf']}

            self.assertEqual(client.get(base).status_code, 401)
            payload = dict(create_key=str(uuid.uuid4()), name='业务联系人', include_words=['设备'],
                           channels={'email':'recipient@example.org'})
            for user in ('reader', 'staff'):
                headers = login(user)
                self.assertEqual(client.get(base).status_code, 403)
                self.assertEqual(client.post(base+'/contacts', json=payload, headers=headers).status_code, 403)
                self.assertEqual(client.post(base+'/review', json={}, headers=headers).status_code, 403)
            headers = login('owner')
            self.assertFalse(client.get(base).json()['outbound_enabled'])
            self.assertEqual(client.post(base+'/contacts', json=payload).status_code, 403)
            preview = client.post(base+'/preview', json={'include_words':['设备']}, headers=headers)
            self.assertEqual(preview.json()['matched'], 1)
            self.assertNotIn(secret_site, preview.text)
            sample = {'project_id':preview.json()['items'][0]['project_id'], 'include_words':['设备'], 'ai_prompt':'设备采购'}
            self.assertEqual(client.post(base+'/review', json=sample).status_code, 403)
            self.assertEqual(client.post(base+'/review', json=sample, headers=headers).status_code, 503)
            self.assertEqual(client.get(base).json()['contacts'], [])
            reply = client.post(base+'/contacts', json=payload, headers=headers)
            self.assertEqual(reply.status_code, 201, reply.text)
            row = reply.json()
            self.assertEqual(client.post(base+'/contacts', json=payload, headers=headers).json()['id'], row['id'])
            target = f"{base}/contacts/{row['id']}"
            edit = {k:v for k,v in row.items() if k!='id'}
            self.assertEqual(client.put(target, json=edit | {'enabled':True}, headers=headers).status_code, 400)
            self.assertEqual(client.put(target, json=edit | {'name':'新名称'}, headers=headers).status_code, 200)
            self.assertEqual(client.put(target, json=edit, headers=headers).status_code, 409)
            self.assertEqual(client.delete(target, params={'revision':row['revision']}, headers=headers).status_code, 409)
            current = client.get(base).json()['contacts'][0]
            self.assertEqual(client.delete(target, params={'revision':current['revision']}, headers=headers).status_code, 200)
            self.assertEqual(client.get(base).json()['events'], [])

    def test_ai_trial_uses_real_library_projection_and_creates_no_delivery(self):
        self.accounts.create_user('owner', 'integration-test-password', 'admin')
        source = '样例采购平台'
        url = 'https://source.example.org/bids/22'
        project_id, _ = self.store.upsert_project({
            'title': f'{source} 冷链设备采购公告', 'source': source, 'url': url,
            'content': f'采购冷库压缩机与温控设备，详情见 {url}',
        })
        provider = Mock(outbound_enabled=True, fetch_public_body=False)
        provider.ready.side_effect = lambda channel: channel == 'ai'
        provider.analyze.return_value = (True, f'{source} 将采购冷库压缩机 {url}')
        with patch('apps.workbench.bidmonitor_workbench.api.AlertProviders', return_value=provider):
            app = create_app(self.store.db_path, security=self.accounts, library_read_only=True)
        base = '/api/admin/alerts'
        with TestClient(app, base_url='https://testserver') as client:
            login = client.post('/api/auth/login', json={'username':'owner', 'password':'integration-test-password'})
            headers = {'X-CSRF-Token':login.json()['csrf']}
            rule = {'include_words':['冷链'], 'exclude_words':[], 'ai_prompt':'是否采购冷库设备？'}
            preview = client.post(base+'/preview', json=rule, headers=headers).json()
            self.assertEqual(preview['items'][0]['project_id'], project_id)
            provider.analyze.assert_not_called()
            sample = {**rule, 'project_id':project_id}
            def review(**overrides):
                return client.post(base+'/review', json=sample | overrides, headers=headers)
            self.assertEqual(review(project_id='absent').status_code, 404)
            self.assertEqual(review(ai_prompt=' ').status_code, 400)
            self.assertEqual(review(content='客户端自行提供的正文').status_code, 422)
            excluded = review(exclude_words=['压缩机']).json()
            self.assertEqual((excluded['stage'], excluded['matched']), ('keywords', False))
            provider.analyze.assert_not_called()
            decision = review()
            self.assertEqual(decision.status_code, 200, decision.text)
            self.assertEqual((decision.json()['stage'], decision.json()['matched']), ('ai', True))
            self.assertIn('冷库压缩机', provider.analyze.call_args.kwargs['content'])
            for hidden in ('source.example.org', source):
                self.assertNotIn(hidden, decision.text)
                self.assertNotIn(hidden, str(provider.analyze.call_args))
            provider.analyze.return_value = (False, '现有证据不足')
            self.assertFalse(review().json()['matched'])
            provider.analyze.side_effect = AlertProviderError('服务端细节')
            failed = review()
            self.assertEqual(failed.status_code, 502)
            self.assertNotIn('服务端细节', failed.text)
            provider.deliver.assert_not_called()
            state = client.get(base).json()
            self.assertEqual((state['contacts'], state['events']), ([], []))

    def test_simultaneous_trials_are_bounded_and_failure_frees_a_slot(self):
        service = Mock()
        providers = Mock()
        entered = threading.Barrier(3)
        release = threading.Event()
        def slow_review(project_id, rule):
            entered.wait(timeout=5)
            release.wait(timeout=5)
            raise AlertProviderError('无有效答复')
        service.review_sample.side_effect = slow_review
        app = FastAPI()
        app.include_router(alert_router(service, providers))
        path = '/api/admin/alerts/review'
        body = {'project_id':'sample', 'include_words':['设备'], 'ai_prompt':'采购设备'}
        with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
            trials = [pool.submit(client.post, path, json=body) for _ in range(2)]
            try:
                entered.wait(timeout=5)
                self.assertEqual(client.post(path, json=body).status_code, 429)
            finally:
                release.set()
            self.assertEqual([job.result(timeout=5).status_code for job in trials], [502, 502])
            service.review_sample.side_effect = None
            service.review_sample.return_value = {'matched':True, 'reason':'设备采购', 'stage':'ai'}
            self.assertTrue(client.post(path, json=body).json()['matched'])

    def test_alert_database_backup_restores_rules_paused(self):
        class Configured:
            def ready(self, channel):
                return True
        service = AlertService(self.store, self.root/'alerts.db', Configured())
        service.save_contact(None, {'name':'值班', 'include_words':['电气'], 'channels':{'email':'alert@example.org'},
                                    'enabled':True})
        files = {name:self.root/name for name in ('bids.db','security.db','alerts.db')}
        snap = backup(self.root/'backups', files)
        manifest = verify_snapshot(snap)
        self.assertEqual(manifest['files']['alerts.db']['counts']['alert_contacts'], 1)
        self.assertTrue(recent_backup(snap.parent, snap.stat().st_mtime + 1))
        dest = restore(snap, self.root/'restored') / 'data'
        restored = AlertService(WorkbenchStore(dest/'bids.db', read_only=True), dest/'alerts.db', Configured())
        self.assertFalse(restored.list_contacts()[0]['enabled'])
        self.assertTrue(service.list_contacts()[0]['enabled'])

    def test_ai_evidence_uses_eligible_sources_and_respects_host_cooldown(self):
        source = '样例采购平台'
        url = 'https://notice.example.org/bid/17'
        with self.store.connection() as db:
            db.execute("INSERT INTO workbench_sources(id,enabled,status) VALUES('listed',0,'success')")
        key, _ = self.store.upsert_project({'title':'园区设备采购公告', 'source':source, 'url':url}, source_id='listed')
        row = self.store.project(key)
        on = SimpleNamespace(fetch_public_body=True)
        with patch('apps.workbench.bidmonitor_workbench.alert_evidence.fetch_page_response') as fetch:
            self.assertEqual(additional_ai_content(self.store, row, on), '')
            with self.store.connection() as db:
                db.execute("UPDATE workbench_sources SET enabled=1 WHERE id='listed'")
            self.assertEqual(additional_ai_content(self.store, row, SimpleNamespace(fetch_public_body=False)), '')
            fetch.assert_not_called()
            html = '<article><p>' + ('需要采购符合精度指标的机械设备。' * 12) + source + ' ' + url + '</p></article>'
            fetch.return_value = (html, url, {})
            text = additional_ai_content(self.store, row, on)
            self.assertIn('精度指标', text)
            self.assertNotIn(source, text)
            self.assertNotIn('notice.example', text)
            fetch.assert_called_once_with(url, reject_redirect=True)
            fetch.side_effect = FeedUnavailable('访问受限', 'blocked', 3600)
            self.assertEqual(additional_ai_content(self.store, row | {'url':url + 'a'}, on), '')
            self.assertEqual(additional_ai_content(self.store, row | {'url':url + 'b'}, on), '')
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.store.project(key)['content'], '')
