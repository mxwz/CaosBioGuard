# 云边同步协议（V2 签名）

[**简体中文**](cloud-edge-sync.md) | [**English**](cloud-edge-sync_en.md)

## 1. 现状与耦合问题

旧实现中边缘端通过 `managers.py` 直接连接 MySQL / 调用云端 HTTP，问题：

1. **强耦合**：边缘端进程持有 MySQL 连接池与云端地址，云端不可达时业务写入直接失败或阻塞。
2. **无幂等**：网络超时后重试可能产生重复考勤/门禁事件。
3. **无签名**：同步接口只靠网络边界，事件可被伪造或篡改。
4. **无退避**：失败后立即重试，云端抖动时形成重试风暴。
5. **不可观测**：失败事件没有持久化死信，排障只能翻日志。

## 2. 新模型：Outbox → 批量推送 → 云端去重

```
边缘端业务写入
   │  (本地 SQLite 事务)
   ├── 业务表（records / events / biometrics）
   └── sync_outbox(event_type, payload, idempotency_key, next_at)
             │
             ▼
       SyncClient.flush()
             │  POST /api/sync/events（HMAC 签名）
             ▼
云端按 idempotency_key 去重 → 返回 accepted / duplicates
             │
             ▼
       mark_acked() / mark_retry(指数退避 + 抖动)
```

代码：`biometrics/sync.py`（`SyncOutbox` / `SyncClient` / `SyncConfig`）。

## 3. 请求契约

`POST {endpoint}`，`Content-Type: application/json; charset=utf-8`。

请求头（HMAC V2，自 v0.10.38-dev 起默认强制）：

| Header | 说明 |
|---|---|
| `X-Caos-Device` | 边缘设备标签（必须与 body.device_id 一致） |
| `X-Caos-Timestamp` | Unix 秒（字符串）；服务端允许 ±300s 偏移 |
| `X-Caos-Version` | 固定为 `'2'` |
| `X-Caos-Nonce` / `X-Sync-Nonce` | 每次请求生成的一次性随机串（`[A-Za-z0-9_-]{8,128}`），两头的值必须相同 |
| `X-Caos-Signature` | V2 签名小写 hex（见下方材料格式） |
| `X-Sync-Signature`（可选替代） | 业务 HTTP 同步接口也可用 `X-Sync-Timestamp` / `X-Sync-Version: 2` / `X-Sync-Nonce` / `X-Sync-Signature` 风格，服务端两种头风格等价识别 |

V2 签名材料（五行以 `\n` 连接）：

```text
CAOS-SYNC-V2
<METHOD 大写>
<规范化 target：path 做 percent-encode（保留 '/'），query 按键值对排序后 urlencode>
<整数时间戳>
<请求原始 body 字节的 sha256 hex>
signature = HMAC_SHA256(secret, material.encode('utf-8')).hex()
```

- **防篡改范围**：V2 同时绑定 HTTP 方法、路径（含人脸姓名）、全部 query 参数（如 `device_id`）与请求体哈希，篡改 query 或路径立即验签失败。
- **防重放**：验签与时间窗通过后，服务端在 `sync_nonces` SQLite 表中**原子占用 nonce**（跨线程/跨进程/重启后 360s 内不可重用），同一签名请求重发第二次返回 401；验签失败不占用 nonce，伪造请求无法抢先“烧毁”合法请求的 nonce。
- **旧 V1 默认拒绝**：旧格式 `HMAC_SHA256(secret, f"{timestamp}.{body}")`（无 nonce/版本头）默认返回 401。仅在迁移过渡窗口可临时设环境变量 `CAOS_SYNC_ALLOW_LEGACY=1` 或 ini `[Sync] allow_legacy_signature=true` 兼容，过渡期结束应立即关闭。
- **跨机 Bearer 与密钥一致性**：配置了 HMAC secret 后，携带合法 V2 签名的业务同步接口（`/api/face/sync/*`、`/api/sync/events` 等）即视为已认证通道，**不再强绑两端各自本地 `WebAdmin.token` 必须相同**（各路由仍会执行下述设备名单与归属授权）；在已配 secret 时，攻击者即使知道静态 Bearer token 但伪造不出合法 V2 也会被 401 拒绝（禁止降级为静态 Bearer 重放）。

请求体必须是 **canonical JSON**（`sort_keys=True`、无空格分隔符、UTF-8、不转义中文）：

```json
{
  "device_id": "edge-001",
  "sent_at": 1763500000.0,
  "events": [
    {
      "idempotency_key": "attendance:9f2c...",
      "type": "attendance",
      "payload": {"user_name": "张三", "status": "正常", "timestamp": "2026-11-18 09:01:00"},
      "created_at": 1763500000.0
    }
  ]
}
```

响应：

```json
{"accepted": ["attendance:9f2c..."], "duplicates": []}
```

- `accepted`：本次新写入的事件 key；
- `duplicates`：云端已存在、按幂等键忽略的事件 key；
- 未出现在任一列表中的 key 视为失败，进入退避重试。

## 4. 重试与死信

- 指数退避：`min(base_delay * 2^(attempts-1), 3600)` 秒，叠加 0~30% 抖动。
- `attempts >= max_attempts` 标记 `dead`，保留在 outbox 供人工重放。
- 建议边缘端每 30~60 秒调用一次 `flush()`；云端恢复后自动追平。

## 5. 云端实现要点

1. 先验签，再解析 JSON；时间戳超窗直接 401。
2. `idempotency_key` 建唯一索引；插入冲突即视为 duplicate。
3. 单事务写入本批 accepted，避免部分成功。
4. 返回前不要做重业务；异步落库可用但需保证 key 已持久化。
5. 建议按 `device_id` 做限流与审计。

## 6. 迁移步骤

1. 边缘端配置 `[Sync] endpoint/secret/device_id`，启动时 `SyncOutbox('./dd/sync_outbox.db')`。
2. 业务写入后调用 `outbox.enqueue('attendance', payload)`，替换原直接 HTTP。
3. 后台线程定时 `SyncClient.flush()`；管理页展示 `stats()` 与 `dead_letters()`。
4. 云端上线 `/api/sync/events` 后再切流量；旧 MySQL 直连保留只读回退。
5. 观察 `acked / retry / dead` 三个指标，稳定后移除直连。

## 7. 安全建议

- `secret` 使用高熵随机值，存放在环境变量或配置文件（0600 权限），不写入仓库；不同拓扑域不要混用弱口令密钥。
- 跨机同步强烈建议全链路 HTTPS；V2 HMAC 防篡改防重放，但明文 `http://` 下报文载荷与模板数据仍可被链路窃听。
- 事件 payload 不含原始生物特征模板；模板同步走独立加密通道（Fernet 模板加密存储）。

## 8. 云边一体与跨机拓扑规则（v0.10.38-dev 起）

### 8.1 官方支持的拓扑模型（单一云端权威）

全局只承认**一个云端权威**：所有业务节点（Qt 终端、Web 子进程）与事件/人脸同步都围绕它运转。

| 部署形态 | `Deployment.services` 配置 | 说明 |
|---|---|---|
| 云边同机（如树莓派一体机） | `cloud,edge` | 本地库即权威，Qt/Web 本机协作；`[Sync] endpoint` 指本机回环或置空均可，系统检测到 cloud 角色或自指本机 Web 端口时**自动禁止自代理写**，避免自调用递归耗尽 Web 线程死锁 |
| 纯云中心（无现场终端） | `cloud` | 只运行 Web 管理后台与同步接收端 |
| 云边不同机：1 台云 + N 台纯边缘 | 云：`cloud`（或一体机 `cloud,edge` 作为主云）；各边缘：`edge` | 每个边缘在 `edge.ini` 的 `[Sync] endpoint` 指向唯一主云的 `/api/sync/events`；Web 后台设置同步参数时会同步写回 `edge.ini` |

多边缘部署前提（`deploy/start.py --check` 会自动体检并告警）：

1. **设备号唯一**：每台边缘的 `[Sync] device_id`（及 `Kiosk.device_id`）必须互不相同；不得多台共用默认 `caos-terminal-01`，否则名单标签碰撞拦截与命令归属隔离会阻止误配设备同步。
2. **Ed25519 设备私钥 + 名单审批**：
   - 设备首次接触云端会在 `cloud_devices.json` 登记为 `pending`（`touch` **只在验完 `X-Device-*` Ed25519 私钥签名之后**才写入名单，伪造签名不能污染名单）。
   - 管理员在 Web「设备名单」审批为 `approved` 后，该设备才具备模板拉取/推送、删除、拉取/确认冲突裁决命令的资格。
   - **命令防冒领**：`GET /api/sync/commands` 与 `POST /api/sync/commands/<id>/ack` 强制要求已审批设备的 Ed25519 私钥签名（不接受无 UID 的纯共享 HMAC），并且只能拉取/确认属于自身绑定标签（或未在名单登记的本机别名）的命令——B 设备无法拉走 C 设备的命令、无法冒领 ack 把 C 的冲突标记为已解决。
   - **事件/冲突防伪造**：`POST /api/sync/events`、`POST /api/sync/conflicts` 即使走 HMAC V2，只要 body/URL 中的 `device_id` 指向名单里另一台设备，一律返回 403。
3. **防降级与跨机 token**：设备私钥头 `X-Device-UID / X-Device-PubKey / X-Device-Hardware / X-Device-Timestamp / X-Device-Signature` 的签名内容为 `f"{uid}.{timestamp}."`（Ed25519，base64，时间窗 ±300s）。
4. **版本一致**：V2 与旧 V1 客户端默认互不兼容，多机升级应**一次性把所有节点升级到同一新版本**（≥ v0.10.38-dev），不要长期新旧混跑。
5. **密钥与模板加密一致性**：同机 `edge.ini`（Qt 读取）与 `cloud.ini`（本机 Web 读取）共用本地 `biometrics.db`，`ensure_runtime_configs()` 会自动对齐两者的 `Security.encryptionkey` 并互补空缺 `Sync.token` ↔ `WebAdmin.token`（不覆盖非空自定义值）。跨机边缘与云端必须配置相同的 `[Sync] secret`（HMAC 密钥）。

### 8.2 官方不支持：交叉双主互联（A 云连 B 边、同时 B 云连 A 边）

两台互为 `cloud,edge` 且互相把 `[Sync] endpoint` 指向对方的拓扑属于**多主交叉写入**，没有全局事务仲裁：

- 本版本已能阻断「代理到自己本机 Web」导致的线程死锁自循环，并在 `deploy/start.py` 预检中对「含 cloud 角色却配了外部非回环 `Sync.endpoint`」打印交叉双主风险警告。
- 但两主并发写同一人脸/策略时仍会产生双向冲突裁决队列互相覆盖与同步震荡，**不能承诺逻辑无冲突**。生产环境必须指定唯一主云，其余机器一律配纯 `edge`。

### 8.3 认证因子在边缘与云端的一致安全底线

- 声纹认证因子只允许 **朗读随机数字口令（`voice_challenge`）**；自由朗读声纹 `voiceprint` 模板仅可录入保存，不能保存为门禁/登录策略，也不能作为 Web 后台登录方式（运行时同样拦截历史遗留的脏策略）。
- NFC 是非生物特征持有物因子，只能作为辅助因子放在 **`all`（全部通过）** 组合里（如 NFC+签名、NFC+人脸）；单 NFC 或 `any` 含 NFC 在策略保存与运行时均被无条件拒绝。
- 边缘现场声纹录入/核验只允许麦克风实采、禁止导入 WAV 文件；`record_microphone` 录音前先过 `probe_microphone` 硬件门禁，无物理麦克风直接返回空（防止 Linux PipeWire/PulseAudio 静音源录回全零 WAV 冒充录音成功），并检查 `arecord` 返回码与 RIFF 文件头。
- 音频后端兼容：优先 `sounddevice`（PortAudio），系统未安装 `libportaudio2` 时自动回退系统自带 ALSA `arecord`/`aplay`（需 `alsa-utils`，树莓派 Raspberry Pi OS 默认已装），无需 sudo 安装额外动态库；无硬件时明确提示去 Web 端录入或接好麦克风。

## 9. 实现状态

- 接收端：`biometrics/sync_server.py` 实现 `POST /api/sync/events`（V2 HMAC + nonce 防重放 + 设备名单归属校验、`idempotency_key` 幂等入库）、`GET /api/sync/stats`（登录可读）、`GET/POST /api/sync/settings`（仅管理员 `admin`/管理员角色可读写；分体边缘运行时同步原子写回 `edge.ini`）。
- 冲突与命令：`GET/POST /api/sync/conflicts`（GET/裁决需管理员，POST 需 V2 与设备归属）、`GET /api/sync/commands` 与 `POST /api/sync/commands/<id>/ack`（V2 + 已审批设备 Ed25519 私钥 + 归属校验）。
- 存储：`dd/sync_inbox.db`（WAL，事件/冲突/命令）、`sync_nonces.db`（防重放 nonce 表）、`cloud_devices.json`（设备公钥/指纹/绑定标签/审批状态名单）。
- 配置：`edge.ini` 与 `cloud.ini` 物理分开；`deploy/launch.py` 启动时向进程注入生效角色 `CAOS_NODE_SERVICES` 与 `CAOS_RUNTIME_SPLIT_INI=1`。
