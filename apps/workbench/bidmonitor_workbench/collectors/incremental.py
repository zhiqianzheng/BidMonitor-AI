"""Incremental traversal of an explicitly configured, date-ordered public listing."""
import hashlib
import re
import time
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from .feeds import FeedUnavailable
from .generic import parse_listing
from .public_pager import public_next_page


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _channel_url(url, entry):
    try:
        target, name = urlsplit(url), urlsplit(entry)
        if target.scheme not in ('http', 'https') or not target.hostname or len(url) > 4096:
            return False
        if target.username is not None or target.password is not None:
            return False
        same_host = target.hostname.removeprefix('www.') == (name.hostname or '').removeprefix('www.')
        standard_ports = (None, 80, 443)
        return same_host and (target.port == name.port or (target.port in standard_ports and name.port in standard_ports))
    except (ValueError, TypeError):
        return False


def _listing_pagination(soup, final, hint=None):
    links = set()
    active = False
    for control in soup.select('a, input[title], button, [aria-label], span[onclick]'):
        labels = [control.get('aria-label', ''), control.get('title', ''), control.get_text('', strip=True)]
        next_label = any(re.fullmatch(r'(?:下一页|下页|next(?: page)?)(?:\s*[>›»]+)?', label.strip(), re.I)
                         for label in labels)
        next_arrow = labels[-1] in ('>', '›', '»') and control.find_parent(class_=re.compile(r'pag(?:e|in)|fenye|pageno', re.I))
        if not (next_label or next_arrow or 'next' in control.get('rel', [])):
            continue
        if any(node.has_attr('disabled') or node.get('aria-disabled') == 'true'
               or any('disabled' in cls.lower() for cls in node.get('class', []))
               for node in (control, control.parent)):
            continue
        active = True
        href = control.get('href', '').strip()
        if control.name == 'a' and href.startswith('#'):
            # Read a literal relative filename used by Beijing's public pager.
            # The basename grammar rules out external origins and other directories.
            static = re.fullmatch(r"""\s*location\.href\s*=\s*encodeURI\(\s*(['"])(index_[1-9][0-9]{0,5}\.html)\1\s*\)\s*;?\s*""",
                                  control.get('onclick', ''))
            if static:
                href = static[2]
        if not href or href.startswith('#'):
            continue
        url = urldefrag(urljoin(final, href))[0]
        if any(re.search(r'(?:下一页|下页|next(?: page)?)\s*[>›»]+$', s.strip(), re.I) for s in labels):
            if urljoin(url, '.') != urljoin(final, '.'):
                continue
        if _channel_url(url, final) and url != final:
            links.add(url)
    if len(links) > 1:
        raise FeedUnavailable('栏目有多个不同的下一页入口，需核对分页范围', 'needs_adapter')
    if links:
        return links.pop(), 'linked'
    public = public_next_page(soup, final)
    if public:
        return public, 'linked'
    if active or hint == 'head_only':
        return '', 'head_only'
    for pager in soup.select('.p_pages'):
        page = pager.select_one('.p_no_d')
        if (page and page.get_text(strip=True) == '1' and pager.select_one('.p_first_d')
                and pager.select_one('.p_last_d') and pager.select_one('.p_next_d')):
            return '', 'single_page'
    return '', 'unknown'


def collect_incremental(source, stop, pages, html_fetch):
    entry = source.get('list_url') or source['url']
    checkpoint = source.get('checkpoint')
    state = checkpoint.get('listing_v1') if isinstance(checkpoint, dict) else None
    if not isinstance(state, dict) or state.get('entry') != entry:
        state = {}
    known = set(state.get('head', ()))
    pending = [u for u in state.get('pending', ()) if isinstance(u, str) and _channel_url(u, entry)]
    old_pages = list(state.get('archives', ()))
    now = int(time.time())
    next_sweep = state.get('next_sweep') or now + 86400
    # For a three-page configuration the total cap is nine requests, including
    # up to two saved archive pages. A cold start first establishes a baseline.
    budget = max(4, min(12, 3 * pages))
    archive_budget = min(2, pages) if pending else 0
    head_limit = budget - archive_budget if known else min(pages, budget - archive_budget)
    cache, rows, head_urls, warnings = {}, {}, [], []
    calls = 0
    blocked, retry_after = False, 0
    pagination_scope = 'unknown'

    def read(url):
        nonlocal calls, pagination_scope
        if url not in cache:
            if calls and stop.wait(1):
                return None
            calls += 1
            html, final = html_fetch(url)
            if not _channel_url(final, entry):
                raise FeedUnavailable('栏目跳转到了不同站点，需核对栏目地址', 'needs_adapter')
            soup = BeautifulSoup(html, 'lxml')
            page_rows = list(parse_listing(soup, final, source))
            for row in page_rows:
                rows[row['url']] = row
            following, scope = _listing_pagination(soup, final, source.get('pagination_hint'))
            if url == entry:
                pagination_scope = scope
            cache[url] = page_rows, following
        return cache[url]

    current = entry
    fresh, older_date = set(), None
    overlap, ordered = 0, True
    head_pages = set()
    try:
        while current and not stop.is_set() and calls < head_limit:
            if current in head_pages:
                raise FeedUnavailable('栏目分页出现循环，需核对原站')
            head_pages.add(current)
            page = read(current)
            if page is None:
                break
            page_rows, current = page
            unique = [row for row in page_rows if row['url'] not in fresh]
            for row in unique:
                head_urls.append(row['url'])
                fresh.add(row['url'])
                day = row['published_at'][:10]
                if older_date and day > older_date:
                    ordered = False
                older_date = day
            # All distinct records on two full successive pages must be known.
            # A page consisting only of repeated pinned rows contributes nothing.
            if ordered and unique and all(_digest(row['url']) in known for row in unique):
                overlap += 1
                if overlap >= 2:
                    # Late publications can appear behind a previously stable
                    # boundary. Recheck the deeper chain periodically in small batches.
                    if current and not pending and now >= next_sweep:
                        old_pages.clear()
                        next_sweep = now + 86400
                    else:
                        current = ''
                    break
            else:
                overlap = 0

        # Advance one saved branch even during a burst on page one. Preserve
        # both the old tail and a newly opened gap between the head and tail.
        if pending and not stop.is_set():
            archive = pending.pop(0)
            start_calls = calls
            walked = set()
            try:
                while archive and not stop.is_set() and calls - start_calls < archive_budget:
                    if archive in walked:
                        raise FeedUnavailable('续采页出现分页循环，需核对原站')
                    walked.add(archive)
                    page = read(archive)
                    if page is None:
                        break
                    records, following = page
                    signature = _digest('\0'.join([archive, following, *(r['url'] for r in records)]))
                    if signature in old_pages:
                        # This exact page and its successor were scheduled before.
                        archive = ''
                    else:
                        old_pages.append(signature)
                        archive = following
            finally:
                if archive and archive not in pending:
                    pending.append(archive)
    except ValueError as error:
        if not rows:
            raise
        warnings.append(str(error))
        blocked = getattr(error, 'status', '') == 'blocked'
        retry_after = getattr(error, 'retry_after', 0)

    if not rows and not stop.is_set():
        raise FeedUnavailable('栏目未识别到有发布日期的公告，需核对列表', 'needs_adapter')
    new_head = list(dict.fromkeys([*map(_digest, head_urls), *state.get('head', ())]))[:512]
    if current and current != entry and current not in pending:
        if len(pending) < 64:
            pending.append(current)
        else:
            # Keep the previous head watermark so this gap remains eligible on retry.
            new_head = list(state.get('head', ()))
            warnings.append('栏目续页积压，保留原进度以便下次重查')
    first_page_urls = [row['url'] for row in cache[entry][0]] if entry in cache else []
    result = dict(rows=list(rows.values()), warnings=warnings, head_urls=head_urls,
                  first_page_urls=first_page_urls, pages_read=calls, pagination_scope=pagination_scope,
                  blocked=blocked, retry_after=retry_after, empty_ok=False, list_url=entry,
                  coverage='backfill' if pending else 'window', truncated=bool(pending),
                  message=f'栏目读取 {calls} 页，识别 {len(rows)} 条公告，待续分页入口 {len(pending)} 个')
    if not stop.is_set():
        result['checkpoint'] = {'listing_v1': {'entry': entry, 'head': new_head, 'next_sweep': next_sweep,
                                               'pending': pending, 'archives': old_pages[-128:],
                                               'pagination_scope': pagination_scope}}
    return result
