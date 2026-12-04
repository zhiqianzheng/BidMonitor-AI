"""Deployment options shared by the workbench and public gateway."""
import os
import re


def collection_command(method, path):
    if method == 'PUT' and path == '/api/schedule':
        return True
    if method == 'POST' and path in ('/api/collect', '/api/collect/provincial', '/api/collect/stop', '/api/sources/import'):
        return True
    source = re.fullmatch(r'/api/sources/([^/]+)(/collect)?', path)
    if not source or source[1] in ('.', '..'):
        return False
    return method == ('POST' if source[2] else 'PATCH')


def deployment_mode():
    mode = os.environ.get('BIDMONITOR_DEPLOYMENT', 'standard')
    if mode not in ('demo', 'standard'):
        raise ValueError('BIDMONITOR_DEPLOYMENT 须为 demo 或 standard')
    return mode


def workspace_markup(markup, mode):
    marker = '<!-- deployment-notice -->'
    notice = '<p class="notice deployment-notice" data-bidmonitor-demo>公网体验环境 · 展示真实公告，请勿填写客户资料。</p>'
    if marker in markup:
        return markup.replace(marker, notice if mode == 'demo' else '')
    if mode == 'demo' and 'data-bidmonitor-demo' not in markup:
        # The gateway can label an older workbench while its collector finishes a round.
        return re.sub(r'(<main\b[^>]*>)', lambda match: match.group() + notice, markup, count=1, flags=re.I)
    return markup
