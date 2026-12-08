# CaosBioGuard Agent 部署与运维手册

[**简体中文**](agent-deployment.md) | [**English**](agent-deployment_en.md)

> 读者：AI Agent、自动化脚本、远程运维助手。  
> 人类部署请看 [`小白部署与使用指南.md`](小白部署与使用指南.md)。  
> 本手册只写 Agent 需要的判断、命令、验收和禁区，不重复讲界面怎么点。

---

## 0. Agent 的任务边界

Agent 可以做：

- 检查环境、读配置、校验部署组合；
- 按用户确认的角色生成/修改 `config.ini`；
- 安装依赖、启动/停止/重启、看日志、做健康检查；
- 诊断同步、单实例、多云端、端口、模型、相机问题；
- 在用户明确要求时提交代码/文档。

Agent 不可以擅自做：

- 删除或覆盖 `dd/`、`sideUI/face_images/`、`web_admin/uploads/`；
- 用 `git reset --hard`、强制推送、覆盖用户未提交改动；
- 同时启动两个 `services=cloud` 的实例；
- 把 `6100` 直接暴露公网；
- 把密钥、密码、Token 写进 Git、日志正文或最终回答；
- 在没确认角色前，凭“看起来像”就改 `services`。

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
| 数据不共享 | `dd/`、`logs/`、`config.ini` 每台独立，不能用网络盘共享 |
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

`services` 是**实际进程**自报，不是配置文件。两者不一致 = 改了配置没重启。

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
| 启动包装 | 树莓派用 `deploy/pi/`；普通 Linux/Windows 用 `deploy/start.py` |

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
   └─ services = edge + kiosk，或 terminal --preview
```

Agent 必须把选择结果复述给用户确认，尤其是“主机器兼任边缘”和“额外边缘”的区别。

---

## 4. 标准执行流程

### Step 1：确认仓库和 Python

```bash
pwd
python --version
python -c "import flask, cv2, PySide6; print('deps ok')"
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

```bash
python deploy/start.py --check
```

或者：

```bash
python deployment.py
```

有 `errors` 就停，按错误修配置。不要用 `--force` 绕过（没有这个参数）。

### Step 3：改配置（只在用户确认后）

只改这些段：

```ini
[Deployment]
services = cloud,edge
cloud_id = caos-main-01

[Cloud]
enabled = false
FaceStore = auto

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
device_id = caos-main-01
secret = <长随机字符串>

[WebAdmin]
host = 0.0.0.0
port = 6100
protocol = http
```

改完必须重新跑 `deployment.py`。不要改 `dd/` 里的数据库来“修配置”。

**运行中不能热切 `services`。** 边缘/云端后台没有角色切换接口；后台“云边同步”只能改 endpoint/device_id/secret，且同步客户端通常要重启才生效。切换 `cloud`/`edge`/`cloud,edge` 必须改配置并重启进程，再核对 `/api/health` 的 `services`。

### Step 4：启动

单机/边缘：

```bash
python deploy/start.py
```

纯云端前台：

```bash
python deploy/start.py
```

Linux 长期运行：

```bash
sudo systemctl start caos-cloud
```

树莓派：

```bash
bash deploy/pi/run_all.sh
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

配置：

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

### 5.2 仅边缘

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

必须确认本地 6100 能登录、能加人、断网还能识别。

### 5.3 同机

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

主机器：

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

额外边缘：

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

顺序：先云端，后边缘。每台边缘 `device_id` 唯一，`secret` 完全相同。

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
python deploy/start.py --check   # 只看角色和错误
python deploy/start.py           # 预检 + 启动
```

它做三件事：

1. 读配置、校验 `services`；
2. 打印角色、警告、错误；
3. 无阻断错误时调用 `deploy/launch.py`。

它**不做**：

- 不自动 `pip install`；
- 不自动改 `config.ini`；
- 不自动删数据库；
- 不绕过单实例锁。

### 6.2 平台入口

| 平台 | 一键启动 | 停止 |
|---|---|---|
| Windows 开发/单机 | `python deploy\start.py` | 关窗口 / `stop_all` |
| Linux 通用（Ubuntu/Debian 等） | `python deploy/start.py` | `Ctrl+C` 或结束 `launch.py` |
| Linux 云端长期运行 | `sudo systemctl start caos-cloud` | `sudo systemctl stop caos-cloud` |
| 树莓派边缘 | `bash deploy/pi/run_all.sh` | `bash deploy/pi/stop_all.sh` |

Linux 通用部署不要照抄树莓派路径：树莓派只是 Linux 的一个特例，`run_all.sh` 额外处理了 `DISPLAY`、fcitx 和 libcamera；普通服务器/小主机直接用 `deploy/start.py` 或 systemd。

### 6.3 不建议的“一键”

不建议做一个“安装依赖 + 改配置 + 启动 + 自动迁移数据”的黑盒脚本：

- 安装失败会被掩盖；
- 配置被自动改写，现场无法审计；
- 数据迁移不可逆；
- Agent 无法向用户解释哪一步做了什么。

一键只应该覆盖“预检 + 启动 + 单实例锁”，安装和配置必须可审计。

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
   sudo systemctl stop caos-cloud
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

### 9.1 事件同步

- 边缘事件写本地库 + `dd/sync_outbox.db`；
- 后台线程约 10 秒 flush 一次；
- 云端 `POST /api/sync/events` 按 `idempotency_key` 幂等入库；
- 断网时留在 outbox，恢复后补传。

验收：

```bash
tail -50 logs/web_admin.log
curl -s http://127.0.0.1:6100/api/sync/stats
```

### 9.2 冲突命令

- 云端冲突页选 `keep_local` / `use_remote`；
- 云端入队 `sync_commands`；
- 边缘每 10 秒 `GET /api/sync/commands?device_id=`；
- 执行后 `POST /api/sync/commands/<id>/ack`；
- ack 成功，云端才把冲突标 `resolved`。

前提：边缘 `[Cloud] enabled=true`，且能访问云端，secret/时间正确。

### 9.3 相机

- 边缘终端管理台是机位唯一写入口；
- 云端相机页只代理边缘 `/api/edge/cameras/*`；
- 云端必须能路由到边缘 6100；
- 跨 NAT/公网通常不可用，需要 VPN/专线或命令队列方案。

### 9.4 迁移

源码不是数据。迁移按三层做：

1. 源码：新机 `git clone` + `git lfs pull`，不复制 `.venv`（OS/架构不通用）；
2. 配置：复制 `config.ini` 后改 `services`/`cloud_id`/`device_id`/endpoint，保留 `[Security] encryptionkey`；
3. 数据：停机后整体迁 `dd/`、`sideUI/face_images/`、`web_admin/uploads/`；不能停机用 `sqlite3 .backup`，不要只拷主 `.db`。

云端：备份 `dd/` + MySQL（`mysqldump --single-transaction`）+ R2/S3；新云端 `services=cloud`、唯一 `cloud_id`、沿用 secret；所有边缘改 endpoint 后再下线旧云端。

边缘：换硬件保留身份就沿用 `device_id`，并先清空/迁移 `sync_outbox.db`；新身份就换 `device_id`。同一 `device_id` 不要两台同时在线。

不要迁 `dd/instance.lock`、`dd/instance.json`、`dd/launcher_blocked.json`。不要用边缘的 `dd/records.db` 覆盖云端 MySQL。

仓库提供 `deploy/migrate/` 一键工具，优先使用它，不要临时手写拷贝脚本：

```bash
python -m deploy.migrate backup
python -m deploy.migrate inspect <包>
python -m deploy.migrate restore <包> --yes
python -m deploy.migrate push user@host --apply --target-dir /home/user/CaosBioGuard
```

约束：

- `push` 先本地打包再 scp；SSH/SCP 失败时包仍保留在 `migrations/`，应把包路径和手动恢复命令返回给用户；
- 恢复前检查目标机 `dd/instance.json`，有活 PID 默认拒绝，需先停服务；`--force` 只用于用户明确确认覆盖；
- 默认先做目标机 rollback 包；默认恢复 `config.ini`，新设备新身份用 `--no-config`；
- `config.ini` 含密钥，禁止把包内容或 secret 打进聊天/日志；
- 目标机必须已有同版本 `deploy/migrate/`，否则先更新代码或让用户手动运行包内恢复流程；
- MySQL 用 `mysqldump --single-transaction`、R2/S3 单独同步，本工具不替代它们。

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
| 升级后缺模块 | 只替换了部分文件 | 整仓库/整包部署 |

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

## 14. 命令速查

```bash
# 预检
python deployment.py
python deploy/start.py --check

# 启动/停止
python deploy/start.py
bash deploy/pi/run_all.sh
bash deploy/pi/stop_all.sh
bash deploy/pi/wake.sh
sudo systemctl start|stop|restart caos-cloud

# 状态
curl -s http://127.0.0.1:6100/api/health
cat dd/instance.lock
pgrep -af "[d]eploy/launch.py"
ss -lntp | grep 6100

# 日志
tail -50 logs/web_admin.log
grep '\[launch\]' logs/launcher.log | tail -5
```
