"""Find related procurement websites from public navigation, with provenance."""
import re
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup

from .registry import normalize_source, redact_url_secrets, source_identity
from ..source_policy import excluded_aggregator_source, excluded_aggregator_url
from ..storage.public_region import source_platform_location

PLATFORM = re.compile(r'采购(?:网|平台|中心|系统|管理|与招标)|招标(?:网|平台|采购|中心|代理)|招投标|招采|公共资源|交易中心|阳光采购|电子交易|易采|中招')
NOISE = re.compile(r'公告|公示|新闻|通知|办法|条例|政策|培训|认证|登录|注册|操作|指南|收费|合同|文件|下载|法律|标准|手册|关于|系统维护|制度')
COLUMN_LABELS = frozenset('招标公告 采购公告 采购信息 招标采购 招标信息 采购与招标 公开招标 询价公告 采购意向 采购计划 招采公告 采购招标 招标与采购 采购中心 招标采购中心'.split())
PUBLISHER_KINDS = {'高校科研', '医疗卫生', '政府采购', '公共资源', '企业招标', '招标代理', '金融采购'}
# Save only stable list routes. Arbitrary query keys can be session IDs,
# tracking parameters or detail selectors even on public procurement sites.
COLUMN_KEYS = set('catid categoryid categorynum catalogid classid columnid channelid partid tid type typeid category channel column c a m method view sid'.split())
COLUMN_NAME = re.compile(r'(?:list|index|column|channel|catalog(?:ue)?|category|bidding|bids?|tenders?|procurement|purchase|notices?|announcements?|news|zbcg|cggg|zbgg|cgxx|zbxx|tzgg|cgyx|cgjh|招标|采购|公告|信息|[-_])+(?:\.(?:s?html?|jhtml|aspx?|jsp|php|do|action))?', re.I)
DETAIL_OR_PAGE = re.compile(r'(?:detail|article[/._-]|/info/|content[/._-]|show[/._-]|/20\d{2}/\d|/\d+(?:\.[a-z]+)?/?$|(?:index|list|page|more)[_-]?\d+(?:\.|/|$)|/pages?/\d+|/page\.(?:htm|jsp))', re.I)
PRIVATE_PATH = re.compile(r'/(?:admin|login(?:page)?|logon|signin|signup|register|user[-_]?center|account|auth|captcha|verify|challenge)(?:[/._-]|$)', re.I)
SESSION_KEY = re.compile(r'token|session|captcha|ticket|signature|password|credential|auth|challenge|webshield|m5d7ojkh', re.I)


def public_navigation_url(url):
    try:
        p = urlsplit(url)
        return (p.scheme in ('http', 'https') and bool(p.hostname) and p.port != 0
                and not p.username and not p.password and not PRIVATE_PATH.search(unquote(p.path))
                and not re.search('jsessionid|sessionid', unquote(p.path), re.I)
                and redact_url_secrets(url) == url and not excluded_aggregator_url(url)
                and not any(SESSION_KEY.search(k) for k, _ in parse_qsl(p.query, keep_blank_values=True)))
    except ValueError:
        return False


def stable_query(url):
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key.lower() not in COLUMN_KEYS or not re.fullmatch(r'[\w-]{1,40}', value):
            return False
        if key.lower() == 'sid' and not re.fullmatch(r'\d{1,8}', value):
            return False
    return True


def verified_column(source, url, requested, evidence_url, label, rows):
    """Promote a visited first-party directory only when its own list yielded dated notices."""
    if not source.get('id') or excluded_aggregator_source(source):
        return None
    if not all(public_navigation_url(u) and stable_query(u) for u in (url, requested, evidence_url)):
        return None
    p = urlsplit(url)
    evidence = urlsplit(evidence_url)
    registered = urlsplit(source.get('list_url') or source['url'])
    linked = urlsplit(requested)
    if any((r.scheme, r.netloc) != (evidence.scheme, evidence.netloc) or r.fragment for r in (p, linked)):
        return None
    if p.hostname.removeprefix('www.') != registered.hostname.removeprefix('www.'):
        return None
    if source.get('kind') not in PUBLISHER_KINDS and not p.hostname.endswith(('.edu.cn', '.gov.cn')):
        return None
    path = unquote(p.path)
    if not COLUMN_NAME.fullmatch(path.rstrip('/').rsplit('/', 1)[-1]) or any(
            DETAIL_OR_PAGE.search(unquote(r.path)) for r in (p, linked)):
        return None
    key = source_identity({'url': url})
    if any(key == source_identity({'url': source[k]}) for k in ('url', 'list_url') if source.get(k)):
        return None
    opportunities = [r for r in rows if r['published_at'] and r['url'] != url and public_navigation_url(r['url'])]
    if min(len({r['title'] for r in opportunities}), len({r['url'] for r in opportunities})) < 2:
        return None
    publisher = source.get('column_publisher') or source['name']
    prefix, sep, suffix = publisher.rpartition(' · ')
    if sep and suffix in COLUMN_LABELS:
        publisher = prefix
    try:
        row = normalize_source(dict(name=f'{publisher} · {label}', url=url, province=source['province'],
                                    kind=source.get('kind', '行业平台')))
    except ValueError:
        return None
    row.update(column_publisher=publisher, evidence_url=evidence_url, directory_group='站内采购栏目',
               discovered_from=source['id'], auto_discovered=True)
    registered_area = source_platform_location(source)
    if registered_area:
        row['directory_province'] = registered_area
    return row


def discover_links(html, page_url, source):
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, 'lxml')
    rows, seen = [], set()
    for anchor in soup.select('a[href],option[value]'):
        href = anchor.get('href') or anchor.get('value') or ''
        if not href.strip():
            continue
        url = urljoin(page_url, href.strip())
        parsed = urlsplit(url)
        if parsed.scheme not in ('https', 'http') or not parsed.hostname:
            continue
        if parsed.hostname == urlsplit(page_url).hostname:
            continue
        name = re.sub(r'\s+', ' ', anchor.get('title') or anchor.get_text(' ', strip=True)).strip()
        if not 4 <= len(name) <= 100 or not PLATFORM.search(name) or NOISE.search(name):
            continue
        if re.search(r'\.(?:pdf|docx?|xlsx?|zip|jpg|png)(?:$|\?)', url, re.I) or re.search(r'/20\d{2}[/-]?\d{2}[/-]?\d{2}', parsed.path):
            continue
        if name in seen:
            continue
        kind = '高校科研' if re.search('大学|学院|高校', name) else '医疗卫生' if re.search('医院|卫生|医疗', name) else '公共资源' if '公共资源' in name else '行业平台'
        try:
            item = normalize_source(dict(name=name, url=url, province='待核实', kind=kind))
        except ValueError:
            continue
        item.update(evidence_url=page_url, directory_group='来源网站关联导航', auto_discovered=True,
                    discovered_from=source['id'])
        seen.add(name)
        rows.append(item)
    return rows
