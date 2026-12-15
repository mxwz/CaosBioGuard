"""Agent 中心：名册、运行记录、定时巡检与 Web 管理界面。

对外只暴露 :func:`build_agency`，由 ``web_admin/app.py`` 在工具注册器与
分层 Agent 系统装配完成后调用一次；AI 助手随后可通过 ``delegate_agent`` 工具派单。
"""
from __future__ import annotations

import os
from typing import Any, Tuple

from .api import create_agency_blueprint
from .definitions import BUILTIN_AGENTS
from .service import AgencyService
from .store import AgencyStore, AgencyStoreError

__all__ = [
    'build_agency', 'AgencyStore', 'AgencyStoreError', 'AgencyService', 'BUILTIN_AGENTS',
]


def build_agency(db_manager, config_manager, tool_registry, agent_system,
                 base_dir: str, version_text: str = '',
                 notify_factory: Any = None) -> Tuple[Any, AgencyStore, AgencyService]:
    """组装 Agent 中心：SQLite 名册 → 执行服务 → HTTP 蓝图。"""
    db_path = os.environ.get('CAOS_AGENCY_DB') or os.path.join(
        base_dir, 'web_admin', 'data', 'agents.db',
    )
    store = AgencyStore(db_path)
    store.seed(BUILTIN_AGENTS)
    service = AgencyService(
        store=store,
        agent_system=agent_system,
        db_manager=db_manager,
        config_manager=config_manager,
        tool_registry=tool_registry,
        base_dir=base_dir,
        notify_factory=notify_factory,
    )
    blueprint = create_agency_blueprint(service, version_text=version_text)
    return blueprint, store, service