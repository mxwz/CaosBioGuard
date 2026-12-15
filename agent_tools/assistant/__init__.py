"""AI 助手子包：自建对话、模型提供商、MCP 接入与工具编排。

对外只暴露 :func:`build_assistant`：由 ``web_admin/app.py`` 在装配完成后调用一次，
返回 Flask 蓝图与存储/服务实例，其余模块保持可独立测试。
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Tuple

from agent_tools.telemetry import TelemetryStore

from .api import create_assistant_blueprint, dify_config, parse_embed
from .mcp_client import MCPClient, MCPError
from .models_api import create_model_center_blueprint
from .providers import PRESETS, ProviderClient, ProviderError, list_presets, resolve_endpoint
from .service import ChatService
from .store import AssistantStore, StoreError
from .tools_catalog import ToolRunner

__all__ = [
    'build_assistant', 'AssistantStore', 'StoreError', 'ChatService', 'ToolRunner',
    'ProviderClient', 'ProviderError', 'MCPClient', 'MCPError', 'PRESETS',
    'list_presets', 'parse_embed', 'resolve_endpoint', 'dify_config',
]


def build_assistant(db_manager, config_manager, tool_registry, agent_system,
                    base_dir: str, version_text: str = '',
                    agency: Any = None) -> Tuple[Any, Any, AssistantStore, ChatService, TelemetryStore]:
    """组装 AI 助手：存储 → 工具目录 → 对话服务 → HTTP 蓝图（对话 + 模型服务中心）。"""
    db_path = os.environ.get('CAOS_ASSISTANT_DB') or os.path.join(
        base_dir, 'web_admin', 'data', 'assistant.db',
    )
    store = AssistantStore(db_path, config_manager)
    telemetry_path = os.environ.get('CAOS_TELEMETRY_DB') or os.path.join(
        base_dir, 'web_admin', 'data', 'telemetry.db',
    )
    telemetry = TelemetryStore(telemetry_path)

    def _audit(actor: str, action: str, target: str, details: str, sensitivity: str) -> None:
        try:
            db_manager.add_admin_log(actor or 'assistant', action, target, details, sensitivity)
        except Exception:
            pass

    runner = ToolRunner(
        tool_registry=tool_registry,
        catalog=getattr(agent_system, 'catalog', None),
        store=store,
        audit=_audit,
        upload_root=os.path.join(base_dir, 'web_admin', 'data', 'assistant_uploads'),
        agency=agency,
        telemetry=telemetry,
        limits_provider=getattr(agency, 'runtime_settings', None),
    )
    runner.refresh()

    def _context() -> dict:
        context = {
            'version': version_text or '未知',
            'mode': '未知',
            'cloud_enabled': False,
            'user': 'admin',
            'device_count': '未知',
            'now': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        try:
            context['mode'] = config_manager.get_mode()
            context['cloud_enabled'] = bool(config_manager.get_cloud_enabled())
        except Exception:
            pass
        try:
            context['device_count'] = len(db_manager.get_all_devices() or [])
        except Exception:
            pass
        try:
            from flask import has_request_context, session
            if has_request_context():
                context['user'] = session.get('user') or 'admin'
        except Exception:
            pass
        return context

    service = ChatService(
        store, runner, _context,
        limits_provider=getattr(agency, 'runtime_settings', None),
    )
    blueprint = create_assistant_blueprint(
        store=store,
        service=service,
        runner=runner,
        config_manager=config_manager,
        db_manager=db_manager,
        base_dir=base_dir,
        version_text=version_text,
    )
    model_blueprint = create_model_center_blueprint(store, runner, version_text=version_text)
    return blueprint, model_blueprint, store, service, telemetry
