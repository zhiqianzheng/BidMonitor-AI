"""Read the public numbered-page branch of three verified official listing templates."""
import re
from urllib.parse import urlsplit, urlunsplit


# Each homepage and its second page were checked against the same official notice list.
# The limit is the exclusive zero-based page index in the site's own click handler.
CHANNELS = {
    ('http', 'ggzy.zaozhuang.gov.cn', '/jyxx/018003/018003002'):
        ('about_jyxx.html', 100, 'window.location.replace', '#infoContent h2 a[href]'),
    ('https', 'ecp.chinasalt.com.cn', '/zbcg/001002'):
        ('moreinfo.html', 20, 'verify', '.public-list a.public-list-item[href]'),
    ('https', 'e.ytport.com:8000', '/scxj'):
        ('market_inquiry.html', 6, 'verify', '.info-list .info-item-main[href]'),
}

PUBLIC_BRANCH = re.compile(r'''
    (?P<pager>\$pager|\$\("\#pager"\))\.on\(\s*["']pageClicked["']\s*,\s*function\s*\(\s*event\s*,\s*data\s*\)\s*\{
    \s*if\s*\(\s*data\.pageIndex\s*==\s*0\s*\)\s*\{
    \s*window\.location\.href\s*=\s*"(?P<home>/[\w./-]+)"\s*;\s*\}
    \s*else\s+if\s*\(\s*data\.pageIndex\s*<\s*(?P<limit>[1-9]\d{0,3})\s*\)\s*\{
    \s*window\.location\.href\s*=\s*"(?P<directory>/[\w/-]+/)"\s*\+
    \s*\(\s*data\.pageIndex\s*\+\s*1\s*\)\s*\+\s*"\.html"\s*;\s*\}
    \s*else\s*\{\s*(?P<fallback>verify|window\.location\.replace)\(
''', re.VERBOSE)


def public_next_page(soup, final):
    parsed = urlsplit(final)
    directory, _, filename = parsed.path.rpartition('/')
    channel = CHANNELS.get((parsed.scheme, parsed.netloc, directory))
    if not channel or parsed.query or parsed.fragment:
        return ''
    home, limit, fallback, item_selector = channel
    scripts = [tag.string for tag in soup.select('script:not([src])')
               if tag.string and 'pageClicked' in tag.string]
    if len(scripts) != 1:
        return ''
    script = scripts[0]
    matches = list(PUBLIC_BRANCH.finditer(script))
    if len(matches) != 1:
        return ''
    branch = matches[0]
    if (branch['home'] != f'{directory}/{home}' or branch['directory'] != directory + '/'
            or int(branch['limit']) != limit or branch['fallback'] != fallback):
        return ''
    if branch['pager'] != ('$pager' if fallback == 'window.location.replace' else '$("#pager")'):
        return ''
    indexes = re.findall(r'\bvar\s+pageIndex\s*=\s*(\d{1,6})\s*;', script)
    totals = re.findall(r'\bvar\s+total\s*=\s*(\d{1,9})\s*;', script)
    sizes = re.findall(r'\bpageSize\s*:\s*(\d+)\s*[,}]', script)
    if len(indexes) != 1 or len(totals) != 1 or sizes != ['10']:
        return ''
    index = int(indexes[0])
    if filename != (home if index == 0 else f'{index + 1}.html'):
        return ''
    next_index = index + 1
    if next_index >= limit or next_index * 10 >= int(totals[0]):
        return ''
    detail = re.compile(re.escape(directory) + r'/\d{8}/[0-9a-f-]+\.html$')
    if not any(detail.fullmatch(link['href']) for link in soup.select(item_selector)):
        return ''
    return urlunsplit((parsed.scheme, parsed.netloc, f'{directory}/{next_index + 1}.html', '', ''))
