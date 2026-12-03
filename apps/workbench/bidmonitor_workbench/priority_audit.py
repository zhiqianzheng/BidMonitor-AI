"""Compare independent official list entries against a read-only workbench snapshot."""
import argparse
import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup

from .collectors.listing_cache import read_official_sample, read_snapshot
from .storage.availability import CHINA_TIME


EXACT = '已收录原文'
REVIEW = '同标题同日待核实'
MISSING = '未查到原文'
EXCLUDED = '结果类不计入'
HEADERS = ('栏目', '官网列表', '官网日期', '官网标题', '官网原文', '对照结果')
RESULT = re.compile(r'中标(?:结果|候选人|公示|公告)|成交(?:结果|候选人|公示|公告)|采购结果公告|评标结果公示')


def list_entries(html, final, channel):
    rule = channel['audit']
    soup = BeautifulSoup(html, 'lxml')
    seen = set()
    for item in soup.select(rule['items']):
        a = item if rule['link'] == ':scope' else item.select_one(rule['link'])
        if not a or not a.get('href'):
            continue
        try:
            url = urljoin(final, a['href'].strip())
            parsed = urlsplit(url)
        except ValueError:
            continue
        if (parsed.scheme not in ('http', 'https') or parsed.hostname != urlsplit(final).hostname
                or parsed.username is not None or parsed.password is not None):
            continue
        if rule.get('detail_pattern') and not re.search(rule['detail_pattern'], parsed.path):
            continue
        if not parsed.fragment.startswith(('/', '!/')):
            url = urldefrag(url)[0]
        if url in seen or url == final:
            continue
        label = a.select_one('[title],.item-name,.title,.txt')
        title = (a.get('title') or (label.get('title') or label.get_text(' ', strip=True) if label else '')
                 or a.get_text(' ', strip=True)).strip()
        if not title:
            continue
        seen.add(url)
        date_node = item.select_one(rule['date']) if rule.get('date') else item
        match = re.search(r'(20\d\d)[年./-](\d{1,2})[月./-](\d{1,2})', date_node.get_text(' ', strip=True)) if date_node else None
        day = '-'.join(v.zfill(2) for v in match.groups()) if match else ''
        yield (channel['name'], channel['url'], day, title, url)
        if len(seen) >= 10:
            break


def compare(db, entry):
    _, _, day, title, url = entry
    if RESULT.search(title):
        return EXCLUDED
    rest = url.split('://', 1)[1]
    ids = tuple(hashlib.sha256((scheme + rest).encode()).hexdigest() for scheme in ('http://', 'https://'))
    if db.execute('SELECT 1 FROM projects WHERE id IN (?,?) AND search_visible=1', ids).fetchone():
        return EXACT
    if day and db.execute('SELECT 1 FROM projects WHERE search_visible=1 AND title=? AND substr(published_at,1,10)=? LIMIT 1',
                          (title, day)).fetchone():
        return REVIEW
    return MISSING


def reference_entries(path):
    with Path(path).open(encoding='utf-8-sig', newline='') as source:
        return [(r['采购公告栏目'], r['栏目网址'], r['官网发布日期'], r['官网公告标题'], r['官网公告网址'])
                for r in csv.DictReader(source)]


def csv_value(value):
    return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value


def publish(path, write, encoding):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding=encoding, newline='', delete=False) as out:
        temp = Path(out.name)
        try:
            write(out)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def write_dashboard(output, audit_result, state):
    from .priority_collector import report
    stats = report(state)
    def local(value):
        return datetime.fromisoformat(value).astimezone(CHINA_TIME).strftime('%m-%d %H:%M') if value else '待查'
    samples = stats['delay_samples']
    delay = (f"可计时样本 {samples} 条，中位数 {stats['p50_delay_minutes']} 分钟，"
             f"90% 分位数 {stats['p90_delay_minutes']} 分钟" if samples else '暂无可计时的新公告')
    statuses = {'pending':'待查', 'success':'成功', 'error':'失败', 'partial':'部分成功',
                'deferred':'避让或等待', 'needs_adapter':'待适配', 'blocked':'访问受限', 'empty':'窗口为空'}
    paging = {'linked':'可沿官网入口翻页', 'head_only':'仅核查首页', 'single_page':'官网当前仅一页',
              'unknown':'待核实'}
    body = ''.join('<tr>' + ''.join('<td>' + escape(str(v)) + '</td>' for v in (
        item['name'], statuses.get(item['status'], item['status']), local(item['last_checked']),
        local(item['next_due']), item['interval_minutes'], item['checks'], paging[item['pagination_scope']],
        item['message'])) + '</tr>' for item in stats['items'])
    issues = ''.join('<li>'+escape(i['channel']+'　'+i['reason'])+'</li>' for i in audit_result['issues'])
    html = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>重点栏目复查</title><style>body{{font:16px/1.6 system-ui,sans-serif;margin:2em auto;padding:0 1em;max-width:1120px;color:#17334a}}
table{{border-collapse:collapse;width:100%}}td,th{{padding:.45em;border-bottom:1px solid #ccd7df;text-align:left}}th{{background:#eef3f6}}
section{{overflow:auto}}small{{color:#526576}}</style><h1>重点栏目复查</h1>
<small>北京时间 {escape(local(stats['as_of']))} 更新</small><h2>官网首页抽查</h2>
<p>应收 {audit_result['eligible']} 个栏目条目，已确认原文 {audit_result['confirmed']} 个，待复核 {audit_result['review']} 个，
未匹配 {audit_result['missing']} 个。抽取已配置独立核对规则的栏目，每栏最多 10 个条目。</p>
<a href="{escape(audit_result['csv'], quote=True)}">查看逐条核对清单（CSV）</a><ul>{issues}</ul>
<h2>公告发布到入库</h2><p>{escape(delay)}。按试点期间新出现且有可信发布时间的公告统计，精确到日期的公告及历史补采单列。</p>
<h2>各栏目复查情况</h2><p>共 {stats['channels']} 个栏目，累计执行 {stats['checks']} 次，其中完整成功 {stats['successful_checks']} 次。</p>
<section><table><thead><tr><th>栏目</th><th>状态</th><th>最近检查</th><th>下次应查</th><th>目标间隔（分钟）</th><th>检查次数</th><th>分页范围</th><th>说明</th></tr></thead>
<tbody>{body}</tbody></table></section></html>"""
    publish(output / '重点栏目复查.html', lambda f: f.write(html), 'utf-8')


def audit(database, output, *, config=None, state=None, reference=None):
    instant = datetime.now(CHINA_TIME)
    entries, issues, checked = [], [], {}
    if reference:
        entries = reference_entries(reference)
    else:
        channels = json.loads(Path(config).read_text())['channels']
        for channel in channels:
            if not channel.get('audit'):
                continue
            name = channel['name']
            path = str(state) + '.pages'
            try:
                official = read_official_sample(path, channel['url'])
            except sqlite3.OperationalError:
                official = None
            if official is None:
                try:
                    snapshot = read_snapshot(path, channel['url'])
                except sqlite3.OperationalError:
                    snapshot = None
                if snapshot:
                    final, html, observed = snapshot
                    official = observed, list(list_entries(html, final, channel))
            if not official or not 0 <= time.time() - official[0] <= 3600:
                issues.append({'channel': name, 'reason': '缺少近一小时的官网列表快照'})
                continue
            observed, sample = official
            if not sample:
                issues.append({'channel': name, 'reason': '独立选择器未识别到官网条目'})
            checked[name] = datetime.fromtimestamp(observed, CHINA_TIME).isoformat(timespec='seconds')
            entries.extend(sample)
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        rows = [(*entry, compare(db, entry)) for entry in entries]
    counts = Counter(row[-1] for row in rows)
    output = Path(output)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    stem = ('固定样本' if reference else '官网首页') + instant.strftime('-%Y%m%d-%H%M%S-%f')
    def write_rows(file):
        writer = csv.writer(file)
        writer.writerow(HEADERS)
        writer.writerows([csv_value(cell) for cell in row] for row in rows)
    publish(output / (stem + '.csv'), write_rows, 'utf-8-sig')
    result = dict(as_of=instant.isoformat(timespec='seconds'), sample=len(rows), eligible=len(rows)-counts[EXCLUDED],
                  confirmed=counts[EXACT], review=counts[REVIEW], missing=counts[MISSING], excluded=counts[EXCLUDED],
                  by_channel={name: dict(Counter(row[-1] for row in rows if row[0] == name))
                              for name in dict.fromkeys(row[0] for row in rows)},
                  issues=issues, checked=checked, csv=stem + '.csv')
    latest = 'reference-latest.json' if reference else 'latest.json'
    publish(output / latest, lambda f: json.dump(result, f, indent=2, ensure_ascii=False), 'utf-8')
    if not reference and Path(state).is_file():
        write_dashboard(output, result, state)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--reference-csv', type=Path)
    mode.add_argument('--config', type=Path)
    parser.add_argument('--state', type=Path)
    args = parser.parse_args()
    if args.config and not args.state:
        parser.error('--config 需要 --state')
    result = audit(args.database, args.output, config=args.config, state=args.state, reference=args.reference_csv)
    print(json.dumps(result, ensure_ascii=False))
    if not result['eligible'] or result['issues']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
