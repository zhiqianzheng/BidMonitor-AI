"""Format a source platform's registered area for public display."""
import json
import re
from pathlib import Path
from urllib.parse import urlsplit


def _region_names():
    # Prefecture-level names from the repository's geography-baseline-2023.json.
    provinces = json.loads(Path(__file__).with_name('prefectures.json').read_text(encoding='utf-8'))
    names = {}
    for province, cities in provinces.items():
        short = re.sub(r'(维吾尔自治区|壮族自治区|回族自治区|特别行政区|自治区|省|市)$', '', province)
        for city in cities:
            for label in (city, city.removesuffix('市')):
                names[label] = (province, city)
                names[province + label] = names[short + label] = (province, city)
        # The standalone '吉林' in source metadata denotes the province.
        names[province] = names[short] = (province, '')
    return names


_REGIONS = _region_names()
_SEPARATORS = re.compile(r'[\s/／,，、·＞>—-]+')
_DISTRICT = re.compile(r'[\u3400-\u9fff]{1,12}(?:区|县|旗)')
_LOCAL_PLATFORM = re.compile(
    r'(.+?)(?:人民政府(?:门户)?(?:网|网站)?|财政局|'
    r'政府采购(?:网|中心|平台|信息网|电子交易平台)|'
    r'公共资源交易(?:中心|网|平台|信息网|服务网|公共服务平台|电子服务系统)|'
    r'电子招(?:投标|标投标)交易平台|招标投标公共服务平台)'
)
_NATIONAL_PORTAL = re.compile(r'全国公共资源交易平台[（(]([^()（）]+)[)）]')
# The operator confirmed this platform's location; match the original host.
_CONFIRMED_HOSTS = {'0566yc.com': '安徽省池州市'}


def _known_region(value):
    compact = _SEPARATORS.sub('', (value or '').strip().removeprefix('中国'))
    if compact in _REGIONS:
        return _REGIONS[compact]
    # A district following a known city may be present in structured addresses.
    # Never echo a free-text field as location or resolve an ambiguous district alone.
    if compact.endswith(('区', '县', '旗')) and not re.search('公司|集团|平台|交易|项目|银行|学校|医院', compact):
        for end in range(min(len(compact) - 1, 32), 1, -1):
            if compact[:end] in _REGIONS and _DISTRICT.fullmatch(compact[end:]):
                return _REGIONS[compact[:end]]
    return None


def public_region(region: str, source_region: str = '') -> str:
    """Format known geographic labels, refining a province only within that province."""
    primary = _known_region(region)
    fallback = _known_region(source_region)
    if not primary or (fallback and not primary[1] and primary[0] == fallback[0]):
        primary = fallback or primary
    return ''.join(primary) if primary else ''


def common_platform_location(values) -> str:
    """Combine known locations for one platform; conflicts reduce the displayed precision."""
    locations = {parsed for value in values if (parsed := _known_region(value))}
    provinces = {province for province, _ in locations}
    if len(provinces) != 1:
        return ''
    cities = {city for _, city in locations if city}
    return provinces.pop() + (cities.pop() if len(cities) == 1 else '')


def _platform_area(name, url, registered_areas):
    try:
        host = (urlsplit(url or '').hostname or '').lower().removeprefix('www.')
    except ValueError:
        host = ''
    if host in _CONFIRMED_HOSTS:
        return _CONFIRMED_HOSTS[host]
    label = (name or '').strip()
    match = _LOCAL_PLATFORM.fullmatch(label) or _NATIONAL_PORTAL.fullmatch(label)
    return common_platform_location((*registered_areas, match[1] if match else ''))


def platform_location(name: str, url: str, source_region: str = '') -> str:
    """Return the verified province/city, or '' when the source has no known area."""
    return _platform_area(name, url, (source_region,))


def source_platform_location(source: dict, base_source: dict | None = None) -> str:
    """Read platform geography from its own registration, never from an announcement."""
    if source.get('adapter') == 'national':
        # These channels describe the covered province, not a separate local platform.
        return ''
    registration = base_source or source
    region = ''
    # Census import and automatic discovery may infer province from free-text names.
    if not registration.get('census_imported_at') and not registration.get('auto_discovered'):
        region = registration.get('province', '')
    return _platform_area(source.get('name', ''), source.get('list_url') or source.get('url', ''),
                          (region, source.get('directory_province', '')))
