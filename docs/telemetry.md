# 运行统计与长任务可观测性

统计中心把「模型用了多少 Token」「工具跑了多久、是否还活着」从业务库里独立出来，默认写入
`web_admin/data/telemetry.db`（可用 `CAOS_TELEMETRY_DB` 覆盖）。页面只读，不提供修改入口。

## 1. 菜单与页面

| 一级菜单 | 二级页面 | 路径 |
| --- | --- | --- |
| 统计 | Token 用量 | `/stats/tokens` |
| 统计 | 工具调用 | `/stats/tools` |

- **Token 用量**：总 Token、输入/输出、缓存命中、每日柱状图、按提供商、按模型汇总、最近 100 次调用。
- **工具调用**：调用次数、成功率、失败数、心跳数、平均/最长耗时、按工具汇总、最近调用；点一行查看参数、结果、错误和完整心跳/事件时间线。

筛选参数：`days`（1–365）、`source`、`model` / `status`、`tool`、`limit`。API：

- `GET /api/stats/usage`
- `GET /api/stats/tools`
- `GET /api/stats/tools/<call_id>`

## 2. 数据来源

- `llm_usage`：对话助手与子 Agent 每次收到厂商 `usage` 事件就记一条；兼容 OpenAI 的
  `prompt_tokens/completion_tokens` 与 Anthropic 的 `input_tokens/output_tokens`。
- `tool_calls`：工具名、来源、状态、耗时、错误、参数/结果预览、心跳次数、关联的对话/运行记录。
- `tool_events`：开始、心跳、结束以及工具自己写的进度事件。

参数预览会递归脱敏 `key/token/secret/password/authorization` 字段；不记录完整密钥。

## 3. 长任务与看门狗

子 Agent 的 `timeout_seconds` 现在是「连续无进展超时」，不再是写死的总时长：

- 模型流式输出文字会重置计时；
- 工具正常返回后会再给模型一个完整的超时窗口做总结，长命令跑完后不会被旧 deadline 截断；
- 工具执行期间由 `ToolRunner` 每 `tool_heartbeat_seconds`（默认 15 秒）写一次**外层进程心跳**；
  心跳只证明执行线程还活着，不代表业务已经推进；进度要看工具主动上报的事件，
  工具调用页会同时显示“进程心跳”和“最后业务进度”。
- 工具代码可在执行线程里调用 `agent_tools.tool_runtime.report_progress('已处理 30%', 30)` 主动写进度，
  不需要拿到 `ToolRunner` 实例；`wait_for` 已内置每 5 秒一次的等待进度；
- Agent 可用 `wait_for` 分段等待外部任务，单次上限由 `tool_wait_max_seconds`（默认 60 秒）控制；
- `wait_for` 期间心跳持续写入，不会被当成卡死。

代码层硬约束：`AgentLoop.timeout_seconds` 必须大于 `tool_wait_max_seconds`；即使管理员把超时配得更小，运行时也会抬到等待上限 + 1 秒。

需要区分两种情况：

1. **任务确实很长**：工具仍在执行、心跳持续增加，属于正常流程；等它返回后继续总结。
2. **真的卡住**：心跳停止、状态长期停在 `running`，或工具返回错误。此时看工具详情和事件，不要靠反复重试掩盖。

当前工具是同步 Python 调用，超时只停止「继续等」，不会强制杀死已经进入写操作的线程；这是为了避免写一半被强杀造成数据不一致。

## 4. 运行参数

「Agent 中心 → 运行参数」新增并可持久化：

- `tool_heartbeat_seconds`：工具心跳间隔，默认 15 秒；
- `tool_wait_max_seconds`：单次工具最长等待，默认 60 秒。

每个参数仍可设置默认值、最小值、最大值，保存到 `agency_settings.runtime_limits`，重启后保留。

## 5. 与慧学智导的关系

统计页的交互参考了慧学智导的「运行统计」思路，但使用本项目现有的 Flask + Bootstrap + 原生 JS 和深色卡片风格重新实现；没有复制其 Vue 组件，也没有修改其源码。