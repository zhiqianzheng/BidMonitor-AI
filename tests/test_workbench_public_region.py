import unittest

from apps.workbench.bidmonitor_workbench.storage.public_region import (
    common_platform_location, platform_location, public_region, source_platform_location,
)


class PublicRegionTests(unittest.TestCase):
    def test_geographical_labels(self):
        for label, expected in (
            ('安徽 / 池州', '安徽省池州市'), ('池州市', '安徽省池州市'),
            ('安徽省池州市贵池区', '安徽省池州市'), ('吉林', '吉林省'),
            ('吉林市', '吉林省吉林市'), ('北京市海淀区', '北京市'),
            ('内蒙古 / 阿拉善盟', '内蒙古自治区阿拉善盟'),
            ('广西', '广西壮族自治区'), ('香港', '香港特别行政区'),
            ('朝阳区', ''), ('待核实', ''), ('全国', ''),
        ):
            with self.subTest(label=label):
                self.assertEqual(public_region(label), expected)

    def test_registered_host_precedes_display_name(self):
        self.assertEqual(platform_location('亿川项目咨询集团有限公司', 'http://www.0566yc.com/', '待核实'),
                         '安徽省池州市')
        self.assertEqual(platform_location('亿川项目咨询集团有限公司', 'https://0566yc.com.example/', ''), '')

    def test_geographic_government_platform_can_refine_consistent_source_area(self):
        self.assertEqual(platform_location('荆州市电子招投标交易平台', '', '湖北'), '湖北省荆州市')
        self.assertEqual(platform_location('全国公共资源交易平台（安徽省·池州市）', ''), '安徽省池州市')
        self.assertEqual(platform_location('荆州市电子招投标交易平台', '', '湖南'), '')
        self.assertEqual(platform_location('北京政府采购网', '', '北京'), '北京市')

    def test_no_location_inference_from_a_company_notice_or_raw_source_text(self):
        for name in ('池州市工程咨询有限公司', '安徽省财政局关于某项目的公告', '采购代理交易网站'):
            self.assertEqual(platform_location(name, ''), '')
        self.assertEqual(platform_location('某公司', '', '亿川项目咨询集团有限公司'), '')

    def test_coverage_and_guessed_geography_are_not_published_as_platform_locations(self):
        source = dict(name='安徽设备采购服务有限公司', url='https://example.org/', province='安徽')
        self.assertEqual(source_platform_location(source | dict(census_imported_at='2026-11-16')), '')
        self.assertEqual(source_platform_location(source | dict(auto_discovered=True)), '')
        self.assertEqual(source_platform_location(source | dict(census_imported_at='2026-11-16'), source), '安徽省')
        self.assertEqual(source_platform_location(source | dict(adapter='national')), '')
        self.assertEqual(source_platform_location(source | dict(census_imported_at='t', directory_province='广东')), '广东省')
        self.assertEqual(source_platform_location(source | dict(name='池州市公共资源交易中心', directory_province='广东')), '')

    def test_multiple_source_entries_share_the_most_specific_consistent_location(self):
        self.assertEqual(common_platform_location(('', '安徽', '池州')), '安徽省池州市')
        self.assertEqual(common_platform_location(('池州市', '合肥')), '安徽省')
        self.assertEqual(common_platform_location(('池州市', '黄冈市')), '')
