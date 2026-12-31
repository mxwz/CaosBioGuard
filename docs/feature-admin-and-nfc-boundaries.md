# 特征管理、管理员密码、NFC 与云边同步边界规则（v0.10.48-dev）

本文说明后台「特征管理」、管理员登录与密码、NFC 一人一卡、云边同步和设备进程守护的行为边界，供管理员、部署人员和二次开发者对照排查问题。

> 本文只写业务规则与安全行为，**不包含任何 NFC 卡片 KeyA/KeyB、扇区密钥、密钥派生算法或卡内密钥写入参数**。卡片密钥材料不进入 Git 仓库；内部密钥与写卡参数说明只保存在仓库本地未跟踪的私密手册中。

---

## 1. 模态独立与冲突确认

- 人脸（`face`）、声纹（`voiceprint`）、签名（`signature`）、NFC 是互相独立的模态。给一个人**新增另一种模态**时，只要所选模态本人尚未录入，就直接放行，不弹「覆盖确认」。
- 「已录入、是否覆盖」确认只在**同一个人的同一个模态**内触发；不会因为一个人已有 NFC 卡而拦截录人脸。
- 同一模态按**来源设备（`device_id`）**分行存储（`bio_templates` 唯一约束为 `(subject, modality, device_id, backend)`），例如树莓派来源行与浏览器 Web 来源行可以并存。

---

## 2. NFC 边界规则（重点区分「原地重录」与「换卡」）

### 2.1 一人一卡，卡必绑人

- NFC 卡必须绑定到一个具体人员姓名（`subject`），不存在游离的「无主卡」。
- 同一个人在任意时刻库里**只有 1 张有效 NFC 卡**（若按多卡槽分片存储，同一逻辑卡视为一套卡绑定，绝不允许两张不同卡号同时有效）。
- **一人一卡只约束 NFC 模态本身**，不影响该人员的人脸、声纹、签名数量与录入。NFC 卡**永远不能作为 Web 后台登录钥匙**（`login_modalities` 归一化时会自动剔除 `nfc`），只能作为现场 `all` 组合的辅助因子。

### 2.2 容易混淆的四个场景

| 场景 | 系统行为 | 会不会把本人卡误注销？ |
|---|---|---|
| **原地重录同一张卡**（同一卡号重新写扇区/重录特征） | 卡槽标识不变，原地更新备注/扇区特征；`replaced_count = 0` | **不会**。这不算换卡 |
| **绑定新卡号（换卡）** | 原子写入新卡绑定，并注销本人名下其余旧卡号的有效绑定，保证最终有效卡号只有 1 个，同步写入 outbox 下发边缘 | 只注销旧卡号；新卡号立即生效 |
| **甲卡已绑在乙名下，再给甲绑定** | 默认拒绝并返回 `409 card_owner_conflict`，防止误刷卡把别人的卡抢走 | 不会改动乙的绑定；确需过户须先解绑 |
| **丢卡 / 卡损坏后补卡** | 管理员或本人在 NFC 有自动读卡器/PC/SC/PN532 的环境重新绑定新卡号；按「换卡」处理自动注销丢失的旧卡，旧卡随后在全网同步失效。无需先找到旧卡 | 补的新卡成为唯一有效卡 |

### 2.3 加密卡防降级

- 采用加密扇区写卡的绑定，卡模板中记录了扇区加密标记。
- 如果之后有人用**只读卡号（UID）**的方式给这个人绑定**另一张卡**，属于换卡（注销旧卡、绑定新卡号）；但**同一张加密卡**不能被降级为「只验卡号、不验扇区密钥」的普通卡——原地重录时若试图去掉加密标记，按安全策略拒绝降级。
- **免驱键盘 HID 读卡器**只能读到公开卡号（UID），任何拿空白同型卡改 UID 的人都能复制卡号。要防复制必须使用 **PC/SC（如 ACR122U 系列）或 PN532 串口/USB-TTL** 做扇区密钥认证。采购硬件与密钥安全细节见内部私密手册（不入库）。

### 2.4 NFC 卡的使用范围（全局 / 指定设备）与归属修改

- NFC 卡支持 `device_scope`：
  - `global`：所有已接入的边缘设备都可识别使用；
  - `devices` + `bound_devices`：只有勾选列表内的边缘设备可用（精确按设备校验）。
- 修改 NFC 范围、改分组、改名单类型、解绑、换卡全部走 `feature_ops` 原子动作：业务表写入与 `bio_sync_outbox` 写入在**同一事务**提交，随后进入云边 LWW 同步队列下发到边缘设备。
- **纯边缘 Web 后台修改数据**：若本机部署形态为纯边缘（`should_proxy_write=True`），写请求会先代理到云端权威节点执行，云端成功后立即拉回增量；若云端不可达，直接返回 **503** 且**本地零写入**，杜绝「本地删了、云端没删、过一会又复活」。

---

## 3. 管理员密码生命周期铁律

密码哈希只保存在 `dd/admin_security.db`（`credentials` 表），云边同步传输 PBKDF2 哈希（外层仍有 HMAC 签名与同步 Fernet 加密信封），绝不传明文密码。

| 触发动作 | 密码哈希 | `auth_epoch`（会话代次） | 角色与登录钥匙 |
|---|---|---|---|
| **新授予管理员**（此前非在职管理员 `make_admin=True`） | **物理清空**（即使历史上设过也不继承） | 精确推进到 `cur_ep + 1` | 设置角色；未显式给钥匙时自动挑选库里已录入可用的钥匙 |
| **在职保存角色授权 / 重复 `make_admin=True`** | **保留不动** | **不变** | 保留或更新钥匙 |
| **在职保存登录钥匙**（`login_modalities`） | **保留不动** | **不变**（被取消勾选的钥匙对应的旧会话由 `login_modality_revoked` 精确清退，不影响其他有效会话） | 更新 `login_modalities` |
| **在职改分组、名单类型、特征使用范围** | **保留不动** | **不变** | 同步角色扩展字段 `groups`/`list_type` |
| **本人或超管主动设置密码** | 写入新 PBKDF2 哈希 | 递增（旧密码与其他会话失效） | 不变 |
| **主动清空密码** | 物理删除 | 递增（密码登录会话立即失效） | 生物登录钥匙保留 |
| **撤销管理员（`make_admin=False`）/ 拉黑（`list_type='black'`）** | **立即物理删除** | **立即递增**（所有已登录会话下一请求即清退） | 移除角色、写入撤权标记、清除人脸 `is_admin` 镜像标记 |

补充约束：

- **即使撤职后过很久再重新授予管理员，旧密码也不会恢复**（密码哈希行已被 `DELETE` 物理删除，重授时再次确保清空）。
- 非管理员不再拥有密码登录资格：降级为非管理员的那一刻密码哈希即被删除，所有登录途径同步失效。
- 仅内置 `admin` 可以授予或撤销他人角色、修改他人 `login_modalities`；内置 `admin` 自身的角色与内置超管标志不可通过接口修改或撤销。
- 拉黑（`list_type='black'`）与撤销管理员都会清除 NFC/现场通行资格；黑名单人员不能被授予管理员。

---

## 4. 特征精细删除、批量勾选与防自锁（409）

### 4.1 删除粒度

- **按来源设备精确删除**：传入 `device_id` 只删除该来源行的 `bio_templates` 记录（同模态其他设备来源行保留），并写对应 `template delete` + `face delete` outbox，云边一致删除；**不会把其他设备来源一起端掉**。
- **按模态删除**：删除该模态全部来源行、`faces` 镜像、同步 outbox，并同步收敛管理员角色里的 `login_modalities`（例如删光人脸后，角色的登录钥匙列表会移除 `face`）。
- **签名按通道独立删除**：签名支持 `mouse`（鼠标）、`touchpad`（触控板）、`touch`（触屏）、`pen`（手写笔）、`default`（默认兜底通道，兼容历史无输入通道标记的模板）五类通道。
  - 删某个通道只从签名 bundle 的 `channels` 和对应 `通道__*` 数组键中移除该通道；只要还剩任意一个通道，签名模板与 `signature` 登录钥匙就继续有效。
  - **只有删光最后一个剩余通道**，才会删除整个签名模板并把 `signature` 从 `login_modalities` 移除。
  - 若调用方传入了非法通道名（过滤后一个有效通道都不剩），后端**直接报 400 拒绝**，绝不把「参数写错」静默当成「删除整个签名」（防误删）。
- **NFC 解绑**：解绑指定卡槽会清理对应 `bio_templates` 行、写 NFC 墓碑与 outbox，并同步下发边缘注销该卡。
- **删特征后的会话精确清退（不连坐、不漏杀）**：
  - 删除特征**不递增全局 `auth_epoch`**，因此**不会误踢该管理员的密码会话或其他仍有效的生物模态会话**。
  - 整体删光某登录模态（人脸 / 数字口令声纹 / 签名最后一个通道）时，角色的 `login_modalities` 同步移除该钥匙，该模态的旧登录会话在下一次请求时立即以 `login_modality_revoked` 失效。
  - **内置超管 `admin`** 不受普通角色表约束，系统在其生物会话每次请求时直接只读核查名下是否仍有允许 Web 登录的该模态有效模板（声纹还要求 `mfcc-vp2`），删光后立即以 `login_modality_revoked` 清退（同时修复了历史键名不一致导致删声纹未清退内置超管旧声纹会话的隐患）。
  - 只删签名某一个输入通道、或只删人脸的某一个来源设备（模态本身仍在且仍在 `login_modalities` 中）时，对应模态会话与密码会话均保持有效。

### 4.2 权限与本人操作边界

- **本人可以删除本人的单项特征或解绑本人的 NFC**（例如自己的鼠标通道签名录砸了删掉重录），但**不能整人删除自己**（`purge_subjects` 对自己/内置超管返回 403）。
- 普通角色管理员（非内置 `admin`）**不能维护内置 `admin`、不能删除或修改其他管理员账号的特征与角色**；只能管理普通员工（或按接口细粒度权限放行本人）。

### 4.3 至少保留一种可核验登录方式（防自锁 409）

- 对管理员执行删模态、删签名最后通道、清空 `login_modalities` 等操作前，系统会在事务内模拟「本次操作完成后还剩哪些登录方式」：
  - 剩余可用生物登录钥匙（人脸、数字口令声纹 `voice_challenge`、签名）数量 ≥ 1，**或**
  - 账号已有可用的管理员密码哈希（密码登录可用）。
- 若两者都不满足（删完就再也登不进后台），返回 **409**，提示先设置登录密码；事务整体回滚，零残留。
- 已有密码的「纯密码管理员」允许把生物钥匙列表清空为 `[]`（只保留密码登录）。

### 4.4 批量勾选操作

- 「特征管理」页支持跨页勾选人员，批量执行：删指定模态/签名通道、整人删除、改分组、改名单类型（白/黑名单）、改使用范围（全局/指定设备）、导出 zip。
- 批量操作**逐人独立事务**执行：某 1 人触发防自锁 409、无权限或已是目标状态失败时，只记录该人的失败原因，**不影响其他人员继续执行**，返回 `success_count`、`fail_count`、`partial` 与逐项明细。
- 前端批量结果展示采用局部重绘，保留当前筛选条件、搜索关键字、滚动位置与有效勾选。

---

## 5. 导出与导入安全

- **导出 zip**：
  - `信息.json` 包含 `device_scope`、`bound_devices`、分组、名单类型等元数据；`is_admin` **恒导出为 `False`**（安全默认，避免拷贝 zip 扩散管理员权限）。
  - 模板的 `.b64` 文件**只包含人脸、声纹、签名等生物模板编码**，**绝不导出 NFC 卡模板、卡内扇区密钥或完整密钥参数**；`.b64` 是 Base64 编码，本身并非独立加密层，但 zip 不含卡密钥材料，且密码哈希永不导出。
  - 指纹、掌纹等外部生物模态按各自文件导出，不含 NFC 密钥块。
- **导入 zip**：
  - 拒绝旧版 `mfcc-stats+pitch`（v1）声纹模板导入（声纹只收 `mfcc-vp2` 且 `vp_version >= 2`），人脸/声纹向量非空校验。
  - 导入模板的设备范围按**本次导入目标范围**重新写入，不残留来源机器的旧 `bound_devices`；人脸 `faces` 镜像行与 `bio_templates` 范围一致（授权 Web 使用时写入 `WEB` 镜像行，避免 Web 刷脸找不到人）。
  - 导入包不会绕过同步与角色生命周期：角色变更统一走 `update_scope`，与云边 outbox、epoch 对齐。
  - **在职管理员被导出包覆盖导入保护**：因为导出包 `is_admin` 恒为 `False`，若目标账号当前是在职管理员，覆盖导入时**保留其现有角色与密码不动**，绝不因一次资料覆盖导入把管理员密码抹掉或误撤职。只有由超管显式发起 `is_admin=True` 授予时才按新授规则处理（且新授仍需重设密码）。

---

## 6. Web 后台声纹登录规则（自由朗读永久禁用）

- Web 登录页只开放**声纹·数字口令挑战（`voice_challenge`）**登录，永久禁止自由朗读 `login_type='voiceprint'` 登录（旧客户端提交 `voiceprint` 一律硬拒并记入限流/审计）。
- 数字口令一次性消费、120 秒过期，使用后立即作废防重放。声纹模板仅认 `mfcc-vp2` 版本（`vp_version >= 2`），旧版 `mfcc-stats+pitch` 模板不参与核验并提示重新录入。
- **性能优化**：Web 声纹多候选核验前只对口令内容和 16kHz 重采样波形预计算一次（且仅在 WAV 能正常解码时启用预计算快路径），口令内容不匹配直接拒绝，不再对最多 40 个候选重复跑 HMM 口令识别与音频解码；正常核验只遍历启用 `voice_challenge` 钥匙且在 `all` 等范围内、且允许 Web 设备范围（`meta_allows_web_login`）的候选人。
- **登录范围与权限同步**：人脸登录候选同时核对 `faces` 镜像范围与 `bio_templates` 实际行范围；签名、声纹在候选循环前过滤非 Web 范围模板，避免范围外高分模板抢占 1:N 第一名。登录成功后 `session` 整体 `clear()` 再签发新会话（防会话固定）。

---

## 7. 云边同步链路可靠性（v0.10.46-dev 深审加固）

同步基于 `bio_sync_outbox`（按 `entity_key` 压缩最新状态）+ `bio_sync_lww`（实体最大 `origin_seq` 水位）+ `bio_sync_tombstones`（删除墓碑永久保存）：

1. **事务一致**：业务 SQL 写入与 outbox 写入在同一 SQLite 事务提交；消费远端同步项时**不写入本地 outbox**（防回声环）。
2. **持久单调 `origin_seq`**：本地 `origin_seq` 取 `max(持久计数器+1, 当前微秒时间戳)`，持久化在 `bio_sync_state`（进程重启不归零、时钟回拨不倒退）。收到远端时间异常超前的 `origin_seq` 时钳制到 `now_us + 300s`（与签名允许时钟偏差一致），防止单台无 RTC 或时钟错误的机器永久污染 LWW 水位。
3. **密码与角色 epoch 精确对齐**：
   - 携带 `epoch` 的密码 set/clear、角色 set/revoke 在边缘应用时使用 `exact=True`，把本地 `auth_epoch` **对齐到 `max(cur, epoch)`**，重放同一 `origin_seq` 绝不连跳 epoch（不会把自己刚改完密码登录的会话二次踢掉，也不会出现边缘 epoch 比云端多 1 的错位）。
   - 兼容无 `epoch` 的旧格式密码 clear/set 与角色 revoke：用 `oseq <= seen_seq` 严格跳过重复项，保证重放不多递增 epoch。
4. **确定性坏数据进死信，不阻塞整页游标**：按条 `SAVEPOINT` 隔离。单条数据格式错误（`ValueError`/`KeyError`/`TypeError` 等确定性异常）回滚本条所有部分 SQL 写入，记入 `bio_sync_deadletter` 表（仅保留最新 500 条审计），推进该条 LWW 水位并继续处理后续条目。
5. **瞬态数据库/IO 失败绝不丢数据、绝不推游标**：
   - `sqlite3.Error`、数据库锁、未知异常导致整批回滚并返回加密信封 **HTTP 503**（云端接收边缘 outbox 接口同样对数据库异常整批回滚 503，绝不跳过单项返回 200 骗边缘删队列）。
   - 拉取方遇到 `ok=False` / `transient_failed=True` **不推进 `pull_cursor`**，推送方失败**不删本地 outbox**，下一轮原游标幂等重拉重试。
6. **纯边缘代理与同步建表**：纯边缘写操作走 `proxy_action_to_cloud`（4s 连接超时，连接错误/超时自动换全新连接与全新签名重试一次；云不可达 503 本地零写入）。后台同步线程启动后立即 `ensure_sync_schema` 建齐所有同步表（不再等首次懒写入），纯边缘拉取失败指数退避（3s 起封顶 60s），云边同机非纯边缘模式 10s 低频检查角色切换避免空转刷请求。
7. **同步删除不遗留「删了还认」**：云端/边缘同步删除人脸接口 `/api/face/<name>` 在删 `faces` 镜像的同时删除 `bio_templates` 对应来源行并写 `template delete` + `face delete` 墓碑 outbox（不再出现「镜像删了但现场 Qt 只读 `bio_templates` 照样认脸」）。旧 `/faces/*` 兼容路由中 `GET` 请求只提示并跳转、**绝不改数据**（防浏览器链接预取误删），所有变更必须 `POST` 并走统一权限/自锁/同步逻辑。

---

## 8. 硬件指纹 v2、网络切换无感与进程守护

### 8.1 为什么换 WiFi / 插拔网线不再报 `device hardware mismatch`

- 旧版机器指纹调用 `uuid.getnode()` 取 MAC：Linux 下 `uuid.getnode()` 会跳过处于 DOWN 状态的网卡。WiFi 断开瞬间指纹临时改用有线 `eth0` MAC 计算，与云端登记在 WiFi MAC 上的指纹不一致，云同步报 `device hardware mismatch`；WiFi 恢复后又变回去。
- **指纹 v2**（`X-Device-SigVer: '2'`）只由固定物理/系统量构成：`machine-id`（Windows 为 `MachineGuid`）+ 有效 `product_uuid` + CPU 序列号（树莓派）+ **非本地管理位、非 USB 的物理网卡永久 MAC 排序集合**。不读 `uuid.getnode()`、不看网卡 UP/DOWN、不含主机名。
  - 日常 WiFi 波动、开关 WiFi、WiFi 与有线互切、改主机名、IP 变化：**指纹完全不变，云同步零感知**。
- **已审批旧设备一次性无感迁移**：
  - 请求携带 `X-Device-SigVer: 2`、`X-Device-Hardware`（新指纹）、`X-Device-Board`（主板哈希）与 `X-Device-Hardware-Alt`（旧公式候选指纹列表），且**全部字段都参与 Ed25519 私钥签名串** `v2.{uid}.{ts}.{hw}.{board}.{hw_alt}.`，外部无法篡改请求头伪造迁移。
  - 服务端校验：必须已审批（`approved`）+ 公钥匹配 + Ed25519 私钥签名有效 + 主板哈希一致（或无登记主板时旧指纹命中已登记指纹）→ 自动调用 `update_hardware` 把旧指纹并入 `hardware_aliases` 别名表并更新为新指纹。之后旧指纹或新指纹命中任一即可，`hardware_aliases` 保留最近 12 个，此后零写盘。
  - **主板哈希不同一律不迁移、直接拒绝信任**，防止不同物理机器冒用同一标签。
- **网络波动/切换无感重试**：
  - `CloudSyncClient` 复用进程内 `requests.Session` keep-alive 连接池（`max_retries=0` 由应用层控制重试），连接超时收紧为 `min(timeout, 4.05s)` 读取超时不变，让切网后旧路由上的假死连接尽快超时。
  - 遇到 `ConnectionError`/`Timeout` 立即关闭并丢弃旧连接池，在下一轮用全新连接、全新 HMAC nonce、全新 Ed25519 时间戳与签名重试一次（不会撞 nonce 防重放）。
  - `cloud_devices.json` 的 `touch` 写盘节流：仅状态字段变化或距上次落盘 ≥60s 才写 SD 卡文件，避免边缘轮询高频刷写 SD 卡。
  - 同时保留 `cd.set_board` 仅在原记录 `board` 为空时补写，不覆盖已登记板号。
  - 现场 Qt 与 Web 后台的云同步请求都统一走 `CloudSyncClient.device_auth_headers()`（`managers.local_edge_device_headers` 复用同一入口），所以 Qt 直连云端与 Web 同步都会带 v2 签名头；服务端 CORS `Allow-Headers` 已包含 `X-Device-SigVer, X-Device-Hardware-Alt`。

### 8.2 Web 子进程防孤儿（杜绝异常退出残留占 6100 端口）

- 背景：Qt C++ 层发生 `abort()` 或进程被 `SIGKILL` 强杀时，Python 的 `finally` 不会执行。以往 `launch.py` 直接死掉后，子进程 `python -m web_admin.app` 会被 PID 1 收养变成孤儿，继续占用 6100 端口，导致新拉起的 Web 后台端口冲突或访问到旧代码。
- 双保险机制（`process_guard.py`）：
  1. **`prctl(PR_SET_PDEATHSIG, SIGKILL)`**（Linux 内核级）：`launch.py` 拉起 Web 子进程时注入 `CAOS_PDEATHSIG=1` 与 `CAOS_LAUNCHER_PID=<父PID>`，`web_admin/app.py` 启动最早期调用 `arm_parent_death_signal(expected_ppid=父PID)`。父进程无论正常退出、`SIGKILL` 还是 C++ `abort()` 死亡，内核立即向子进程发送 `SIGKILL`。设置后立即检查一次 `os.getppid()`，若已不等于预期父 PID 立即 `os._exit(1)` 消除设置前后的竞态。
  2. **2 秒一次 `getppid()` 巡检线程兜底**：极端环境 `prctl` 失败或父进程被非 PID 1 的子回收器接管时，后台守护线程在 2 秒内发现父 PID 变化也会退出子进程。
- `launch.py` 本身增强：
  - 启动 Web 子进程前先扫描 `/proc` 清理上一代孤儿：必须同时满足「cmdline 独立参数含 `web_admin.app`」「`cwd` 等于本项目根目录」「`PPid == 1` 或环境 `CAOS_LAUNCHER_PID` 指向的启动器已死亡」三个严格条件才清理（先 SIGTERM 等 3 秒，未退再 SIGKILL），**不会误杀父启动器健在的正常后台，也不会误杀其他目录或其他项目进程**。
  - `launch.py` 捕获 `SIGTERM` 转为 `SystemExit(0)`，确保 `finally` 中的 `stop_web_admin` 和单实例锁 `release()` 被执行。
  - 仅云端（`kind == 'web'`）运行模式下主循环每次重读 `holder['proc']`，配合 Web watchdog 线程拉起崩溃子进程，父启动器不空转退出。
- 会话鉴权防线：`before_request` 会话守卫在检查 `session_matches_subject` 出现异常时 **fail-closed 清退会话**（不允许异常时放行被撤职管理员的旧会话）；`/api/health` 版本号在环境变量未设置时回退 `version.CURRENT_VERSION` 显示真实运行版本。

---

## 9. 现场端与待机性能注意点

- **现场认脸库只读 `bio_templates`**（`BioTemplateStore.gallery('face', for_device=本机设备, aliases=本机别名)`），并以 `meta_allows_device` 二次校验 `device_scope`/`bound_devices`。任何改人脸范围、名单类型、黑名单或删人脸的动作都会同步 `bio_templates`（因此现场 `maybe_reload_faces` 通过 `biometrics.db` / `-wal` 文件 mtime+size 签名在 0.3–0.6 秒节流内感知变更并清理范围缓存；同时也把真实镜像库 `sideUI/dd/records.db` 纳入文件签名）。
- 黑名单判定 `is_blacklisted_subject` 同时查真实镜像库 `<root>/sideUI/dd/records.db`（和 `CAOS_DATA_DIR` 指定目录）的 `faces` 表 `list_type='black'`，不再被根目录下历史遗留的 0 字节 `dd/records.db` 空文件挡住。`managers._face_row_belongs_to_device` 已修复字符串 JSON `metadata` 先判 `dict` 导致永远不解析的死代码问题。
- **历史全局人脸行的 Web 登录口径（v0.10.48-dev）**：未声明 `device_scope` / `bound_devices` 的旧人脸镜像行（例如边缘回填 `records.db` 且 `device_id` 为 `caos-terminal-01` / `PI5-KIOSK-01` 的模板）按 `biometrics.device_scope` 统一口径视为全局可用，可参与 Web 人脸候选统计、`find_best_match(device_id='WEB')` 比对与 `_face_db_allows_web` 复核；显式 `device_scope='devices'` 仍严格按 `bound_devices` 过滤（未包含 `WEB` 则不得 Web 登录）。登录页在无可用生物方式时按原因精确提示（未注册 / 未启用后台登录钥匙 / 未检测到可用硬件或浏览器未授权 / 需 HTTPS / 检测中），不把未启用误报为没有摄像头。
- **浅待机屏保省电（v0.10.47-dev 二次优化）**：浅待机时全屏屏保层盖在最上方，底层检测界面 `view` 与 `console` 的画面逐帧转换（BGR→QImage→QPixmap）和检测框重绘完全不可见，跟踪框也不绘制——因此浅待机期间跳过底层画面重绘、跳过跟踪器（tracker）投递，**保留摄像头抓帧、Web 远程实时画面流**。
- **浅待机「存在性巡检」安全边界**：浅待机唤醒条件只消费 `result.faces > 0`（画面里有没有足够大的正脸），且代码明确规定**屏保期间绝不打卡/开门**。指纹按压属于主动操作：主屏常驻指纹监听一旦采集到有效一帧，会在开始 1:N 比对前立即调用 `_exit_standby('检测到指纹按压')` 退出浅待机并显示「检测到指纹，正在核验…」，不等比对结束；NFC 刷卡同理立即唤醒。因此浅待机下 `InferenceWorker.set_standby_pacing(True, fps)` 自动切换为**仅人脸框存在性检测**（SCRFD `input_size` 默认 256，可由 `Kiosk.standby_det_size` 调整，夹取在 `[160, 640]`；保留与正常模式相同的「短边 12% 最小尺寸 + 宽高比 0.55–1.9」背景杂框过滤），**跳过 ArcFace 512 维特征提取、跳过 1:N 身份比对、跳过 PAD 活体模型**，返回结果硬编码 `passed=False`、`name=''`、`liveness=0.0`、`embedding=None`。退出浅待机时 `set_standby_pacing(False)` 立即恢复完整「检测 + 特征提取 + 活体」链路。默认巡检频率仍按用户的 `standby_fps`（默认 2 fps）与 `standby_anim` / `standby_anim_fps` 运行，不改写 `edge.ini`。实测在树莓派 5 上，仅 SCRFD 检测在 `256` 输入下单帧约 90–103ms（原 416 全链路空景约 260ms、有人含特征与活体约 400–500ms），浅待机推理 CPU 占用预期下降约 70%–85%。
