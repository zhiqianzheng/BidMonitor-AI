"""Optional public HTML evidence for AI review of an already matched announcement."""
import threading
import time
from functools import lru_cache
from urllib.parse import urlsplit

from .collectors.detail import extract_detail, fetch_page_response
from .collectors.feeds import FeedUnavailable
from .original_url import public_original_host
from .storage.source_visibility import public_text, source_labels


_blocked_until = {}
_fetching_hosts = set()
_host_condition = threading.Condition()


@lru_cache(maxsize=128)
def _article_excerpt(url, time_bucket):
    html, final_url, _ = fetch_page_response(url, reject_redirect=True)
    return extract_detail(html, final_url, require_article=True)['content'][:8000]


def additional_ai_content(library, raw, provider):
    if not getattr(provider, 'fetch_public_body', False):
        return ''
    url = raw['url']
    host = public_original_host(url)
    if not host:
        return ''
    parts = urlsplit(url)
    if parts.fragment.startswith(('/', '!')) or parts.path.lower().endswith(('.pdf', '.doc', '.docx', '.zip', '.rar', '.xlsx', '.xls')):
        return ''
    with library.connection() as db:
        eligible = db.execute("""SELECT 1 FROM project_sources ps JOIN workbench_sources s ON s.id=ps.source_id
            WHERE ps.project_id=? AND s.enabled=1 AND s.status IN ('success','empty','partial')
            AND (s.retry_at IS NULL OR s.retry_at='' OR julianday(s.retry_at)<=julianday('now')) LIMIT 1""",
                              (raw['id'],)).fetchone()
        if not eligible:
            return ''
        port = f':{parts.port}' if parts.port not in (None, 80, 443) else ''
        if len(library.setting('source_host_blocks', {}, db=db).get(host + port, [])) >= 3:
            return ''
    # Contacts may match the same notice concurrently. Let the next review see
    # either the cached article or the site's cooldown before contacting it.
    with _host_condition:
        _host_condition.wait_for(lambda: host not in _fetching_hosts)
        now = time.monotonic()
        if _blocked_until.get(host, 0) > now:
            return ''
        _fetching_hosts.add(host)
    try:
        excerpt = _article_excerpt(url, int(now // 300))
    except FeedUnavailable as exc:
        if exc.status == 'blocked':
            with _host_condition:
                for expired in [key for key, until in _blocked_until.items() if until <= now]:
                    del _blocked_until[expired]
                _blocked_until[host] = time.monotonic() + max(3600, exc.retry_after)
        return ''
    except (OSError, ValueError, RecursionError):
        return ''
    finally:
        with _host_condition:
            _fetching_hosts.remove(host)
            _host_condition.notify_all()
    return public_text(excerpt, source_labels(raw))
