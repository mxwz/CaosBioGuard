# 部署服务与文件结构

本文是部署的唯一入口说明。旧文档里的 `topology = integrated/separated` 已废弃，不再控制启动；现在只看：

```ini
[Deployment]
services = cloud,edge
```

- `cloud`：全局后台、主库、同步接收、审计，不带终端 UI。
- `edge`：终端 UI + 本地后台 + 本地库 + 相机，可离线自治。
- `cloud,edge`：同一台机器兼任两者。
- 全局云端始终只有一个，可以接多个边缘。

---

## 1. 四种部署

### 1.1 仅云端

```ini
[Deployment]
services = cloud
```

```bash
python deploy/launch.py
```

- 进程：只有 B（Web 后台），没有 Qt UI。
- 能力：登录后台、看全局人脸库、收边缘事件、发命令、审计。
- 不能：本地采集、识别、开门。
- 数据：云端数据库/对象存储是全局视图；没有边缘时库是空的，除非导入。
- 适用：机房服务器、云主机。

### 1.2 仅边缘

```ini
[Deployment]
services = edge

[Cloud]
enabled = false

[Sync]
endpoint =
```

- 进程：A（终端 UI）+ B（本地后台）。
- 能力：本地人脸库增删查改、识别、开门、考勤，断网可用。
- 数据：本地 SQLite + 本地图片目录即权威。
- 适用：单点门禁、临时工地、无外网场景。

如果 `[Cloud] enabled=true` 且配了 `[Sync] endpoint`，就是“边缘 + 远程云端”，断网时仍按本地库运行，事件进 outbox。

### 1.3 边缘 + 云端（同机）

```ini
[Deployment]
services = cloud,edge

[Cloud]
enabled = false

[Sync]
endpoint = http://127.0.0.1:6100/api/sync/events
```

- 进程：A + B，只有一套库。
- 云端角色就是本机 B，后台页面调用边缘能力走回环。
- 不存在“云端在线、边缘离线”的半在线状态。
- 适用：单机一体机、PoC、无独立服务器。

### 1.4 边缘 + 云端 + 额外边缘（混合）

主机器：

```ini
[Deployment]
services = cloud,edge
```

额外边缘（每台都这样）：

```ini
[Deployment]
services = edge

[Cloud]
enabled = true

[Sync]
endpoint = https://guard.example.com/api/sync/events
secret = 同一把 HMAC 密钥
```

- 主机器既是自己门口的边缘，也是全局云端。
- 额外边缘各自有本地库，离线可开门，恢复后补传。
- 全局云端只有一个；不要在多台机器上都写 `services=cloud`。
- 额外边缘的 `device_id` 必须唯一。

额外边缘的 `[Cloud] enabled=true` 只表示“连远端云端”，不会自动切 MySQL：没有 `[MySQL] Password` 时仍用本地 SQLite。纯云端要使用 MySQL 大库，才配置 `[MySQL]` 密码；也可以用 `[Cloud] FaceStore=local|cloud` 强制指定。边缘的写代理和对账地址优先从 `[Sync] endpoint` 推导，所以只要 endpoint 指向主机器，就不需要再单独填 `[Cloud] host`。

---

## 2. 文件结构

代码是一套，不按角色分叉。磁盘上建议放完整仓库：

```text
CaosBioGuard/
├─ deploy/
│  ├─ launch.py              所有角色共用入口
│  ├─ start.py               预检 + 一键启动
│  ├─ pi/                    边缘启动/停止/唤醒脚本
│  ├─ Dockerfile.web         云端容器
│  └─ Dockerfile.edge        边缘容器
├─ sideUI/
│  ├─ terminal/              生产端 UI（仅 edge 使用）
│  └─ kiosk/                 演示端 UI（仅 edge 使用，功能冻结）
├─ web_admin/                云端后台 + 边缘本地后台（两者共用）
├─ biometrics/               人脸/多模态、同步协议（两者共用）
├─ managers.py               数据层、云边读写代理（两者共用）
├─ runtime_lock.py           单机单实例锁（launch.py 自动使用）
├─ deployment.py             服务组合校验
├─ models/                   人脸模型（两边同一版本）
├─ notify/ registry/ agent_tools/   后台依赖
├─ requirements/             依赖清单
├─ dd/                       运行时数据：每台机器独立
├─ logs/                     运行时日志：每台机器独立
├─ config.ini                运行时配置：每台机器独立
└─ docs/ tests/              可按需不带
```

### 2.1 各场景需要拉什么

| 场景 | 必须拉取 | 可以不拉 | 说明 |
|---|---|---|---|
| 仅云端 | `web_admin/`、`biometrics/`、`managers.py`、`deployment.py`、`models/`、`notify/`、`registry/`、`agent_tools/`、`deploy/launch.py`、`requirements/` | `sideUI/`、`deploy/pi/`、`hardware/`、`mobile/`、`x2000/` | 云端摄像头页只代理到边缘 `/api/edge/cameras/*`，不在云端打开本地相机，因此不需要 `sideUI/`；相机探测与切机位由边缘执行 |
| 仅边缘 | `sideUI/`、`web_admin/`、`biometrics/`、`managers.py`、`deployment.py`、`models/`、`notify/`、`registry/`、`agent_tools/`、`deploy/pi/`、`requirements/` | `deploy/Dockerfile.web`、云端部署文档 | 边缘必须带 `web_admin/`，否则本地后台起不来，无法离线增删改查人脸库 |
| 边缘+云端同机 | 完整仓库 | 无 | 一套进程树、一套库 |
| 混合的主机器 | 完整仓库 | 无 | 同时承担两个服务 |
| 混合的额外边缘 | 同“仅边缘” | 云端部署文件 | endpoint 指向主机器 |

**建议**：除非镜像体积是硬约束，否则所有机器都放完整仓库，用 `services` 控制进程。这样不会出现“云端少一个模块、运行时才报错”的问题。

### 2.2 绝不能共享的东西

- `dd/`：每台机器独立的数据库、outbox、缓存。
- `logs/`：各自写各自。
- `config.ini`：每台机器自己的角色、endpoint、密钥、设备号。
- `models/`：可以同版本复制，但不要用网络盘共享加载。

---

## 3. 启动与停止

```bash
# 按 services 启动（推荐）
python deploy/launch.py

# 强制只起后台（兼容旧脚本）
python deploy/launch.py --ui web

# 边缘无头诊断：只起 UI，不起后台
python deploy/launch.py --no-web
```

### 3.1 怎么确认当前机器在跑什么

```bash
# 1. 静态配置：读 config.ini 的 [Deployment] services
python deployment.py

# 2. 运行态：后台自报 services
curl -s http://127.0.0.1:6100/api/health
# {"ok":true,"service":"caos-web-admin","version":"...","services":["cloud","edge"]}

# 3. 启动器日志
grep '\[launch\]' logs/launcher.log | tail -1
# [launch] root=... services=cloud,edge ui=terminal port=6100
```

三者一致才是真的在跑对应角色。`deployment.py` 只看配置，`/api/health` 看实际进程。

本机开到哪个 UI：

- `ui=terminal`：生产终端，A + B；
- `ui=kiosk`：演示壳，A + B；
- 日志里没有 `ui=`：没有起 UI，只有后台 B。

边缘机：

```bash
bash deploy/pi/run_all.sh     # 启动
bash deploy/pi/stop_all.sh    # 停止
bash deploy/pi/wake.sh        # 清除崩溃熔断并重启
```

云端机建议用 systemd 或容器守护。纯云端直接托管 Web 后台最干净；`launch.py` 现在也会守着后台不退出，但多一层父进程没有额外收益：

```ini
[Service]
WorkingDirectory=/opt/CaosBioGuard
Environment=FLASK_ENV=production
Environment=FLASK_PORT=6100
ExecStart=/opt/CaosBioGuard/.venv/bin/python -m web_admin.app
Restart=always
```

`services=cloud` 时 `launch.py` 会一直守着后台进程，直到你按 Ctrl+C 或结束它；前台试跑可以这样用。长期运行仍建议用上面的 systemd 直接托管 `web_admin.app`。`services=cloud,edge` 时父进程守着 UI 和后台。

---

## 4. 数据与存储边界

- 云端：全局人员视图、事件汇总、冲突审计、对象存储凭证。
- 边缘：本地人员库、模板、图片缓存、outbox。
- 两边都可写；非冲突字段自动合并，同字段冲突进 `conflict_audit` 人工裁决。
- 云端不直接改边缘文件；跨端动作走 `sync_commands`，边缘执行后 ack。
- 人脸图片桶同一时间只有一个 active；换桶走“预配置 → 拷贝 → 校验 → 翻转”。

---

## 5. 旧配置迁移

旧配置里的：

```ini
[Deployment]
topology = integrated
```

不再生效。启动器只读 `services`；没有 `services` 时按“UI + 本地后台”兼容运行。

建议手工补一行：

```ini
[Deployment]
services = cloud,edge
```

然后运行校验：

```bash
python deployment.py
```

输出会显示 `services`、能力、警告和错误；退出码 0 表示无阻断错误。

