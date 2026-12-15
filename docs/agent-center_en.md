# Agent Center: main agent + sub-agents

The Agent Center turns inspection reports, log analysis and device checks into managed agents. A main agent
routes work; sub-agents own one domain each. Agents can be run manually, on a daily schedule, or from the
built-in AI assistant through `delegate_agent`. Source code lives in `agent_tools/agency/`; the shared
capability catalog lives in `agent_tools/capabilities.py`. Only this Agent framework is kept in the project;
the legacy `agent_tools/agents/` orchestration layer has been removed.

## Entry points

- Sidebar **Intelligent → Agent Center** (`/agents`).
- Inspection report page: **Generate now** / **Agent settings**.
- Runtime logs page: **Agent analysis**.
- Device management page: **Agent inspection**.
- In the AI assistant, ask for an inspection report or log analysis and it delegates to the matching agent.

## Built-in agents

| Agent | Responsibility | Default schedule |
| --- | --- | --- |
| Main agent | Understand, route, summarize | — |
| Inspection agent | Health, devices, denied access, attendance and logs → report + push | Daily 08:30 |
| Log agent | Error/warning aggregation, noisy modules, troubleshooting order | Off (custom time) |
| Query agent | Attendance, access, statistics, system/admin logs | — |
| Device agent | Device list, details and online check | — |
| Face library agent | List/add/delete faces (writes require confirmation) | — |
| Config agent | Read config, change whitelisted fields (confirmation required) | — |
| System agent | Health check, sync, face reconciliation | — |
| Skill agent | Composite skills such as attendance report | — |

Built-in agents can be renamed, re-scoped, scheduled, enabled/disabled, but not deleted. Custom agents can be
deleted; their run history is retained.

With a search source configured under **Model Services → Web search**, the capability picker also exposes
`web_search`. It is off by default; enable it per agent so not every background job reaches the public web.

## Inspection report flow

1. Read-only tools for the current day: `health_check`, `query_devices`, `query_access(Denied)`,
   `query_attendance`, `query_statistics`, `query_system_logs`.
2. Status: `critical` when health fails, ≥ 3 devices are offline and ≥ 50% of the fleet, or ≥ 10 errors;
   `warning` when any device is offline, any denial exists, or any error exists; otherwise `normal`.
3. Render Markdown with health, devices, access anomalies, attendance, logs and suggestions. If a model is
   configured and polishing is enabled, the model rewrites the narrative **without changing numbers**; any
   model failure falls back to the rule-based text.
4. Save to `agent_reports` and optionally notify via the existing `agent_report` subscription.
5. Duplicate protection: one report per day unless the operator explicitly forces a regeneration. Scheduled
   runs are de-duplicated by `agent_schedule_fires(agent_id, run_date)`, with one catch-up run after a restart.

Push modes: abnormal only (default), always, or never.

## Log analysis

- **Disabled by default.** It runs only when triggered manually, from the logs page or by the assistant. Enable
  the daily schedule in the Agent Center and set any `HH:MM` if you want automatic analysis.
- Reads the last 24 hours (configurable 1–720) up to 500 system logs (configurable 50–2000).
- Reports ERROR/WARNING counts, error ratio, noisy modules, repeated messages and troubleshooting advice.
- `critical` when ERROR ≥ 20, or sample ≥ 20 with an error ratio ≥ 25%; `warning` when any ERROR exists.
- Disabling the schedule does not block the conversation: the assistant and main agent can still call
  `query_system_logs` directly.

## Configuration and dispatch

Each generic sub-agent exposes:

- **Capability boundary** — the tools/skills it may call.
- **Multi-round execution** — on by default for generic sub-agents. Configure max thinking rounds, max tool
  calls and timeout. The timeout is a no-progress timeout: streaming text or a tool returning normally resets
  it; tools write a heartbeat every 15 seconds and agents can use `wait_for` in 60-second slices. Their allowed
  ranges come from **Agent Center → Runtime settings**, not hard-coded values. The model can inspect a result
  and call another capability before answering; when a limit is reached it summarizes what it has. Inspection
  and log agents keep their fixed pipelines and do not show this option.
- **Optional model provider** — configured in **Model Services → Providers**. Tool-only agents do not need one.
- **Daily schedule**, push mode, LLM polishing toggle and enable switch. The log agent also exposes its analysis
  window and log limit; its schedule is off by default.

**Agent Center → Runtime settings** stores all tunable limits in `agency_settings` and applies them immediately:

- Each parameter has a default, minimum and maximum; agents without an override use the default, while
  per-agent values are clamped into the configured range.
- Covers sub-agent rounds, tool calls, timeout, heartbeat interval, wait limit, context budget, tool-result
  and trace limits, context compaction, main-agent step/parallel counts, and assistant chat rounds, history
  budget, tool-result, preview and image limits.
- Code enforces `timeout > wait limit` even if an operator saves a smaller timeout. Tool heartbeats and
  progress events are visible in **Statistics → Tool calls**.

Dispatch modes:

1. Automatic: keyword rules split the request into sub-tasks (the count is the **main-agent max steps** runtime
   setting, default 3), then a model planner is used when rules miss. Results run in order and are summarized.
   Tick **parallel read-only** to run selected read-only agents concurrently; concurrency is also configurable.
2. Explicit: choose one target agent in the dispatch console.

All writes still return `pending_confirmation`; the multi-round loop stops when it reaches a write and nothing
executes until the operator approves it in the page or the assistant. Successful runs are written to
`admin_logs`.

## Storage and APIs

Database: `web_admin/data/agents.db` (override with `CAOS_AGENCY_DB`).

- `agent_definitions` — roster and settings
- `agent_runs` — trigger, status, input/output, duration
- `agent_schedule_fires` — per-day schedule de-duplication
- `agency_settings` — global runtime limits saved by the administrator (`runtime_limits`)

Admin-only endpoints:

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/agents` | Snapshot: agents, counts, catalog, providers, runtime limits, recent runs |
| POST | `/api/agents` | Create a custom agent |
| PATCH | `/api/agents/<id>` | Update configuration |
| DELETE | `/api/agents/<id>` | Delete a custom agent |
| POST | `/api/agents/<id>/toggle` | Enable/disable |
| POST | `/api/agents/<id>/run` | Run with `goal`/`intent`/`arguments`/`confirmed`/`force` |
| POST | `/api/agents/dispatch` | Main-agent dispatch (`goal`, optional `agent_id`, optional `parallel`) |
| GET | `/api/agents/runtime` | Read global runtime limits |
| PATCH | `/api/agents/runtime` | Save global runtime limits (`limits`) |
| GET | `/api/agents/runs` | Run history (without large outputs) |
| GET | `/api/agents/runs/<run_id>` | Full run detail |

The legacy `/api/agent/v2/*` routes were removed together with `agent_tools/agents/`; use the `/api/agents/*`
routes above for programmatic access.

Assistant tools: `agent_roster` and `delegate_agent`. Runtime tools available to sub-agents regardless of the
capability boundary: `wait_for` (heartbeat-backed waiting) and `tool_logs` (inspect recent tool events).

## Safety

- No model keys are stored in the agent database; providers are referenced by id.
- Log analysis is read-only. When LLM polishing is enabled, only statistics and masked samples are sent to the
  configured model.
- Reports never include passwords, tokens or face embeddings.
- The scheduler runs inside the web process. In multi-process deployments, run the scheduler in one process or
  set `CAOS_DISABLE_AGENT_SCHEDULER=1` elsewhere.

## Troubleshooting

- **No scheduled report**: check the agent is enabled, the schedule is on, and the time is correct. If a report
  already exists for the day, the scheduler skips it.
- **No notification**: check the push mode and the `agent_report` subscription under **Settings → Notifications**.
- **Polishing failed**: test the provider in **Model Services**; the rule-based report is still saved.
- **Assistant does not delegate**: confirm the target agent is enabled and mention the task explicitly
  (inspection report / log analysis).