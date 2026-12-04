"""Build a locked title from recognised procurement terms; source titles stay private."""
import re

from .taxonomy import CATEGORIES, NOTICE_TYPES


def _alternatives(words):
    return '|'.join(sorted(set(words.split()), key=len, reverse=True))


# These are common nouns for deliverables. Location, organisation, facility names,
# brands, models and project numbers have no place in the output vocabulary.
_GOODS_AND_SERVICES = """
    机械设备 挖掘机 装载机 吊车 扒渣机 起重机 叉车 压路机 推土机 工程机械
    输送带 胶带 输送机 安全阀 止回阀 阀门 管件 钢管 螺栓 轴承 滤芯 电动机
    发电机 变压器 断路器 配电柜 开关柜 水泵 离心泵 潜水泵 风机 压缩机 空压机
    变电设备 配电设备 机电设备 消防设备 通风设备 光伏组件 储能设备 电缆 电线
    光谱仪 测量仪 分析仪 检测仪 监测仪 测试仪 显微镜 色谱仪 试验机 仪器仪表
    服务器 工作站 交换机 打印机 复印机 摄像机 无人机 机器人 计算机 数据库
    网络安全 信息系统 操作系统 软件 网络设备 硬件 教材 图书 体育器材
    医疗器械 诊疗设备 药品 试剂 防护用品 办公用品 家具 食材 用品
    混凝土 钢材 水泥 砂石 沥青 建筑材料 装饰材料 管材 建材 燃料
    备品备件 零部件 备件 配件 耗材 设备 器械 仪器 物资 材料
    工程监理 工程设计 工程勘察 造价咨询 工程咨询 技术咨询
    物业管理 物业服务 保洁服务 安保服务 运输服务 物流服务 劳务服务
    检测服务 检验服务 培训服务 审计服务 餐饮服务 运维服务 运营服务
    消防设施 基础设施 污水处理 垃圾清运 道路工程 市政工程 土建工程
    装饰装修 房屋修缮 园林绿化 食堂改建
"""
_MODIFIERS = """手持式 手持 便携式 阻燃 防爆 通用 校园 教学 科研 实验室
                医疗 医用 办公 电子 工业 电气 通信 消防 维修 建筑 矿用"""
_ACTIONS = '租赁服务 维修服务 维保服务 安装服务 租赁 维修 维保 运维 安装 维护 改建 改造'
_SUBJECT = re.compile(
    rf'(?:{_alternatives(_MODIFIERS)}){{0,2}}(?:{_alternatives(_GOODS_AND_SERVICES)})'
    rf'(?:{_alternatives(_ACTIONS)})?')
_BROAD_SUBJECT = re.compile(_alternatives(
    '工程施工 装修改造 建设工程 勘察设计 施工 监理 勘察 设计 咨询 审计 修缮 改建 改造 '
    '信息化 绿化 保洁 培训 租赁 维修 运维 劳务 工程 货物 服务'))

# Discard entity clauses before reading their words as an order (e.g. a supplier
# called “某医疗器械有限公司” may itself be buying office furniture).
_ENTITY_END = re.compile(
    r'公司|集团|委员会|人民政府|管理局|财政局|教育局|分局|医院|卫生院|大学|学院|学校|'
    r'中学|小学|幼儿园|研究院|研究所|图书馆|博物馆|街道办事处|'
    r'发电厂|水泥厂|钢铁厂|机械厂|污水处理厂|选矿厂|冶炼厂|'
    r'交易中心|采购中心|交易平台|采购平台|交易网|招标网|采购网|项目经理部|项目部')
_CLAUSE = re.compile(r'[^,，。、;；:：()【】\[\]/|—\-]+')

_STAGE = re.compile(_alternatives(
    '资格预审公告 资格预审 采购意向 招标计划 采购计划 采购需求 '
    '更正公告 变更公告 澄清公告 延期公告 终止公告 废标公告 流标公告 '
    '中标候选人公示 成交候选人公示 中标结果公告 成交结果公告 中标公告 成交公告 '
    '结果公示 结果公告 合同公告 验收公告 开标记录'))
_METHOD = re.compile(_alternatives(
    '竞争性磋商 竞争性谈判 单一来源采购 单一来源 公开招标 邀请招标 框架协议采购 '
    '询比采购 询价采购 竞价采购 比选采购 谈判采购 磋商采购 询比价 询价 询比 '
    '竞价 比选 遴选 比价 采购 招标'))
_ROUND = re.compile(r'\((第?[一二三四五六七八九十1-9]次)(?:采购|招标)?\)')


# Search indexes hold source titles. A query copied from a preview may instead
# join formerly distant words. Index on a fragment guaranteed to occur in the
# source, then let the caller check the complete query against the preview.
_RAW_WORDS = set((_GOODS_AND_SERVICES + ' ' + _MODIFIERS + ' ' + _ACTIONS).split())
for _pattern in (_STAGE, _METHOD, _BROAD_SUBJECT):
    _RAW_WORDS.update(_pattern.pattern.split('|'))
_METADATA = set(CATEGORIES + NOTICE_TYPES) - {'待分类', '其他'}
_GENERATED_CHARS = set(''.join(_METADATA) + '采购公告、及与和等（）第一二三四五六七八九十123456789次')
_OUTPUT_CHARS = _GENERATED_CHARS.union(*_RAW_WORDS)


def _substrings(word):
    return {word[i:j] for i in range(len(word)) for j in range(i + 1, len(word) + 1)}


def _search_anchors():
    methods = _METHOD.pattern.split('|')
    kinds = set(methods + [m + '公告' for m in methods] + _STAGE.pattern.split('|')) | _METADATA
    # A fragment from metadata, or crossing the join from subject to procedure,
    # may be missing in the source. All other subject fragments occur verbatim.
    prefixes = {kind[:end] for kind in kinds for end in range(1, len(kind) + 1)}
    outside_subject = set().union(*(_substrings(kind) for kind in kinds))
    fragments = set().union(*(_substrings(word) for word in _RAW_WORDS))
    anchors = {word for word in fragments - outside_subject
               if not any(word[start:] in prefixes for start in range(1, len(word)))}
    # Even inside a procedure, individual characters outside the metadata and
    # punctuation vocabulary must come from the source.
    return anchors | (_OUTPUT_CHARS - _GENERATED_CHARS)


_ANCHORS = _search_anchors()
_MAX_ANCHOR_LENGTH = max(map(len, _ANCHORS))


def locked_search_anchor(term):
    """None excludes locked rows; '' needs no raw filter; otherwise search this fragment."""
    if any(char not in _OUTPUT_CHARS for char in term):
        return None
    for size in range(min(_MAX_ANCHOR_LENGTH, len(term)), 0, -1):
        for start in range(len(term) - size + 1):
            fragment = term[start:start + size]
            if fragment in _ANCHORS:
                return fragment
    return ''


def _strip_entity(match):
    clause = match[0]
    end = 0
    for entity in _ENTITY_END.finditer(clause):
        end = entity.end()
    return clause[end:]


def _literal_matches(pattern, text, raw):
    # HTML removal and entity decoding can join or create characters. Emitting
    # only intact terms also lets the raw-title index find visible matches.
    return (m for m in pattern.finditer(text) if m[0] in raw)


def _subject(text, raw):
    matches = list(_literal_matches(_SUBJECT, text, raw))
    if not matches:
        broad = next(_literal_matches(_BROAD_SUBJECT, text, raw), None)
        return broad[0] if broad else ''
    groups = [matches[0][0]]
    for previous, current in zip(matches, matches[1:]):
        gap = text[previous.end():current.start()]
        combined = groups[-1] + gap + current[0]
        if gap in ('', '及', '与', '和', '等') and combined in raw:
            groups[-1] = combined
        else:
            groups.append(current[0])
    return '、'.join(groups)


def summarize_locked_title(title, *, purchaser='', agency='', category='', notice_type='', names=()):
    """Release only controlled subject, procedure and round labels, even for legacy rows."""
    # public_text handles broken HTML, hidden elements, attributes and URLs. Import
    # locally because source_visibility also uses this projection.
    from .source_visibility import public_text

    raw = title or ''
    text = public_text(raw).casefold()
    if isinstance(names, str):
        names = (names,)
    entities = (name.strip().casefold() for name in (purchaser, agency, *(names or ())) if name)
    for name in sorted(set(entities), key=len, reverse=True):
        if name:
            text = text.replace(name, '|')
    text = text.replace('（', '(').replace('）', ')')
    if _ENTITY_END.search(text):
        text = _CLAUSE.sub(_strip_entity, text)

    subject = _subject(text, raw)
    if not subject and category in CATEGORIES and category != '待分类':
        subject = category
    stage = next(_literal_matches(_STAGE, text, raw), None)
    if stage:
        kind = stage[0]
    else:
        methods = list(_literal_matches(_METHOD, text, raw))
        # In “设备采购项目竞争性磋商公告”, “采购” introduces the subject,
        # whereas “竞争性磋商” is the specific procedure.
        method = next((m for m in reversed(methods) if m[0] not in ('采购', '招标')), None)
        method = method or (methods[-1] if methods else None)
        if method:
            kind = method[0]
            if '公告' in text[method.end():]:
                kind += '公告'
        else:
            kind = notice_type if notice_type in NOTICE_TYPES and notice_type != '其他' else '采购公告'

    result = subject + kind
    if repeat := _ROUND.search(text):
        result += f'（{repeat[1]}）'
    return result
