import unittest

from apps.workbench.bidmonitor_workbench.storage.notice_title import (
    locked_search_anchor, summarize_locked_title,
)


class LockedTitleTests(unittest.TestCase):
    def test_public_subject_and_procedure_without_the_site_or_entity(self):
        cases = {
            '兴仁市麻沙河天生桥水电站项目施工挖掘机、装载机、吊车、扒渣机等机械设备租赁询比采购公告':
                '挖掘机、装载机、吊车、扒渣机等机械设备租赁询比采购公告',
            '贵州锦麟化工有限责任公司摩天冲磷矿阻燃胶带询比采购': '阻燃胶带询比采购',
            '贵州锦麟化工有限责任公司选矿厂11月备件询比采购(二次)': '备件询比采购（二次）',
            '摩天冲磷矿11月耗材询比采购（二次）': '耗材询比采购（二次）',
            '选矿厂手持光谱仪询比采购(三次)': '手持光谱仪询比采购（三次）',
            '陌生市污水管廊一期GX6060普通标段配电柜及电缆公开招标公告': '配电柜及电缆公开招标公告',
            '医疗器械有限公司西环路新址办公家具采购项目竞争性磋商公告': '办公家具竞争性磋商公告',
            '某县第一中学实验室设备采购项目更正公告': '实验室设备更正公告',
            '星埠街道关于物业管理项目竞争性谈判的公告': '物业管理竞争性谈判公告',
            '校园变电设备采购公告': '校园变电设备采购公告',
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(summarize_locked_title(source), expected)

    def test_structured_entities_markup_and_unknown_labels(self):
        title = ('<b>图书之窗</b>为耗材之家委托办公家具频道办理 '
                 '服务器采购公告 https://unknown.example/光谱仪?产品=药品&amp;name=阀门')
        self.assertEqual(summarize_locked_title(
            title, purchaser='图书之窗', agency='耗材之家', names=('办公家具频道',)), '服务器采购公告')
        self.assertEqual(summarize_locked_title(
            'NX北极星鉴赏计划《远航之约》9C / 2026-11', category='服务', notice_type='竞争性谈判'), '服务竞争性谈判')
        self.assertEqual(summarize_locked_title(
            '长泾湾三期ZB-123', category='北极星(甲方)', notice_type='创谷采购平台'), '采购公告')
        self.assertEqual(summarize_locked_title(None), '采购公告')
        self.assertEqual(summarize_locked_title('标的前往 example.org 查询(三次)'), '采购公告（三次）')

    def test_search_fragments_cannot_exclude_a_visible_locked_match(self):
        self.assertIsNone(locked_search_anchor('贵州锦麟'))
        self.assertEqual(locked_search_anchor('采购公告'), '')
        for term in ('挖掘机', '服务器', '设备', '光谱仪', '备件'):
            self.assertEqual(locked_search_anchor(term), term)
        for source in (
            '精密机械制造有限公司2026年度甲级标段手持光谱仪采购项目竞争性谈判公告(二次采购)',
            '水泵X9、配电柜（三次）', '图书及办公耗材专项采购', '设备<b>耗</b>材采购', '阻燃胶&#x5e26;采购',
            '&lt;script&gt;物资&lt;/script&gt;预告', '技术咨询服<b>务</b>器械采购', 'NX-006',
        ):
            preview = summarize_locked_title(source, category='货物', notice_type='招标公告')
            for start in range(len(preview)):
                for end in range(start + 1, len(preview) + 1):
                    query = preview[start:end]
                    with self.subTest(source=source, query=query):
                        anchor = locked_search_anchor(query)
                        self.assertIsNotNone(anchor)
                        self.assertIn(anchor, source)
                        self.assertIn(anchor, query)
