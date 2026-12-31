"""常驻认知运行时（Mind）。

由 ``web_admin/app.py`` 在能力目录与模型服务装配完成后调用 :func:`build_mind` 一次。
阶段 0/1 为**观察模式**：只读事件、打分、审议、记账与复盘，不注册任何执行器。
设计文档见 ``docs/cognitive-runtime-design.md``。
"""
from __future__ import annotations

import os
from typing import Any, Tuple

from .api import create_mind_blueprint
from .bus import EventBus, emit_global, get_global_bus
from .events import EVENT_LABELS, LANE_LABELS, MindEvent, event_label, new_event
from .salience import compute_salience, route_lane
from .service import MindService
from .store import MindStore
from .voice import SpeechService

__all__ = [
    'build_mind', 'MindStore', 'MindService', 'MindEvent', 'new_event', 'emit_global',
    'get_global_bus', 'EventBus', 'compute_salience', 'route_lane', 'event_label',
    'EVENT_LABELS', 'LANE_LABELS', 'SpeechService',
]


def build_mind(db_manager: Any = None, config_manager: Any = None, base_dir: str = '',
               version_text: str = '', assistant_store: Any = None,
               telemetry: Any = None) -> Tuple[Any, MindStore, MindService]:
    """组装认知运行时：SQLite 存储 → 服务 → HTTP 蓝图。

    数据库路径默认 ``web_admin/data/mind.db``，可用环境变量 ``CAOS_MIND_DB`` 覆盖。
    """
    db_path = os.environ.get('CAOS_MIND_DB') or os.path.join(base_dir, 'web_admin', 'data', 'mind.db')
    store = MindStore(db_path)
    service = MindService(
        store=store,
        bus=get_global_bus(),
        db_manager=db_manager,
        assistant_store=assistant_store,
        telemetry=telemetry,
        base_dir=base_dir,
    )
    blueprint = create_mind_blueprint(service, version_text=version_text)
    return blueprint, store, service
