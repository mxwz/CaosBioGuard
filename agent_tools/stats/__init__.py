"""运行统计：Token 用量与工具调用。

数据来自 :mod:`agent_tools.telemetry` 的独立 SQLite 库，不写入业务库；
页面只读，不提供修改入口。
"""
from .api import create_stats_blueprint

__all__ = ['create_stats_blueprint']