"""Display the deployment designation at either a standalone app or a public gateway."""
import os
import re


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
