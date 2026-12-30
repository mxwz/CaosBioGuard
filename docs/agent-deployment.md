# CaosBioGuard Agent 部署与运维手册

[**简体中文**](agent-deployment.md) | [**English**](agent-deployment_en.md)

> 读者：AI Agent、自动化脚本、远程运维助手。  
> 人类部署请看 [`小白部署与使用指南.md`](小白部署与使用指南.md)。  
> 本手册只写 Agent 需要的判断、命令、验收和禁区，不重复讲界面怎么点。

---

## 0. Agent 的任务边界

Agent 可以做：

- 检查环境、读配置、校验部署组合；
- 按用户确认的角色生成/修改 `edge.ini` 和/或 `cloud.ini`（绝不新建或修改废弃的 `config.ini`）；
- 安装依赖、启动/停止/重启、看日志、做健康检查；
- 诊断同步、单实例、多云端、端口、模型、相机问题；
- 在用户明确要求时提交代码/文档。

Agent 不可以擅自做：

- 删除或覆盖 `dd/`、`sideUI/face_images/`、`web_admin/uploads/`；
- 用 `git reset --hard`、强制推送、覆盖用户未提交改动；
- 同时启动两个 `services=cloud` 的实例；
- 把 `6100` 直接暴露公网；
- 把密钥、密码、Token 写进 Git、日志正文或最终回答；
- 在没确认角色前，凭“看起来像”就改 `services`；
- 用 Docker / Compose 部署生产，或拉取仓库遗留的 `caos-web:latest` 镜像用于生产（CI 已关闭自动推送且已禁用 `Deploy Cloud` 工作流，严禁擅自恢复这些工作流）；
- 绕过应用层策略校验直接写 SQLite/MySQL 篡改认证策略（如往 `bio_auth_policies` 插 `voiceprint` 或单 `nfc`）。

遇到“需要用户决定”的岔路，先问，不要猜：

1. 这台机器是云端、边缘，还是两者同机？
2. 有没有第二台边缘？
3. 是否已有云端在跑？如果有，哪台是正式云端？
4. 数据以哪边为准：本地已有人员库，还是云端空库？

---

## 1. 不可违反的约束

| 约束 | 说明 |
|---|---|
| 一套源码 | 不复制“云端版/边缘版”两份代码 |
| 一个全局云端 | 整个系统只能有一个 `services` 含 `cloud` 的正式云端 |
| 一台机器一个实例 | 同一台机器只能有一个 `deploy/launch.py` 实例；重复启动会被锁拒绝 |
| 一台机器一个边缘 | 不要在同一台机器上跑两个边缘；多边缘用多台机器/虚拟机 |
| `device_id` 唯一 | 每台边缘的 `[Sync] device_id` 必须不同 |
| secret 一致 | 云端与所有边缘的 `[Sync] secret` 必须完全相同 |
| 数据不共享 | `dd/`、`logs/`、`edge.ini`、`cloud.ini` 每台独立，不能用网络盘共享 |
| 配置读取规则 | `node_config_path()`（供 `deployment.py`/`launch.py`/`start.py`）在 `edge.ini` 存在时优先读 `edge.ini`，否则读 `cloud.ini`；同机两份 ini 的 `services` 必须一致 |
| 模板密钥区分场景 | **同机**共用本地库的 `edge.ini`/`cloud.ini` 必须同一 `Security.encryptionkey`（`ensure_runtime_configs` 自动对齐）；**跨机在线同步**两端 `encryptionkey` 可不同（发送方解密后 base64 传、接收方重加密入库）；**整库文件搬迁**必须保留原 `encryptionkey` |
| 同步防重放（V2 默认） | HMAC V2 绑定方法/规范化路径+排序 query/时间戳/body sha256 + 一次性 nonce（SQLite 原子占用，TTL 360s，先验签再占 nonce）+ ±300s 窗口；**默认拒 V1**（仅 `CAOS_SYNC_ALLOW_LEGACY`/`allow_legacy_signature` 显式开启限隔离内网临时迁移） |
| 设备审批与签名头 | 边缘首次连云端需在「设备管理」（`/device_management`）审批；拉取/ack 命令要求 approved+trusted Ed25519 私钥签名头（`X-Device-UID` 为身份 uid），纯 HMAC 返回 403 |
| 声纹仅数字口令 | 认证因子只允许 `voice_challenge`；`voiceprint` 模板只可录入，禁止作为认证因子、登录方式或测试预置通过 |
| 边缘禁导 WAV | 边缘声纹录入/核验只能物理麦克风实采，严禁导入 WAV；无麦克风时探测 `ok=False` 属正常，不可绕过（WAV 导入仅 Web 云端录入开放） |
| NFC 仅辅助因子 | 禁止单独 NFC 认证、禁止 `any` 含 NFC，只能与生物因子组成 `all`（后端强校验） |
| 硬件先探后录 | 实时录入前先探测物理硬件；未接实时驱动的厂商模组（指纹/虹膜/掌静脉等）不得写进现场门禁策略 |
| 云端不碰边缘文件 | 跨端动作走 `sync_commands`，边缘执行后 ack |
| 公网必须 HTTPS | `network_scope=public` 时 `protocol=https` 且 `public_base_url` 为 `https://` |

`services` 只允许：

```ini
services = cloud
services = edge
services = cloud,edge
```

`integrated` / `separated` / `topology` 不再控制启动。

---

## 2. 先看机器，不要先改配置

### 2.1 读版本与配置

```bash
cd <仓库根目录>
python -c "from version import CURRENT_VERSION; print(CURRENT_VERSION)"
python deployment.py
```

`deployment.py` 输出 JSON：

```json
{
  "ok": true,
  "services": ["cloud", "edge"],
  "cloud_enabled": false,
  "sync_endpoint": "http://127.0.0.1:6100/api/sync/events",
  "warnings": [],
  "errors": []
}
```

判断：

- `ok=false`：先修 `errors`，不要启动；
- `services` 与用户目标不一致：改 `[Deployment] services`；
- `sync_endpoint` 空但 `cloud_enabled=true`：配置不完整。

### 2.2 读运行态

```bash
curl -s http://127.0.0.1:6100/api/health
```

返回：

```json
{"ok":true,"service":"caos-web-admin","services":["cloud","edge"],"cloud_id":"caos-main-01"}
```

`services` 是**实际进程**自报，不是配置文件。两者不一致 = 改了配置没重启。注意：返回里的 `version` 取自环境变量 `CAOS_VERSION`——源码启动未注入时它是 `""`，**属正常**（镜像构建时才注入），角色核对看 `services` 与 `cloud_id`。`/api/health` 免登录；`/api/sync/stats` 与 `/api/biometrics/factors` 需登录 session——裸 curl 实测 `/api/sync/stats` 首跳返回 **302 → `/login`**（全局登录守卫先拦截；若加 `-L` 跟随跳转拿到的是 200 登录页 HTML，不是统计数据）、`/api/biometrics/factors` 返回 **401 JSON**，均不泄露数据，属正常拦截。

### 2.3 读单实例锁

```bash
cat dd/instance.json
cat dd/instance.lock    # 仅用于确认字节锁；Windows 下被锁时读不到内容
```

`dd/instance.json` 是持有者信息（可读）：

```json
{"pid": 1234, "services": "cloud,edge;device=caos-main-01", "since": "2026-12-07 10:00:00"}
```

锁由操作系统维护：进程退出后锁自动释放；`instance.lock` 文件会保留，`instance.json` 在正常退出时删除（被 kill/断电可能残留，下一次启动会覆盖）。不要因为锁文件存在就判定“还在跑”，先看 `instance.json` 的 PID 是否存活。

### 2.4 平台适配：看能力，不看机器名

树莓派不是独立代码分支，只是 arm64 + Linux 的一个部署目标。Agent 不要假设“树莓派 = 必然 CSI”或“Linux = 必然有桌面”：

| 维度 | 实际判断 |
|---|---|
| OS / 架构 | `platform_utils.OS_FAMILY` / `ARCH_FAMILY`（windows/linux，x86_64/arm64） |
| 摄像头 | `[Camera] backend=auto` 探测 `picamera2` 和真实 V4L2 节点；CSI → USB → CSI 回退 |
| 显示 | 有 `DISPLAY` 才起 Qt；无头服务器只跑后台 |
| 依赖 | aarch64 可能用系统 PySide6；x86_64 用 pip |
| 启动包装 | 统一推荐 `deploy/start.py`（先预检再调 `launch.py`）；树莓派图形桌面也可用 `deploy/pi/run_all.sh` |

业务层（`web_admin/`、`managers.py`、`biometrics/`、同步协议）完全共用。`services` 决定角色，与操作系统无关。

---

## 3. 角色选择决策树

```text
用户要什么？
├─ 只想要一个总后台，不接相机
│  └─ services = cloud
├─ 只有一台机器，要刷脸 + 后台
│  └─ services = cloud,edge
├─ 一台机器，永远不联网
│  └─ services = edge, [Cloud] enabled=false
├─ 多台门口机 + 一个总后台
│  ├─ 主机器：services = cloud,edge
│  └─ 每台门口机：services = edge, [Cloud] enabled=true
└─ 只是演示界面
   └─ UI 演示调试时可用 `python deploy/launch.py --ui kiosk`（生产 UI 仍为 `terminal`；不要盲用未经核实的参数）
```

Agent 必须把选择结果复述给用户确认，尤其是“主机器兼任边缘”和“额外边缘”的区别。

---

## 4. 标准执行流程

### Step 1：确认仓库和 Python

```bash
pwd
python --version
python -c "import flask, cv2, cryptography, onnxruntime; print('core deps ok')"
# 仅当本机 services 包含 edge（要起 Qt 终端 UI）时再检查：python -c "import PySide6; print('ui deps ok')"
```

缺依赖时不要静默安装到系统 Python；先确认虚拟环境：

```bash
# Windows
.\.venv\Scripts\python.exe --version
# Linux
.venv/bin/python --version
```

首次部署在 Debian/Ubuntu 上可以交给仓库脚本：

```bash
bash deploy/install.sh --deps
```

其他发行版先按指南 3.1 装系统库，再：

```bash
python3 -m venv .venv
.venv/bin/python deploy/install.py --install-deps
```

### Step 2：预检

源码部署第一步先跑自检（会创建/补齐 `edge.ini` 与 `cloud.ini`，不碰废弃 `config.ini`）：

```bash
python deploy/install.py
# 若报告缺少依赖或 LFS 指针模型，会打印 [!!] 并以退出码 1 结束（已修复旧版“指针文件也算模型就绪”的假绿灯）
```

配置与角色预检：

```bash
python deployment.py            # 退出码 0=ok，1=存在阻断 errors；只读 node_config_path() 指向的 ini，不生成文件
python deploy/start.py --check  # 退出码 0=通过，2=阻断错误；若 ini 不存在会先调用 ensure_runtime_configs 生成初始 ini 再只预检不启动
```

**注意（避免误判）**：`deployment.py` 与 `start.py --check` **只校验配置一致性**（`services` 合法值、`Cloud.enabled=true` 且含 `edge` 时的 `Sync.endpoint`/`Sync.secret`、`operation_mode=public` 时的 HTTPS 与非默认 token、`cloud_id` 等），**不会检查端口是否被占用**。端口占用必须另查：

```bash
# Linux / 树莓派
ss -lntp | grep -E ':(6100|443|8443)\b'
# Windows PowerShell
netstat -ano | findstr ":6100"
```

判断标准：
- `deployment.py` 的 `ok=false` 或 `start.py --check` 退出码非 0：先修 `errors`，不要硬启动；
- 有 `warnings`：打印给用户确认（如纯边缘仍用默认 `device_id=caos-terminal-01`、跨机 `http://` 明文 endpoint 等），不要盲目忽略。

### Step 3：改配置（只在用户确认后）

只改项目根目录的 **`edge.ini`** 和/或 **`cloud.ini`**：

- 同机 `cloud,edge`：两份 ini 里的 `[Deployment] services` 保持一致；`[Sync]` 同时存在于两份 ini，Qt 终端与后台读各自那份，建议把 `[Sync]`（`endpoint`、`secret`、`device_id`）在两份 ini 写成一致。`[Security] encryptionkey` 由 `ensure_runtime_configs` 在同机配对时自动对齐，不要手改成两个不同值。
- 纯云端：改 `cloud.ini`（`services = cloud`），且**必须确保项目根目录不存在 `edge.ini`**！因为首次运行 `install.py`/`start.py` 会自动生成 `edge.ini` 且默认 `services = cloud,edge`，而 `node_config_path()` 在 `edge.ini` 存在时优先读它——残留 `edge.ini` 会把纯云端拉成边缘/混合角色（把 `edge.ini` 备份移走或删除，不要留在根目录）。
- 纯边缘 / 接远端云的边缘：主改 `edge.ini`；若同目录有 `cloud.ini`（`launch.py` 起本地后台用），同步把 `cloud.ini` 的 `[Deployment] services` 改为 `edge`，避免角色撕裂。

各参数应写在哪份 ini：

| 参数 | 写入文件 | 说明 |
|---|---|---|
| `[Deployment] services`、`cloud_id`、`operation_mode`、`network_scope` | 角色对应的 `edge.ini`（含 edge 时必有）和 `cloud.ini`（含 cloud 或有本地后台时同步） | `services` 仅允许 `cloud`、`edge`、`cloud,edge`；环境变量 `CAOS_NODE_SERVICES` 可覆盖（由 `launch.py` 自动注入给子进程） |
| `[Cloud] enabled`、`FaceStore` | `edge.ini`（边缘连远端云设 `true`，离线/本机即云设 `false`） | `enabled=true` 只表示"连接远端云"，不等于切 MySQL；切 MySQL 看 `[MySQL] Password` 或 `[Cloud] FaceStore` |
| `[Sync] endpoint`、`secret`、`device_id` | `edge.ini`（同时把 `[Kiosk] device_id` 改成同一值）与本地 `cloud.ini`（云端接收方在 `cloud.ini` 配同一个 `secret` 验签） | `endpoint` 是完整事件地址如 `https://cloud.example.com/api/sync/events`；`secret` 与云端完全一致；`device_id` 每台边缘全网唯一，**`[Kiosk]` 和 `[Sync]` 两处一起改**（Qt 读 `Kiosk`，同步读 `Sync`） |
| `[Camera] backend`、`index`、`width`、`height` | `edge.ini` | `backend = auto` 自动探测 `picamera2`/CSI → V4L2/USB |
| `[UI] app` | `edge.ini` | 生产固定 `terminal`；`kiosk` 仅为冻结的演示界面 |
| `[WebAdmin] port`、`token` | `cloud.ini` | Web 后台经 Waitress 监听 `0.0.0.0:6100`（`launch.py` 从 `cloud.ini` 读 port 注入 `FLASK_PORT`） |

Agent 改 ini 的安全写法（先备份、用 `configparser` 保留其他键、不在终端回显 `secret`）：

```python
# 示例：修改 edge.ini 的角色与同步（在仓库根目录用 python - 运行；输出只打印非敏感键）
import configparser, shutil, time
from pathlib import Path
p = Path('edge.ini')
shutil.copy2(p, p.with_suffix(f'.ini.bak.{time.strftime("%Y%m%d%H%M%S")}'))  # 注意 .ini.bak.* 已被 gitignore 或属本地备份
cp = configparser.ConfigParser(interpolation=None)
cp.read(p, encoding='utf-8')
for sec in ('Deployment', 'Cloud', 'Sync'):
    if not cp.has_section(sec):
        cp.add_section(sec)
cp.set('Deployment', 'services', 'edge')
cp.set('Cloud', 'enabled', 'true')
cp.set('Sync', 'endpoint', 'https://cloud.example.com/api/sync/events')
for sec in ('Kiosk', 'Sync'):
    cp.set(sec, 'device_id', 'caos-edge-gate-01')  # Qt 读 [Kiosk]、同步读 [Sync]，两处必须一致
# secret 用用户提供的真实值设置：cp.set('Sync', 'secret', user_secret)
with open(p, 'w', encoding='utf-8') as f:
    cp.write(f)
print('updated services=', cp.get('Deployment', 'services'), 'device_id=', cp.get('Sync', 'device_id'))
```

改完必须重跑 `python deployment.py` 与 `python deploy/start.py --check`。**绝不要直接改 `dd/` 下的数据库来"修配置"。**

### Step 4：启动与开机自启（源码方式）

临时/前台启动（所有平台通用，推荐先预检）：

```bash
python deploy/start.py           # 自动先预检，再按 services 拉起后台与终端 UI
```

树莓派脚本：

```bash
bash deploy/pi/run_all.sh     # 幂等检查已有实例（已跑则复用，不重复起）后启动
bash deploy/pi/stop_all.sh    # 只停止本仓库 launch 进程（含强杀保护）
bash deploy/pi/wake.sh       # 熔断后清除熔断标记并重启
```

开机自启 / 后台常驻（**项目官方机制，无需 sudo，不需要手写 `caos-cloud.service`**）：

```bash
python autostart.py enable     # 开启自启，输出 JSON（如 {"ok": true, "method": "...", "path": "..."}）
python autostart.py status     # 查看自启状态
python autostart.py disable    # 关闭并移除自启项
```

**重要注意事项（Agent 必读）**：
1. `autostart.py` **没有 argparse**，不要传 `--help`（传 `--help` 会落入默认分支执行 `status`）。只看这三个子命令：`enable` / `disable` / `status`（不带参数也等于 `status`）。
2. 自动按环境选择机制（只动当前用户目录，不碰系统 `/etc`，一般不需要 sudo）：
   - Windows：`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\CaosBioGuard.cmd`（调用 `pythonw.exe` 运行 `deploy/launch.py --autostart`）；
   - Linux 桌面（labwc）：`~/.config/labwc/autostart` 中的 `# >>> Caos BioGuard autostart >>>` 标记块（树莓派默认走这里，保持开启，不要删改标记块外他人配置）；
   - Linux 其他图形桌面（XDG）：`~/.config/autostart/caos-bioguard.desktop`；
   - 无桌面纯服务器（无 `labwc` / 桌面 session）：自动注册 **`systemctl --user` 用户服务 `caos-bioguard.service`** 并执行 `loginctl enable-linger`（系统级操作失败时会在 JSON 中如实返回）。
3. **关于 `caos-cloud.service`**：仓库**不会自动安装** `/etc/systemd/system/caos-cloud.service`。只有用户明确按文档手写过该系统 unit 时，`sudo systemctl start caos-cloud` 才存在；不要默认去执行它（在无 sudo 密码环境会卡死或报错）。用户手写系统服务时单元名建议 `caos-bioguard.service` 或与项目自启协调好，**确保不要和 `autostart.py` 管理的实例重复启动**（单实例锁会拦下重复进程，但会造成日志混乱）。
4. 停止当前运行实例（非关闭自启）：树莓派用 `bash deploy/pi/stop_all.sh`；其他平台先读 `dd/instance.json` 拿 PID，确认该 PID 的命令行属于本仓库 `deploy/launch.py` 后再定向结束（不要按模糊名称 `killall python` 乱杀）。

首次启动初始管理员密码（`Token`/`Salt` 为空时生成 24 位随机密码，只打印一次）：

```bash
grep "WEB ADMIN INITIAL PASSWORD" logs/web_admin.log | tail -1
# Windows PowerShell: Select-String -Path logs\web_admin.log -Pattern "WEB ADMIN INITIAL PASSWORD" | Select-Object -Last 1
```

### Step 5：验收

```bash
curl -s http://127.0.0.1:6100/api/health
python deployment.py
tail -50 logs/web_admin.log
```

对照用户目标检查：

- `services` 对不对；
- UI 有没有起来（日志 `ui=`）；
- 相机/模型/云灯状态；
- 边缘 outbox 是否在补传；
- 云端是否收到事件。

初始管理员密码：只在 `[WebAdmin] Token/Salt` 为空、首次启动时随机生成，日志行是 `WEB ADMIN INITIAL PASSWORD:`。让用户在**云端机器**执行（不要把密码回显到聊天）：

```bash
grep -n "WEB ADMIN INITIAL PASSWORD" logs/web_admin.log | tail -1
# systemd：sudo journalctl -u caos-cloud --no-pager | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
# Docker：docker logs <容器名> 2>&1 | grep "WEB ADMIN INITIAL PASSWORD" | tail -1
```

如果日志没有这行，说明已有 `Token/Salt`（迁移沿用旧密码）或日志被清空；不要反复重启，按小白指南 5.3 重置。只有浏览器、没有机器访问权限时，当前版本无法查初始密码。

### Step 6：报告

按第 10 节模板输出，不要只说“已完成”。

---

## 5. 四种部署 Recipe

### 5.1 仅云端

配置（写入 **`cloud.ini`**；若根目录有残留 `edge.ini` 先备份移走或删除，确保 `node_config_path()` 读的是 `cloud.ini`）：

```ini
[Deployment]
services = cloud
cloud_id = caos-cloud-01

[Cloud]
enabled = false

[Sync]
secret = <长随机字符串>
device_id = caos-cloud-01
```

验证：

```bash
python deployment.py
curl -s http://127.0.0.1:6100/api/health
# services 必须只有 ["cloud"]
```

不要：

- 起 UI；
- 期待本地相机；
- 同时再起第二个 `services=cloud`。

### 5.2 仅边缘（完全离线、不连远端云）

写入 **`edge.ini`**；若同目录存在 `cloud.ini`（本地后台读取），将其 `[Deployment] services` 也改为 `edge`：

```ini
[Deployment]
services = edge

[Cloud]
enabled = false

[Sync]
endpoint =
device_id = caos-edge-01
secret =
```

验证：

```bash
curl -s http://127.0.0.1:6100/api/health
# ["edge"]
```

必须确认本地 6100 能登录、能加人、断网还能识别。若这台边缘**需要接远端云**，则 `[Cloud] enabled` 设 `true`、`[Sync] endpoint` 填云端 `/api/sync/events`、`secret` 与云端一致、`device_id` 全网唯一，并在云端「设备管理」审批通过（见 5.4）。

### 5.3 同机

`edge.ini` 与 `cloud.ini` **两份都写**（至少保证 `services` 与 `[Sync]` 一致）：

```ini
[Deployment]
services = cloud,edge
cloud_id = caos-main-01

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = <长随机字符串>
```

验证：

```bash
curl -s http://127.0.0.1:6100/api/health
# ["cloud","edge"]
grep '\[launch\]' logs/launcher.log | tail -1
# ui=terminal
```

### 5.4 混合

主机器（写 `edge.ini` 与 `cloud.ini` 两份，保持一致）：

```ini
[Deployment]
services = cloud,edge
cloud_id = caos-cloud-01

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = <S>
```

额外边缘（写 `edge.ini`；同目录有 `cloud.ini` 时同步 `services = edge`；公网/跨不可信网络应把 `http://` 换成 `https://`）：

```ini
[Deployment]
services = edge

[Cloud]
enabled = true
FaceStore = auto

[Sync]
endpoint = http://<主机器IP>:6100/api/sync/events
device_id = caos-edge-02
secret = <S>
```

顺序：先云端，后边缘。每台边缘 `device_id` 唯一，`secret` 完全相同；`[Sync] encryptionkey` 不在 `[Sync]` 段（在 `[Security]`），跨机在线同步时各机可有自己的 `encryptionkey`。**设备首次上报后，必须在云端 Web 后台「设备管理」（`/device_management`）审批该设备为 approved**，否则边缘拉取命令会被拒绝（403）。

验证：

```bash
# 边缘
curl -s http://127.0.0.1:6100/api/health
# 主机器
curl -s http://127.0.0.1:6100/api/health
# 边缘日志
tail -50 logs/web_admin.log
```

`[Cloud] enabled=true` 只表示“连远端云端”，不会自动切 MySQL：没有 `[MySQL] Password` 仍用本地 SQLite；写代理地址从 `[Sync] endpoint` 推导。

---

## 6. 一键启动：建议做，但只做“启动”

### 6.1 推荐入口

```bash
python deploy/start.py --check   # 只看配置角色、警告和阻断错误（退出码 0 通过 / 2 阻断；不检查端口占用）
python deploy/start.py           # 预检 + 按 services 启动
```

它做三件事：

1. 调用 `ensure_runtime_configs()`（ini 缺失时按模板生成 `edge.ini`/`cloud.ini` 并 `chmod 0o600`，已有非空 token/密钥绝不覆盖）并构造 `DeploymentProfile` 校验 `services`；
2. 打印角色、`[warn]` 警告和 `[error]` 阻断错误；
3. 没有阻断错误且非 `--check` 时，调用 `deploy/launch.py` 拉起进程（`launch.py` 通过环境变量 `CAOS_NODE_SERVICES` 把 `services` 传给子进程）。

它不做：

- 自动 `pip install`；
- 自动修改 `edge.ini` / `cloud.ini` 的业务值（只补缺生成初始文件）；
- 自动删除数据库；
- 绕过单实例锁；
- 检查 6100 等端口是否已被其它非本项目进程占用（请另用 `ss`/`netstat`）。

### 6.2 平台入口与启停/自启对照

| 场景 | 启动 | 停止 / 自启管理 |
|---|---|---|
| Windows 开发或单机（含 `edge`） | `python deploy\start.py`（后台无 UI 用 `python deploy\start.py` 配置 `services=cloud` 即可） | 前台 `Ctrl+C`；关闭当前自启进程树后，自启用 `python autostart.py enable\|status\|disable` |
| 普通 Linux（Ubuntu/Debian 等，无桌面云） | `python deploy/start.py`（`services=cloud`） | 前台 `Ctrl+C`；常驻自启用 `.venv/bin/python autostart.py enable`（自动走 `systemctl --user` + linger，免 sudo） |
| 树莓派边缘 / 同机 | `bash deploy/pi/run_all.sh` 或 `python deploy/start.py` | `bash deploy/pi/stop_all.sh`；自启检查 `.venv/bin/python autostart.py status`（labwc 自启应保持启用） |
| 用户已手写创建的系统 systemd 服务 | `sudo systemctl start <用户自定义unit>`（例如用户明确建过 `caos-https.service` 或自建的 `caos-cloud.service`） | `sudo systemctl stop <unit>`；**`caos-cloud.service` 不是项目自动安装的，未手写创建前不要调用** |
| Docker / Compose | **禁用（未验证、未同步维护，不推荐）** | **不要执行 `docker compose up`；`Deploy Cloud` workflow 已从 `.github/workflows/` 移除禁用，CI 自动推 `latest` 已关闭，严禁擅自恢复** |

不要把树莓派的 `deploy/pi/` 路径生搬到普通 x86 Linux 服务器：树莓派只是 Linux 的一种部署目标，`run_all.sh` 会额外处理 `DISPLAY`、输入法与 libcamera 环境；普通服务器用 `deploy/start.py` 与 `autostart.py`。

### 6.3 不建议的“一键”

不要造一个“装依赖 + 改配置 + 启动 + 自动迁移数据”全包的黑盒脚本：

- 安装失败会被隐藏；
- 配置被静默改写，现场无法审计；
- 数据迁移不可逆；
- Agent 无法向用户解释每一步做了什么。

一键只做「预检 + 启动 + 单实例锁」（`deploy/start.py` 已经满足）。安装（`deploy/install.py`）和配置修改（编辑 `edge.ini` / `cloud.ini`）保持可审计。

---

## 7. 多个云端怎么处理

### 7.1 先明确：系统没有自动选举

CaosBioGuard 假设**全局云端只有一个**。它不会自动选主、不会自动合并两个云端，也不会阻止你在两台机器上都写 `services=cloud`。

两个云端同时跑，后果是：

- 边缘的 `endpoint` 只会指向其中一个，另一个收不到事件；
- 两边人员库/冲突记录各写各的；
- 同一个 `secret` 下，数据看起来都“成功”，但实际分叉；
- 之后合并只能离线做，成本高。

### 7.2 检测是否有多个云端

对每台候选机器执行：

```bash
python deployment.py
curl -s http://127.0.0.1:6100/api/health
```

看：

- `services` 是否含 `cloud`；
- `cloud_id` 是否不同；
- `[Sync] endpoint` 在各边缘上指向哪台。

Agent 应输出一张表：

| 机器 | services | cloud_id | 边缘 endpoint 指向 |
|---|---|---|---|
| A | cloud,edge | caos-cloud-01 | A |
| B | cloud | caos-cloud-02 | 未知 |

只要“含 cloud 的机器”超过一台，就进入处理流程。

### 7.3 处理流程

1. **选正式云端（canonical）**：数据最全、地址稳定、由用户确认的那台。
2. **停掉非正式云端**：

   ```bash
   bash deploy/pi/stop_all.sh
   # 或
   # 按该机器实际的启动方式停止（例：树莓派 bash deploy/pi/stop_all.sh；前台启动 Ctrl+C；自启管理的 launch 进程确认 PID 属于本仓库后定向结束）
   bash deploy/pi/stop_all.sh
   ```

3. **不要删它的数据**：保留 `dd/` 作为证据/待合并数据。
4. **把所有边缘的 `[Sync] endpoint` 改到正式云端**，`secret` 改成正式云端的 secret。
5. **重启所有边缘**，确认 outbox 补传。
6. **需要合并旧数据时**：停两台，离线备份，比较 `sync_inbox`/`conflict_audit`/人员库，再人工导入；不要在线直接拷贝 SQLite 覆盖。
7. **给正式云端设置唯一 `cloud_id`**，旧云端标记 retired，不再启动。

### 7.4 Agent 的硬规则

- 发现第二台 `services=cloud`，先问用户“哪台是正式云端”，不要自行停；
- 用户确认后，只停非正式那台；
- 不要用同一个 `device_id` 把两台云端“伪装成一台”；
- 不要把两个 `dd/` 直接合并成一个文件；
- 不要在两边都保持 `cloud` 的情况下宣称“已经统一”。

---

## 8. 一台机器只能有一个边缘实例

### 8.1 锁机制

`deploy/launch.py` 启动时会获取：

```text
dd/instance.lock
```

- 第一个实例持有锁；
- 第二个实例拿不到锁，打印持有者信息，退出码 `3`；
- 进程退出，操作系统自动释放锁；
- 锁文件保留，只用于记录最后 PID/角色/设备号。

示例输出：

```text
[launch] 本机已有 CaosBioGuard 实例在运行：pid=1234 services=cloud,edge;device=caos-main-01 since=...
[launch] 一台机器只允许一个实例；先 stop_all/wake，或结束旧进程再启动。
```

### 8.2 怎么发现已经起了两个

**Linux：**

```bash
pgrep -af "[d]eploy/launch.py"
ss -lntp | grep 6100
cat dd/instance.json
```

**Windows：**

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*deploy\launch.py*' }
netstat -ano | findstr :6100
Get-Content dd\instance.json
```

如果看到两个 `launch.py`，或两个终端窗口都在跑，就是重复实例。

### 8.3 怎么恢复

优先用项目脚本：

```bash
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh
```

Windows：

- 关闭多开的终端窗口；
- 或按 PID 结束：

  ```powershell
  Stop-Process -Id <PID> -Force
  ```

只有在确认没有任何 `launch.py`/UI 进程后，才考虑删 `dd/instance.lock` 和 `dd/instance.json`。**进程还活着时删锁文件不会解除占用，反而让下一个实例绕过检查。**

### 8.4 为什么不做“两个边缘实例”

一个边缘实例 = 一套 `dd/` + 一个相机 + 一个 `device_id` + 一个 UI。两个实例会：

- 抢同一个摄像头；
- 两个 UI 抢同一个屏幕；
- 两个进程写同一个 SQLite；
- 事件重复/`device_id` 混乱。

需要多边缘：用多台机器/虚拟机，每台一个 `services=edge`，`device_id` 不同。

---

## 9. 同步、冲突与相机

### 9.1 事件同步（默认 V2 签名）

- 边缘事件写入本地业务库并进入 `dd/sync_outbox.db`；后台线程定期批量推送（失败指数退避 + 抖动，超限转死信可重放）；
- 云端 `POST /api/sync/events` 验签后按 `idempotency_key` 幂等入库（返回 `accepted` / `duplicates`）；
- 签名默认 **HMAC V2**：`CAOS-SYNC-V2` 材料绑定大写方法、规范化 path（保留 `/` percent-encode）+ 排序 query、整数时间戳、body 的 sha256；请求头兼容 `X-Caos-*`（含 `X-Caos-Version: 2`、`X-Caos-Nonce`/`X-Sync-Nonce`）与 `X-Sync-*`（`X-Sync-Timestamp`、`X-Sync-Version: 2`、`X-Sync-Nonce`、`X-Sync-Signature`）两种风格，等效识别；
- 时间窗默认 ±300 秒；nonce 存 SQLite（TTL 360s）原子占用，**先验签名和时间窗再占 nonce**（伪造请求烧不掉合法请求的 nonce，nonce 库异常 fail-closed）；**默认拒绝 V1**（仅配置 `CAOS_SYNC_ALLOW_LEGACY` 或 ini `allow_legacy_signature` 显式开启才临时兼容）；
- 断网时事件留在 outbox，恢复后自动补传，不阻塞本地门禁判定。

验收（只读、无副作用）：

```bash
# 1) 看本机与云端日志中的 [sync] 统计（如 [sync] {'sent': 1, 'acked': 1, 'failed': 0, 'duplicates': 0}）
tail -n 100 logs/web_admin.log | grep "\[sync\]"

# 2) 查看待同步积压（只读 sqlite 查询，不改库）
python -c "import sqlite3; c=sqlite3.connect('file:dd/sync_outbox.db?mode=ro', uri=True); print(c.execute('select status, count(*) from sync_outbox group by status').fetchall())" 2>/dev/null || true

# 3) 匿名调用受保护接口验证鉴权未被绕过（预期 401 或重定向）
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:6100/api/sync/stats        # 预期 302（守卫跳 /login；不要加 -L，否则跟随到 200 登录页 HTML 会误判）
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:6100/api/biometrics/factors # 预期 401（需登录 session）
```

### 9.2 冲突命令与设备签名头

- 云端冲突页选择 `keep_local` / `use_remote` 后写入 `sync_commands`；边缘轮询拉取、执行后 `ack`，云端收到成功 `ack` 后才将冲突标记 `resolved`；
- **设备私钥签名强制要求**：`/api/sync/commands`（拉取与 `ack`）以及受保护同步路由经过 `web_admin/device_guard.py` 守卫——拉取/回执必须携带**已审批（approved）且受信任设备的 Ed25519 私钥签名头**（`X-Device-UID` 用的是身份的 `uid` 而非 `Sync.device_id`）；只有 HMAC 没有合法设备签名的拉取/ack 返回 **403**；
- **命令归属隔离**：设备只能拉到发给本人的命令（按名单允许的 `device_id` 标签过滤），B 对发给 C 的命令做 ack 会返回 `status: 'not_found'` 且不改变命令/冲突状态。

**Agent 绝对禁止的操作**：
- **不要用 curl 去拉 `GET /api/sync/commands`**：① 裸 curl 连 HMAC 头都没有，先被 HMAC 门返回 401（签名校验失败）；即便带了合法 HMAC 但缺设备签名头也会返回 403，两者都在消费 pending 之前拦截；② 即便你用合法凭证调用成功，服务端 `take_commands()` 会**把 pending 命令消费成 delivered（有副作用）**，可能导致边缘真正轮询时漏拿指令！查命令状态只读查询数据库/后台页面。
- 不要在未经用户确认时对真实生产 `device_id` 做写操作测试（POST `/api/sync/events` 会真的写入事件库！）。只读健康检查用 `/api/health`。

前置条件：边缘 `Cloud.enabled=true`、能连通云端、`Sync.secret` 一致、系统时钟与云端偏差在 ±300 秒内、设备已在云端名单审批通过且本机 `dd/identity/edge_key.pem` 与登记公钥匹配。

### 9.3 相机

- 边缘终端控制台（本机 Qt）是改机位的唯一写入口；云端相机页只代理边缘的 `/api/edge/cameras/*`；
- 云端必须能路由到边缘 6100 端口（若边缘 Web 有 token/鉴权或跨 NAT，直连代理会失败，走 VPN/专线或命令队列）；
- 摄像头枚举/硬件探测不要把 OpenCV `import cv2` 成功当作「模组已接入」；只用能拿到真实帧/VID-PID 的探测结果，厂商未接实时驱动的模组只标为联调可用。

### 9.4 迁移与备份（`deploy/migrate/` 已适配双 ini）

源码不是数据，分三层迁移：

1. 源码：新机器 `git clone` + `git lfs pull`（若从 Gitee 拉代码，Gitee 免费版不支持 LFS，需按 README「快速开始」从 GitHub 拉 LFS 或直接拷贝 `models/` 目录）；**绝不跨系统/架构复制 `.venv`**（目标机用 `deploy/install.sh --deps` 或重建 venv 安装）。
2. 配置：`deploy/migrate` 现已自动打包与恢复 **`edge.ini` 和 `cloud.ini`**（源机只有旧 `config.ini` 时才回退打包它并在恢复时给出 `split_config.py` 拆分提示）。若手动拷贝：
   - 迁移的是同一套本地 SQLite 数据（连同 `dd/` 一起搬）：必须连同 `edge.ini` / `cloud.ini` 一起复制，**保持 `[Security] encryptionkey` 不变**（否则本地库里的 Fernet 加密模板解不开）；
   - 全新空库接入已有云：只需配 `services` / `cloud_id` / `device_id` / `Sync.endpoint` / `Sync.secret`，本地模板由云端同步下发（云端重新用接收方密钥加密，此时两端 `encryptionkey` 不必相同）；
   - 旧现场只有 `config.ini` 时：备份后执行 `python deploy/split_config.py`（参数 `--source` / `--edge` / `--cloud` / `--force`）拆分成 `edge.ini` 与 `cloud.ini`，核对角色后再启动。
3. 数据：停机后整体迁移 `dd/`、`sideUI/dd/`、`sideUI/face_images/`、`web_admin/uploads/`；不能停机的数据库用 SQLite 在线 `.backup` API（`deploy/migrate` 内部即用 `sqlite3.Connection.backup()`），绝不只复制主 `.db` 而漏掉 `-wal`。

官方迁移命令（优于手写拷贝脚本）：

```bash
python -m deploy.migrate backup
python -m deploy.migrate inspect <package>
python -m deploy.migrate restore <package> --yes
python -m deploy.migrate restore <package> --yes --no-config     # 保留目标机自己的 edge.ini / cloud.ini
python -m deploy.migrate push user@host --apply --target-dir /home/user/CaosBioGuard
```

行为约束（与 `deploy/migrate/core.py` 当前实现一致）：

- `push` 先在本机打包成 `migrations/*.tar.gz` 再 scp；SSH/SCP 失败时包仍留在本机 `migrations/`，必须把包路径和手动恢复命令返回给用户；
- 恢复前检查目标机 `dd/instance.json`，PID 仍存活默认拒绝覆盖（先停服务）；恢复前默认生成目标机 `caos-rollback-*.tar.gz` 回滚包；
- 默认恢复包内 `edge.ini` / `cloud.ini`；**若目标机根目录存在包里没有的另一份 ini**（如纯云包恢复到曾跑过边缘的机器），工具会把它移到 `migrations/retired-config-*/` 备份目录（不物理删除），防止残留的 `edge.ini` 抢占 `node_config_path()`；加 `--no-config` 则完全不动目标机 ini；
- `edge.ini` / `cloud.ini` 含密钥，迁移包按敏感文件保管，绝不把包内容或 secret 打印到聊天或公开日志；
- 目标机须先部署同版本源码（含最新 `deploy/migrate/`）；MySQL 仍需 `mysqldump --single-transaction` 单独备份、R2/S3 单独同步，本工具不替代。

### 9.5 三档待机、LD2410B 毫米波、屏幕背光与 NFC 扇区加密（v0.10.40-dev 起）

**三档待机（配置在 `edge.ini` 的 `[Terminal]` 段，管理台下拉直接修改）：**

| `standby_mode` | 行为 | 准入与降级规则 |
| --- | --- | --- |
| `light`（默认） | 浅待机：暗色光轨屏保（`standby_anim=1` 开启 20fps 轻量矢量动画，`0` 为静态低功耗时钟），摄像头保持开启，人脸或交互唤醒 | 任何硬件均可用；也是深待机无硬件/掉线时的降级目标 |
| `standby`（深待机） | 释放摄像头与演示流 + 背光调 0/写 `bl_power=4`（有背光节点时）+ 纯黑 `#000000` 覆盖层仅显示 2 秒一刷的低亮时钟/日期；**绝不打卡、绝不 `hardware.unlock()`、绝不自动开门** | **仅当 LD2410B 串口握手在线时允许进入**。无硬件/未配置串口时内存自动降级 `light` 且**绝不改写 ini**；深待机中雷达掉线立即恢复摄像头、背光并退出深待机；雷达检测到人员靠近自动恢复显示与摄像头（**只恢复画面，不开门**） |
| `off` | 无待机常亮 | 永远可选 |

- `[Terminal]` 相关键：`standby_mode`（默认 `light`）、`standby_enter_sec`（无人活动多少秒进入待机，默认 `30`）、`standby_anim`（默认 `1`）、`backlight_enabled`（默认 `1`）、`standby_backlight_percent`（浅待机背光百分比，默认 `20`）、`deep_standby_backlight_off`（深待机关背光，默认 `1`）。
- 有人在场保护：雷达判定 `presence_is_present()` 为真时持续刷新待机活动计时（有人站着不动也不会误判进入深待机）；管理台 `standby` 下拉项在传感器不在线时置灰，手动保存 `standby` 会被拒绝且不写 ini。
- 屏保文案铁律：屏保层**绝不出现**「触摸屏幕 / 点击鼠标 / 按任意键」等提示词，也不要在主题/语言补丁里加回。

**LD2410B 毫米波人体存在传感器（`edge.ini` 的 `[Presence]` 段，全部只读、不自动改 ini）：**

| 键 | 默认值 | 说明 |
| --- | --- | --- |
| `port` | 空（不启用雷达，安全停留在浅待机） | 串口路径：Linux 推荐 `/dev/serial/by-id/...` 或 `/dev/ttyUSB0`，Windows 为 `COMx`；禁止含 `..` |
| `type` | `ld2410` | 传感器类型（`ld2410` / `ld2410b` / `mmwave`） |
| `baudrate` | `256000` | LD2410B 串口固定 256000 8N1 |
| `offline_sec` | `3.0`（1–15） | 超过该秒数无 UART 帧判为掉线（心跳离线检测） |
| `hold_sec` | `1.0`（0–10） | 无人状态保持/去抖秒数 |
| `reconnect_sec` | `5.0`（2–60） | 掉线后重连串口间隔 |
| `wake_max_gate` | `8`（1–8） | 参与唤醒判定的最大距离门（distance gate） |

- **接线与串口纪律**：LD2410B 用 5V 供电（电源峰值余量建议 >200mA）、TX/RX 交叉连接并共地；TTL 为 3.3V 电平可接 Pi GPIO UART 或 USB 转 TTL（CH340/CP2102 等，出现 `/dev/ttyUSB*`）。运行用户须在 `dialout` 组（如 `hakan` 已在组内）。
- **绝不抢占其他进程或外设串口**：打开前会校验与 `[NFC] uart_port`、指纹、X2000 等 ini 串口配置不冲突、串口节点存在，并在 Linux 扫描 `/proc/<pid>/fd` 检测**其他进程是否已打开该节点**（例如智行领航 `car-edge.service`、GPS/4G 模块、串口控制台）。若被占用一律拒绝打开并在硬件面板标明原因，**绝不强开、绝不杀第三方进程**；另有跨进程 `flock` 文件锁与原子快照协调 Qt 监测线程与 Web 读取。配置后点 Qt 管理台「重新检测人体传感器」按钮做握手确认。
- 硬件面板：Web「特征与硬件」页与边缘硬件能力接口会给出 `hardware['presence_sensor']` 和 `hardware['backlight']`（只读探测，`probe_handshake=False` 或读取快照，**不打开摄像头、不抢占串口**）。传感器离线时只禁用深待机，不影响人脸/签名/普通 NFC 识别。

**屏幕背光软件控制（`biometrics/backlight.py`）：**

- 自动探测 `/sys/class/backlight/*/brightness` 与 `bl_power`（`FB_BLANK_POWERDOWN=4`），浅待机调暗到 `standby_backlight_percent`，深待机亮度 0 + 关背光电源；所有唤醒、切模式、进管理台、关机路径都会幂等 `restore()` 恢复首次保存的原始亮度（绝不调得比原亮度更高）。
- **普通 HDMI/USB 显示器（含当前部分树莓派外接屏）没有 `/sys/class/backlight` 节点**：此时探测返回 `supported=False / controllable=False / reason='no_backlight_device'`，属**正常降级**（屏保用深色像素覆盖，液晶屏背光仍常亮），不是 Bug；以后更换向内核暴露背光驱动的适配 MIPI DSI / 背光屏后**无需改代码**自动生效（需保证运行用户对 `brightness`/`bl_power` 有写权限，可用 udev 规则授权）。

**NFC 扇区密钥加密（防复制 UID、防重放；仍只是辅助因子）：**

- **硬件门槛（先探测再承诺）**：
  - 支持 **PC/SC 读卡器**（如 ACR122U；树莓派/Debian 需安装系统服务 `pcscd` 与 Python 包 `pyscard`，见环境准备文档）或 **PN532 串口模块**（`[NFC] backend=pn532_uart` 或 `auto` + `[NFC] uart_port`，`baudrate` 默认 `115200`，也可用环境变量 `CAOS_NFC_BACKEND` / `CAOS_NFC_UART_PORT`）。
  - 卡片要求 **MIFARE Classic S50（1K，4 字节 UID）**；PN532 代码明确只接受 4 字节 UID。扇区 `sector` 取 `1–15`（默认 `1`），数据块默认 `sector*4+1`，且必须落在该扇区的普通数据块 `sector*4`～`sector*4+2` 内（跨扇区块拒绝）；**严禁块 0，严禁任何扇区尾块当数据块**。
  - **免驱 USB HID 键盘读卡器只能输出卡号 UID**，物理上无法做扇区认证，只能绑定普通 `uid` 卡。
- **扇区密钥配置**：推荐环境变量 `CAOS_NFC_SECTOR_KEY`（优先于 ini），或在 Web「特征管理 → NFC」页保存到 `[NFC] sector_key_hex`（12 位十六进制 = 6 字节；`000000000000`、`FFFFFFFFFFFF`、`A0A1A2A3A4A5`、`D3F7D3F7D3F7`、`B0B1B2B3B4B5` 等出厂/弱密钥一律拒绝）。相关键：`[NFC] sector`、`block`、`auth_key_type`（`A`/`B`，默认 `A`；**保持 `A`**：当尾块访问位允许读 KeyB（如固定配置 `FF 07 80`）时，NXP 芯片规则禁止 KeyB 用于认证，配 `B` 会被卡拒绝认证）、`challenge_ttl_sec`（挑战有效期秒数，默认 `20`，范围 `5–60`）。**密钥属机密：不要写进文档/聊天/commit，Pi 未接读卡器时保持不配置即可。**
- **初始化与安全边界（已实现且有测试覆盖，排障时按此理解）**：
  - 全新白卡初始化必须显式勾选/传入 `init_blank_key`（普通 `uid` 绑定永远不会改卡密钥）。流程：私有 KeyA 认证失败时允许用出厂 `FFFFFFFFFFFF` 尝试 → **先读目标数据块**，非全 `00`/非全 `FF` 且未显式 `allow_overwrite=True` 时返回 `409 data_block_not_empty`，**一个字节都不写卡** → 写入每卡独立 16 字节随机 `card_secret` 并回读校验 → 将扇区尾块 KeyA 升级为私有 KeyA（固定访问位 `FF 07 80`，保留原 GPB 与 KeyB，绝不动 0 扇区）→ 用新 KeyA 重新认证并回读比对。全部成功才落库；写库失败如实报错并提示卡内密钥已写入需重试覆盖，绝不静默不一致。
  - 存储与防泄漏：`card_secret` 只存在 **Fernet 加密的 `template` BLOB**（`tmpl.arrays['card_secret']`）中；`meta`、原始采集 JSON、日志、异常文本、HTTP 响应、Qt 提示/信号字典**均不含** `card_secret` 或 KeyA（M1 KeyA 本身物理不可读）。
  - 核验防重放与防降级：Web 远程/服务端核验使用一次性 `nonce`（16 字节）+ `uid` 的 **HMAC-SHA256** 挑战应答（`hmac.compare_digest` 比较）；`NfcChallengeStore` 校验 `subject` 归属（**subject 不符拒绝且不销毁原挑战**，防止恶意烧毁他人挑战；归属与有效期通过后在锁内立即弹出，单次作废，无论 HMAC 对错）。`/api/biometrics/verify/mfa` **不接受**客户端传 `nfc_live_secret` / `_live_card_secret` 等密钥注入参数，`/api/biometrics/enroll` 也拒绝伪造 `security_mode='sector_hmac'`。
  - 原地升级与一人一卡核验：同一卡 `uid → sector_hmac` 升级复用原卡槽（卡数不变）；已加密卡在同一槽位再收到普通 `uid` 绑定返回 **409** 拒绝降级（防知道卡号者绕过密钥），如需改普通卡须换另一张物理卡绑定（换卡即注销旧加密卡）或先解绑再重绑。**核验以库中本人当前唯一 NFC 模板的 `meta.security_mode`** 为准，加密卡纯 `uid` 一律拒绝；一名人员名下同一时刻**最多只有一张有效 NFC 卡**（要么普通卡、要么加密卡，不会同时并存）。
  - 写卡前归属预检：卡已绑定给他人时直接 409 拦截且不改写卡片任何字节；全程持有非重入读卡互斥锁（默认最长等锁 15s），普通刷卡的非阻塞 `reader_busy` 语义不变。
  - **PN532 串口防抢占与防误配（v0.10.41-dev 起，与普通串口直读/写卡同级强制）**：所有 PN532 串口打开路径（`nfc_reader.read_card_once` 的 `pn532_uart` 直选与 `auto` 回退分支、`nfc_crypto.SectorCardSession` 真实串口分支）在打开前统一执行 `validate_nfc_serial_port`：① 拒绝含空格/换行/控制字符/首尾空白/`..` 或非绝对路径的串口字符串（`invalid_port_path`）；② 与 ini 中 `[Presence]`（毫米波雷达）、`[Fingerprint]`、`[X2000]` 及 `[Hardware]/[Serial]` 下其他外设串口键做 `realpath`/`normpath` 比对（`by-id` 符号链接指向同一 tty 也判冲突，`port_config_conflict`；跳过键名含 `nfc` 的自身镜像键）；③ Linux 下扫描 `/proc/<pid>/fd` 检测外部进程占用（`port_occupied`，忽略本进程 PID、权限不足目录跳过，不杀任何第三方进程）。HTTP `/nfc/read`、`/nfc/sector/bind` 等调用方即使传 `check_open_fds=false`/`force=true` 也不能关闭检查。遇 `port_occupied`/`port_config_conflict` 先排查占用 PID 与串口配错，不要停雷达或改别人的进程。
- **一人一卡、丢卡/换卡/覆盖规则（v0.10.42-dev 起一人一卡硬约束，运维排障速查）**：
  - **一名人员名下最多一张有效 NFC 卡，新卡绑定成功即原子同步注销本人其余全部旧卡**：Web `/api/biometrics/enroll`（`modality='nfc'`）、Web `/api/biometrics/nfc/sector/bind`、Qt 管理台普通/加密卡录入全部收口到 `enroll_nfc_card` → 单 SQLite 事务内删除本人其他 `modality='nfc'` 行 + upsert 新槽位 + 写 `auto-revoke-one-card-per-subject` 审计日志；同时由 `uq_nfc_card_owner`（一卡全库仅属一人）和 `uq_nfc_one_card_per_subject`（一人全库至多一行 NFC）两个部分唯一索引在 SQLite 层兜底跨进程并发。老库升级若存在历史一人多卡行，建索引时自动保留 `updated_at` 最新一张并注销其余旧卡。
  - **新卡落库/采集保存失败自动回滚，绝不误杀原有效卡**：单库事务异常由 SQLite 整体回滚；模板已提交但加密原始样本 `save_capture` 失败时，仅当库中本人当前行仍是本次写入的槽位与摘要时，才在同事务内恢复事前快照（含原 `id`/`template`/`meta`/时间戳）并回滚涉及槽位的采集版本快照；若并发已被另一张更新的卡合法取代，只清理本次槽位残留采集并返回 409 并发取代，**绝不覆盖他人刚提交的新卡**。加密卡写卡成功后若库绑定失败，卡内已写入的密钥字节需重试覆盖（软件提示已注明），但**数据库内原有效卡继续有效不受影响**。
  - **卡丢失/挂失处置（一人一卡后大幅简化）**：给本人**直接补录绑定一张新卡**，绑定成功落库瞬间丢失的旧卡即被**同步注销、立刻核验失败**（核验原因提示「可能是换卡后已注销的旧卡」），不必先手动解绑旧卡；若希望卡没到货前即刻锁定本人 NFC 权限，也可立即手动解绑当前唯一卡（Web「多因子管理 → NFC 当前有效卡 → 解绑」或 Qt 管理台「解绑/注销此卡」；接口 `GET /api/biometrics/nfc/cards?subject=...`、`POST /api/biometrics/nfc/cards/delete`）。解绑权限：超管/受信 Token 可解任何人；普通管理员可解**本人及普通员工**的卡（不能解超管或同级管理员）；无管理员角色的普通员工不能自助解绑（防降低认证等级），需找管理员。注意：注销只删服务器数据库绑定，软件无法隔空擦除丢失物理卡内已写入的密钥字节（但该物理卡在一人一卡与防降级规则下已无法刷过核验）。
  - **同一张卡原地重录/重置秘密（卡还在手里）**：无需先解绑，直接再次执行加密卡绑定（同 `device_id` 原地覆盖）。卡尾块 KeyA 已是私有 KeyA 时**不要勾 `init_blank_key`，勾 `allow_overwrite=True`**（否则块 5 非空返回 409 `data_block_not_empty`），系统会生成全新随机 `card_secret` 覆盖卡内旧秘密并同步更新模板。
  - **换绑给另一人 / 卡物理锁死或忘私有 KeyA**：卡已属甲时绑给乙会被 409 `card_owner_conflict` 拒绝且不动卡，须先在甲名下解绑再绑给乙（同样建议 `allow_overwrite=True` 换新随机秘密）。KeyA 物理不可回读且库中不存 KeyA，尾块被非法访问位永久锁死或 KeyA 遗忘时无法软件救卡，只能解绑卡槽并换新卡重新初始化，因此**私有扇区 KeyA 必须离线备份**。
  - **易混淆边界速查表（现场问答与排障必读）**：
    | 现场场景 | 系统行为 | 正确处置 |
    | --- | --- | --- |
    | 同一张卡原地改备注 / 普通卡原地升级加密卡 | 复用原槽位 `slot`，`replaced_count=0`，名下仍为 1 张卡，不会触发注销 | 直接重录即可（升级加密后纯卡号不再能核验通过） |
    | 同一张加密卡原地降级为普通卡号绑定（同一 `slot`） | **409 `nfc_downgrade_blocked`**，原加密卡继续有效 | 若卡必须留在本人名下又想彻底改普通模式：先在本人名下手动解绑，再按普通卡重录；或直接换另一张物理普通卡 |
    | 换另一张物理普通卡（新 `slot`）替换旧加密卡 | 属正常换卡，**允许绑定**并原子注销旧加密卡，`replaced_count=1`，旧卡立刻失效 | 直接绑新普通卡（不同槽位不触发同卡防降级） |
    | 卡还在手上，仅想重置卡内秘密 | 同槽覆盖，`replaced_count=0`；已初始化私有 KeyA 时必须 `allow_overwrite=True` 且不勾 `init_blank_key`（否则 409 `data_block_not_empty` 不写卡） | 直接对同一张卡再次执行加密绑定 |
    | 甲名下的卡想直接绑给乙（不先解绑） | **409 `card_owner_conflict`**，不改写卡内字节、甲的卡继续有效 | 必须先由有权限的管理员在甲名下解绑释放归属，再绑给乙；绑给乙时也会注销**乙自己原有的卡**（乙同样一人一卡） |
    | 已被换卡注销释放的无主旧卡（回收重用） | 已不在任何人名下，可重新绑定给其他人员 | 直接正常发卡绑定即可（若卡内已有私有 KeyA，绑定时勾 `allow_overwrite=True` 换全新秘密） |
    | 卡丢失、新卡还没到货，想立即挂失 | 手动解绑使本人当前唯一卡立即失效，名下 NFC 卡数变为 0 | Web「多因子管理 → NFC 当前有效卡 → 解绑」或 Qt「解绑/注销此卡」，接口 `POST /api/biometrics/nfc/cards/delete`（body `{"subject": ..., "device_id": ...}`）。权限：匿名 401；超管/受信 Token 解任何人；普通管理员解本人及普通员工（不能解超管或同级管理员）；无管理员角色的普通员工会话不能自助解绑。解绑只删数据库绑定，不能隔空擦除丢失物理卡内字节，但该卡已无法刷过核验 |
  - **「只有这张卡存在有效期」的准确语义**：当前实现保证的是**同一时刻只有当前这一张卡处于有效状态**（一人名下唯一有效卡，其余卡失效注销）；**数据库目前没有卡级独立到期时间（`valid_until`）字段，尚未实现到期自动失效**，不得向现场宣称支持“到期自动过期”。
  - **云边拓扑对一人一卡与换卡的作用域（v0.10.45-dev 起按操作入口区分，多机部署必读）**：`biometrics/sync.py` 仍只同步考勤等业务事件；跨机同步 `bio_templates`（含 NFC 卡模板、签名、声纹等）、人脸镜像、范围/分组/名单、角色与密码哈希的是本轮新增的 **`web_admin/feature_sync.py`（`bio_sync_outbox` 通道）**。各入口行为不同，现场发卡必须认清入口：
    - **云边同机（同一台机器、同一份代码目录）**：Qt 终端与本地 Web 读写**同一个 `dd/biometrics.db`**，跨进程受 `store._lock`、SQLite 写锁与两个部分唯一索引约束，一人一卡跨界面即时强一致——在本机 Web 换卡，本机 Qt 核验立刻只认新卡。
    - **入口 ①：Web「特征管理」页及 `/api/features/*`（推荐作为跨机统一发卡/挂失/改范围的唯一入口）**：云权威、云边自动同步。云端执行时业务写入与 `bio_sync_outbox` 同事务提交；纯边缘瘦客户端角色（`feature_sync.should_proxy_write` 为真）会自动把写请求代理到云端 `/api/sync/bio/apply` 重放执行，**云端不可达时返回 503 且本地零写入**，成功后立即拉回本地。边缘后台线程每 **3 秒**自动增量拉取云端变更并先推本地非密码 outbox，因此**在云端 Web 特征管理换卡/解绑/改范围，3 秒级自动改写各在线边缘机本地库，旧卡在各边缘同步失效，绝不会“复活”**（精确行墓碑 + 单调 `origin_seq` LWW + 防回声，NFC 应用 upsert 时同事务清理本机旧卡/旧归属冲突行）。
    - **入口 ②：Web 本机读卡器现场写卡 `/api/biometrics/nfc/sector/bind` 与通用 `/api/biometrics/enroll`（含 `/api/biometrics/nfc/cards/delete` 解绑）**：加密卡物理写卡必须在插读卡器的机器本机完成。成功后同样写 `bio_sync_outbox`（新卡 upsert + 旧卡精确 `(subject, modality, device_id, backend)` delete 墓碑）并联网经双向同步推云/下发（`/enroll` 非 NFC 录入成功后也会 `sync_after_enroll` 写 outbox）。解绑接口 `/api/biometrics/nfc/cards/delete` 走 `run_action` 代理写云端；现场写卡本机路径在断网时可先落本机并入队，恢复联网后按 `origin_seq` LWW 收敛到云端与其他边缘。
    - **入口 ③：Qt 屏幕面板本机直接录入（非 Web 请求）**：直接写本机 `dd/biometrics.db`（与同机 Web 共享库即时一致），其中人脸另有 `managers.py` 人脸镜像同步（已支持 `device_scope` 过滤）；**Qt 面板本机直录的非人脸/NFC 模板默认只落本机库、不自动写 `bio_sync_outbox` 上报云端**。因此：**多机统一发卡、跨机换卡/挂失、跨机改范围/删特征，请统一在云端 Web「特征管理」操作**，避免张三在云 A 拿卡 X、又在纯边 B 的 Qt 屏幕独立录卡 Y（那种离线本机直录只在本机一人一卡，不会自动顶掉远端卡）。
  - **实机运维常见误区（树莓派实测确认）**：
    - 桌面按了 `Ctrl+Q` / `Ctrl+Shift+Q` 或窗口管理器关闭消息（如 `Alt+F4`）会让 Qt 返回退出码 `0`；`deploy/launch.py` 设计上把 `code == 0` 视为正常主动退出，会在 `finally` 里**停掉自己拉起的 6100 Web 子进程并退出，不当崩溃自动重启**，于是 443（`caos-https.service`）与 8443（labwc autostart 的 `https_proxy.py`）因上游 6100 不在返回 502。恢复：在项目根执行 `.venv/bin/python deploy/launch.py --autostart`（后台运行需脱离 SSH 会话，如 `setsid nohup ... >> logs/launcher.log 2>&1 < /dev/null &`），或重登桌面触发自启。
    - 双网卡（有线 `eth0` + WiFi `wlan0`）同时启用时，`sideUI/device_identity.py` 的 `hardware_fingerprint()` 包含 `str(uuid.getnode())`，而 Python `uuid.getnode()` 在 Linux 上会跳过未处于 `UP` 状态的网卡：WiFi 被断开（网卡 DOWN）后选中 MAC 会变成 `eth0`，导致硬件指纹与已审批记录不一致、同步报 `device hardware mismatch`；网卡状态恢复后指纹自动恢复。现场固定一种主联网方式，避免频繁切换有线/无线导致同步鉴权抖动。
---

### 特征精细管理、管理员密码生命周期与云边同步铁律（v0.10.45-dev，Agent 与运维必读）

> 本节所有规则均为后端硬约束（`web_admin/feature_ops.py`、`feature_sync.py`、`admin_security.py` 与 Qt 现场门控），UI 只是入口；直接调 API 也无法绕过。

1. **Web 后台声纹登录仅「声纹·数字口令挑战」，自由朗读永久禁止**
   - 后台登录页提供「声纹口令」页（`login_type='voice_challenge'`）：先调 `POST /api/login/voice_challenge/start` 获取随机数字挑战（返回 `challenge_id`、`digits`、`text`，有效期 120 秒；单 IP 60 秒最多申请 12 次，超出返回 429），浏览器麦克风录音编码 WAV 提交 `/login`（`login_type=voice_challenge` + `challenge_id` + `audio_data` 或 `audio_file`）。
   - **一次性消费**：提交登录无论成败都会立即从 `_VOICE_LOGIN_CHALLENGES` 移除该 `challenge_id`——重放旧挑战直接失败，超过 120 秒同样失败；浏览器后退/`pageshow` 不重复提交旧音频逻辑之外，过期挑战也会清掉。
   - 模板资格：只接受**声纹 v2 数字口令模板**（`meta['feature_backend'] == 'mfcc-vp2'` 且 `vp_version >= 2`）、`device_scope` 允许 `'WEB'`（全局或 `bound_devices` 含 `WEB`）且对应管理员角色 `login_modalities` 包含 `'voice_challenge'` 的已录入主体；旧版自由声纹模板会标注「旧版模板·不支持口令登录」，需重新按数字口令录入。
   - **`login_type='voiceprint'` 硬拒绝**：后端直接拒绝并计入登录失败限流（15 分钟窗口锁 IP）；HTML/JS 不出现自由声纹录入按钮（回归测试硬断言）。`voiceprint` 模态名仅作模板库存储键，不是认证因子。

2. **管理员密码登录与「撤权即失效、重授不恢复」铁律**
   - 登录页「密码」页有 `username` 输入框（label「管理员账号 / 姓名」，默认 `admin`）+ 密码框。**所有在管理员角色名单中的管理员**（含内置 `admin` 与其他 `is_admin` 角色账号）都支持密码登录：角色管理员用本人姓名/账号登录（服务端按该姓名查角色与凭据库，非 `admin` 绝不回退读 `config.ini` 的 token）。
   - 密码策略：8~128 位、必须同时含字母与数字、首尾无空格；只存 PBKDF2-SHA256（20 万次迭代，`pbkdf2_sha256$200000$...`）哈希，绝不存明文。设置/重置/清空权限：**本人且当前为管理员**，或**内置超管 `admin`**；非管理员普通员工不能被设密码（400「只有管理员账号才能设置后台登录密码」），也不能设/清他人密码（403）。前端只有 `permissions.can_set_password` 为真（本人或超管、且目标为管理员）才显示密码编辑框。
   - **撤去管理员（`scope` 传 `make_admin=False`）或改为黑名单（`list_type='black'`）**：立即执行——物理 `DELETE` 凭据表密码哈希行 + 写入 `password_cleared` 标记 + **递增 `auth_epoch`** + 移除角色（`login_modalities` 清空）+ 拉黑清理人脸管理员标记（`is_admin`）+ 写 `admin_log` 与 outbox 撤权/清密码项。
     - **会话即刻失效**：已签发的 Cookie 会话带 `auth_epoch`，下一次任意请求由 `check_auth` / `session_matches_subject` 强校验 epoch（及撤权/黑名单/密码已清空状态），不符立即清退 session——`/api/*` 返回 **401** JSON，页面请求重定向 `/login`。
     - **重新授权绝不恢复旧密码**：之后即便重新授予管理员（`make_admin=True`），旧密码哈希已被物理删除且 `password_cleared` 标记保留，必须重新设置密码；`set_role(..., make_admin=True)` 路径同样清空旧密码。密码登录前会校验 `is_revoked`（非内置 admin）、黑名单与 `is_admin_subject`。
   - 主动改密/重置密码同样推进 `auth_epoch` 使该账号其他已登录会话失效；本人在页面给自己改密时，`/api/features/password` 与「设置 → 安全」页都会把新 `epoch` 写回当前 session，避免把自己误踢。「设置 → 安全」页改内置 `admin` 密码也已统一收口到凭据库（自动清 `password_cleared` 标记）并同步更新 `WebAdmin.token` 与内存 `ADMIN_TOKEN`、写入 `pass:admin` 同步 outbox。
   - **密码登录不依赖生物模板加密初始化**：`/login` 密码分支使用 `FeatureContext(..., defer_store=True)`，**不构建 `BioTemplateStore`**——最小 `config.ini`（未生成 Fernet key）下也能正常密码登录；旧版 32 位 MD5 token 登录成功透明升级为 PBKDF2 时通过 `set_web_admin_config` 完整保留 `host/port/salt` 写回，并同步凭据库与内存配置（`marker_cleared` 只认 `password_cleared` 表显式清空记录，不与「尚未设密码」混淆）。
   - **密码云边同步安全边界**：密码同步项 `entity='password'`（`pass:<subject>`）的 payload **只含 PBKDF2 哈希 `hash`（或 `clear` 清空）与 `epoch`**，绝无明文。密码设置/清空在边缘走 `run_action` **代理到云端鉴权重放**（离线 503 零本地写入），由云端写 `bio_sync_outbox` 下发到各边缘凭据库；**云端接收边缘 outbox 的 `/api/sync/bio/apply_outbox` 明确跳过 `entity == 'password'`**，禁止边缘绕过云端鉴权直推密码哈希。边缘接收远端 `password` 同步项只写本地凭据库（内置 `admin` 同时更新 `WebAdmin.token` 配置与内存 `ADMIN_TOKEN`），**不写本地 outbox**（防回声），并按 `min_epoch` 推进撤权代次。

3. **删特征防自锁、同步收敛 `login_modalities` 与权限矩阵**
   - **管理员登录钥匙口径**：`login_modalities` 只可能是 `face`、`voice_challenge`、`signature` 的子集（`DEFAULT_ADMIN_MODALITIES`）；`normalize_login_modalities` 会把历史 `'voiceprint'` 归一为 `'voice_challenge'` 并**过滤 `'nfc'`**——NFC 永不作后台登录钥匙。`admin_roles.set_role(..., allow_empty=False)` 默认不允许把非内置角色的钥匙列表设为空。
   - **防自锁 409**：管理员删除模态（单个或批量）后，系统检查其**剩余已录入、未删除、且 `device_scope` 覆盖当前核验场景的生物登录钥匙**（在 `login_modalities` 内）以及**是否已设置管理员密码**：两者皆空 → 返回 **409** 拒绝本次删除（明确提示「至少保留一种可核验登录方式」）。前端在详情/列表展示「操作被拒绝（防自锁保护）」后端原始原因，不掩盖失败。
   - **同步收敛角色钥匙**：成功删除某模态后，若角色 `login_modalities` 含该模态（如删人脸移 `face`、删声纹移 `voice_challenge`、删签名移 `signature`），同步从角色钥匙列表移除并写角色同步 outbox。
   - **权限矩阵（后端 `can_manage_target` 硬约束）**：
     - 内置 `admin`：可管理所有普通人员与角色管理员（`can_manage_role` 授予/撤销角色仅内置 `admin` 可操作）；但**整人删除禁止删内置 `admin`**（`can_whole_del=False`，后端拒绝），本人可删 `admin` 自己的单项模态/签名通道/NFC（仍受 409 防自锁保护）。
     - 本人（`actor == subject`）：**可删本人的单项模态、单个签名通道、本人 NFC 解绑/改范围、本人样本回滚/删版本**；但**禁止整人删除自己（`whole_person` / `purge_subjects` 403）**；本人改本人归属名单/角色属 `allow_self=False` 操作同样 403。
     - 普通管理员（非内置 `admin` 的其他角色管理员）：可管理本人与**普通员工**；**不可整人删/改范围/改密码其他管理员或内置 `admin`**（403「普通管理员可维护本人，不可操作其他管理员」），导出 zip 也只能导普通员工或本人。
     - 非管理员普通员工：只能管理本人已允许的自项（走特征管理接口）；老多因子 `/api/biometrics/nfc/cards/delete` 有前置 `_policy_subject_guard`，仅管理员/超管/受信 Token 可调（普通员工会话在那里仍 403，需找管理员解绑）。

4. **5 个删除/详情短板修复明细（前端与 API 契约一致）**
   - **① 按 `device_id` 精确删来源，不误删全部**：`POST /api/features/delete` 传 `modality` + `device_id` 时，对**所有模态**（不再只人脸）都只删该 `(subject, modality, device_id)` 来源行；签名若该来源行只含被删通道，只删该来源行不影响其他来源行。列表模态 chip 的 `×`：该模态只有 1 个来源时直接带精确 `device_id` 删除；有多个来源时弹窗选择「删除该模态全部来源（需二次确认）」或「打开详情精确删」，绝不拿代表行 `device_id` 误导用户。
   - **② 签名按四通道独立删**：`channels=['mouse'|'touchpad'|'touch'|'pen']` 只从签名 bundle 中移除指定通道的子模型并重新序列化写回；**只有删光最后一个通道才删除整个签名模板行**；删光最后通道后才按规则清理对应行，不误伤同 bundle 其他通道，也不误删该人其他设备来源的签名行。
   - **③ 删模态同步 `login_modalities`**：见第 3 条。
   - **④ 样本版本回滚与删除真正生效**：`capture_versions` 固定保留两版——`version=1` 为当前生效版、`version=0` 为上一版归档。`POST /api/features/captures/rollback` 传 `version`（0 或 1）调用 `activate_version` 切活，并**把该版本模板写回 `bio_templates`**（`replace_lower_quality=False` 允许回滚到较低分模板；人脸同步刷新 `faces` 镜像行并写 `template` + `face` 同步 outbox）。若写回 `bio_templates` 阶段异常，会把激活版本补偿恢复回 `_prev_cap` 再报错，绝不出现「样本库切了、模板库没变」的分裂状态。`POST /api/features/captures/delete_version` 删 `version`（仅接受 0 或 1），删除后存活行重编号为 `version=1, is_active=1`；**只剩 1 个样本版本时后端拒绝删除并返回 409**；版本不存在返回 404。老接口 `/api/biometrics/captures/rollback` 不传 `version` 时维持原「回滚到上一版」语义。
   - **⑤ 详情面板可操作与整人删除彻底清理**：详情接口 `/api/features/detail` 返回扁平 JSON（无外层 `data` 包裹）：顶层含 `subject, is_admin, is_builtin_admin, is_blacklisted, is_revoked, auth_epoch, login_modalities, has_password, groups, list_type, face_mirror_devices, nfc_cards, features, policy, available_devices, permissions:{can_whole_delete, can_set_password, can_manage_role}`；样本版本在各 `features[i].captures` 内（另含 `store_modality`、`signature_channels`、`channel_labels`、`nfc_card`、`scope_label`；孤儿存档项带 `orphan=True` 也有 `captures`）。`features.js` 按此结构渲染并在每次详情操作后先局部刷新列表、再原地刷新详情（保留 `#detailActionMsg` 结果提示）。**整人删除**（`/api/features/delete` 无 `modality/channels/card_slot` 或 `whole_person=True`，或 `batch` 的 `delete_subjects`）在同一事务/补偿链中彻底清理：`bio_templates`、`capture_versions`（含加密原始样本文件）、人脸库 `admins` 行与 `faces` 镜像行/磁盘底图文件（`faces.metadata` 内 `is_admin` 一并清零）、角色（`admin_roles` 与角色库）、**凭据库中的密码哈希、`auth_epochs` 代次推进、`password_cleared` 清空标记与 `revoked_admins` 撤权标记**、MFA 策略（`bio_auth_policies`）、`bio_subject_meta`，写精确墓碑 outbox（`subject_all` 或精确键 + `role`/`password`/`policy`/`subject_meta` 删除项）并写 `admin_log` 审计。
   - **NFC 绑定与范围打通**：详情页 NFC 区支持输入完整卡号/UID 绑定新卡（`/api/features/nfc/bind` → `bind_nfc_card` → `bind_nfc_card_direct`，物理加密卡写 KeyA 仍需下方多因子页读卡器现场写卡）、解绑当前卡槽（`/api/features/nfc/unbind` 传 `card_slot`/`device_id`）、修改 NFC 范围（`/api/features/scope` 传 `modality='nfc'` + `card_slot` + `device_scope`/`bound_devices` → `_update_nfc_scope_op` 写回加密模板 meta 与 outbox）。`update_scope` 参数白名单：`device_scope, bound_devices, groups, list_type, modality, card_slot, new_device_id, make_admin, login_modalities`（不收客户端任意 `device_id` 键，防止绕过卡槽/来源语义）。注意改普通模态范围（`save_scope`）对**该模态全部来源行**生效；NFC 范围界面只选边缘设备（不含 `WEB`）。

5. **批量勾选、部分失败汇总与局部重绘**
   - 批量动作名（前端 `data-batch-act` 与后端 `batch_operation` 一一对应）：`delete_modality`（可带 `modality` 与 `channels`）、`delete_subjects`（整人删）、`set_groups`（带 `groups`）、`set_list_type`（带 `list_type`）、`set_scope`（带 `device_scope`、`bound_devices` 与 `modality`——**只改所选模态的范围，不串改其他模态**）。单次批量上限 500 人；逐人独立执行与独立事务。
   - 返回结构：`{ok: fail_count==0, partial: ok>0 and fail>0, success_count, fail_count, results:[{subject, ok, message, ...}], message}`。例如同时勾选内置 `admin` 与普通员工执行批量改分组：`admin` 项失败、普通员工项成功，`partial=True`，前端在 `#batchResult` 展示成功/失败总数与**逐人失败原因**（无论 HTTP 状态是否 200 都解析响应 JSON），绝不用整页刷新掩盖部分失败。
   - **局部重绘契约**：列表删除、详情修改、批量操作、`/api/features/import` 导入成功后统一调 `window.refreshSubjectsPartial()`（请求 `GET /api/features/subjects` 返回 `{ok, data}`，用 `refreshSeq` 丢弃过期响应）：原地 `SUBJECTS.splice` 更新内存数据并重建 `#subjectTable` 的 `<tbody>`（10 列结构与 Jinja 初始渲染一致，保留 `#emptyRow`/`#noMatchRow`），随后 `buildFilters()`（回写仍有效勾选）+ `applyFilters()`（触发 `__syncBatchSelectionUI` 更新批量按钮禁用态）并恢复 `window.scrollY` 与 `.table-responsive` 的 `scrollTop`。**全文无 `location.reload()`**，筛选下拉值、搜索词、拼音过滤、滚动位置与仍存在的勾选全部保留。详情弹窗异步请求带 `detailReqSeq` 与 `currentDetailSubject` 双重守卫，防止快速切换人员时旧响应覆盖新弹窗。严格 CSP：所有按钮事件通过 `addEventListener` 事件委托绑定，无 `onclick=` 等内联事件。

6. **导出 zip / 再导入的安全边界（防泄露、防克隆、防提权）**
   - 导出接口 `POST /api/features/export` 返回 `application/zip`；非超管调用时不能导出超管 `admin` 或其他管理员（403），普通管理员可导普通员工与本人。
   - 包结构：每人一个目录，内含 `信息.json`（强制 `is_admin: False` 安全默认，**不含密码哈希/盐**）、`templates/<modality>__<device_id>.b64`（`BioTemplate.encode()` 的无损 base64，只含特征数组与 meta，**不含** NFC 明文卡号字段或扇区秘密泄露在说明文件里）、常规媒体快照（`face.jpg`/`signature.png` 等）以及脱敏的 `NFC绑定说明.json`（只写掩码卡号/范围说明）。**NFC 完整卡号、扇区 KeyA、`card_secret` 与密码 PBKDF2 哈希绝不写入导出包**。
   - 再导入 `/api/features/import`：识别 `信息.json`/`info.json` 并优先无损恢复 `templates/*.b64` 中的生物模板（**NFC `.b64` 明确跳过，禁止用导入文件克隆/恢复 NFC 门禁卡**；NFC 必须用读卡器重新现场写卡绑定），人脸按 meta 中的 `device_scope` 重建 `faces` 镜像并 `sync_after_enroll` 写同步 outbox。**非超管导入会剥离模板 meta 的 `is_admin` 标志且不隐式授予管理员角色**（导入不授管理员），**也不恢复密码**。支持 `overwrite='1'` 覆盖已有模板（前端提供「覆盖已有特征」勾选），导入后展示 `#importStatus` 并局部刷新列表。

7. **NFC 设备使用范围（全局 / 指定多设备）与人、机器绑定关系**
   - NFC 卡**必须绑定到人**（`subject` 为归属人，不可绑定给匿名「设备公共卡」绕过一人一卡），存储只记卡槽 `device_id = 'nfc_' + hash(uid)[:16]` 与掩码 `masked_uid`，不存完整明文卡号；`card_secret` 只存在加密模板 BLOB 内，API/meta 列表/日志/导出绝不外泄。
   - **NFC 与机器的关系由 `device_scope` + `bound_devices` 决定，而不是把卡绑死在单一台机器**：`device_scope='global'` 表示全局所有边缘设备可用；`device_scope='devices'` 时 `bound_devices` 列出允许的一台或多台边缘设备编号。**核验按发生刷卡的设备判定**：卡同步到所有边缘，但只有 `bound_devices` 包含当前发生核验设备（含其别名映射）时才允许该卡作为因子参与，其余设备上刷卡判不通过；改范围后立即写 outbox 同步到各边缘，无需重新发卡。
   - 生物特征（人脸、声纹、签名等）同理支持 `global` / `devices`；其 `bound_devices` 还可包含特殊伪设备 **`WEB`**（代表 Web 后台登录核验）：`bound_devices` 不含 `WEB` 且非 `global` 时，Web 后台人脸/声纹口令登录会拒绝（提示「该特征的适用设备范围未包含 Web 后台登录」）。NFC 没有也不允许 `WEB` 登录用途。
   - 结合**模组粒度防覆盖**规则（参见内部约定：按 `(主体, 模态)` 判断冲突）：同一人的人脸、声纹、签名、NFC 互相独立，新增其他模态不会提示覆盖已有模态；只有对**已存在的同一模态**再录入才按该模态覆盖/按来源更新（并保留两版样本）。

8. **云边同步一致性与现场端（Qt / Kiosk）即时拒绝**
   - `feature_sync` 一致性机制：`bio_sync_outbox` 按 `entity_key` 去重压缩只保留最新状态，`bio_sync_lww` 记录实体 `origin_seq` 水位（单调混合时钟 `max(counter+1, time.time()*1e6)`），`bio_sync_tombstones` 记录精确行墓碑（防已删行被旧同步包“复活”）；接收端应用远端同步项时不写本地 outbox（防回声环）。传输走 HMAC V2 签名 + 设备审批校验（`check_sync_operation`）+ 密钥派生 Fernet 加密响应/请求信封，内网 HTTP 下模板与哈希不明文裸奔。
   - 应用远端模板删除必须携带精确 `(subject, modality, device_id[, backend])`（或显式 `subject_all=True` 的整人删除项），空 `device_id` 绝不执行全模态删除。密码字段在导出、日志、审计详情中均不出现。
   - 边缘后台同步：仅当 `feature_sync.should_proxy_write(...)` 为真（纯边缘瘦客户端角色）时 `_start_feature_sync_bg` 守护线程运行，每 3 秒 `pull_bio_changes_once`（每轮最多 3 页，先推本地非密码 outbox 再拉云端增量，异常退避 5 秒）；`pytest` 运行中或设 `CAOS_FEATURE_SYNC_DISABLE_BG=1` 不启动。前端详情弹窗「立即同步」按钮调 `/api/features/sync_now` 手动触发一次拉取收敛。
   - **现场端不开锁/不打卡保证**：同步落到边缘本地 `biometrics.db` / 角色与黑名单后，Kiosk（`sideUI/kiosk/`）与现场终端（`sideUI/terminal/shell.py`）按 0.5 秒短缓存 + 数据库文件签名节流（≤0.6s 一次 `stat`）+ `_faces_version` 变化清缓存感知变化（`device_scope` 纯函数判断与黑名单查询在 SQL 异常时 fail-closed），不在识别热路径每帧解密所有模板；命中黑名单或当前设备不在 `bound_devices` 时现场核验直接拒绝，不下发继电器开锁、不写正常考勤通过记录。

- **不变的安全铁律（Agent 不得因「卡已加密」而放宽）**：
  - MIFARE Classic 底层 Crypto-1 已被密码学界破解，扇区加密提升的是「复制 UID / 手机 NFC 模拟卡号 / 手输卡号 / 抓包重放」的门槛，**不是绝对不可破**。因此后端继续硬限制：**NFC（普通卡与加密卡一样）只能进 `all` 组合当辅助因子，必须与生物特征或声纹数字口令一起通过；禁止单 NFC、禁止 `any` 含 NFC、禁止单独 NFC 开门/登录**（`PolicyStore.validate` 保存期校验 + `evaluate_factors` 运行期 fail-closed 双重强制）。
  - 声纹铁律同样不变：认证**只允许数字口令 `voice_challenge`**，禁止自由朗读 `voiceprint` 当认证因子；**边缘端声纹录入仅允许本机麦克风实采，禁止导入 WAV**（仅 Web 支持导入）。未接麦克风/扬声器时如实报硬件不支持，严禁用文件冒充现场录音。

---

## 10. Agent 输出模板

部署完成：

```text
角色：cloud,edge（同机）
配置：services=cloud,edge；endpoint=回环；device_id=caos-main-01
运行：health ok，services=["cloud","edge"]，ui=terminal
数据：dd/records.db 已初始化；人脸图片目录正常
风险/待办：...
```

故障报告：

```text
现象：...
已确认：配置/运行态/日志（列出实际输出）
根因：...
已做：...
未做/需要你决定：...
```

不要输出：

- 完整密钥、密码、Token；
- 与本机无关的内部路径/ID；
- 没验证过的“应该可以”。

---

## 11. 故障码与快速判断

| 现象 | 优先检查 | 处理 |
|---|---|---|
| `deployment.py` 退出 1 | `errors` 字段 | 修 `services`/endpoint/secret/公网 HTTPS |
| `launch.py` 退出 3 | `dd/instance.lock`、`pgrep` | 停旧实例，不要删锁 |
| `start.py` 退出 2 | 配置阻断错误 | 修配置后重跑 `--check` |
| `health` 打不开 | 端口/进程/host | `ss`/`netstat`、`host=0.0.0.0`、防火墙 |
| `health` 的 services 与配置不一致 | 没重启 | 重启并看 `[launch]` 日志 |
| 同步 401 | secret、时间、endpoint | 两边 secret 一致；时间差 < 5 分钟 |
| 边缘云灯灰 | `enabled`、endpoint、secret | 额外边缘 `enabled=true` |
| 冲突一直 pending | 边缘命令轮询 | `enabled=true`、能访问云端、看 ack |
| 相机页 502 | 边缘 IP/端口/网络 | 云端能访问边缘 6100 |
| 后台崩溃循环 | `logs/web_admin.log` 最后报错 | 修根因；`wake.sh` 清熔断 |
| 升级后缺模块 | 只替换了部分文件 | 全量部署源码仓库（`git merge --ff-only`），不要只覆盖几个 py |
| `install.py` 报「模型仍是 Git LFS 指针」或模型一百多字节 | `.onnx` 开头是否为 `version https://git-lfs` | 未装 LFS 或 origin 为 Gitee 免费仓库（不支持 LFS）：`git lfs pull https://github.com/mxwz/CaosBioGuard.git main` 或从已部署机器拷 `models/` |
| `/api/sync/stats` 302（或视图层 401）/ `factors` 401 / curl `commands` 401（带 HMAC 缺设备签名则 403） | 缺登录 session / 缺签名头 | 均为正常安全拦截；**不要 curl `commands`**（成功会消费 pending 命令） |
| 边缘声纹不可用 `ok=False` | 物理麦克风是否接入、`arecord -l` 采集设备 | HDMI（`vc4hdmi*`）是播放设备不是麦克风；边缘禁止导 WAV 绕过，须接真实麦克风 |

---

## 12. 验收矩阵

| 场景 | 必须通过 |
|---|---|
| demo | `--check` ok；UI/后台能开；无相机有演示画面 |
| 仅云端 | `services=["cloud"]`；能登录；能收边缘事件 |
| 仅边缘 | `services=["edge"]`；断网识别/记录/开门；本机后台可加人 |
| 同机 | `services=["cloud","edge"]`；`ui=terminal`；回环 endpoint |
| 混合 | 云端唯一；每台边缘 `device_id` 唯一；secret 一致；断网补传；冲突 ack |
| 重复启动 | 第二个实例退出码 3，且不产生第二个 UI/相机占用 |
| 多云端 | 只剩一个 `services` 含 `cloud`；所有边缘 endpoint 指向它 |
| 同步与签名安全 | 合法 V2 返回 200；同 nonce 重放 401；篡改 query/body 401；默认 V1 401；匿名 `stats` 302 跳登录页 / `factors` 401；裸 curl（无 HMAC）拉 `commands` 401；纯 HMAC 缺设备签名拉 `commands` 403 |
| 声纹/NFC 策略底线 | 保存 `voiceprint`、单 `nfc`、`any`+`nfc` 均被拒（400/非空错误列表）；`voice_challenge` 组合生物因子 `all` 可通过 |
| 边缘声纹实采边界 | 边缘 UI/API 无 WAV 导入；无物理麦时实采明确不可用而非录出静音假样本 |

---

## 13. 给用户的 Prompt 模板

部署：

```text
请按 docs/agent-deployment.md 部署 CaosBioGuard。
目标：<仅云端 / 仅边缘 / 同机 / 主云端+额外边缘>。
机器：<IP/系统>，代码目录：<路径>。
先做 --check，把 services、endpoint、device_id、secret 计划发我确认；
不要自动改 dd/，不要起第二个云端，不要暴露 6100 到公网。
```

诊断：

```text
请按 docs/agent-deployment.md 诊断 CaosBioGuard。
现象：<打不开/不同步/相机黑/冲突 pending>。
先收集 health、deployment.py、最后 50 行日志，再给根因；
不要先重启或删数据。
```

多云端：

```text
请盘点所有机器的 services 和 cloud_id，确认是否有多于一个云端。
如果有，先列出候选和边缘 endpoint，等我指定正式云端；
不要自行停任何一台，不要合并 dd/。
```

---

## 14. 命令速查（源码部署专用）

```bash
# 模型与依赖自检（识别 LFS 指针；纯云不强制 PySide6）
python deploy/install.py

# 预检（0 通过；deployment.py 1 有错、start.py --check 2 阻断错误；均不查端口占用）
python deployment.py
python deploy/start.py --check

# 启动 / 停止（源码）
python deploy/start.py
bash deploy/pi/run_all.sh        # 树莓派
bash deploy/pi/stop_all.sh       # 树莓派停止
bash deploy/pi/wake.sh           # 树莓派熔断恢复

# 官方开机自启（免 sudo，用户级；不要传 --help）
python autostart.py enable
python autostart.py status
python autostart.py disable
# （不要默认执行 sudo systemctl start caos-cloud —— 项目不自动安装该 unit；也不要用 docker compose）

# 只读状态（health 免登录；stats 需登录 session，裸 curl 401 正常）
curl -s http://127.0.0.1:6100/api/health
cat dd/instance.json             # instance.lock 只是锁文件，判断存活先看 instance.json 的 PID
pgrep -af "[d]eploy/launch.py"
ss -lntp | grep 6100

# 日志
tail -n 50 logs/web_admin.log
grep "\[launch\]" logs/launcher.log | tail -5
```
