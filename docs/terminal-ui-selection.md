# 端侧终端 UI 选型手册

[**简体中文**](terminal-ui-selection.md) | [**English**](terminal-ui-selection_en.md)

这份文档只回答三个问题：**这台设备要不要后台、用哪种布局、现场怎么配**。
所有界面来自同一套 `sideUI/terminal` 代码，打包也是同一个可执行文件，差别只在
`edge.ini`（端侧终端读取的配置文件，非已废弃的 `config.ini`）里 `[Terminal]` / `[UI]` 段的 `exposure` 与 `layout`。截图均为 2026-12 离屏渲染，姓名为演示数据。

> 首次上电怎么配静态 IP、纯识别版怎么进部署模式、服务端怎么切布局、断网
> 怎么兜底，见 [`terminal-deployment.md`](terminal-deployment.md)。

![七寸纯识别待机](screenshots/terminal/14-idle-7inch-pure.png)

## 1. 先选暴露模式：要不要后台

| 模式 | 设备上有什么 | 适合谁 | 代价 |
| --- | --- | --- | --- |
| `pure` 纯识别 | 只有识别画面与结果，**不创建**管理台、入口、认证弹层、人员库写入 | 展厅、通道闸机、外包现场、交付给第三方 | 改人员/阈值要改配置或换一台机器 |
| `hidden` 带后台 | 识别界面 + 隐藏入口 → 口令/管理员人脸 → 整屏管理台 | 自管理现场、需要现场录入人员、调规则 | 多一套入口与认证，需设管理员口令 |

`hidden` 的入口三选一（`entry`）：右下角圆点 `corner`、状态栏 `statusbar`、
完全隐形热区 `hidden`；手势 `longpress / tap / double / triple`。触摸屏优先
`longpress`，鼠标设备用 `triple`，`hidden` 适合不想让访客看到入口的展厅。

`pure` 与 `hidden` 不是按尺寸绑定的，**同一块屏两种都能跑**：`exposure` 只决定
要不要创建后台，`layout` 只决定构图，两者正交。下面的尺寸表除了特别标注，
每一档都给出纯识别与带后台两套配置。

唯一例外是 4–5 寸 `minimal`（800×480）：`hidden` 虽然能创建管理台，但管理台
最小高度约 592px，480 高的屏放不下，实际不可用，所以这一档只建议 `pure`。

**七寸 600×1024 两种都支持**：

- 无后台：`exposure=pure`，识别面板自动切紧凑版式（图 13/14）。
- 有后台：`exposure=hidden`，管理台窄屏模式：侧栏收成 64px 图标、隐藏副标题、
  考勤规则改单列，最小宽度约 477px，能完整放进 600 宽屏幕（图 15/16）。

## 2. 再选布局：屏幕决定构图

| `layout` | 建议分辨率 | 设备 | 无后台 `pure` | 有后台 `hidden` | 构图 |
| --- | --- | --- | --- | --- | --- |
| `stage` | 1440×900 / 1920×1080 | 15.6–21.5 寸横屏壁挂、立式闸机 | 支持（图 02） | 支持（图 01） | 全屏画面 + 底部结果横幅 + 48px 状态栏 |
| `portrait` | 720×1280 | 8–10.1 寸竖装门禁机 | 支持（图 17） | 支持（图 03） | 上 58% 画面 + 下 42% 面板，三列「上班/下班/工时」 |
| `portrait`（紧凑） | 600×1024 | 7 寸竖装考勤机 | 支持（图 13/14） | 支持（图 15/16） | 下方面板只留姓名、状态大字、工时 |
| `compact` | 1024×600 | 7–10.1 寸横屏、桌面一体机 | 支持（图 04） | 支持（图 18） | 全屏画面 + 104px 横幅 + 34px 状态栏 |
| `minimal` | 800×480 | 4–5 寸嵌入屏、低配主板 | 支持（图 05） | 不推荐：管理台最小 592 高，480 屏放不下 | 仅画面 + 单行结果 + 时钟，无状态栏 |

`layout=auto` 的选型顺序：宽高比 < 1.05 → `portrait`；短边 ≤ 500 → `minimal`；
短边 ≤ 660 或宽 < 1150 → `compact`；其余 `stage`。现场建议**显式写死布局**，
避免系统任务栏/分辨率变化让 `auto` 选错。

## 3. 按尺寸的两套配置

每一档先给无后台、再给有后台；两段配置只有 `exposure` 不同。

### 3.1 15.6–21.5 寸横屏：展厅 / 通道闸机

识别通过即开闸。交付给第三方、不想让现场改设置就用 `pure`；自己运维、需要
长按右下角进后台就用 `hidden`。

```ini
# 无后台
layout = stage
exposure = pure
```

```ini
# 有后台
layout = stage
exposure = hidden
entry = corner
entry_gesture = longpress
```

![横屏无后台待机](screenshots/terminal/02-stage-pure-idle.png)
![横屏有后台通过态](screenshots/terminal/01-stage-hidden-pass.png)

### 3.2 8–10 寸竖屏：办公区门禁

720×1280 竖装，三列指标能看清上下班与工时。无后台版只有识别面板；有后台版
管理台完整（图 03 右下角可见隐藏入口圆点）。

```ini
# 无后台
layout = portrait
exposure = pure
```

```ini
# 有后台
layout = portrait
exposure = hidden
entry = corner
entry_gesture = longpress
```

![竖屏无后台通过态](screenshots/terminal/17-portrait-pure-pass.png)
![竖屏有后台通过态](screenshots/terminal/03-portrait-hidden-pass.png)

### 3.3 七寸考勤机（无后台）：只要刷脸打卡

600×1024，`exposure=pure`，现场不提供任何管理入口；人员与规则由部署方配置。

```ini
layout = portrait
exposure = pure
purpose = attendance
```

待机提示只出现在下方面板的「请正对屏幕」大字区，画面上不再叠引导胶囊；
摄像头断流等异常仍会在画面上方给出警示条。

![七寸纯识别待机](screenshots/terminal/14-idle-7inch-pure.png)
![七寸签到结果](screenshots/terminal/13-attendance-7inch-checkin.png)

### 3.4 七寸考勤机（有后台）：现场可改规则

同样 600×1024，`exposure=hidden`；管理台窄屏模式可改班次、看今日考勤。

```ini
layout = portrait
exposure = hidden
entry = corner
entry_gesture = longpress
purpose = attendance
```

![七寸管理台规则](screenshots/terminal/15-admin-7inch-attendance.png)
![七寸管理台今日考勤](screenshots/terminal/16-admin-7inch-today.png)

### 3.5 7–10.1 寸横屏：前台 / 桌面机

1024×600，画面占比更高，适合鼠标操作与人工核验。纯识别版没有入口；带后台版
右下角保留一个隐藏圆点，鼠标三击进管理台。

```ini
# 无后台
layout = compact
exposure = pure
```

```ini
# 有后台
layout = compact
exposure = hidden
entry = corner
entry_gesture = triple
```

![紧凑横屏无后台待机](screenshots/terminal/04-compact-pure-idle.png)
![紧凑横屏有后台待机](screenshots/terminal/18-compact-hidden-idle.png)

### 3.6 4–5 寸嵌入式小屏：只做识别

800×480，结果只有一行，适合闸机副屏或低配主板。这一档**只建议 `pure`**：
管理台最小高度约 592px，480 高的屏放不下，`hidden` 即使能创建也点不开完整页面。

```ini
layout = minimal
exposure = pure
```

![极简屏拒绝态](screenshots/terminal/05-minimal-pure-deny.png)

## 4. 后台与认证

隐藏入口触发后弹出认证层：8 位口令点阵 + 数字键盘，支持物理键盘；录入过
管理员人脸时可切人脸验证。管理台 6 页：概览、人员、考勤、参数、外观、系统，
顶部有解锁状态与自动锁定倒计时（默认 120 秒），右上角「锁定并返回识别」。

![认证弹层](screenshots/terminal/06-auth-sheet.png)
![管理台概览](screenshots/terminal/07-admin-overview.png)
![管理台人员](screenshots/terminal/08-admin-people.png)
![管理台外观](screenshots/terminal/09-admin-appearance.png)

七寸有后台时，管理台自动进入窄屏模式：侧栏 64px、隐藏副标题、考勤规则单列、
页面左右留白收窄；表格仍保留横向滚动，不会把窗口撑出屏幕。

## 5. 考勤界面

考勤模式与门禁模式共用采集/识别链路，管理台点一下即时切换。判定规则
（固定/弹性/混合、上下班窗、状态定性）见 [`terminal-ui.md`](terminal-ui.md) 第 2 节。

![横屏签到](screenshots/terminal/10-attendance-stage-checkin.png)
![竖屏签退](screenshots/terminal/11-attendance-portrait-checkout.png)
![管理台考勤](screenshots/terminal/12-admin-attendance.png)

## 6. 截图索引

| 文件 | 内容 |
| --- | --- |
| `01-stage-hidden-pass.png` | 1440×900 横屏通过态 |
| `02-stage-pure-idle.png` | 横屏纯识别待机 |
| `03-portrait-hidden-pass.png` | 720×1280 竖屏通过态 |
| `04-compact-pure-idle.png` | 1024×600 紧凑横屏 |
| `05-minimal-pure-deny.png` | 800×480 极简屏拒绝 |
| `06-auth-sheet.png` | 隐藏入口认证弹层 |
| `07-admin-overview.png` | 管理台概览 |
| `08-admin-people.png` | 管理台人员 |
| `09-admin-appearance.png` | 管理台外观与部署信息 |
| `10-attendance-stage-checkin.png` | 横屏考勤签到（迟到） |
| `11-attendance-portrait-checkout.png` | 竖屏考勤签退与工时 |
| `12-admin-attendance.png` | 桌面管理台考勤页 |
| `13-attendance-7inch-checkin.png` | 七寸签到（紧凑面板） |
| `14-idle-7inch-pure.png` | 七寸纯识别待机 |
| `15-admin-7inch-attendance.png` | 七寸管理台 · 班次规则 |
| `16-admin-7inch-today.png` | 七寸管理台 · 今日考勤 |
| `17-portrait-pure-pass.png` | 720×1280 竖屏无后台通过态 |
| `18-compact-hidden-idle.png` | 1024×600 紧凑横屏有后台待机 |
| `19-layout-chooser-7inch.png` | 七寸首次启动布局选择（只问一次） |
| `20-layout-chooser-stage.png` | 横屏首次启动布局选择（只问一次） |

## 7. 选型检查清单

1. **现场要不要改人员/规则？** 要 → `hidden`；不要 → `pure`。
2. **屏幕宽高比？** 竖装选 `portrait`；横装按短边选 `stage/compact/minimal`。
   除 4–5 寸 `minimal` 外，每一档都能同时选 `pure` 或 `hidden`，不要因为尺寸小而
   默认砍掉后台。
3. **面板宽是否 < 660？** 是 → 七寸紧凑面板，只显示姓名/状态/工时。
4. **是否触摸？** 触摸用 `longpress`；鼠标用 `triple`，避免误触。
5. **600 宽且要后台？** 用本版窄屏管理台，最小 477px；仍建议 1024 高以保证
   单列规则能滚动查看。
6. **是否联动闸机？** 门禁模式默认开闸；考勤模式需勾选「门禁联动」。
7. **是否多人共用一台？** 识别冷却默认 3 秒，可在参数页调整。

## 8. 运行与打包

```powershell
# 七寸无后台
python -m sideUI.terminal --layout portrait --exposure pure --width 600 --height 1024

# 七寸有后台（预览）
python -m sideUI.terminal --layout portrait --exposure hidden --windowed --width 600 --height 1024

# 打包：完整版（hidden 可用）
python -m PyInstaller packaging/edge_terminal.spec --noconfirm --clean

# 打包：纯识别版（不含管理台代码，配置改 hidden 也无效）
python -m PyInstaller packaging/edge_terminal_pure.spec --noconfirm --clean
```

尺寸不拆包：同一产物用 `layout` 适配；能力拆两个构建：`full` / `pure`。
产物分别在 `dist/CaosBioGuardTerminal/` 与 `dist/CaosBioGuardTerminalPure/`。
