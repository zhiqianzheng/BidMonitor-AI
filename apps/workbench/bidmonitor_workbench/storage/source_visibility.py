"""The fields and public text returned by the team workbench before a source is unlocked."""
import html
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlsplit

from ..original_url import public_original_host


_WEB_ADDRESS = re.compile(
    r"""(?:https?://|www\.)[^\s，。；、（）【】<>"']+|"""
    r"""(?<![A-Za-z0-9.-])(?:(?:[a-z0-9-]+\.)+(?:[a-z]{2,63}|中国|公司|网络)|(?:\d{1,3}\.){3}\d{1,3})"""
    r"""(?::\d+)?(?:[/#?][^\s，。；、（）【】<>"']*)?""", re.I | re.ASCII)
_MARKUP_START = re.compile(r'<(?:/?[A-Za-z][A-Za-z0-9_.:-]*(?=[\s/>]|$)|[!?])')

# A whitelist keeps new collector fields private until their public representation is defined.
_VISIBLE = frozenset("""
    id project_id title region industry category notice_type published_at deadline budget purchaser agency project_no
    created_at updated_at detail_status edit_revision availability availability_label lead_id stage owner priority
    next_followup contact_name contact_info version lead notes kind body related content excerpt
""".split())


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


def visible_record(row, access):
    key = row.get('project_id') or row['id']
    status = access.status(key)
    allowed = status == 'approved'
    permission = {'source_locked': not allowed, 'source_access': allowed, 'source_access_status': status}
    if 'url' in row:
        permission['has_original'] = bool(public_original_host(row['url']))
    if allowed:
        return {k: v for k,v in row.items() if k != '_source_labels'} | permission
    names = source_labels(row)

    def visible(value):
        if isinstance(value, str):
            return public_text(value, names)
        if isinstance(value, list):
            return [visible(item) for item in value]
        if isinstance(value, dict):
            return {k: (v if k in ('id', 'project_id', 'lead_id', 'edit_revision') else visible(v))
                    for k, v in value.items() if k in _VISIBLE}
        return value

    return visible(row) | permission
