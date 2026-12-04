import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from apps.workbench.bidmonitor_workbench.alerts import AlertService, pause_restored_alerts
from apps.workbench.bidmonitor_workbench.alerts_providers import AlertDeliveryUncertain, AlertProviderError
from apps.workbench.bidmonitor_workbench.storage.workbench import ConflictError, WorkbenchStore


class LocalProvider:
    def __init__(self):
        self.observed = []
        self.sent = []
        self.actions = {}
        self.disabled = set()

    def ready(self, channel):
        return channel not in self.disabled

    def analyze(self, **values):
        self.observed.append(values)
        return ('排水' not in values['title'], '符合采购条件，见采购交易网站 https://origin.example.org/abc')

    def deliver(self, **values):
        self.sent.append(values)
        failure = self.actions.get(values['channel'])
        if failure:
            raise failure


class AlertPipelineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'alerts.db'
        self.writer = WorkbenchStore(self.path.with_name('bids.db'))
        self.library = WorkbenchStore(self.writer.db_path, read_only=True)
        self.provider = LocalProvider()
        self.service = AlertService(self.library, self.path, self.provider)
        self.addCleanup(self.service.stop)

    def save(self, name='业务组', key=None, **extra):
        values = dict(name=name, enabled=True, include_words=['AI', '泵'], exclude_words=['租赁'],
                      ai_prompt='', channels={'email': 'test@example.org'})
        if key is not None:
            values['revision'] = next(r['revision'] for r in self.service.list_contacts() if r['id'] == key)
        return self.service.save_contact(key, values | extra)

    def add(self, title, content='', source='采购交易网站', source_id=None):
        return self.writer.upsert_project({'title': title, 'source': source,
                                           'url': 'https://origin.example.org/' + os.urandom(5).hex(),
                                           'content': content}, source_id=source_id)[0]

    def drain(self):
        while self.service._scan():
            pass
        while (event := self.service._claim()) is not None:
            self.service._process(event)

    def test_independent_contacts_public_projection_keyword_preview_and_ai_gate(self):
        with self.writer.connection() as db:
            db.execute("INSERT INTO workbench_sources(id,search_name) VALUES('secondary','别名交易中心')")
        old = self.add('历史水泵采购公告')
        self.save(ai_prompt='工业设备', channels={'wechat': 'operator1', 'email': 'test@example.org'})
        self.save('医疗组', include_words=['医疗'], channels={'sms': '+8613800002000'})
        accepted = self.add('采购交易网站 ＡＩ 程控设备采购公告', '别名交易中心 https://origin.example.org/正文', source_id='secondary')
        self.add('消防水泵采购公告', '租赁')
        rejected = self.add('排水泵采购公告', '排水设备采购要求')
        medical = self.add('医疗设备采购公告')
        self.add('医疗设备中标结果公告')
        preview = self.service.preview({'include_words': ['ai', '泵'], 'exclude_words': ['租赁'], 'ai_prompt': '工业类'})
        self.assertTrue(preview['ai_requested'])
        self.assertEqual({r['project_id'] for r in preview['items']}, {old, accepted, rejected})
        self.assertFalse(self.provider.sent or self.provider.observed)
        self.drain()
        self.assertEqual({r['project_id'] for r in self.provider.sent}, {accepted, medical})
        self.assertEqual(sorted(r['channel'] for r in self.provider.sent), ['email', 'sms', 'wechat'])
        self.assertEqual(len(self.provider.observed), 2)
        for secret in ('origin.example.org', '采购交易网站', '别名交易中心'):
            self.assertNotIn(secret, str(self.provider.sent) + str(self.provider.observed) + str(self.service.events()))
        self.assertEqual({e['status'] for e in self.service.events() if e['channel'] == 'ai'}, {'matched', 'filtered'})
        self.assertFalse({old, rejected} & {r['project_id'] for r in self.provider.sent})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_fetched_article_exclusions_apply_before_ai_and_are_not_stored(self):
        self.save(ai_prompt='购买设备')
        project = self.add('水泵采购项目公告')
        with patch('apps.workbench.bidmonitor_workbench.alert_evidence.additional_ai_content',
                   return_value='招标内容为租赁服务') as fetch:
            self.service.preview({'include_words': ['水泵']})
            fetch.assert_not_called()
            self.drain()
            fetch.assert_called_once()
        self.assertFalse(self.provider.sent or self.provider.observed)
        self.assertEqual(self.service.events()[0]['status'], 'filtered')
        self.assertEqual(self.writer.project(project)['content'], '')

    def test_named_buyer_rules_match_internal_evidence_and_send_only_the_locked_title(self):
        buyer = '贵州锦麟化工有限责任公司'
        title = buyer + '摩天冲磷矿阻燃胶带询比采购(三次)'
        rules = dict(include_words=[buyer], exclude_words=[], ai_prompt='关注该单位采购')
        self.save(**rules)
        self.save('短信订阅', include_words=[buyer], channels={'sms': '+8613800002000'})
        project = self.writer.upsert_project(dict(
            title=title, source='采购交易网站', purchaser=buyer, category='货物',
            url='https://origin.example.org/notice/1', content='采购物资，交货时间待定',
            published_at='2026-12-01'))[0]

        preview = self.service.preview(rules)
        self.assertEqual(preview['items'][0]['title'], title)
        self.assertEqual(preview['items'][0]['matched_words'], [buyer])
        self.assertTrue(self.service.review_sample(project, rules)['matched'])
        self.assertTrue(self.service._scan())
        # A retry may contain the unmodified title written by an earlier release.
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE alert_events SET title=?', (title,))
        self.drain()

        self.assertEqual([r['title'] for r in self.provider.observed], [title, title])
        self.assertCountEqual([r['channel'] for r in self.provider.sent], ['sms', 'email'])
        for delivery in self.provider.sent:
            self.assertEqual(delivery['title'], '阻燃胶带询比采购（三次）')
            self.assertEqual(delivery['project_id'], project)
            self.assertIn('2026-12-01', delivery['message'])
            for hidden in (buyer, '摩天冲', '采购交易网站', 'origin.example.org'):
                self.assertNotIn(hidden, str(delivery))

    def test_redaction_labels_are_never_used_as_positive_or_negative_keywords(self):
        self.save(name='仅关注链接', include_words=['链接'])
        self.save(name='设备预警', include_words=['水泵'], exclude_words=['来源'])
        notice = self.add('采购交易网站 消防水泵采购公告', '详见 https://origin.example.org/item')
        self.assertEqual(self.service.preview({'include_words': ['来源', '链接']})['matched'], 0)
        self.drain()
        self.assertEqual([r['project_id'] for r in self.provider.sent], [notice])
        self.assertEqual([r['contact_name'] for r in self.service.events()], ['设备预警'])

    def test_manual_review_uses_worker_evidence_without_queuing_or_sending(self):
        rules = dict(include_words=['泵'], exclude_words=['租赁'], ai_prompt='采购工业设备')
        self.save(**rules)
        accepted = self.add('采购交易网站 消防水泵采购公告')
        excluded = self.add('消防水泵租赁公告')
        irrelevant = self.add('办公设备采购公告')
        rejected = self.add('排水泵采购公告', '排水设备采购要求')
        with patch('apps.workbench.bidmonitor_workbench.alert_evidence.additional_ai_content',
                   return_value='需要购买符合压力要求的设备') as fetch:
            result = self.service.review_sample(accepted, rules)
            self.assertTrue(result['matched'])
            self.assertEqual(result['stage'], 'ai')
            self.assertNotIn('origin.example.org', result['reason'])
            self.assertNotIn('采购交易网站', result['reason'])
            self.assertEqual(self.provider.observed[0]['content'], '需要购买符合压力要求的设备')
            self.assertNotIn('采购交易网站', self.provider.observed[0]['title'])
            for project, reason in ((excluded, '命中排除词'), (irrelevant, '未命中关注词')):
                result = self.service.review_sample(project, rules)
                self.assertFalse(result['matched'])
                self.assertEqual(result['stage'], 'keywords')
                self.assertEqual(result['reason'], reason)
            result = self.service.review_sample(rejected, rules)
            self.assertFalse(result['matched'])
            self.assertEqual(result['stage'], 'ai')
            fetch.assert_called_once()
            self.assertFalse(self.service.events() or self.provider.sent)
            sample_calls = list(self.provider.observed)
            self.drain()
            self.assertCountEqual(sample_calls, self.provider.observed[len(sample_calls):])
        self.assertEqual([item['project_id'] for item in self.provider.sent], [accepted])

    def test_manual_review_rejects_invalid_input_and_fetched_exclusions_without_ai(self):
        project = self.add('水泵项目采购公告')
        hidden = self.add('水泵设备中标结果公告')
        rules = dict(include_words=['水泵'], exclude_words=['租赁'], ai_prompt='采购设备')
        for invalid in ({'include_words': []}, {'ai_prompt': '  '}, {'ai_prompt': '泵' * 1001}):
            with self.assertRaises(ValueError):
                self.service.review_sample(project, rules | invalid)
        for key in (hidden, 'missing'):
            with self.assertRaises(KeyError):
                self.service.review_sample(key, rules)
        with patch('apps.workbench.bidmonitor_workbench.alert_evidence.additional_ai_content',
                   return_value='招标内容为租赁服务') as fetch:
            self.provider.disabled.add('ai')
            with self.assertRaises(AlertProviderError):
                self.service.review_sample(project, rules)
            fetch.assert_not_called()
            self.provider.disabled.clear()
            result = self.service.review_sample(project, rules)
            self.assertFalse(result['matched'])
            self.assertEqual(result['stage'], 'keywords')
            fetch.assert_called_once()
        self.assertFalse(self.provider.observed or self.provider.sent or self.service.events())
        self.assertEqual(self.writer.project(project)['content'], '')

    def test_same_notice_uses_each_contacts_ai_criteria_and_addresses(self):
        accepted = self.save(ai_prompt='采购机械设备', channels={'email': 'one@example.org', 'wechat': 'operator'})
        rejected = self.save(name='软件组', ai_prompt='采购软件')
        retrying = self.save(name='待复核组', ai_prompt='采购医疗设备')
        direct = self.save(name='物资组', channels={'email': 'two@example.org'})
        project = self.add('水泵设备采购公告', '采购机械设备')

        def analyze(title, content, criteria):
            if criteria == '采购医疗设备':
                raise AlertProviderError('无效的模型答复')
            return criteria in content, '已检查采购范围'

        self.provider.analyze = analyze
        self.drain()
        self.assertCountEqual([(r['channel'], r['target'], r['project_id']) for r in self.provider.sent], [
            ('email', 'one@example.org', project), ('wechat', 'operator', project), ('email', 'two@example.org', project)])
        results = {(e['contact_id'], e['channel']): e['status'] for e in self.service.events()}
        self.assertEqual(results, {(accepted['id'], 'ai'): 'matched', (accepted['id'], 'email'): 'sent',
                                   (accepted['id'], 'wechat'): 'sent', (rejected['id'], 'ai'): 'filtered',
                                   (retrying['id'], 'ai'): 'retrying', (direct['id'], 'email'): 'sent'})

    def test_unavailable_notice_library_before_submission_can_safely_retry(self):
        self.save()
        project = self.add('水泵采购公告')
        self.service._scan()
        event = self.service._claim()
        with patch.object(self.library, 'connection', side_effect=sqlite3.OperationalError('暂不可用')):
            self.service._process(event)
        self.assertFalse(self.provider.sent)
        self.assertEqual(self.service.events()[0]['status'], 'retrying')
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE alert_events SET next_at=0')
        self.drain()
        self.assertEqual([r['project_id'] for r in self.provider.sent], [project])
        self.assertEqual(self.service.events()[0]['attempts'], 2)

    def test_recovery_preserves_watermarks_and_never_retries_an_ambiguous_delivery(self):
        self.save(channels={'email': 'test@example.org', 'voice': '+8613800002000', 'wechat': 'operator1'})
        self.provider.actions = {'email': AlertProviderError('connection refused'), 'voice': AlertDeliveryUncertain('lost reply')}
        notice = self.add('污水泵采购公告')
        self.drain()
        statuses = {e['channel']: e['status'] for e in self.service.events()}
        self.assertEqual(statuses, {'email': 'retrying', 'voice': 'uncertain', 'wechat': 'sent'})
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE alert_events SET next_at=0')
        self.service = AlertService(self.library, self.path, self.provider)
        self.provider.actions.clear()
        self.drain()
        calls = [(r['project_id'], r['channel']) for r in self.provider.sent]
        self.assertCountEqual(calls, [(notice, 'email'), (notice, 'email'), (notice, 'voice'), (notice, 'wechat')])

        # The process can die after service acceptance but before recording success.
        self.add('水泵第二批采购公告')
        self.service._scan()
        claimed = self.service._claim()
        self.service._recover_claims()
        self.assertEqual(next(e['status'] for e in self.service.events() if e['id'] == claimed['id']), 'uncertain')
        self.drain()
        self.assertFalse(any(r['channel'] == claimed['channel'] and r['project_id'] == claimed['project_id']
                             for r in self.provider.sent))

    def test_edit_disable_and_restore_do_not_replay_old_notices(self):
        saved = self.save()
        self.add('历史水泵采购公告')
        self.service._scan()
        held = self.service._claim()
        self.save(key=saved['id'], enabled=False)
        with self.assertRaises(ConflictError):
            self.save(key=saved['id'], revision=saved['revision'])
        with self.assertRaises(ConflictError):
            self.service.delete_contact(saved['id'], saved['revision'])
        self.service._process(held)
        self.assertFalse(self.provider.sent)
        self.add('停用期间水泵采购公告')
        self.save(key=saved['id'], channels={'wechat': 'second'})
        expected = self.add('新规则水泵采购公告')
        self.drain()
        self.assertEqual([r['project_id'] for r in self.provider.sent], [expected])

        self.add('快照旧水泵采购公告')
        self.service._scan()
        with sqlite3.connect(self.path) as db:
            pause_restored_alerts(db)
        self.assertFalse(self.service.list_contacts()[0]['enabled'])
        self.save(key=saved['id'])
        self.drain()
        self.assertEqual(len(self.provider.sent), 1)
        self.service.delete_contact(saved['id'], self.service.list_contacts()[0]['revision'])
        self.assertFalse(self.service.list_contacts() or self.service.events())
        self.assertNotEqual(self.save()['id'], saved['id'])

    def test_outbound_must_be_ready_and_stopped_drafts_never_send(self):
        self.provider.disabled.update(('sms', 'ai'))
        with self.assertRaises(ValueError):
            self.save(ai_prompt='相关物资')
        with self.assertRaises(ValueError):
            self.save(channels={'sms': '+8613800002000'})
        with self.assertRaises(ValueError):
            self.save(channels={'wechat': '@all'})
        self.save(enabled=False, ai_prompt='相关物资', include_words=[], channels={})
        self.add('水泵采购公告')
        self.drain()
        self.assertFalse(self.service.events() or self.provider.sent)
        with self.assertRaises(ValueError):
            AlertService(self.library, Path(self.writer.db_path), self.provider)

    def test_late_ai_verdict_cannot_enqueue_after_delete_or_disable(self):
        saved = self.save(ai_prompt='采购设备')
        self.add('消防水泵采购公告', '工程设备采购')
        self.service._scan()
        event = self.service._claim()
        def disable_during_analysis(**_):
            self.save(key=saved['id'], enabled=False)
            return True, '符合规则'
        self.provider.analyze = disable_during_analysis
        self.service._process(event)
        self.assertEqual([e['status'] for e in self.service.events()], ['cancelled'])
        self.assertFalse(self.provider.sent)
        self.save(key=saved['id'], ai_prompt='采购设备')
        self.add('消防水泵采购第二标段', '工程设备采购')
        self.service._scan()
        event = self.service._claim()
        self.service.delete_contact(saved['id'], self.service.list_contacts()[0]['revision'])
        self.save()
        self.service._process(event)
        self.assertFalse(self.service.events() or self.provider.sent)

    def test_retried_creation_is_atomic_and_a_deleted_subscription_cannot_return(self):
        token = str(uuid4())
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: self.save(create_key=token), range(4)))
        original = replies[0]
        self.assertTrue(all(reply == original for reply in replies))
        self.assertEqual(len(self.service.list_contacts()), 1)
        with self.assertRaises(ConflictError):
            self.save(name='别的用户', create_key=token)

        self.save(key=original['id'], name='新名称')
        with self.assertRaises(ConflictError):
            self.save(create_key=token)
        self.add('旧用户水泵采购公告')
        self.service._scan()
        old_event = self.service._claim()
        self.service.delete_contact(original['id'], 2)
        with self.assertRaises(ConflictError):
            self.save(create_key=token)
        new = self.save(create_key=str(uuid4()))
        self.assertGreater(new['id'], original['id'])
        with self.assertRaises(KeyError):
            self.service.save_contact(original['id'], original)
        self.add('新用户水泵采购公告')
        self.service._scan()
        new_event = self.service._claim()
        self.assertGreater(new_event['id'], old_event['id'])
        self.service._process(old_event)
        self.assertFalse(self.provider.sent)
        self.assertEqual(self.service.events()[0]['status'], 'processing')
        self.service._process(new_event)
        self.assertEqual(len(self.provider.sent), 1)

        with sqlite3.connect(self.path) as db:
            pause_restored_alerts(db)
        self.assertFalse(self.service.list_contacts()[0]['enabled'])

    def test_two_workers_share_one_owner_and_restart_without_duplicates(self):
        contact = self.save()
        other = AlertService(self.library, self.path, self.provider)
        self.addCleanup(other.stop)
        self.service.start()
        other.start()
        self.add('第一份水泵采购公告')
        self.service._wake.set()
        other._wake.set()
        end = time.monotonic() + 8
        while time.monotonic() < end and not any(e['status'] == 'sent' for e in self.service.events()):
            threading.Event().wait(.05)
        self.service.stop()
        other.stop()
        self.assertEqual(len(self.provider.sent), 1)
        self.assertEqual(self.service.list_contacts()[0]['id'], contact['id'])
