"""指纹手指槽位定义（左右手 + 五指）。

现场录入与核验必须区分「哪只手的哪根手指」：同一个人可以录入多根手指，
每根手指独立保存一份模板（互不覆盖）；核验时任意一根已录入手指通过即可。

存储层复用 ``bio_templates`` 既有唯一键 ``(subject, modality, device_id, backend)``：
内置指纹引擎的 ``backend`` 以 ``model:<slot>`` 区分手指槽位（无槽位的旧模板为 ``model``），
槽位 key 同时写入模板 ``meta['finger_slot']``（随模板加密同步，云端/边缘一致）。
"""

from __future__ import annotations

from typing import Dict, List, Tuple

# 展示顺序：按「左手小指 → 左手拇指，右手拇指 → 右手小指」或手掌视角更直观：
# 这里按手别 + 拇指到小指排列，UI 一眼能按顺序找到。
FINGER_SLOTS: Tuple[Tuple[str, str], ...] = (
    ('left_thumb', '左手拇指'),
    ('left_index', '左手食指'),
    ('left_middle', '左手中指'),
    ('left_ring', '左手无名指'),
    ('left_little', '左手小指'),
    ('right_thumb', '右手拇指'),
    ('right_index', '右手食指'),
    ('right_middle', '右手中指'),
    ('right_ring', '右手无名指'),
    ('right_little', '右手小指'),
)

FINGER_SLOT_LABELS: Dict[str, str] = dict(FINGER_SLOTS)
FINGER_SLOT_KEYS = frozenset(FINGER_SLOT_LABELS)
DEFAULT_FINGER_SLOT = 'right_thumb'
LEGACY_FINGER_SLOT_LABEL = '未指定手指（旧模板）'


def normalize_finger_slot(value: object, default: str = DEFAULT_FINGER_SLOT) -> str:
    """归一化手指槽位 key；未知值抛 ValueError，空值回落 default（可为 ''）。"""
    raw = str(value or '').strip().lower()
    if not raw:
        if default and default not in FINGER_SLOT_KEYS:
            raise ValueError(f'未知指纹手指槽位：{default}')
        return default
    if raw not in FINGER_SLOT_KEYS:
        raise ValueError(f'未知指纹手指槽位：{raw}（只能是左右手五指之一）')
    return raw


def finger_slot_label(slot: object) -> str:
    key = str(slot or '').strip().lower()
    if not key:
        return LEGACY_FINGER_SLOT_LABEL
    return FINGER_SLOT_LABELS.get(key, key)


def finger_backend(slot: object) -> str:
    """模板 backend 列值：无槽位保持旧约定 model，有槽位用 model:<slot> 保证一槽一行。"""
    key = str(slot or '').strip().lower()
    return f'model:{key}' if key in FINGER_SLOT_KEYS else 'model'


def slot_from_backend(backend: object) -> str:
    raw = str(backend or '').strip().lower()
    if raw.startswith('model:'):
        key = raw.split(':', 1)[1]
        if key in FINGER_SLOT_KEYS:
            return key
    return ''


def slot_label_from_meta(meta: object, backend: object = '') -> str:
    slot = ''
    if isinstance(meta, dict):
        slot = str(meta.get('finger_slot') or '').strip().lower()
    if slot not in FINGER_SLOT_KEYS:
        slot = slot_from_backend(backend)
    return slot
