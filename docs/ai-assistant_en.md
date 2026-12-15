# AI Assistant: Built-in Chat, Model Providers and MCP

> Applies to v0.7.0 and later. Entry points: **Intelligence → AI Assistant** and **Settings → Model Services**.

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
- **Delegation**: `agent_roster` / `delegate_agent` hand inspection reports, log analysis and device checks to
  specialised agents in the Agent Center; writes still require confirmation in the chat.
- **Input**: images (vision models), TXT/Markdown/CSV/JSON/log/PDF attachments.

## 2. Layout

```
agent_tools/assistant/
├─ store.py          # SQLite: providers, conversations, messages, MCP, uploads, settings
├─ providers.py      # presets, endpoint resolution, OpenAI / Anthropic streaming clients
├─ mcp_client.py     # minimal MCP client (initialize / tools.list / tools.call)
├─ tools_catalog.py  # unified catalog over built-in tools, skills and MCP
├─ service.py        # history assembly, tool loop, confirmation and resume
├─ api.py            # Flask blueprint: bootstrap, SSE, upload, settings
└─ render.py         # Markdown rendering (escape first, render second)
```

## 3. Getting started

1. Open **Settings → Model Services**.
2. Pick a preset (DeepSeek, Qwen/DashScope, Zhipu GLM, Moonshot, SiliconFlow, OpenRouter, OpenAI, Anthropic, Ollama, vLLM, custom).
3. Enter **your own API key**, click **Test connection**, save, and mark it as default.
4. Open **AI Assistant → Built-in Agent** and start chatting; the model selector switches between models of the same provider.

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
- Configure under **Model Services → External MCP services**; then click **Sync tools**.
- Tools are namespaced `mcp_<server>_<tool>` to avoid collisions.
- "Confirm before call" defaults to on because third-party tools are untrusted.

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
2. Paste it under **Model Services → Dify instance**; the system extracts `src`.
3. Enable **Show Dify instance on AI Assistant**.
4. Add this site's domain to Dify's iframe allowlist.
5. Expand **Dify Assistant** on the AI Assistant page; **Reload** re-creates the iframe.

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
| POST | `/api/assistant/providers/test` | connectivity test |

SSE events: `meta`, `delta`, `tool_start`, `tool`, `pending`, `done`, `error`, `end`.

## 8. Security notes

- Admin session authentication applies to every route.
- Model output is HTML-escaped before Markdown rendering; `javascript:` links are neutralised.
- Writes require human confirmation; configuration changes are whitelisted.
- Tool results are truncated before entering the context.
- The built-in Agent does not browse the web; external data comes only from MCP servers you configure.

## 9. FAQ

**401 on test connection** — wrong key/region, or the Base URL points at the wrong host.

**Model never calls tools** — pick a model with function calling (`deepseek-chat`, `qwen-plus`, `glm-4-plus`, `gpt-4o-mini`, ...).

**"No model provider"** — enable a provider and mark it default.

**MCP 404** — point to the MCP endpoint (usually `/mcp`), not the service homepage.

**Blank Dify panel** — add this domain to Dify's iframe allowlist, or open the embed URL directly to verify.

## 10. Relation to HuiXueZhiDao

The interaction model (chat + tools/MCP/skills + provider settings) follows the design of the HuiXueZhiDao project, but no source code was copied or modified. This implementation is rewritten on Caos BioGuard's Flask + vanilla JS stack, and the HuiXueZhiDao repository remains read-only.