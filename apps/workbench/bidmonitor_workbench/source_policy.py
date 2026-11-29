"""Exclude commercial announcement aggregators while retaining original publishers.

Match hostnames, not site labels: aggregator channels can use official-looking
regional names. Trading operators and procurement agencies are not excluded
solely for using commercial domains.
"""
from urllib.parse import urlsplit

EXCLUDED_AGGREGATOR_DOMAINS = frozenset({
    'qianlima.com', 'bidcenter.com.cn', 'bidchance.com', 'zhaobiao.cn',
    'bidizhaobiao.com', 'jianyu360.cn', 'yfbzb.com', 'zhaobiao.net',
    'tbrdh.com', 'gc-zb.com', 'chinabidding.com.cn', 'chinabidding.org.cn',
})


def excluded_aggregator_url(url):
    try:
        host = (urlsplit(str(url or '')).hostname or '').lower().rstrip('.')
    except ValueError:
        return False
    return any(host == domain or host.endswith('.' + domain)
               for domain in EXCLUDED_AGGREGATOR_DOMAINS)


def excluded_aggregator_source(source):
    return any(excluded_aggregator_url(source.get(field))
               for field in ('url', 'list_url', 'feed_url'))
