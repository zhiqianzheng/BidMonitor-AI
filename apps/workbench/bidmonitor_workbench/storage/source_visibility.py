"""The fields and public text returned by the team workbench before a source is unlocked."""
import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlsplit

from ..original_url import public_original_host
from .notice_title import summarize_locked_title
from .public_region import public_region
from .taxonomy import CATEGORIES, INDUSTRIES, NOTICE_TYPES


_WEB_ADDRESS = re.compile(
    r"""(?:https?://|www\.)[^\s，。；、（）【】<>"']+|"""
    r"""(?<![A-Za-z0-9.-])(?:(?:[a-z0-9-]+\.)+(?:[a-z]{2,63}|中国|公司|网络)|(?:\d{1,3}\.){3}\d{1,3})"""
    r"""(?::\d+)?(?:[/#?][^\s，。；、（）【】<>"']*)?""", re.I | re.ASCII)
_MARKUP_START = re.compile(r'<(?:/?[A-Za-z][A-Za-z0-9_.:-]*(?=[\s/>]|$)|[!?])')

# Only structured notice fields and team-authored CRM data have a locked representation.
_INTERNAL_FIELDS = {'id', 'project_id', 'lead_id', 'edit_revision', 'version', 'created_at', 'updated_at',
                    'availability', 'availability_label', 'detail_status', 'stage', 'priority', 'next_followup', 'kind'}
_CRM_TEXT = {'owner', 'contact_name', 'contact_info', 'body'}
_LABELS = {'industry': frozenset(INDUSTRIES), 'category': frozenset(CATEGORIES), 'notice_type': frozenset(NOTICE_TYPES)}
_DATE = re.compile(r'[0-9]{4}[0-9年月日时分秒.:：/+TZ -]{2,35}')
_BUDGET = re.compile(r'(?:人民币\s*|[¥￥]\s*)?[\d,.]+(?:\s*[-~至]\s*[\d,.]+)?\s*(?:亿|万|千)?\s*元?')


class _PlainNotice(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'template', 'noscript'):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'template', 'noscript') and self.hidden:
            self.hidden -= 1
        elif tag in ('p', 'div', 'tr', 'li', 'br'):
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def public_text(text, names=()):
    if not text:
        return ''
    if '&' in text:
        text = html.unescape(text)
    if '<' in text and _MARKUP_START.search(text):
        # A list excerpt may stop in the middle of an HTML tag.
        last_open = text.rfind('<')
        if last_open > text.rfind('>') and _MARKUP_START.match(text, last_open):
            text = text[:last_open]
        parser = _PlainNotice()
        try:
            parser.feed(text)
            parser.close()
        except (AssertionError, ValueError):
            return ''
        text = ''.join(parser.parts)
    text = _WEB_ADDRESS.sub('〔链接已隐藏〕', text)
    for name in names:
        if name and name not in ('手动录入', '其他', '未知', '全国') and len(name) >= 2 and name.casefold() in text.casefold():
            text = re.sub(re.escape(name), '〔来源已隐藏〕', text, flags=re.IGNORECASE)
    return text


def source_labels(row):
    names = set(row.get('collected_sources') or ())
    names.update((row.get('_source_labels') or '').split('\x1f'))
    if row.get('source'):
        names.add(row['source'])
    url = row.get('url') or ''
    try:
        names.add((urlsplit(url).hostname or '').removeprefix('www.'))
    except ValueError:
        pass
    return sorted(filter(None, names), key=len, reverse=True)


@dataclass(frozen=True)
class SourceAccess:
    all_sources: bool = False
    states: dict = field(default_factory=dict)

    def status(self, key):
        return 'approved' if self.all_sources else self.states.get(key, 'locked')

    def allows(self, key):
        return self.status(key) == 'approved'


FULL_ACCESS = SourceAccess(all_sources=True)


def locked_label(key, value):
    if key == 'region':
        # Legacy imports occasionally put an organization or address in this field.
        return value if value and (value == '全国' or value in public_region(value)) else ''
    return value if value in _LABELS[key] else ''


def locked_date(value):
    return value if _DATE.fullmatch(value or '') else ''


def locked_record_title(row):
    names = source_labels(row)
    if row.get('project_no'):
        names.append(row['project_no'])
    return summarize_locked_title(row.get('title', ''), purchaser=row.get('purchaser', ''), agency=row.get('agency', ''),
                                  category=row.get('category', ''), notice_type=row.get('notice_type', ''), names=names)


def alert_evidence_record(row):
    """Internal source-scrubbed evidence for keyword matching and AI review."""
    names = source_labels(row)
    return {'id': row['id'], 'published_at': row.get('published_at', ''),
            'title': public_text(row.get('title', ''), names), 'content': public_text(row.get('content', ''), names)}


def visible_record(row, access):
    key = row.get('project_id') or row['id']
    status = access.status(key)
    allowed = status == 'approved'
    permission = {'source_locked': not allowed, 'source_access': allowed, 'source_access_status': status}
    if 'url' in row:
        permission['has_original'] = bool(public_original_host(row['url']))
    if allowed:
        return {k: v for k,v in row.items() if k != '_source_labels'} | permission
    title = locked_record_title(row)
    private_pairs = None

    def crm_text(value):
        nonlocal private_pairs
        if not value:
            return value
        text = public_text(value, source_labels(row))
        for key in ('purchaser', 'agency', 'project_no'):
            if identifier := row.get(key):
                text = re.sub(re.escape(identifier), '〔项目信息已隐藏〕', text, flags=re.I)
        # Also cover a private title prefix copied into a team note when the
        # collector never populated an organization or project number.
        if private_pairs is None:
            original, summary = row.get('title', '').casefold(), title.casefold()
            private_pairs = {original[i:i + 2] for i in range(len(original) - 1) if original[i:i + 2] not in summary}
        spans = []
        for i in range(len(text) - 1):
            if text[i:i + 2].casefold() in private_pairs:
                if spans and i <= spans[-1][1]:
                    spans[-1][1] = i + 2
                else:
                    spans.append([i, i + 2])
        parts, end = [], 0
        for start, stop in spans:
            parts.extend((text[end:start], '〔项目信息已隐藏〕'))
            end = stop
        return ''.join(parts) + text[end:]

    def visible(fields):
        result = {k: v for k, v in fields.items() if k in _INTERNAL_FIELDS}
        for k, v in fields.items():
            if k in _CRM_TEXT:
                result[k] = crm_text(v)
            elif k in _LABELS or k == 'region':
                result[k] = locked_label(k, v)
            elif k in ('deadline', 'published_at'):
                result[k] = locked_date(v)
            elif k == 'budget':
                result[k] = v if _BUDGET.fullmatch(v or '') else ''
        return result

    result = visible(row) | {'title': title} | permission
    if 'lead' in row:
        result['lead'] = visible(row['lead']) if row['lead'] else None
    if 'notes' in row:
        result['notes'] = [visible(note) for note in row['notes']]
    return result
