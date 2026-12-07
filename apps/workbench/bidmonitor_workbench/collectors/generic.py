"""Conservative, bounded collection for additional public notice lists."""
import re
from datetime import datetime
from urllib.parse import parse_qs
from urllib.parse import urljoin, urlsplit, urldefrag

from bs4 import BeautifulSoup

from .detail import normalized_date
from .discovery import COLUMN_LABELS, discover_links, public_navigation_url, verified_column
from .notice_identity import notice_identity_url
from ..storage.availability import CHINA_TIME
from ..storage.taxonomy import classify_notice, is_result_notice


NOISE = re.compile(r'操作指南|用户手册|平台维护|系统升级|政策解读|管理办法|工作动态|新闻|培训通知|招聘|采购法规|专家征集|工作组|采购规则|采购制度|采购指南|招标培训|采购培训|系统演示|系统测试|测试项目|国泰测试|测试公告|全国统一大市场|招标投标领域|实施意见')
NOTICE = re.compile(r'招标|采购|询价|询比|磋商|谈判|竞价|比选|遴选|资格预审|招募|征集')
AMENDMENT = re.compile(r'(?:澄清|修改|更正|补遗|答疑|变更|延期)(?:[、，,及和与/\s]*(?:澄清|修改|更正|补遗|答疑|变更|延期))*(?:公告|通知|文件|函)')
PROJECT = re.compile(r'项目|工程|施工|建设|维保|修缮|勘察|监理|总承包')
CHANNEL_NOTICE = re.compile(r'快速交易公告|单一来源(?:采购)?公告')
DATE = re.compile(r'20\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}(?:日)?'
                  r'(?:[ T]+\d+:\d+(?::\d+)?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?')
NOT_PUBLICATION = re.compile(r'截止|开标|报名|会议时间|活动时间')


def publication_stamp(text):
    """Preserve the precision of a date explicitly printed by the source."""
    match = DATE.search(text)
    if not match:
        return ''
    stamp = match[0]
    day = normalized_date(stamp)
    clock = re.search(r'[ T](\d{1,2}):(\d{2})(:\d{2})?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$', stamp)
    if not day or not clock:
        return day
    try:
        tz = (clock[4] or '').replace('Z', '+00:00')
        value = datetime.fromisoformat(f'{day}T{int(clock[1]):02}:{clock[2]}{clock[3] or ""}{tz}')
        if value.tzinfo is not None:
            value = value.astimezone(CHINA_TIME).replace(tzinfo=None)
        return value.isoformat(sep=' ', timespec='seconds' if clock[3] else 'minutes')
    except ValueError:
        return day


def publication_date(anchor, row, title, path):
    """Read publication fields, never the first of several unrelated dates."""
    value = publication_stamp(anchor.get('data-published', ''))
    schedule_table = False
    if not value and row and row.name == 'tr':
        table = row.find_parent('table')
        headers = table.select('thead th') if table else []
        if not headers and table:
            headers = table.select('tr th')
        schedule_table = any(NOT_PUBLICATION.search(header.get_text()) for header in headers)
        cells = row.find_all('td', recursive=False)
        for index, header in enumerate(headers):
            if re.search('发布时间|发布日期|公告日期|发布日', header.get_text()):
                if index < len(cells):
                    cell = cells[index]
                    stamp = cell.select_one('time[datetime]')
                    value = publication_stamp(stamp['datetime'] if stamp else cell.get_text(' ', strip=True))
                break
    parent = row
    if not value:
        for _ in range(3):
            if not parent or parent.name in ('body', 'html', 'main'):
                break
            text = parent.get_text(' ', strip=True)
            if len(text) > 2000:
                break
            others = [a for a in parent.select('a[href]') if a is not anchor
                      and len(a.get_text(' ', strip=True)) >= 8
                      and (NOTICE.search(a.get_text(' ', strip=True)) or AMENDMENT.search(a.get_text(' ', strip=True)))
                      and a.get('href') != anchor.get('href')]
            if others:
                break
            label = anchor.select_one('[title],.item-name,.title,.txt')
            visible = label.get_text(' ', strip=True) if label else title
            text = text.replace(title, '').replace(visible, '')
            explicit = re.search(r'(?:发布时间|发布日期|发布于|公告日期)\s*[:：]?\s*(' + DATE.pattern + ')', text)
            if explicit:
                value = publication_stamp(explicit[1])
            elif not schedule_table and not NOT_PUBLICATION.search(text):
                dates = {publication_stamp(m[0]) for m in DATE.finditer(text)}
                dates.update(publication_stamp(t['datetime']) for t in parent.select('time[datetime]'))
                dates.discard('')
                # A machine-readable time may refine the same visible calendar date.
                if dates and len({d[:10] for d in dates}) == 1 and sum(len(d) > 10 for d in dates) <= 1:
                    value = max(dates, key=len)
            if value:
                break
            parent = parent.parent
    if not value:
        value = normalized_date(path)
    if not value:
        compact = re.search(r'/(20\d{2})([01]\d)([0-3]\d)(?:/|_)', path)
        if compact:
            value = normalized_date('-'.join(compact.groups()))
    if value and value[:10] > datetime.now(CHINA_TIME).date().isoformat():
        return ''
    return value


def etrading_kind(link):
    parsed = urlsplit(link)
    if not (parsed.hostname or '').endswith('.etrading.cn'):
        return ''
    category = (parse_qs(parsed.query).get('categorynum') or [''])[0]
    if not category:
        match = re.search(r'/((?:001|002)00[1-9]00[1-4]|02600[1-5])/', parsed.path)
        category = match[1] if match else ''
    if category.startswith(('001', '002')) and len(category) == 9:
        return {'001': '招标公告', '002': '变更公告', '003': '中标候选', '004': '中标结果'}.get(category[-3:], '')
    return {'026001': '招标公告', '026002': '变更公告', '026003': '中标候选', '026004': '中标结果', '026005': '采购需求'}.get(category, '')


def parse_listing(html, url, source):
    """Require a dated opportunity link; never invent a date from the title."""
    soup = html if isinstance(html, BeautifulSoup) else BeautifulSoup(html, 'lxml')
    seen = set()
    # Decode only the observed literal URL argument, without executing JavaScript.
    for anchor in soup.select('a[onclick]:not([href])'):
        match = re.fullmatch(r"geturl\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"][\w-]+['\"]\s*,\s*['\"]\d+['\"]\s*\)\s*;?", anchor['onclick'])
        if match:
            anchor['href'] = match[1]
    for anchor in soup.select('a[href]'):
        label = anchor.select_one('[title],.item-name,.title,.txt')
        label_text = (label.get('title') or label.get_text(' ', strip=True)) if label else anchor.get_text(' ', strip=True)
        title = re.sub(r'\s+', ' ', anchor.get('title') or label_text).strip()
        link = urljoin(url, anchor['href'].strip())
        if not urlsplit(link).fragment.startswith(('/', '!/')):
            link = urldefrag(link)[0]
        parsed = urlsplit(link)
        if parsed.scheme not in ('http', 'https') or parsed.hostname != urlsplit(url).hostname:
            continue
        kind = etrading_kind(link)
        amendment = AMENDMENT.search(title) and (PROJECT.search(title) or source.get('incremental_listing'))
        channel_notice = source.get('incremental_listing') and CHANNEL_NOTICE.search(title)
        if not 8 <= len(title) <= 500 or not (NOTICE.search(title) or kind or amendment or channel_notice):
            continue
        identity = notice_identity_url(link)
        if identity in seen:
            continue
        if NOISE.search(title) or is_result_notice(title, kind) or anchor.find_parent(['nav', 'header', 'footer']):
            continue
        if re.search(r'\.(xlsx?|zip|rar|exe|jpg|png)$|/(login|register|help)(/|$)', parsed.path, re.I):
            continue
        parent = anchor.find_parent(['li', 'tr']) or anchor.parent
        published = publication_date(anchor, parent, title, parsed.path)
        if not published:
            continue
        if parsed.hostname.removeprefix('www.') == 'jihuacaigou.com':
            # This template prints the month in the minutes field and can print
            # three digits in the seconds field. Only its calendar date is usable.
            published = published[:10]
        seen.add(identity)
        notice_type = kind or ('变更公告' if amendment else classify_notice(title))
        if not kind and channel_notice and channel_notice[0] == '快速交易公告' and notice_type in ('其他', '招标公告'):
            notice_type = '交易公告'
        yield dict(title=title, url=link, published_at=published, source=source['name'],
                   region='' if source['province'] in ('全国', '待核实') else source['province'],
                   notice_type=notice_type)


def collect_generic(source, stop, pages, html_fetch):
    from .feeds import FeedUnavailable
    if source.get('incremental_listing'):
        from .incremental import collect_incremental
        return collect_incremental(source, stop, pages, html_fetch)
    queued = [source.get('list_url') or source['url']]
    visited, seen, rows, warnings = set(), set(), [], []
    column_links = {}
    visited_targets = set()
    first_listing = None
    discovered = []
    blocked = False
    while queued and len(visited) < pages and not stop.is_set():
        url = queued.pop(0)
        if url in visited or url in visited_targets:
            continue
        if visited and stop.wait(1):
            break
        visited.add(url)
        try:
            html, final = html_fetch(url)
            soup = BeautifulSoup(html, 'lxml')
            discovered.extend(discover_links(soup, final, source))
            navigation = soup.select('a[href]')
            page_rows = list(parse_listing(soup, final, source))
            if url in column_links and final not in visited_targets and not soup.select_one(
                    'meta[property="og:type"][content="article" i],meta[name="ArticleTitle" i]'):
                evidence, label = column_links[url]
                column = verified_column(source, final, url, evidence, label, page_rows)
                if column:
                    discovered.append(column)
            visited_targets.add(final)
            for row in page_rows:
                identity = notice_identity_url(row['url'])
                if identity not in seen:
                    seen.add(identity)
                    rows.append(row)
                    if first_listing is None:
                        first_listing = final
            for anchor in navigation:
                label = anchor.get_text('', strip=True)
                category = label in COLUMN_LABELS
                following = 'next' in (anchor.get('rel') or ()) or re.fullmatch(r'下一页|下页|Next|[>›»]+', label, re.I)
                if not category and not following:
                    continue
                link = urldefrag(urljoin(final, anchor['href']))[0]
                if len(queued) >= 20:
                    break
                if public_navigation_url(link) and urlsplit(link).hostname == urlsplit(final).hostname and link not in visited and link not in queued:
                    queued.append(link)
                    if category and not following:
                        column_links[link] = (final, label)
        except ValueError as error:
            if not rows:
                raise
            warnings.append(str(error))
            blocked = getattr(error, 'status', '') == 'blocked'
            break
    if not rows and not stop.is_set():
        error = FeedUnavailable('未识别到含发布时间的公开招采列表；动态页面或专用接口需要适配，不能视为已接入', 'needs_adapter')
        error.discovered_sources = discovered
        raise error
    return dict(rows=rows, warnings=warnings, blocked=blocked, discovered_sources=discovered, empty_ok=False, truncated=True,
                list_url=first_listing, message=f'公开列表读取 {len(visited)} 页，收录 {len(rows)} 条标题、原始链接及发布时间；非全量覆盖')
