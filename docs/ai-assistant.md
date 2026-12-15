# AI 助手：自建对话、模型提供商与 MCP

> 适用版本：v0.10.0 起。管理后台「智能 → AI 助手」、一级菜单「模型服务」与「统计」。

## 1. 它是什么

AI 助手页现在是一个**双实例容器**，顶部有两个收缩按键，点哪个展开哪个，再点一次收起：

| 实例 | 说明 | 依赖 |
|---|---|---|
| 内置 Agent | 项目自建的对话界面，直连本系统的工具、技能与 MCP，可查可改 | 至少一个模型提供商 |
| Dify 助手 | 可选的第三方实例，用你自己的 Dify 应用嵌入 | 自己的 Dify 应用 |

设计目标：不再把作者的 Dify 应用和额度硬编码进公开仓库；每个部署者用自己的模型 Key、自己的 Dify 应用，或者干脆只用内置 Agent。

内置 Agent 的能力边界：

- **查**：考勤/通行记录、统计、设备与在线状态、设备详情、人脸库、配置、管理日志、巡检日报；
- **改**：修改白名单配置、触发同步/对账、删除人脸、录入人脸（需二次确认 + 审计）；
- **编排**：考勤日报、系统健康总览、拒绝通行异常简报、设备在线巡检；
- **扩展**：接入任意 MCP 服务（Streamable HTTP），工具自动并入助手；
- **联网**：模型提供商支持原生联网时（如 DeepSeek `deepseek-flash`）由厂商服务端自动搜索并附来源；也可配置 Tavily / 博查 / 自建搜索网关获得 `web_search`，回答保留原始链接并提示交叉验证；
- **派单**：通过 `agent_roster` / `delegate_agent` 把巡检日报、日志分析、设备巡检交给 Agent 中心的专职子 Agent，写操作仍在助手里二次确认。
- **输入**：图片（视觉模型）、TXT/Markdown/CSV/JSON/日志/PDF 附件。

## 2. 目录与模块

```
agent_tools/assistant/
├─ store.py          # SQLite：提供商、搜索源、会话、消息、MCP、上传、界面设置
├─ providers.py      # 预设、端点解析、OpenAI / Anthropic 流式客户端
├─ provider_probe.py # 测试连接、模型清单、余额查询
├─ websearch.py      # Tavily / 博查 / 自定义搜索源适配
├─ mcp_client.py     # 最小 MCP 客户端（initialize / tools.list / tools.call）
├─ tools_catalog.py  # 内置工具 + 技能 + MCP + 联网搜索的统一目录与执行
├─ service.py        # 历史拼装、工具循环、写操作确认与续跑
├─ api.py            # Flask 蓝图：页面数据、SSE、上传、旧设置入口
├─ models_api.py     # 模型服务中心：提供商 / 外部服务 / 搜索 / Dify / 能力清单
└─ render.py         # Markdown 渲染（先转义再渲染）

web_admin/
├─ templates/ai_assistant.html          # 双实例页面
├─ templates/models/providers.html      # 模型提供商卡片
├─ templates/models/services.html       # 外部服务卡片
├─ templates/models/search.html         # 联网搜索卡片
├─ templates/models/dify.html           # Dify 嵌入与重载
├─ templates/models/tools.html          # 能力清单
├─ static/js/assistant.js               # 会话、SSE、附件、确认卡片
├─ static/js/models.js                  # 卡片、探测、余额、搜索、Dify 重载
└─ static/css/assistant.css / models.css
```

## 3. 快速开始

1. 进入左侧一级菜单「模型服务 → 模型提供商」。
2. 点「新建提供商」，选一个预设（DeepSeek / 通义千问 / 智谱 / Kimi / 硅基流动 / OpenRouter / OpenAI / Claude / Ollama / vLLM / 自定义）。
3. 填上**你自己的** API Key，点「获取模型」可自动拉取模型 ID，也可以手填任意模型 ID；点「测试连接」会真实调用一次模型并尝试读取余额。
4. 保存前会再校验一次连接；未通过时可以选择「仍要保存」，但不会伪装成连接成功。
5. 回到「AI 助手 → 内置 Agent」，直接提问即可；模型选择器里可以切换候选模型。

> 本机模型（Ollama / vLLM）可以不填 Key，Base URL 分别形如 `http://127.0.0.1:11434/v1`、`http://127.0.0.1:8000/v1`。余额只对公开了余额接口的厂商显示，其余会明确写“不支持”。

### 凭据如何保存

- 存放位置：`web_admin/data/assistant.db`（已被 `.gitignore` 排除）。
- 加密方式：Fernet（`cryptography`），密钥来自 `CAOS_ENCRYPTION_KEY` 或 `[Security] EncryptionKey`；生产环境未配置密钥时会拒绝保存，避免明文落库。
- 页面与接口只返回掩码（如 `sk-****abcd`）；留空保存表示不修改，填 `-` 表示清空。
- 更换加密密钥后旧密文无法解密，需要重新填写 Key。

### 预设

| 预设 | Base URL | 说明 |
|---|---|---|
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-flash` 支持原生联网、图片输入与工具调用 |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-vl-max` 可读图 |
| 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | `glm-4v-plus` 可读图 |
| Moonshot | `https://api.moonshot.cn/v1` | 长上下文 |
| 硅基流动 | `https://api.siliconflow.cn/v1` | 一个 Key 聚合开源模型 |
| OpenRouter | `https://openrouter.ai/api/v1` | 海外聚合，注意网络 |
| OpenAI | `https://api.openai.com/v1` | 官方接口 |
| Anthropic | `https://api.anthropic.com` | 走 Messages 协议 |
| Ollama | `http://127.0.0.1:11434/v1` | 本机离线 |
| vLLM / 自定义 | 自填 | 任意 OpenAI 兼容网关 |

## 4. 工具、技能与 MCP

### 内置工具

内置工具来自 `agent_tools/tools.py`，与 MCP 端点、v2 Agent 接口共用同一注册器。写工具全部标注 `requires_confirmation`：

| 工具 | 类型 | 说明 |
|---|---|---|
| `query_statistics` / `query_access` / `query_devices` / `query_device_details` | 只读 | 统计与记录 |
| `query_admin_logs` / `query_agent_reports` | 只读 | 审计日志、巡检日报 |
| `list_faces` / `get_config` | 只读 | 人脸库、配置 |
| `set_config` | 写 | 仅白名单：`General.SyncInterval`、`WebAdmin.SessionTimeout`、`General.NetworkMode` |
| `trigger_sync` / `trigger_reconcile` | 写 | 立即同步、云端对账 |
| `delete_face` / `add_face` | 写 | 删除/录入人脸（录入需当轮上传图片 + 已加载人脸模型） |

### 确认与审计

1. 模型发起写工具时，服务端**不会直接执行**，而是返回 `pending` 事件，界面弹出确认卡片；
2. 用户点「批准执行」→ `POST /api/assistant/chat/resume` 续跑同一轮；点「拒绝」→ 把「用户拒绝」作为工具结果回填，模型改说替代方案；
3. 执行成功写 `admin_logs`（`assistant_<来源>_call`，`sensitivity=high`），审计页可查；
4. 默认最多 6 轮思考，超出后返回当前结果并提示继续追问；轮数、历史预算、工具结果长度等可在「Agent 中心 → 运行参数」里由管理员调整。

### MCP 接入

- 传输：Streamable HTTP（POST JSON-RPC 2.0），兼容 JSON 与 SSE 响应、`Mcp-Session-Id` 会话；
- 配置：「模型服务 → 外部服务」填名称、地址（如 `http://127.0.0.1:8931/mcp`）、可选 Bearer Token；
- 每个服务一张卡片，保存后点「同步工具」读取服务端清单；
- 「调用前确认」默认开启：MCP 工具来源不可控，默认按写操作处理；
- 同步失败会在服务卡片上显示 `last_error`，修好后再同步即可。

### 联网搜索

- 位置：「模型服务 → 联网搜索」，同样按卡片管理，可配 Tavily、博查或自建搜索网关；
- 保存前可「测试检索」，直接看第一条结果的标题与链接；
- 启用并设为默认后，助手工具目录自动出现 `web_search`，Agent 中心的能力勾选里也会出现；
- Tavily / 博查的额度查询按各自接口读取；没有余额接口的源明确显示“不支持”；
- 搜索结果带 `notice`，系统提示词要求模型保留来源链接并提示“未经本站核实”。

## 5. 附件与图片

- 允许：PNG/JPG/WebP/GIF/BMP、TXT/MD/CSV/JSON/日志/INI/YAML/PY/SQL/XML、PDF；单文件 12MB。
- 文本类直接抽取正文拼进消息；PDF 需要 `pypdf`，未安装时提示改用文本。
- 图片以 base64 传给支持视觉的模型（OpenAI `image_url`、Anthropic `image` block）；每个部署者可在提供商里关闭「支持读图」。
- 上传文件落在 `web_admin/data/assistant_uploads/`，数据库只存元信息；图片附件在对话里可直接预览。
- 历史上下文默认保留最近约 3 万字符，超出后从最早的消息开始丢弃（工具结果单条上限 8000 字符）。

## 6. Dify：保留但改为可选

### 为什么不再内置作者的 Dify

旧页面把 `https://udify.app/...` 写死在模板里，公开仓库的所有访问者都会消耗作者的 Dify 额度，也无法替换。Dify 的「网站嵌入」是**应用级公开访问**，本身不需要 API Key；真正的限制是它属于某个账号下的应用。

### 现在如何换成你自己的

1. 在 Dify 里发布应用 → 「嵌入网站」→ 复制整段 `<iframe>` 或其中的地址；
2. 打开「模型服务 → Dify 重载」，粘贴保存（系统会自动解析 `src`）；
3. 勾选「在 AI 助手里启用 Dify 面板」；
4. 在 Dify 侧的嵌入设置里，把本站域名加入允许列表（否则 iframe 会被拒绝）；
5. 点「保存并重载」或右上「重载 iframe」即可刷新预览；AI 助手页的 Dify 实例同步生效。

没有 Dify 就保持停用：页面会显示配置引导，不影响内置 Agent。

> 关于 API Key：嵌入模式不使用 App API Key。若你希望后端代理 Dify 的 Service API（隐藏嵌入、统一鉴权），需要 App API Key + `/v1/chat-messages`；当前版本未启用该模式，保留嵌入是为了兼容 Dify 已有的知识库、工作流与会话体验。

## 7. 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/assistant/bootstrap` | 提供商、会话、Dify、工具统计 |
| GET/POST | `/api/assistant/conversations` | 列表 / 新建 |
| PATCH/DELETE | `/api/assistant/conversations/<id>` | 重命名 / 删除 |
| GET | `/api/assistant/conversations/<id>/messages` | 历史消息（含工具轨迹） |
| POST | `/api/assistant/chat` | SSE 对话（`text`、`attachments`、`provider_id`、`model`） |
| POST | `/api/assistant/chat/resume` | 批准/拒绝待确认操作并续跑 |
| POST | `/api/assistant/upload` | 上传附件（multipart） |
| GET | `/api/assistant/uploads/<id>` | 读取附件 |
| GET | `/api/assistant/tools` | 能力清单 |
| POST | `/api/assistant/providers/test` | 兼容旧页面的提供商 ping |
| GET | `/models/providers` | 模型提供商卡片页 |
| GET | `/api/models/providers` | 提供商列表（含掩码与余额缓存） |
| POST/PATCH/DELETE | `/api/models/providers[/<id>]` | 新增 / 编辑 / 删除提供商 |
| POST | `/api/models/providers/test` | 真实补全 + 模型清单 + 余额 |
| POST | `/api/models/providers/models` | 自动获取模型 ID |
| GET | `/api/models/providers/<id>/balance` | 查询并缓存余额 |
| GET | `/models/services` | 外部服务卡片页 |
| POST | `/api/models/services/<id>/sync` | 同步 MCP 工具 |
| GET | `/models/search` | 联网搜索卡片页 |
| POST | `/api/models/search/test` | 用草稿配置测试检索 |
| GET | `/api/models/search/<id>/balance` | 查询搜索源额度 |
| GET | `/models/dify` | Dify 嵌入与重载页 |
| PATCH | `/api/models/dify` | 保存 Dify 嵌入配置 |
| GET | `/api/models/tools` | 能力清单 JSON |
| GET/POST | `/settings/assistant` | 旧入口兼容（GET 重定向到模型提供商） |

SSE 事件：`meta`、`delta`、`tool_start`、`tool`、`pending`、`done`、`error`、`end`。每个事件同时带 `type` 字段，便于非浏览器客户端解析。

## 8. 运行统计

一级菜单「统计」包含两个只读页面：

- `/stats/tokens`：Token 用量，按天、提供商、模型汇总；
- `/stats/tools`：工具调用，含状态、耗时、心跳、进度事件与明细。

数据写入独立的 `telemetry.db`，不污染业务库；详细说明见 [运行统计与长任务可观测性](telemetry.md)。

## 9. 安全与限制

- 管理员会话鉴权与后台一致；`/api/assistant/*` 不对外网匿名开放。
- 模型输出渲染前先做 HTML 转义，`javascript:` 链接会被降级；不允许模型直接写 HTML。
- 写操作必须人工确认，且 `set_config` 有白名单，避免模型改坏数据库/密钥配置。
- 工具结果进入上下文前截断，防止超长响应撑爆模型窗口。
- 联网有两条路：提供商原生联网（目前 DeepSeek `deepseek-flash` 的 `deepseek_web_search`，由厂商服务端搜索并返回来源）和本系统搜索源（Tavily / 博查 / 自建网关的 `web_search`）。原生联网按厂商规则计费；第三方搜索结果必须保留来源并提示核实。
- 原生联网只在对话/子 Agent 的工具请求里声明，标题生成、摘要等非工具补全不会触发搜索。
- 原生联网会把查询内容发送给模型厂商，并按厂商规则计费；涉及敏感数据时请先关掉「厂商原生联网」，改用受控搜索源或不联网。
- 单进程 SQLite + WAL，足够单机/小规模云边部署；多实例高并发请把 `assistant.db` 换到 MySQL（后续版本）。

## 10. 常见问题

**Q：测试连接 401？**
Key 不对、没有该模型的权限，或 Base URL 指到了错误区域（如把 DashScope 填成 OpenAI 域名）。

**Q：模型不调用工具，只聊天？**
部分小模型不支持 function calling。换 `deepseek-flash`、`qwen-plus`、`glm-4-plus`、`gpt-4o-mini` 等支持工具调用的模型。

**Q：内置 Agent 说「未配置模型」？**
到「模型服务 → 模型提供商」确认提供商已启用且设为默认；页面顶部的模型选择器也需要有值。

**Q：联网搜索没有出现在能力里？**
先看模型提供商是否使用支持原生联网的模型（如 DeepSeek `deepseek-flash`）并打开「厂商原生联网」；这类搜索由厂商服务端执行，不会出现在本地工具清单里。若要用 Tavily / 博查 / 自建网关，再到「模型服务 → 联网搜索」启用并设为默认搜索源，之后才会出现 `web_search`。

**Q：MCP 同步报「HTTP 404」？**
地址要填 MCP 端点（通常是 `/mcp`），不是服务首页；确认服务端启用了 Streamable HTTP。

**Q：Dify 面板空白？**
Dify 侧未把本站域名加入 iframe 白名单，或应用未发布；先在浏览器新标签直接打开嵌入地址验证。

**Q：上传 PDF 提示未安装 pypdf？**
`pip install pypdf`，或改传 TXT/Markdown。

## 10. 与慧学智导的关系

本模块的交互形态（会话 + 工具/MCP/Skills + 提供商配置）参照慧学智导项目的设计思路，但**没有复制或修改其源代码**：实现基于本项目的 Flask + 原生 JS 技术栈重写，数据模型、工具协议与安全策略均按 Caos BioGuard 现有结构落地。慧学智导仓库始终保持只读。