"""边缘 Qt 界面旁路事件桥：Qt 侧只追加 JSONL，不上传业务数据、不阻塞 UI。

边缘机上的 Qt 终端（sideUI/kiosk）与 Web 管理端可能运行在同一台设备；Qt 进程通过本地
JSONL 文件把「切页 / 管理员弹层 / 解锁」等旁路信号交给认知运行时慢循环消费。文件路径
默认 ``<repo>/web_admin/data/qt_events.jsonl``，可用环境变量 ``CAOS_MIND_QT_EVENTS`` 覆盖。
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger('mind.qt_bridge')

MAX_QT_LINE_BYTES = 8 * 1024
MAX_QT_FILE_BYTES = 5 * 1024 * 1024


def default_qt_events_path() -> str:
    env_path = os.environ.get('CAOS_MIND_QT_EVENTS', '').strip()
    if env_path:
        return env_path
    try:
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(root, 'web_admin', 'data', 'qt_events.jsonl')
    except Exception:  # noqa: BLE001
        return os.path.join('web_admin', 'data', 'qt_events.jsonl')


def emit_qt_event(event_type: str, payload: Optional[Dict[str, Any]] = None, *,
                  node: str = '', path: Optional[str] = None,
                  ts: Optional[float] = None) -> bool:
    """追加一条 Qt 旁路事件；任何失败都吞掉，绝不影响 Qt 主流程。"""
    try:
        etype = str(event_type or '').strip()
        if not etype.startswith('qt.'):
            etype = 'qt.' + etype if etype else 'qt.signal'
        target = path or default_qt_events_path()
        parent = os.path.dirname(os.path.abspath(target))
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            if os.path.exists(target) and os.path.getsize(target) > MAX_QT_FILE_BYTES:
                # 简单轮转：旧文件改名；消费端发现文件变小会重置偏移，不丢后续事件
                rotated = target + '.1'
                if os.path.exists(rotated):
                    os.remove(rotated)
                os.replace(target, rotated)
        except OSError:
            pass
        record = {
            'event_id': 'qt-' + uuid.uuid4().hex[:16],
            'type': etype,
            'node': str(node or ''),
            'ts': float(ts if ts is not None else time.time()),
            'payload': dict(payload or {}),
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        if len(line.encode('utf-8')) > MAX_QT_LINE_BYTES:
            record['payload'] = {'truncated': True}
            line = json.dumps(record, ensure_ascii=False, default=str)
        with open(target, 'a', encoding='utf-8') as fh:
            fh.write(line + '\n')
        return True
    except Exception:  # noqa: BLE001
        logger.debug('写入 Qt 旁路事件失败', exc_info=True)
        return False


def drain_qt_events(service: Any, path: Optional[str] = None, *,
                    max_lines: int = 200) -> Dict[str, Any]:
    """读取 Qt 旁路 JSONL 的新增行并投递给认知运行时；返回消费统计。"""
    target = path or default_qt_events_path()
    summary: Dict[str, Any] = {'path': target, 'consumed': 0, 'ingested': 0, 'invalid': 0}
    if not os.path.exists(target):
        return summary
    store = service.store
    key = 'qt_event_offsets'
    offsets = store.get_setting(key, {})
    if not isinstance(offsets, dict):
        offsets = {}
    offset = int(offsets.get(target, 0) or 0)
    try:
        size = os.path.getsize(target)
    except OSError:
        return summary
    if size < offset:
        offset = 0
    if size == offset:
        return summary
    try:
        with open(target, 'rb') as fh:
            fh.seek(offset)
            chunk = fh.read(min(size - offset, 1024 * 1024))
    except OSError:
        return summary
    # 只消费完整行，半行留到下次，避免把正在写入的 JSON 当坏数据
    last_nl = chunk.rfind(b'\n')
    if last_nl < 0:
        return summary
    chunk = chunk[:last_nl + 1]
    new_offset = offset + len(chunk)
    now = float(service._clock()) if hasattr(service, '_clock') else time.time()
    lines = chunk.decode('utf-8', 'replace').splitlines()
    for line in lines[:max(1, int(max_lines or 200))]:
        summary['consumed'] += 1
        try:
            record = json.loads(line)
            etype = str(record.get('type') or '').strip()
            if not etype.startswith('qt.'):
                raise ValueError('not a qt event')
            payload = record.get('payload') if isinstance(record.get('payload'), dict) else {}
            ts = float(record.get('ts') or now)
            if ts > now + 300 or ts < now - 30 * 86400:
                ts = now
            event_id = str(record.get('event_id') or '').strip()
            result = service.ingest(
                etype, payload, node=str(record.get('node') or 'edge-qt'),
                source='qt', ts=ts, dedupe_key=event_id or '',
            )
            if result and not result.get('duplicate'):
                summary['ingested'] += 1
        except Exception:  # noqa: BLE001
            summary['invalid'] += 1
    offsets[target] = new_offset
    # 只保留最近 20 个路径，避免设置无限膨胀
    if len(offsets) > 20:
        offsets = dict(sorted(offsets.items(), key=lambda kv: int(kv[1] or 0))[-20:])
    store.set_setting(key, offsets, now=now)
    return summary
