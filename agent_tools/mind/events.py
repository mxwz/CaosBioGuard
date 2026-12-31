"""事件脊：常驻认知运行时（Mind）的最小不可分事件。

一条事件只描述「某个节点上发生了一个不可再分的事实」，而不是「出大事了」。
注意力打分、审议、复盘都建立在这一层之上；事件本身不可修改，只追加。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

# 事件族默认风险权重（0–1）。管理员可在 mind_settings.risk_overrides 覆盖。
RISK_TABLE: Dict[str, float] = {
    'auth.passed': 0.15,
    'auth.denied': 0.75,
    'device.online': 0.20,
    'device.offline': 0.65,
    'device.seen': 0.10,
    'system.unhealthy': 0.80,
    'system.error': 0.60,
    'signal.unclassified': 0.55,
    'speech.requested': 0.30,
    'speech.spoken': 0.20,
    'speech.live': 0.35,
    'admin.feedback': 0.20,
}
DEFAULT_RISK = 0.40

# 人类可读标签（页面与账本使用）
EVENT_LABELS: Dict[str, str] = {
    'auth.passed': '认证通过',
    'auth.denied': '认证拒绝',
    'device.online': '设备上线',
    'device.offline': '设备离线',
    'device.seen': '设备心跳',
    'system.unhealthy': '服务异常',
    'system.error': '错误告警',
    'signal.unclassified': '未归类信号',
    'speech.requested': '请求发言',
    'speech.spoken': '已发言',
    'speech.live': '现场对话',
    'admin.feedback': '管理员反馈',
}

LANE_LABELS: Dict[str, str] = {
    'deliberate': '审议',
    'archive': '归档',
    'drop': '略过',
    'paused': '暂停',
}

MAX_PAYLOAD_TEXT = 400


def event_label(event_type: str) -> str:
    return EVENT_LABELS.get(str(event_type or ''), str(event_type or '未知事件'))


def risk_for(event_type: str, overrides: Optional[Dict[str, Any]] = None) -> float:
    """事件族的风险权重；支持管理员覆盖，非法值回退默认。"""
    table = dict(RISK_TABLE)
    if isinstance(overrides, dict):
        for key, value in overrides.items():
            try:
                table[str(key)] = max(0.0, min(1.0, float(value)))
            except (TypeError, ValueError):
                continue
    if event_type in table:
        return float(table[event_type])
    return float(DEFAULT_RISK)


def _new_id(prefix: str = 'evt') -> str:
    return f'{prefix}-{uuid.uuid4().hex[:16]}'


def _trim_text(value: Any, limit: int = MAX_PAYLOAD_TEXT) -> str:
    text = str(value if value is not None else '')
    return text if len(text) <= limit else text[:limit] + '…'


@dataclass
class MindEvent:
    """认知运行时的事件信封。

    ``payload`` 只允许放判定结果（subject / modality / score / detail 等），
    不得放人脸图、特征向量、指纹模板等生物特征原始数据。
    """

    event_id: str
    type: str
    source: str = ''
    node: str = ''
    ts: float = field(default_factory=time.time)
    payload: Dict[str, Any] = field(default_factory=dict)
    causality_id: str = ''
    confidence: float = 1.0
    snapshot: Dict[str, Any] = field(default_factory=dict)
    dedupe_key: str = ''
    fingerprint: str = ''

    def __post_init__(self) -> None:
        self.event_id = str(self.event_id or '').strip() or _new_id()
        self.type = str(self.type or '').strip()
        if not self.type:
            raise ValueError('事件缺少 type')
        self.source = str(self.source or '').strip()
        self.node = str(self.node or '').strip()
        try:
            self.ts = float(self.ts)
        except (TypeError, ValueError):
            self.ts = time.time()
        if not isinstance(self.payload, dict):
            self.payload = {}
        self.payload = dict(self.payload)
        self.causality_id = str(self.causality_id or '').strip()
        try:
            self.confidence = max(0.0, min(1.0, float(self.confidence)))
        except (TypeError, ValueError):
            self.confidence = 1.0
        if not isinstance(self.snapshot, dict):
            self.snapshot = {}
        self.dedupe_key = str(self.dedupe_key or '').strip()
        self.fingerprint = str(self.fingerprint or '').strip()
        if not self.fingerprint:
            subject = str(self.payload.get('subject') or '').strip()
            self.fingerprint = f'{self.type}|{self.node}|{subject}'

    # ------------------------------------------------------------------
    @property
    def baseline_key(self) -> str:
        """基线统计的维度：事件类型 × 节点。"""
        return f'{self.type}|{self.node}'

    @property
    def subject(self) -> str:
        return str(self.payload.get('subject') or '').strip()

    @property
    def hour(self) -> int:
        return int(time.localtime(self.ts).tm_hour)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'event_id': self.event_id,
            'type': self.type,
            'source': self.source,
            'node': self.node,
            'ts': self.ts,
            'payload': self.payload,
            'causality_id': self.causality_id,
            'confidence': self.confidence,
            'snapshot': self.snapshot,
            'dedupe_key': self.dedupe_key,
            'fingerprint': self.fingerprint,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'MindEvent':
        if not isinstance(data, dict):
            raise ValueError('事件必须是对象')
        if not str(data.get('type') or '').strip():
            raise ValueError('事件缺少 type')
        return cls(
            event_id=str(data.get('event_id') or _new_id()),
            type=str(data.get('type') or ''),
            source=str(data.get('source') or ''),
            node=str(data.get('node') or ''),
            ts=data.get('ts') if data.get('ts') is not None else time.time(),
            payload=data.get('payload') if isinstance(data.get('payload'), dict) else {},
            causality_id=str(data.get('causality_id') or ''),
            confidence=data.get('confidence', 1.0),
            snapshot=data.get('snapshot') if isinstance(data.get('snapshot'), dict) else {},
            dedupe_key=str(data.get('dedupe_key') or ''),
            fingerprint=str(data.get('fingerprint') or ''),
        )


def new_event(event_type: str, payload: Optional[Dict[str, Any]] = None, *,
              node: str = '', source: str = '', ts: Optional[float] = None,
              dedupe_key: str = '', causality_id: str = '',
              confidence: float = 1.0, snapshot: Optional[Dict[str, Any]] = None,
              fingerprint: str = '', event_id: str = '') -> MindEvent:
    """构造事件；文本字段截断，保证入库体积可控。"""
    clean: Dict[str, Any] = {}
    for key, value in dict(payload or {}).items():
        if isinstance(value, str):
            clean[str(key)] = _trim_text(value)
        elif value is None or isinstance(value, (int, float, bool)):
            clean[str(key)] = value
        else:
            clean[str(key)] = _trim_text(value)
    return MindEvent(
        event_id=event_id or _new_id(),
        type=str(event_type or ''),
        source=source,
        node=node,
        ts=time.time() if ts is None else ts,
        payload=clean,
        causality_id=causality_id,
        confidence=confidence,
        snapshot=dict(snapshot or {}),
        dedupe_key=dedupe_key,
        fingerprint=fingerprint,
    )
