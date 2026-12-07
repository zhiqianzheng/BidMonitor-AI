"""Compare equivalent links while preserving the publisher's original URL for opening."""
import re
from urllib.parse import parse_qs, urlsplit

_ANHUI_GROUP_ARTICLE = re.compile(
    r'/jiaoyxx/\d{6}/\d{9}/20\d{6}/'
    r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?:_municipal)?\.html'
)


def notice_identity_url(url):
    # Most historical links have no explicit port and belong to other sites.
    if url.count(':') < 2 and not url.lower().startswith((
            'http://www.bjhmoh.cn/', 'https://www.bjhmoh.cn/', 'https://www.ahggzyjt.com/')):
        return url
    try:
        p = urlsplit(url)
        if p.scheme not in ('http', 'https') or not p.hostname or p.username is not None or p.password is not None:
            return url
        default_port = 443 if p.scheme == 'https' else 80
        port = p.port
    except ValueError:
        return url
    netloc = p.netloc.rsplit(':', 1)[0] if port == default_port else p.netloc
    query = p.query
    if (p.scheme == 'https' and p.hostname == 'www.ahggzyjt.com' and port in (None, default_port)
            and not query and not p.fragment and _ANHUI_GROUP_ARTICLE.fullmatch(p.path)):
        # The group's two official domains publish this exact path and UUID.
        netloc = 'www.ggzyjt.com'
    if (p.hostname == 'www.bjhmoh.cn' and port in (None, default_port)
            and p.path == '/index.php' and not p.fragment):
        # Beijing Hospital stamps all links in each listing with the same time.
        # Only this article route and its unique numeric ID identify the notice.
        params = parse_qs(query, keep_blank_values=True)
        if (params.keys() in ({'r', 'id'}, {'r', 'id', 't'})
                and params['r'] == ['archives/information/new'] and len(params['id']) == 1
                and re.fullmatch(r'[0-9]+', params['id'][0])
                and ('t' not in params or (len(params['t']) == 1 and re.fullmatch(r'[0-9]{10}', params['t'][0])))):
            query = 'r=archives/information/new&id=' + params['id'][0]
    if netloc == p.netloc and query == p.query:
        return url
    return p._replace(netloc=netloc, query=query).geturl()
