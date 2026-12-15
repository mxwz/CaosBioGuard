# AI Assistant: Built-in Chat, Model Providers and MCP

> Applies to v0.10.0 and later. Entry points: **Intelligence → AI Assistant**, the top-level **Model Services** menu and the **Statistics** menu.

## 1. Overview

The AI Assistant page hosts **two collapsible instances** controlled by the two buttons in the header:

| Instance | Description | Requires |
|---|---|---|
| Built-in Agent | Self-hosted chat wired to this system's tools, skills and MCP servers; read **and** write | At least one model provider |
| Dify Assistant | Optional third-party instance, embedded from **your own** Dify app | Your own Dify app |

The hard-coded public Dify app and the author's quota are gone: every deployment supplies its own model key and, optionally, its own Dify app.

Built-in Agent capabilities:

- **Read**: attendance/access records, statistics, devices and online state, device details, face library, configuration, admin logs, inspection reports.
- **Write**: whitelisted configuration, sync/reconcile triggers, delete face, add face — always confirmed and audited.
- **Skills**: attendance daily report, health overview, access-anomaly brief, device fleet status.
- **MCP**: any Streamable HTTP MCP server; its tools are merged into the assistant.
- **Web search**: provider-native search (such as DeepSeek `deepseek-flash`) runs on the vendor side and returns citations automatically; alternatively configure Tavily, Bocha or a custom gateway to expose `web_search`, keeping source URLs and flagging results as unverified.
- **Delegation**: `agent_roster` / `delegate_agent` hand inspection reports, log analysis and device checks to
  specialised agents in the Agent Center; writes still require confirmation in the chat.
- **Input**: images (vision models), TXT/Markdown/CSV/JSON/log/PDF attachments.

## 2. Layout

```
agent_tools/assistant/
├─ store.py          # SQLite: providers, search sources, conversations, messages, MCP, uploads, settings
├─ providers.py      # presets, endpoint resolution, OpenAI / Anthropic streaming clients
├─ provider_probe.py # connectivity, model list and balance probes
├─ websearch.py      # Tavily / Bocha / custom web-search adapter
├─ mcp_client.py     # minimal MCP client (initialize / tools.list / tools.call)
├─ tools_catalog.py  # unified catalog over built-in tools, skills, MCP and web search
├─ service.py        # history assembly, tool loop, confirmation and resume
├─ api.py            # Flask blueprint: bootstrap, SSE, upload, legacy settings route
├─ models_api.py     # Model Services: providers / services / search / Dify / tools
└─ render.py         # Markdown rendering (escape first, render second)
```

## 3. Getting started

1. Open the top-level **Model Services → Providers**.
2. Pick a preset (DeepSeek, Qwen/DashScope, Zhipu GLM, Moonshot, SiliconFlow, OpenRouter, OpenAI, Anthropic, Ollama, vLLM, custom).
3. Enter **your own API key**. **Fetch models** pulls the provider's model IDs; you can still type any custom ID. **Test connection** performs a real completion and tries to read the balance.
4. Saving re-validates the connection. If it fails you may still save deliberately, but the UI never pretends the probe succeeded.
5. Open **AI Assistant → Built-in Agent** and start chatting; the model selector uses the configured candidate list.

Local runtimes (Ollama/vLLM) need no key: use `http://127.0.0.1:11434/v1` or `http://127.0.0.1:8000/v1`.

### Credentials

- Stored in `web_admin/data/assistant.db` (git-ignored).
- Encrypted with Fernet using `CAOS_ENCRYPTION_KEY` (or `[Security] EncryptionKey`); production refuses to save plaintext.
- APIs return masks only (`sk-****abcd`). Leave the field blank to keep the current key, or enter `-` to clear it.
- Rotating the encryption key invalidates existing ciphertext; re-enter the keys.

## 4. Tools, skills and MCP

### Built-in tools

| Tool | Type | Notes |
|---|---|---|
| `query_statistics`, `query_access`, `query_devices`, `query_device_details` | read | records and statistics |
| `query_admin_logs`, `query_agent_reports` | read | audit log, inspection reports |
| `list_faces`, `get_config` | read | face library, configuration |
| `set_config` | write | whitelist: `General.SyncInterval`, `WebAdmin.SessionTimeout`, `General.NetworkMode` |
| `trigger_sync`, `trigger_reconcile` | write | immediate sync, cloud reconciliation |
| `delete_face`, `add_face` | write | face maintenance (add needs an uploaded image and a loaded face model) |

### Confirmation and audit

1. When the model calls a write tool, the server pauses and emits `pending`; the UI renders a confirmation card.
2. **Approve** resumes the same turn via `POST /api/assistant/chat/resume`; **Reject** feeds "user declined" back to the model.
3. Successful writes are recorded in `admin_logs` with `sensitivity=high`.
4. A turn allows at most 6 tool rounds.

### MCP

- Transport: Streamable HTTP (JSON-RPC 2.0), compatible with JSON and SSE responses plus `Mcp-Session-Id`.
- Configure under **Model Services → External services**; then click **Sync tools**.
- Tools are namespaced `mcp_<server>_<tool>` to avoid collisions.
- "Confirm before call" defaults to on because third-party tools are untrusted.

### Web search

- Managed as cards under **Model Services → Web search**; Tavily, Bocha and custom POST gateways are supported.
- **Test search** runs a real query before saving.
- Once an enabled default source exists, `web_search` appears in the assistant catalog and in the Agent Center capability picker.
- Results carry source URLs and a notice that they are third-party and unverified.

## 5. Attachments

- Accepted: PNG/JPG/WebP/GIF/BMP, TXT/MD/CSV/JSON/log/INI/YAML/PY/SQL/XML, PDF; 12 MB per file.
- Text is extracted and appended to the message; PDF requires `pypdf`.
- Images are sent as base64 (`image_url` for OpenAI-compatible APIs, `image` blocks for Anthropic).
- Files live in `web_admin/data/assistant_uploads/`; the database stores metadata only.
- History is trimmed to roughly 30k characters, with each tool result capped at 8k.

## 6. Dify: optional, bring your own app

The old template embedded `https://udify.app/...`, which spent the author's quota for every visitor and could not be replaced. Dify's website embed is a public app-level link and does not need an API key; the real constraint is app ownership.

To use your own app:

1. In Dify: publish → **Embed website** → copy the `<iframe>` snippet or its URL.
2. Paste it under **Model Services → Dify reload**; the system extracts `src`.
3. Enable **Show Dify instance in the AI Assistant**.
4. Add this site's domain to Dify's iframe allowlist.
5. Click **Save and reload** or **Reload iframe**; the AI Assistant page picks up the same config.

Leave it disabled if you do not use Dify; the built-in Agent is unaffected.

> API key note: the embed mode does not use an App API key. Proxying Dify's Service API would require the app key and `/v1/chat-messages`; that mode is intentionally not enabled yet, to preserve Dify's native knowledge-base and workflow experience.

## 7. HTTP API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/assistant/bootstrap` | providers, conversations, Dify, tool counts |
| GET/POST | `/api/assistant/conversations` | list / create |
| PATCH/DELETE | `/api/assistant/conversations/<id>` | rename / delete |
| GET | `/api/assistant/conversations/<id>/messages` | history with tool traces |
| POST | `/api/assistant/chat` | SSE chat |
| POST | `/api/assistant/chat/resume` | approve/reject pending writes |
| POST | `/api/assistant/upload` | multipart upload |
| GET | `/api/assistant/uploads/<id>` | download/preview |
| GET | `/api/assistant/tools` | capability catalog |
| POST | `/api/assistant/providers/test` | legacy provider ping |
| GET | `/models/providers` | provider cards |
| GET/POST/PATCH/DELETE | `/api/models/providers[/<id>]` | provider CRUD |
| POST | `/api/models/providers/test` | real completion + model list + balance |
| POST | `/api/models/providers/models` | auto-fetch model IDs |
| GET | `/api/models/providers/<id>/balance` | query and cache balance |
| GET | `/models/services` | external-service cards |
| POST | `/api/models/services/<id>/sync` | sync MCP tools |
| GET | `/models/search` | web-search cards |
| POST | `/api/models/search/test` | test draft search config |
| GET | `/api/models/search/<id>/balance` | query search quota |
| GET | `/models/dify` | Dify embed and reload |
| PATCH | `/api/models/dify` | save Dify embed config |
| GET | `/api/models/tools` | capability catalog JSON |
| GET/POST | `/settings/assistant` | legacy entry (GET redirects to providers) |

SSE events: `meta`, `delta`, `tool_start`, `tool`, `pending`, `done`, `error`, `end`.

## 8. Statistics

The top-level **Statistics** menu has two read-only pages:

- `/stats/tokens` — token usage by day, provider and model;
- `/stats/tools` — tool calls with status, duration, heartbeats, progress events and details.

Data is stored in a separate `telemetry.db`, not in the business database. See [telemetry](telemetry_en.md) for details.

## 9. Security notes

- Admin session authentication applies to every route.
- Model output is HTML-escaped before Markdown rendering; `javascript:` links are neutralised.
- Writes require human confirmation; configuration changes are whitelisted.
- Tool results are truncated before entering the context.
- The built-in Agent has two web paths: provider-native search (currently DeepSeek `deepseek-flash` via `deepseek_web_search`, executed server-side with citations) and the local `web_search` tool exposed only after an admin configures and enables a search source. Native search is declared only for tool-enabled chat/agent calls; title and summary completions never trigger it.
- Native search sends the query to the model vendor and is billed by that vendor. Disable **Native web search** for sensitive data and use a controlled search source or no web access instead.

## 10. FAQ

**401 on test connection** — wrong key/region, or the Base URL points at the wrong host.

**Model never calls tools** — pick a model with function calling (`deepseek-chat`, `qwen-plus`, `glm-4-plus`, `gpt-4o-mini`, ...).

**"No model provider"** — enable a provider and mark it default.

**Web search is missing** — provider-native search is not listed as a local tool; check that the provider uses a native-search model (such as DeepSeek `deepseek-flash`) and that **Native web search** is enabled. For Tavily/Bocha/custom sources, enable one and mark it default; disabling the source removes `web_search` immediately.

**MCP 404** — point to the MCP endpoint (usually `/mcp`), not the service homepage.

**Blank Dify panel** — add this domain to Dify's iframe allowlist, or open the embed URL directly to verify.

## 11. Relation to HuiXueZhiDao

The interaction model (chat + tools/MCP/skills + provider settings) follows the design of the HuiXueZhiDao project, but no source code was copied or modified. This implementation is rewritten on Caos BioGuard's Flask + vanilla JS stack, and the HuiXueZhiDao repository remains read-only.