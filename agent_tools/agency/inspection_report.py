"""巡检日报：分类分级评估、Markdown 生成与页面 HTML 渲染。

严重度不再只看单个累计数字，而是按 5 个业务域分别评估：

    服务  健康检查是否通过
    设备  离线台数与占比（≥2 台且半数以上离线才算严重，单台离线只算告警）
    门禁  当日拒绝通行次数，区分未注册人员与高频被拒人员
    考勤  当日迟到 / 早退 / 旷工等异常人次
    日志  当日（按报告日期过滤）新增的 ERROR 日志条数与主要来源模块

最终状态取 5 类里最高的一级（critical > warning > normal），并带一句话结论和
分类列表，方便页面把「严重在哪里」直接写在标签旁边。
"""
from __future__ import annotations

import html
import json
import re
from collections import Counter
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

STATUS_LABELS = {'normal': '正常', 'warning': '告警', 'critical': '严重'}
_LEVEL_RANK = {'normal': 0, 'warning': 1, 'critical': 2}

CATEGORY_ORDER = ('service', 'device', 'access', 'attendance', 'logs')
CATEGORY_LABELS = {
    'service': '服务',
    'device': '设备',
    'access': '门禁',
    'attendance': '考勤',
    'logs': '日志',
}
CATEGORY_ICONS = {
    'service': 'fa-heart-pulse',
    'device': 'fa-desktop',
    'access': 'fa-door-open',
    'attendance': 'fa-clock',
    'logs': 'fa-terminal',
}

# 各域判定阈值（集中在这里，方便对照与调整）
THRESHOLDS = {
    'device_critical_offline': 2,      # 至少 2 台离线，且占比 ≥ 50% 才判严重
    'device_critical_ratio': 0.5,
    'access_critical_total': 10,       # 当日拒绝通行 ≥ 10 次判严重
    'access_critical_person': 5,       # 同一人被拒 ≥ 5 次判严重
    'access_critical_unregistered': 5,  # 未注册人员被拒 ≥ 5 次判严重
    'access_warning_total': 3,         # 当日拒绝通行 ≥ 3 次算告警
    'access_warning_person': 2,
    'access_warning_unregistered': 2,
    'attendance_critical_total': 5,    # 当日考勤异常 ≥ 5 条判严重
    'attendance_critical_absent': 2,   # 旷工 ≥ 2 人判严重
    'logs_critical_errors': 10,        # 当日 ERROR ≥ 10 条判严重
}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# 采集辅助：判断拒绝通行是否来自未注册人员、考勤记录属于哪类异常
# ---------------------------------------------------------------------------

_UNREGISTERED_NAMES = ('', '未知', '未注册人员', '未注册', '陌生人', '游客')


def is_unregistered_denied(record: Dict[str, Any]) -> bool:
    """拒绝通行记录是否属于未注册/未登记人员。"""
    name = str(record.get('user_name') or '').strip()
    remark = str(record.get('remark') or record.get('remarks') or '')
    blob = f'{name} {remark}'
    if name in _UNREGISTERED_NAMES or '未注册' in remark or '未登记' in remark or '未录入' in remark:
        return True
    return '未注册' in name


def attendance_kind(status: Any, remark: Any = '') -> str:
    """把考勤记录的 status/remark 归并为异常类型；正常返回空字符串。"""
    status_text = str(status or '').strip()
    remark_text = str(remark or '').strip()
    blob = f'{status_text} {remark_text}'.lower()
    if not blob.strip():
        return ''
    if any(k in blob for k in ('旷工', '缺勤', 'absent')):
        return 'absent'
    is_late = ('迟到' in blob) or ('late' in blob)
    is_early = ('早退' in blob) or ('early' in blob)
    if is_late and is_early:
        return 'late_early'
    if is_late:
        return 'late'
    if is_early:
        return 'early'
    if status_text.lower() in ('normal', '正常', '正常出勤', 'ok'):
        return ''
    if any(k in blob for k in ('请假', 'leave')):
        return ''
    return 'other'


def summarize_attendance_kinds(kinds: Dict[str, Any]) -> Dict[str, int]:
    """补齐考勤异常分类计数，过滤掉 0。"""
    result = {}
    for key in ('late', 'early', 'late_early', 'absent', 'other'):
        count = _as_int((kinds or {}).get(key))
        if count:
            result[key] = count
    return result


# ---------------------------------------------------------------------------
# 分类分级评估
# ---------------------------------------------------------------------------

def _category(code: str, level: str, text: str) -> Dict[str, Any]:
    return {
        'code': code,
        'label': CATEGORY_LABELS.get(code, code),
        'icon': CATEGORY_ICONS.get(code, 'fa-circle-info'),
        'level': level,
        'level_label': STATUS_LABELS.get(level, level),
        'text': text,
    }


def _eval_service(data: Dict[str, Any]) -> Dict[str, Any]:
    health = data.get('health') or {}
    service = str(health.get('service') or '').strip().lower()
    if service == 'ok':
        return _category('service', 'normal', '服务运行正常')
    return _category('service', 'critical', f'服务健康检查未通过（{service or "无响应"}）')


def _eval_device(data: Dict[str, Any]) -> Dict[str, Any]:
    metrics = data.get('metrics') or {}
    offline = data.get('offline') or []
    total = _as_int(metrics.get('devices_total'))
    if total <= 0:
        devices = data.get('devices') or []
        total = len(devices) if devices else _as_int(metrics.get('devices_online')) + _as_int(metrics.get('devices_offline'))
    offline_count = len(offline) or _as_int(metrics.get('devices_offline'))

    if total <= 0:
        return _category('device', 'normal', '暂无已登记设备')
    if offline_count <= 0:
        return _category('device', 'normal', f'{total} 台设备全部在线')

    names = []
    for item in offline[:3]:
        names.append(str(item.get('device_id') or item.get('machine_code') or '未知设备'))
    name_text = '、'.join(names) + (' 等' if offline_count > len(names) else '')
    last_seen = ''
    if offline_count == 1 and offline:
        last_seen = str(offline[0].get('last_seen') or '').strip()
    tail = f'（最近心跳 {last_seen}）' if last_seen else ''

    if (offline_count >= THRESHOLDS['device_critical_offline']
            and offline_count / max(total, 1) >= THRESHOLDS['device_critical_ratio']):
        level = 'critical'
    else:
        level = 'warning'
    return _category('device', level, f'{offline_count}/{total} 台设备离线：{name_text}{tail}')


def _eval_access(data: Dict[str, Any]) -> Dict[str, Any]:
    denied_total = _as_int(data.get('denied_total'))
    denied_unregistered = _as_int(data.get('denied_unregistered'))
    denied_users = data.get('denied_users') or []
    if denied_total <= 0:
        return _category('access', 'normal', '无拒绝通行')

    top_name, top_count = '', 0
    if denied_users:
        try:
            top_name, top_count = denied_users[0][0], _as_int(denied_users[0][1])
        except (TypeError, ValueError, IndexError):
            top_name, top_count = '', 0

    if (denied_total >= THRESHOLDS['access_critical_total']
            or top_count >= THRESHOLDS['access_critical_person']
            or denied_unregistered >= THRESHOLDS['access_critical_unregistered']):
        level = 'critical'
    elif (denied_total >= THRESHOLDS['access_warning_total']
          or top_count >= THRESHOLDS['access_warning_person']
          or denied_unregistered >= THRESHOLDS['access_warning_unregistered']):
        level = 'warning'
    else:
        level = 'normal'

    if level == 'normal':
        return _category('access', 'normal', f'拒绝通行 {denied_total} 次（零星拦截，未达告警阈值）')

    details = []
    if denied_unregistered:
        details.append(f'未注册人员 {denied_unregistered} 次')
    if top_count >= 2 and top_name and top_name not in _UNREGISTERED_NAMES and '未注册' not in top_name:
        details.append(f'{top_name} 被拒 {top_count} 次')
    suffix = f'（{"，".join(details)}）' if details else ''
    return _category('access', level, f'拒绝通行 {denied_total} 次{suffix}')


def _eval_attendance(data: Dict[str, Any]) -> Dict[str, Any]:
    total = _as_int(data.get('attendance_total'))
    kinds = summarize_attendance_kinds(data.get('attendance_kinds') or {})
    anomalies = sum(kinds.values())

    if total <= 0:
        return _category('attendance', 'normal', '当日暂无考勤记录')
    if anomalies <= 0:
        return _category('attendance', 'normal', f'当日考勤 {total} 条，无迟到、早退或旷工')

    absent = _as_int(kinds.get('absent'))
    if anomalies >= THRESHOLDS['attendance_critical_total'] or absent >= THRESHOLDS['attendance_critical_absent']:
        level = 'critical'
    else:
        level = 'warning'

    parts = []
    for key, label in (('late', '迟到'), ('early', '早退'), ('late_early', '迟到+早退'),
                       ('absent', '旷工'), ('other', '其他异常')):
        count = _as_int(kinds.get(key))
        if count:
            parts.append(f'{label} {count} 次')
    return _category('attendance', level, f'考勤异常 {anomalies} 条：{"、".join(parts)}')


def _eval_logs(data: Dict[str, Any]) -> Dict[str, Any]:
    levels = data.get('log_levels') or {}
    errors = _as_int(levels.get('ERROR'))
    warnings = _as_int(levels.get('WARNING'))
    if errors <= 0:
        tail = f'（WARNING {warnings} 条）' if warnings else ''
        return _category('logs', 'normal', f'当日无 ERROR 日志{tail}')

    modules = data.get('error_modules') or []
    module_text = ''
    if modules:
        try:
            module_text = f'，主要来自 {modules[0][0]} 模块 {_as_int(modules[0][1])} 条'
        except (TypeError, ValueError, IndexError):
            module_text = ''
    level = 'critical' if errors >= THRESHOLDS['logs_critical_errors'] else 'warning'
    return _category('logs', level, f'当日新增 ERROR 日志 {errors} 条{module_text}')


def evaluate_inspection(data: Dict[str, Any]) -> Dict[str, Any]:
    """按 5 个域评估巡检数据，返回状态、一句话结论与分类列表。"""
    categories = [
        _eval_service(data),
        _eval_device(data),
        _eval_access(data),
        _eval_attendance(data),
        _eval_logs(data),
    ]
    worst = max(categories, key=lambda item: _LEVEL_RANK.get(item['level'], 0))['level']
    flagged = [c for c in categories if c['level'] != 'normal']
    flagged.sort(key=lambda c: -_LEVEL_RANK.get(c['level'], 0))

    if flagged:
        summary = '；'.join(f"{c['label']}：{c['text']}" for c in flagged[:3])
        if len(flagged) > 3:
            summary += ' 等'
    else:
        summary = '各项指标正常：服务、设备、门禁、考勤与日志均无异常'

    return {
        'status': worst,
        'summary': summary,
        'categories': categories,
        'flagged': [c['code'] for c in flagged],
    }


# ---------------------------------------------------------------------------
# Markdown 日报正文
# ---------------------------------------------------------------------------

def render_inspection_markdown(report_date: str, data: Dict[str, Any], evaluation: Dict[str, Any]) -> str:
    """生成结构化 Markdown 巡检日报（模型润色失败时的兜底正文）。"""
    status = evaluation.get('status') or 'normal'
    health = data.get('health') or {}
    metrics = data.get('metrics') or {}
    offline = data.get('offline') or []
    denied_users = data.get('denied_users') or []
    attendance_status = data.get('attendance_status') or {}
    attendance_kinds = summarize_attendance_kinds(data.get('attendance_kinds') or {})
    errors = data.get('errors') or []
    levels = data.get('log_levels') or {}
    cats = {c['code']: c for c in evaluation.get('categories') or []}
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    service_ok = str(health.get('service') or '').strip().lower() == 'ok'
    flagged = [c for c in (evaluation.get('categories') or []) if c['level'] != 'normal']
    flagged_text = '、'.join(f"{c['label']}（{c['level_label']}）" for c in flagged) or '无'

    lines = [
        f'# 巡检日报 {report_date}',
        '',
        f"**总体结论：{STATUS_LABELS.get(status, status)}**　生成时间：{now}",
        f"**结论摘要：** {evaluation.get('summary') or ''}",
        f"**异常类型：** {flagged_text}",
        '',
        '## 一、系统健康',
        f"- 服务状态：{'ok' if service_ok else (health.get('service') or '异常')}",
        f"- 云端同步：{'已启用' if health.get('cloud_enabled') else '未启用'}",
        f"- MySQL：{'可连接' if health.get('mysql_connectable') else '未连接/未配置'}",
        f"- 对象存储：{'已配置' if health.get('s3_configured') else '未配置'}",
        '',
        '## 二、设备在线',
        f"- 设备总数：{_as_int(metrics.get('devices_total'))}，在线 {_as_int(metrics.get('devices_online'))}，"
        f"离线 {_as_int(metrics.get('devices_offline'))}",
    ]
    if offline:
        lines.append('- 离线清单：')
        for device in offline[:10]:
            lines.append(
                f"  - `{device.get('device_id') or device.get('machine_code') or '未知'}`"
                f"（最近心跳：{device.get('last_seen') or '无'}）"
            )
    else:
        lines.append('- 离线清单：无')

    lines += [
        '',
        '## 三、门禁异常',
        f"- 当日拒绝通行：{_as_int(data.get('denied_total'))} 次",
        f"- 其中未注册人员被拒：{_as_int(data.get('denied_unregistered'))} 次",
    ]
    if denied_users:
        lines.append('- 高频被拒人员：')
        for name, count in denied_users[:8]:
            lines.append(f'  - {name}：{count} 次')
    else:
        lines.append('- 高频被拒人员：无')
    lines.append(f"- 判定：{(cats.get('access') or {}).get('text') or '—'}")

    lines += [
        '',
        '## 四、考勤概览',
        f"- 当日考勤记录：{_as_int(data.get('attendance_total'))} 条",
        f"- 判定：{(cats.get('attendance') or {}).get('text') or '—'}",
    ]
    if attendance_kinds:
        lines.append('- 异常类型：')
        for key, label in (('late', '迟到'), ('early', '早退'), ('late_early', '迟到+早退'),
                           ('absent', '旷工'), ('other', '其他异常')):
            if attendance_kinds.get(key):
                lines.append(f'  - {label}：{attendance_kinds[key]} 次')
    if attendance_status:
        lines.append('- 考勤状态分布：')
        for name, count in sorted(attendance_status.items(), key=lambda item: -item[1])[:8]:
            lines.append(f'  - {name}：{count}')

    lines += [
        '',
        f'## 五、运行日志（{report_date} 当日）',
        f"- ERROR：{_as_int(levels.get('ERROR'))} 条，"
        f"WARNING：{_as_int(levels.get('WARNING'))} 条",
        f"- 判定：{(cats.get('logs') or {}).get('text') or '—'}",
    ]
    modules = data.get('error_modules') or []
    if modules:
        mod_text = '、'.join(f'{name} {count} 条' for name, count in modules[:4])
        lines.append(f'- 错误来源：{mod_text}')
    if errors:
        lines.append('- 最近错误：')
        for item in errors[:6]:
            raw_message = str(item.get('message') or '').strip()
            # 只取首行：waitress 等异常带多行 traceback，整段塞进列表会刷屏
            first_line = raw_message.splitlines()[0] if raw_message else ''
            lines.append(f"  - `{item.get('timestamp') or ''}` [{item.get('module') or '-'}] "
                         f"{first_line[:160]}")
    else:
        lines.append('- 最近错误：无')

    lines += ['', '## 六、建议']
    suggestions: List[str] = []
    if (cats.get('service') or {}).get('level') != 'normal':
        suggestions.append('服务健康检查未通过，先检查后台进程与数据库连接。')
    if (cats.get('device') or {}).get('level') != 'normal':
        suggestions.append(f"有 {len(offline) or _as_int(metrics.get('devices_offline'))} 台设备离线，"
                           '检查网络、电源与心跳服务。')
    if (cats.get('access') or {}).get('level') != 'normal':
        suggestions.append(f"当日拒绝通行 {_as_int(data.get('denied_total'))} 次"
                           f"（未注册人员 {_as_int(data.get('denied_unregistered'))} 次），"
                           '核对未注册人员登记、名单权限与黑名单设置。')
    if (cats.get('attendance') or {}).get('level') != 'normal':
        suggestions.append(f"当日考勤异常 {sum(attendance_kinds.values())} 条，"
                           '核对相关人员的班次规则与打卡记录。')
    if (cats.get('logs') or {}).get('level') != 'normal':
        suggestions.append(f"当日新增 ERROR 日志 {_as_int(levels.get('ERROR'))} 条，"
                           '按「运行日志 → Agent 分析」定位高频模块。')
    if not suggestions:
        suggestions.append('各项指标正常，保持当前巡检频率。')
    lines += [f'- {item}' for item in suggestions]

    lines.append(f"\n> 本报告由「{data.get('agent_name') or '巡检日报 Agent'}」自动生成，"
                 '数据来自考勤/门禁/设备/日志只读查询；日志与考勤按报告日期当日统计。')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Markdown → 页面 HTML（小型、无依赖、先转义再排版）
# ---------------------------------------------------------------------------

_INLINE_CODE_RE = re.compile(r'`([^`]+)`')
_INLINE_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')
_INLINE_LINK_RE = re.compile(r'\[([^\]]+)\]\((https?://[^\s)]+)\)')
_LIST_RE = re.compile(r'^(\s*)-\s+(.*)$')
_QUOTE_RE = re.compile(r'^\s*>\s?(.*)$')
_NUM_PREFIX_RE = re.compile(r'^\s*(?:[一二三四五六七八九十百]+[、.．]|\d+[、.．)）])\s*')

_SECTION_ICONS = (
    (('健康', '服务'), 'fa-heart-pulse'),
    (('设备',), 'fa-desktop'),
    (('门禁', '通行'), 'fa-door-open'),
    (('考勤',), 'fa-clock'),
    (('日志',), 'fa-terminal'),
    (('建议', '处置', '整改'), 'fa-lightbulb'),
    (('结论', '摘要', '概览'), 'fa-clipboard-list'),
)


def _inline(text: str) -> str:
    out = html.escape(str(text or ''), quote=False)
    out = _INLINE_CODE_RE.sub(r'<code>\1</code>', out)
    out = _INLINE_BOLD_RE.sub(r'<strong>\1</strong>', out)
    out = _INLINE_LINK_RE.sub(
        r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>', out)
    return out


def _join_para(lines: List[str]) -> str:
    text = lines[0] if lines else ''
    for nxt in lines[1:]:
        if text and nxt and (ord(text[-1]) < 128 or ord(nxt[0]) < 128):
            text += ' ' + nxt
        else:
            text += nxt
    return text


def _render_blocks(lines: List[str]) -> str:
    """渲染列表 / 引用 / 段落。支持两空格缩进的嵌套列表。"""
    out: List[str] = []
    stack: List[int] = []
    para: List[str] = []
    quote: List[str] = []

    def flush_para():
        if para:
            out.append(f'<p>{_inline(_join_para(para))}</p>')
            para.clear()

    def flush_quote():
        if quote:
            body = '<br>'.join(_inline(q) for q in quote)
            out.append(f'<blockquote>{body}</blockquote>')
            quote.clear()

    def close_lists():
        while stack:
            out.append('</li></ul>')
            stack.pop()

    for raw in lines:
        line = str(raw or '').rstrip()
        if not line.strip():
            flush_para()
            flush_quote()
            close_lists()
            continue

        match = _LIST_RE.match(line)
        if match:
            flush_para()
            flush_quote()
            indent = len(match.group(1).replace('\t', '  '))
            text = _inline(match.group(2).strip())
            while stack and indent < stack[-1]:
                out.append('</li></ul>')
                stack.pop()
            if stack and indent == stack[-1]:
                out.append('</li><li>')
            elif stack and indent > stack[-1]:
                stack.append(indent)
                out.append('<ul><li>')
            else:
                stack.append(indent)
                out.append('<ul><li>')
            out.append(text)
            continue

        qmatch = _QUOTE_RE.match(line)
        if qmatch:
            flush_para()
            close_lists()
            quote.append(qmatch.group(1))
            continue

        flush_quote()
        if stack:
            out.append('<br>' + _inline(line.strip()))
        else:
            para.append(line.strip())

    flush_para()
    flush_quote()
    close_lists()
    return '\n'.join(out)


def _section_icon(title: str) -> str:
    for keys, icon in _SECTION_ICONS:
        if any(k in title for k in keys):
            return icon
    return 'fa-circle-info'


def _clean_section_title(title: str) -> str:
    cleaned = _NUM_PREFIX_RE.sub('', str(title or '').strip()).strip()
    return cleaned or str(title or '').strip()


def split_sections(content: str) -> Tuple[List[str], List[Tuple[str, List[str]]]]:
    """把 Markdown 拆成（导语行, [(二级标题, 行列表)]）。"""
    text = str(content or '').replace('\r\n', '\n').replace('\r', '\n')
    preamble: List[str] = []
    sections: List[Tuple[str, List[str]]] = []
    cur_title: Optional[str] = None
    cur_lines: List[str] = []
    for raw in text.split('\n'):
        line = raw.rstrip()
        if line.startswith('## '):
            if cur_title is not None:
                sections.append((cur_title, cur_lines))
            cur_title = line[3:].strip()
            cur_lines = []
        elif line.startswith('# '):
            continue
        elif cur_title is not None:
            cur_lines.append(line)
        else:
            preamble.append(line)
    if cur_title is not None:
        sections.append((cur_title, cur_lines))
    return preamble, sections


def render_report_html(content: str) -> str:
    """把日报 Markdown 渲染成页面用的 HTML 分块卡片。"""
    text = str(content or '')
    preamble, sections = split_sections(text)

    lead_lines: List[str] = []
    for raw in preamble:
        line = str(raw or '').strip()
        if not line:
            continue
        # 卡片头已有标题、日期、状态徽章、一句话总结与分类标签：
        # 正文导语去掉与头部重复的总体结论、结论摘要、异常类型与生成时间
        line = re.sub(r'^\*\*总体结论[：:][^*]*\*\*\s*[　 ]*', '', line).strip()
        if not line or re.match(r'^生成时间[：:]', line):
            continue
        if re.match(r'^\*\*(结论摘要|异常类型)[：:]', line):
            continue
        lead_lines.append(line)

    parts: List[str] = []
    if lead_lines:
        items = ''.join(f'<p>{_inline(item)}</p>' for item in lead_lines)
        parts.append(f'<div class="rpt-lead">{items}</div>')

    if sections:
        cards: List[str] = []
        for title, lines in sections:
            icon = _section_icon(title)
            clean_title = html.escape(_clean_section_title(title), quote=False)
            body = _render_blocks(lines)
            if not body.strip():
                body = '<p class="rpt-muted">（无内容）</p>'
            cards.append(
                '<section class="rpt-sec">'
                f'<h4 class="rpt-sec-title"><span class="rpt-sec-ico"><i class="fas {icon}"></i></span>'
                f'{clean_title}</h4>'
                f'<div class="rpt-sec-body">{body}</div>'
                '</section>'
            )
        parts.append('<div class="rpt-grid">' + ''.join(cards) + '</div>')
    else:
        body = _render_blocks([ln for ln in text.replace('\r\n', '\n').split('\n') if not ln.startswith('# ')])
        if body.strip():
            parts.append(f'<div class="rpt-grid"><section class="rpt-sec"><div class="rpt-sec-body">{body}</div></section></div>')

    if not parts:
        return '<p class="rpt-muted">（日报内容为空）</p>'
    return '\n'.join(parts)


# ---------------------------------------------------------------------------
# 旧报告 / 外部推送报告的元信息补齐
# ---------------------------------------------------------------------------

def _normalize_categories(categories: Any) -> List[Dict[str, Any]]:
    if isinstance(categories, str):
        try:
            categories = json.loads(categories)
        except Exception:
            categories = []
    if not isinstance(categories, list):
        return []
    result = []
    for item in categories:
        if not isinstance(item, dict):
            continue
        code = str(item.get('code') or '')
        level = str(item.get('level') or 'normal')
        if level not in STATUS_LABELS:
            level = 'normal'
        result.append({
            'code': code,
            'label': str(item.get('label') or CATEGORY_LABELS.get(code, code)),
            'icon': str(item.get('icon') or CATEGORY_ICONS.get(code, 'fa-circle-info')),
            'level': level,
            'level_label': str(item.get('level_label') or STATUS_LABELS.get(level, level)),
            'text': str(item.get('text') or ''),
        })
    return result


def _section_map(content: str) -> Dict[str, str]:
    _, sections = split_sections(content)
    result: Dict[str, str] = {}
    for title, lines in sections:
        result[_clean_section_title(title)] = '\n'.join(lines)
    return result


def parse_report_metrics(content: str) -> Optional[Dict[str, Any]]:
    """从旧版 / 外部 Markdown 日报里抽取评估所需的指标；完全识别不到时返回 None。"""
    text = str(content or '')
    sections = _section_map(text)

    def pick(*names: str) -> str:
        for name in names:
            for key, body in sections.items():
                if name in key:
                    return body
        return ''

    health_body = pick('健康', '服务')
    device_body = pick('设备')
    access_body = pick('门禁', '通行')
    attendance_body = pick('考勤')
    logs_body = pick('日志')

    found = False
    data: Dict[str, Any] = {
        'health': {'service': 'ok'},
        'metrics': {},
        'offline': [],
        'denied_total': 0,
        'denied_unregistered': 0,
        'denied_users': [],
        'attendance_total': 0,
        'attendance_kinds': {},
        'log_levels': {},
        'error_modules': [],
    }

    match = re.search(r'服务状态[：:]\s*([A-Za-z\u4e00-\u9fa5_-]+)', health_body or text)
    if match:
        found = True
        data['health']['service'] = match.group(1).strip().lower()

    match = re.search(r'设备总数[：:]\s*(\d+)\s*[，,]\s*在线\s*(\d+)\s*[，,]\s*离线\s*(\d+)', device_body or text)
    if match:
        found = True
        total, online, offline = (int(x) for x in match.groups())
        data['metrics'] = {
            'devices_total': total, 'devices_online': online, 'devices_offline': offline,
        }
        if offline:
            names = re.findall(r'^\s*-\s*`([^`]+)`', device_body, flags=re.M)
            data['offline'] = [{'device_id': name} for name in names[:offline]]
            while len(data['offline']) < offline:
                data['offline'].append({'device_id': '未知设备'})

    match = re.search(r'拒绝通行[：:]\s*(\d+)\s*次', access_body or text)
    if match:
        found = True
        data['denied_total'] = int(match.group(1))
    match = re.search(r'未注册人员(?:被拒)?[：:]\s*(\d+)|未注册人员\s*(\d+)\s*次', access_body or '')
    if match:
        data['denied_unregistered'] = int(match.group(1) or match.group(2) or 0)
    elif data['denied_total']:
        names = re.findall(r'^\s*-\s*([^：:\n]+?)[：:]\s*(\d+)\s*次', access_body, flags=re.M)
        for name, count in names:
            name = name.strip().strip('`')
            if not name or '拒绝通行' in name or '未注册' in name:
                continue
            data['denied_users'].append((name, int(count)))

    match = re.search(r'(?:今日|当日)考勤记录[：:]\s*(\d+)\s*条', attendance_body or text)
    if match:
        found = True
        data['attendance_total'] = int(match.group(1))
    kinds: Counter = Counter()
    for key, label in (('late', r'迟到'), ('early', r'早退'), ('late_early', r'迟到\s*[+＋]\s*早退'),
                       ('absent', r'旷工|缺勤'), ('other', r'其他异常|异常')):
        counts = re.findall(label + r'[：:]?\s*(\d+)\s*(?:次|条)?', attendance_body or '')
        if counts:
            kinds[key] += max(int(c) for c in counts)
    # 状态分布行（- 迟到：3）也能兜底
    for name, count in re.findall(r'^\s*-\s*(迟到|早退|旷工|缺勤|请假|异常)[：:]\s*(\d+)', attendance_body, flags=re.M):
        key = {'迟到': 'late', '早退': 'early', '旷工': 'absent', '缺勤': 'absent', '异常': 'other'}.get(name)
        if key and key not in kinds:
            kinds[key] = int(count)
    if kinds:
        data['attendance_kinds'] = dict(kinds)

    match = re.search(r'ERROR[：:]\s*(\d+)\s*条\s*[，,]\s*WARNING[：:]\s*(\d+)\s*条', logs_body or text)
    if match:
        found = True
        data['log_levels'] = {'ERROR': int(match.group(1)), 'WARNING': int(match.group(2))}
    mod_counts = Counter()
    for module in re.findall(r'\[([^\]\s][^\]]*?)\]\s', logs_body or ''):
        mod_counts[module.strip()] += 1
    match = re.search(r'错误来源[：:]\s*(.+)', logs_body or '')
    if match:
        mod_counts = Counter()
        for part in re.split(r'[、,，]\s*', match.group(1).strip()):
            m2 = re.match(r'(.+?)\s*(\d+)\s*条', part)
            if m2:
                mod_counts[m2.group(1).strip()] = int(m2.group(2))
    if mod_counts:
        data['error_modules'] = mod_counts.most_common(5)

    return data if found else None


def derive_report_meta(content: str, status: str = 'normal', summary: Any = '',
                       categories: Any = None) -> Dict[str, Any]:
    """补齐日报的展示元信息：优先用落库字段，老数据/外部推送则从正文反推。"""
    status = str(status or 'normal')
    cats = _normalize_categories(categories)
    summary = str(summary or '').strip()
    if summary and cats:
        return {'status': status, 'summary': summary, 'categories': cats}

    data = parse_report_metrics(content)
    if data is not None:
        evaluation = evaluate_inspection(data)
        return {
            'status': evaluation['status'],
            'summary': summary or evaluation['summary'],
            'categories': cats or evaluation['categories'],
        }

    fallback_summary = summary
    if not fallback_summary and status in ('warning', 'critical'):
        fallback_summary = '外部推送的巡检日报，未附带具体原因说明'
    return {'status': status, 'summary': fallback_summary, 'categories': cats}