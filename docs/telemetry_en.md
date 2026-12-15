# Runtime statistics and long-task observability

The Statistics center keeps token usage and tool execution separate from business data. The default
database is `web_admin/data/telemetry.db` (override with `CAOS_TELEMETRY_DB`). Pages are read-only.

## Pages

| Menu | Page | Path |
| --- | --- | --- |
| Statistics | Token usage | `/stats/tokens` |
| Statistics | Tool calls | `/stats/tools` |

Token usage shows totals, input/output, cached tokens, daily bars, per-provider and per-model breakdowns,
and the latest 100 calls. Tool calls shows success rate, errors, heartbeats, average/max duration, per-tool
summary and call details with arguments, result, error and a complete event timeline.

APIs:

- `GET /api/stats/usage`
- `GET /api/stats/tools`
- `GET /api/stats/tools/<call_id>`

Filters: `days`, `source`, `model`, `status`, `tool`, `limit`.

## Data model

- `llm_usage`: one row per provider `usage` event; supports OpenAI and Anthropic field names.
- `tool_calls`: tool, source, status, duration, error, redacted argument/result previews, heartbeat count,
  conversation/run/agent ids.
- `tool_events`: start, heartbeat, progress and finish events.

Argument previews recursively redact keys containing `key`, `token`, `secret`, `password` or `authorization`.

## Long tasks and watchdogs

The sub-agent timeout is a **no-progress timeout**, not a fixed wall-clock kill:

- streaming model text resets the timer;
- a tool returning normally gives the model a fresh timeout window to summarise;
- `ToolRunner` writes an **outer process heartbeat** every `tool_heartbeat_seconds` (default 15s);
- tools can call `agent_tools.tool_runtime.report_progress(...)` without holding the runner;
- agents can use `wait_for`; its limit is `tool_wait_max_seconds` (default 60s);
- `AgentLoop` enforces `timeout_seconds > tool_wait_max_seconds` in code.

A process heartbeat only proves the execution thread is alive, not that business work advanced.
The tool call page shows both the heartbeat count and the **last business progress** timestamp.
A call stuck in `running` with an old last-progress timestamp, or an error result, needs investigation.
A long job that keeps reporting progress is healthy.

Tools run synchronously; a timeout stops waiting, but does not kill a write that is already in progress.
This avoids half-written data.

## Settings

Two new persisted runtime limits:

- `tool_heartbeat_seconds`
- `tool_wait_max_seconds`

Each still has editable default/min/max values in Agent Center → Runtime settings.

## Relation to HuiXueZhiDao

The layout follows the same product idea (runtime statistics), but is rebuilt with this project's Flask,
Bootstrap and vanilla JS dark-card UI. No Vue components were copied and no HuiXueZhiDao source was modified.