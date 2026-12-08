# 端侧终端 UI（sideUI.terminal）

[**简体中文**](terminal-ui.md) | [**English**](terminal-ui_en.md)

面向门禁机 / 闸机 / 壁挂屏的新一代端侧界面。与旧 `sideUI.kiosk` 的「顶栏 + 左侧
208px 导航 + 五个 Tab 同屏」不同，这里**识别画面独占整屏，设置只存在于独立的管理台**，
所以 7 寸、10 寸这类小屏也不会被设置区挤压。

> 现场选型（要不要后台、用哪种布局、六种组合与截图）见
> [`terminal-ui-selection.md`](terminal-ui-selection.md)。
> 首次部署、静态 IP、服务端切布局与离线兜底见
> [`terminal-deployment.md`](terminal-deployment.md)。

代码位置：

| 文件 | 职责 |
| --- | --- |
| `sideUI/terminal/tokens.py` | 布局枚举、尺寸度量 `Metrics`、终端专用 QSS |
| `sideUI/terminal/config.py` | `[Terminal]` 配置段（继承 `KioskConfig`） |
| `sideUI/terminal/view.py` | 四种识别界面 |
| `sideUI/terminal/widgets.py` | 画面舞台、结果横幅、隐藏入口、认证弹层 |
| `sideUI/terminal/admin.py` | 全屏管理台、录入弹窗 |
| `sideUI/terminal/auth.py` | 管理员口令（PBKDF2）与人脸模板、自动锁定 |
| `sideUI/terminal/shell.py` | 主窗口、隐藏入口接线、采集/推理线程 |
| `sideUI/terminal/demo.py` | 无摄像头时的合成画面（预览、走查用） |
| `sideUI/terminal/app.py` | 命令行入口 |

## 1. 两种暴露形态

| `exposure` | 识别界面 | 后台入口 | 管理台对象 |
| --- | --- | --- | --- |
| `pure` | 纯识别，无任何设置项 | **不存在** | 不创建 |
| `hidden` | 纯识别 | 角落 / 状态栏 / 隐形热区 | 认证通过后整屏打开 |

`pure` 不是「把按钮藏起来」，而是根本不实例化 `SecretEntry`、`AdminAuthSheet`、
`AdminConsole`，运行期也没有任何快捷键能进入后台。需要「只识别、不给人碰」的
场景（展厅、通道闸机、外包现场）直接用这一档。

`hidden` 才创建入口与认证弹层，认证通过后 `QStackedWidget` 切到管理台；
锁定后回到识别界面，识别界面本身不保留任何管理状态。

`exposure` 与 `layout` 正交：`stage / portrait / compact` 每一档都能跑
`pure` 或 `hidden`，同一份产物只改配置即可。唯一例外是 4–5 寸 `minimal`
（800×480）：管理台最小高度约 592px，480 高的屏放不下，因此该档只建议 `pure`。

### 1.1 门禁 / 考勤两种用途

`purpose` 决定识别结果怎么解释，采集、推理、人员库完全共用：

| `purpose` | 识别通过后的行为 | 结果文案 |
| --- | --- | --- |
| `access` | 直接放行，按需驱动继电器 | 通行已开启 / 拒绝 |
| `attendance` | 按班次规则计算签到、签退、外出 | 签到成功 / 签退成功 / 外出登记 |

切换入口在「管理台 → 考勤 → 运行用途」，点一下立即生效并写回
`[Terminal] purpose`，不需要重启；识别界面会同步换成考勤文案与统计口径。
也可以直接改配置后启动。

## 2. 考勤规则

考勤不写死「朝九晚六」，而是拆成四个可组合的要素，固定、弹性、混合只是
三组常用默认值。

### 2.1 四个要素

| 要素 | 配置 | 作用 |
| --- | --- | --- |
| 上班窗 | `attendance_in_open` / `attendance_in_close` | 只有窗内**首次**刷脸才算签到；早于开启提示未到时间（不落库），晚于关闭只记出入 |
| 最晚签到 | `attendance_in_deadline` + `attendance_grace_minutes` | 超过它记迟到；`attendance_late_check=0` 时不判迟到 |
| 下班窗 | `attendance_out_open` / `attendance_out_close` | 窗内刷脸才算签退；早于开启算外出，晚于关闭只记出入、不刷新签退时间 |
| 应满足工时 | `attendance_required_hours` | 0 = 只看时点；>0 时应签退取 `max(下班窗开启, 签到 + 工时)` |

跨天由 `attendance_day_cutoff`（默认 05:00）切分：凌晨 02:00 的刷脸归前一个
工作日，不会变成新一天的签到。下班窗关闭时间不晚于开启时间时自动顺延到次日
（例如 18:00–02:00 的夜班）。

### 2.2 三种模式

| 模式 | 关键配置 | 行为 |
| --- | --- | --- |
| `fixed` 固定 | `required_hours=0`，判迟到 | 09:00 前签到、18:00 后签退；17:30 刷脸只是外出，不算签退 |
| `flexible` 弹性 | `required_hours>0`，默认不判迟到 | 只看是否上够时长；下班窗开启仅作「最早可签退」 |
| `hybrid` 混合 | `required_hours>0` | 固定下班点与应满足工时取晚，覆盖「到点打卡就行」和「必须待满且过点」 |

举例（`precision=second`）：

- 弹性 10 小时，07:30 签到 → 17:30 签退正常；17:29:59 签退算早退 1 秒。
- 固定 09:00/18:00，08:50 签到、18:05 签退正常；09:16 签到迟到 16 分钟。
- 混合 18:00 下班 + 满 10 小时，09:00 签到：18:30 签退早退 30 分钟，
  19:01 签退正常。
- 下班窗 18:00–23:00，次日 01:00 刷脸不算签退、也不算新一天签到，只记一次
  出入；当天只有签到，日终判早退（缺下班卡）。

### 2.3 状态定义

日终（或查询时）按两张卡与规则给出唯一状态：

| 状态 | 判定 | 说明 |
| --- | --- | --- |
| 待打卡 | 上班窗关闭前，无任何卡 | 还未到需要定性的时点 |
| 在岗 | 有签到、无签退，且未到下班窗关闭 | 实时状态，不是最终结论 |
| 正常 | 有签到+签退；签到不迟于最晚签到+宽限；签退不早于应签退-早退宽限 | 唯一计入正常出勤的状态 |
| 迟到 | 签到晚于最晚签到且超出宽限，签退正常 | 显示迟到分/秒 |
| 早退 | 签退早于应签退且超出早退宽限；或下班窗关闭仍缺签退 | 缺下班卡也归入早退 |
| 迟到+早退 | 两个条件同时成立 | 分别显示两段时间 |
| 旷工 | 过了上班窗仍无有效签到：全天无卡、只有下班卡、或签到落在上班窗之外 | 下班卡不能单独成立 |

补充约定：

- **只有上班卡、没有下班卡**：下班窗关闭前显示「在岗」，关闭后转「早退（缺下班卡）」，
  不会一直挂着。
- **只有下班卡**：不构成出勤，判旷工并注明「缺上班卡」。
- **反复刷脸**：签退后再刷脸只刷新签退时间（工时重算）并记一次出入；
  下班窗关闭后的刷脸只记出入，不再改签退时间。
- 迟到/早退在宽限内按正常处理，原始秒数仍写入库，便于后续算薪。
- 请假、调休、加班审批不属于端侧考勤机职责，这里只输出事实状态。

### 2.4 是否开闸

`attendance_unlock=0` 时考勤只记录、不开门；设为 1 后，考勤模式下识别通过
也会调用 `HardwareManager.unlock()`，兼容「考勤门禁一体机」。

考勤数据存在独立的 `dd/attendance.db`：

- `attendance_days`：按「工作日 + 人员」保存上下班时间、迟到/早退秒数、
  出入次数、状态与说明；
- `attendance_logs`：每次刷脸的流水，含签到 / 签退 / 外出 / 重置 / 窗外出入。

门禁事件仍写原来的 `dd/kiosk_events.db`，两套记录互不影响。

## 3. 四种识别布局

| `layout` | 典型设备 | 构图 |
| --- | --- | --- |
| `stage` | 15.6–21.5 寸横屏壁挂 / 立式 | 全屏画面 + 底部结果横幅 + 48px 状态栏 |
| `portrait` | 7–10.1 寸竖装门禁机 | 上 58% 画面 + 下 42% 结果面板；面板宽 < 660 自动切七寸紧凑版式 |
| `compact` | 7–10.1 寸横屏 / 桌面机 | 全屏画面 + 104px 紧凑横幅 + 34px 状态栏 |
| `minimal` | 4–5 寸嵌入屏 / 低配主板 | 仅画面 + 单行结果 + 时钟，无状态栏 |

`portrait` 在 720×1280 一类 8–10 寸屏上显示「上班/下班/工时」三列；当面板宽度
小于 660（典型 600×1024 七寸屏）时自动换成紧凑版式：**只保留姓名、状态大字、
工时和底部统计**，去掉三列指标、补充说明与多余文案，字号按面板宽度重新推算，
避免三列数字在窄屏上缩成小字。

`layout=auto` 时按目标屏的 `availableGeometry`（已扣任务栏/缩放）短边与宽高比选型：

1. 宽高比 < 1.05 → `portrait`
2. 短边 ≤ 500 → `minimal`
3. 短边 ≤ 660 或宽 < 1150 → `compact`
4. 其余 → `stage`

显式 `layout` 也要过最小尺寸闸门：`stage` 至少 1100×650、`portrait` 至少
480×720、`compact` 至少 760×440、`minimal` 至少 480×320；放不下时按
`compact → minimal → portrait → stage` 回退，并把 `requested → effective`
记录在 `TerminalWindow.layout_fallback`，避免服务端下发一个七寸屏放不下的
布局导致黑屏或内容溢出。

所有字号、圆角、留白都由 `tokens.metrics_for(w, h, layout, ui_scale)` 从短边推导，
缩放窗口会实时重排；`ui_scale` 用于在同一块屏上整体放大/缩小（1.0 为基准）。

## 4. 隐藏入口

`hidden` 档下入口由 `[Terminal]` 三个键控制：

| 配置 | 取值 | 说明 |
| --- | --- | --- |
| `entry` | `corner` / `statusbar` / `hidden` | 右下角圆点 / 状态栏右侧 / 完全隐形只留热区 |
| `entry_gesture` | `longpress` / `tap` / `double` / `triple` | 长按 1.1 秒 / 单击 / 双击 / 三击 |
| `entry_visible` | `0` / `1` | 为 0 时入口透明，只有热区 |

推荐组合：

- 触摸屏门禁机：`entry=corner` + `longpress`（防误触，按住时画进度圈）
- 鼠标操作的桌面机：`entry=corner` + `triple`
- 完全不想被看见：`entry=hidden` + `longpress`

入口触发后弹出认证层：全屏压暗 + 居中卡片，8 位口令点阵 + 3×4 数字键盘，
支持物理键盘数字、退格、回车、Esc；录入过管理员人脸时多一个「人脸验证」按钮。

## 5. 管理员认证

口令：

- 存储为 PBKDF2-SHA256（20 万次迭代、随机盐），写在 `[Terminal] admin_pin`
- 兼容读取旧 `[Kiosk] admin_pin` 与历史明文，首次验证成功即自动升级为哈希
- 长度 4–8 位；连续 5 次失败锁定 30 秒（仅内存，重启即解除）
- 首次使用（没有口令）会引导「设置口令 → 确认口令」两步

人脸：

- 模板存 `dd/admin_face.npz`（`embedding/quality/ts/version`，文件权限 0600）
- **不写入通行人员库**，只做 1:1 比对，默认阈值 0.55
- 录入时单帧采集并自动保存，质量低于 0.40 直接拒绝；录入面板是管理台内部模态层，不另开系统窗口，采集完成立即释放摄像头
- 进入管理台会释放识别主摄像头并停止后台检测；退出管理台后再恢复识别采集
- 可随时在「系统」页移除，移除后认证层不再显示人脸按钮

自动锁定：`admin_idle_timeout` 默认 120 秒（可 30–900），管理台顶部有倒计时；
任何鼠标、滚轮、键盘、触摸事件都会续期，超时自动回到识别界面。

## 6. 管理台

左侧 104px 自绘图标导航（窗口 < 1000px 时收窄到 84px，< 760px 收到 64px
并隐藏副标题）；五个页面全部放在滚动区：

- **概览**：今日通行/通过/拒绝/在册人员四个指标、最近事件、实时画面、引擎与相机状态
- **人员**：搜索、录入人脸、删除、模板列表
- **考勤**：门禁/考勤模式切换、班次制度（固定/弹性/混合、上下班窗、最晚签到、
  应满足工时、迟到/早退宽限、跨天切分、秒级精度、是否开闸）、今日考勤汇总与状态
- **参数**：比对阈值、活体模式与阈值、识别帧率（每帧 / 15 / 10 / 5 / 3 fps，
  默认每帧）、冷却时间、画面镜像；下方「摄像头机位」卡片
  可切换多台设备并即时预览（见 6.1）
- **外观**：四套主题（深空青 / 极光紫 / 熔金橙 / 晨雾白）+ 当前部署形态
- **系统**：版本、设备、布局、暴露模式、入口、引擎、数据库、管理员人脸；
  修改口令、录入/移除管理员人脸、自动锁定时间

### 6.1 多摄像头切换与预览

现场同时插着 USB 摄像头和树莓派 CSI 时，管理台「参数」页的摄像头卡片负责选机位：

1. 进入本页自动枚举一次（在后台线程逐台试帧，识别画面不受影响）；之后插拔设备
   点「重新检测」刷新；
2. 下拉框里是**真能开到帧**的设备，树莓派 ISP 虚拟节点、编号漂移都已过滤；
3. 选中任意一台直接出小尺寸实时预览（640×480 / 约 15fps），用来核对机位对不对；
   选中的就是当前在用那台时，预览直接复用主视频流，不会二次抢占设备；
4. 点「应用此摄像头」写入 `[Camera] backend/index`，主采集线程当场重启换机位，
   无需重启程序；`[Kiosk] camera_index` 只作为旧版本兼容镜像同步写入，不再是谁的
   独立写入口。

机位参数的**唯一写入口**是这里的摄像头卡片：旧 kiosk 界面（`--ui kiosk`，演示/
兼容形态，功能冻结）只读展示当前生效机位，不再提供数字框。这样不会出现「在旧界面
改了索引、实际启动的还是 `[Camera]` 里那台」的静默失效。

预览线程与主采集线程互斥：切页、锁定、退出管理台都会先放掉预览句柄，保证同一台
设备任何时刻只有一个采集者。

「锁定并返回识别」在右上角，左侧栏底部也有锁定按钮。

窗口宽度 < 760（七寸 600×1024）时进入窄屏模式：侧栏 64px 只留图标、副标题收起、
考勤「运行用途 + 班次制度」由左右双栏改为上下排列、规则表单由两列改单列，
页面左右留白 26px 收到 12px，整个管理台最小宽度约 477px，不会把 600 宽屏幕撑出画面。

## 7. 配置示例

```ini
[Terminal]
purpose = access                 ; access 门禁 / attendance 考勤（管理台可即时切换）
layout = auto
exposure = hidden
entry = corner
entry_gesture = longpress
entry_visible = 1
mirror = 1
ui_scale = 1.0
admin_idle_timeout = 120
admin_pin =
admin_face_threshold = 0.55
admin_face_liveness = degraded
window_width = 1280
window_height = 800

; 考勤规则（purpose=attendance 时生效）
attendance_shift = fixed              ; fixed 固定 / flexible 弹性 / hybrid 混合
attendance_in_open = 07:00:00         ; 上班窗开启，窗内首次刷脸才算签到
attendance_in_deadline = 09:00:00     ; 最晚签到，超过记迟到
attendance_in_close = 12:00:00        ; 上班窗关闭，超过只记出入
attendance_out_open = 18:00:00        ; 下班窗开启，窗内刷脸才算签退
attendance_out_close = 23:59:00       ; 下班窗关闭；填 02:00 表示跨到次日
attendance_required_hours = 0.0       ; 0=只看时点；>0 时应签退=签到+工时
attendance_grace_minutes = 10         ; 迟到宽限
attendance_early_grace_minutes = 0    ; 早退宽限
attendance_day_cutoff = 05:00:00      ; 早于此刻的凌晨打卡归前一个工作日
attendance_precision = second         ; second 精确到秒 / minute 精确到分
attendance_late_check = 1             ; 0 = 不判迟到（弹性班常用）
attendance_unlock = 0                 ; 1 = 考勤识别通过也开闸
```

`layout`、`exposure`、`entry`、`entry_gesture` 在启动时读取，改完需重启终端；
主题、阈值、活体模式等运行期参数在管理台里改，立即生效并写回配置。

## 8. 运行与打包

源码运行：

```powershell
python -m sideUI.terminal --layout stage --exposure hidden --entry corner
python -m sideUI.terminal --exposure pure --windowed --width 1024 --height 600
python -m sideUI.terminal --preview          # 不启动摄像头/推理，只看界面
```

常用参数：`--layout/--exposure/--entry/--gesture/--theme/--screen/--width/--height/
--windowed/--fullscreen/--preview/--allow-escape`。

打包：

```powershell
python -m PyInstaller packaging/edge_terminal.spec --noconfirm --clean
```

产物 `dist/CaosBioGuardTerminal/`，与旧的 `edge_kiosk.spec` 相互独立，可同时分发。

## 9. 截图

`docs/screenshots/terminal/` 下为离屏渲染的走查图（示例姓名与数字均为演示数据）：

| 文件 | 内容 |
| --- | --- |
| `01-stage-hidden-pass.png` | 1440×900 沉浸横屏，有后台通过态 |
| `02-stage-pure-idle.png` | 同尺寸，无后台纯识别待机 |
| `03-portrait-hidden-pass.png` | 720×1280 竖屏，有后台通过态 |
| `17-portrait-pure-pass.png` | 720×1280 竖屏，无后台通过态 |
| `04-compact-pure-idle.png` | 1024×600 紧凑横屏，无后台待机 |
| `18-compact-hidden-idle.png` | 1024×600 紧凑横屏，有后台待机 |
| `05-minimal-pure-deny.png` | 800×480 极简屏，拒绝态（仅 pure） |
| `06-auth-sheet.png` | 隐藏入口认证弹层 |
| `07-admin-overview.png` | 管理台概览 |
| `08-admin-people.png` | 管理台人员 |
| `09-admin-appearance.png` | 管理台外观与部署信息 |
| `10-attendance-stage-checkin.png` | 考勤模式 · 横屏签到（含迟到提示） |
| `11-attendance-portrait-checkout.png` | 考勤模式 · 竖装机签退与工时 |
| `12-admin-attendance.png` | 管理台班次制度与今日考勤（含状态列） |
| `13-attendance-7inch-checkin.png` | 600×1024 七寸签到（紧凑面板） |
| `14-idle-7inch-pure.png` | 600×1024 七寸无后台待机 |
| `15-admin-7inch-attendance.png` | 七寸有后台 · 班次规则（单列） |
| `16-admin-7inch-today.png` | 七寸有后台 · 今日考勤 |
| `19-layout-chooser-7inch.png` | 七寸首次启动布局选择 |
| `20-layout-chooser-stage.png` | 横屏首次启动布局选择 |

重新生成：

```powershell
python scripts/render_terminal_previews.py
```

脚本会复制一份真实 `config.ini` 到临时目录再渲染，不会改动现场配置；
离屏模式下动画不会自动跑完，脚本会停掉动画并把结果横幅与竖屏面板的 reveal 置 1。

## 10. 测试

```powershell
python -m pytest tests/test_terminal_ui.py tests/test_attendance_rules.py -q
```

覆盖：布局选型、度量缩放、`pure` 不创建后台对象、`hidden` 创建入口与认证层、
口令哈希与旧明文升级、失败锁定、管理员人脸 1:1 比对、自动锁定计时；
以及固定班次签到/迟到/外出/签退/重置、弹性班次满工时签退、考勤开闸开关、
七寸竖屏面板自动切紧凑版式。
考勤判定是纯函数式服务，测试直接用固定时间戳驱动，不依赖真实时钟。

## 11. 与旧 Kiosk 的关系

- 复用：`sideUI.kiosk.data`（配置、事件库、主体库）、`sideUI.kiosk.workers`
  （采集/推理/任务池）、`ui_kit`（主题与通用组件）、`biometrics`、`hardware`
- 不复用：`sideUI.kiosk.app` 的窗口与页面结构
- 旧入口 `python -m sideUI.kiosk.app` 与 `packaging/edge_kiosk.spec` 保持不变，
  可在同一台机器上并存，按现场需要选择启动哪一个


## 12. 底部状态栏与常驻按钮

识别界面最底部那一行是状态栏，左到右依次是：设备名 / 三颗状态灯 / 版本号与 FPS。

### 12.1 三颗状态灯（从左到右）

| 位置 | 名称 | 绿色 | 灰色 |
| --- | --- | --- | --- |
| 左 | 人脸引擎 | 模型已加载，可识别 | 未加载或加载失败 |
| 中 | 摄像头 | 视频流正常出帧 | 未连接 / 未出帧（此时画面为演示态） |
| 右 | 云边服务 | 云边同步通道已连上 | 未配置或未连接（本地模式，可正常通行） |

两颗绿一颗灰是常见状态：引擎与相机正常、云边未接，本地识别与开门不受影响。
鼠标停在状态栏上会弹出同样的文字提示，不必翻文档也能确认含义。

### 12.2 「管理员」「退出」按钮

两个按钮常驻在状态栏这一行的右侧，与状态灯同一水平带，有文字标注、半透明描边，
静止时不抢画面，鼠标移上去才提亮。

| 按钮 | 短按 | 长按 |
| --- | --- | --- |
| 管理员 | 提示“长按 1 秒进入管理台” | 按住 1.1 秒打开管理员认证 |
| 退出 | 弹出管理员口令框，验证通过才退出 | 按住 10 秒强制退出（按钮底部黄色进度条走满） |

需要区分度是因为两个按钮并排摆放：靠文字与不同手势防止误触，管理员入口不会被
随手点开，退出也不会被误触。

### 12.3 画面镜像

`[Terminal] mirror` 控制画面是否水平翻转，默认 `0`（关闭，画面与人眼所见一致，
检测框坐标与画面同向）。它只适合“前置摄像头当镜子”的场景；门禁机正对通道时
请保持关闭。管理台「参数」页的「画面方向」可在保存后立即生效。


### 12.4 检测与跟踪是两条线

识别画面里的框由**跟踪线程**负责，不是等推理结果才动：

| 线程 | 职责 | 频率 |
| --- | --- | --- |
| 采集 | 出帧 | 相机帧率（约 15~20fps） |
| 跟踪（`sideUI/terminal/tracking.py`） | 模板匹配 + 速度预测，必要时 Haar 重新捕获，输出框 | 每帧 |
| 推理（`InferenceWorker`） | 检测人脸、特征、比对、活体 | 约 1 次/秒 |

推理结果只用来“校准/换模板”：结果新鲜（<0.6s）且和当前框差得远才换，否则不
覆盖——否则 1 秒前的旧框会把已经跟到人的框拽回去，看起来就是“一顿一顿”。
跟踪连续 5 帧匹配失败会先按速度外推，再用 Haar 抢救；救不回来才隐藏框，等下一次
推理重建。

