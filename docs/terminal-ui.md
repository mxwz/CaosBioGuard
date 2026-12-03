# 端侧终端 UI（sideUI.terminal）

面向门禁机 / 闸机 / 壁挂屏的新一代端侧界面。与旧 `sideUI.kiosk` 的「顶栏 + 左侧
208px 导航 + 五个 Tab 同屏」不同，这里**识别画面独占整屏，设置只存在于独立的管理台**，
所以 7 寸、10 寸这类小屏也不会被设置区挤压。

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

## 2. 四种识别布局

| `layout` | 典型设备 | 构图 |
| --- | --- | --- |
| `stage` | 15.6–21.5 寸横屏壁挂 / 立式 | 全屏画面 + 底部结果横幅 + 48px 状态栏 |
| `portrait` | 8–10.1 寸竖装门禁机 | 上 58% 画面 + 下 42% 结果面板 |
| `compact` | 7–10.1 寸横屏 / 桌面机 | 全屏画面 + 104px 紧凑横幅 + 34px 状态栏 |
| `minimal` | 4–5 寸嵌入屏 / 低配主板 | 仅画面 + 单行结果 + 时钟，无状态栏 |

`layout=auto` 时按窗口短边与宽高比选型：

1. 宽高比 < 1.05 → `portrait`
2. 短边 ≤ 500 → `minimal`
3. 短边 ≤ 660 或宽 < 1150 → `compact`
4. 其余 → `stage`

所有字号、圆角、留白都由 `tokens.metrics_for(w, h, layout, ui_scale)` 从短边推导，
缩放窗口会实时重排；`ui_scale` 用于在同一块屏上整体放大/缩小（1.0 为基准）。

## 3. 隐藏入口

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

## 4. 管理员认证

口令：

- 存储为 PBKDF2-SHA256（20 万次迭代、随机盐），写在 `[Terminal] admin_pin`
- 兼容读取旧 `[Kiosk] admin_pin` 与历史明文，首次验证成功即自动升级为哈希
- 长度 4–8 位；连续 5 次失败锁定 30 秒（仅内存，重启即解除）
- 首次使用（没有口令）会引导「设置口令 → 确认口令」两步

人脸：

- 模板存 `dd/admin_face.npz`（`embedding/quality/ts/version`，文件权限 0600）
- **不写入通行人员库**，只做 1:1 比对，默认阈值 0.55
- 录入时连拍三帧取平均特征，质量低于 0.40 直接拒绝
- 可随时在「系统」页移除，移除后认证层不再显示人脸按钮

自动锁定：`admin_idle_timeout` 默认 120 秒（可 30–900），管理台顶部有倒计时；
任何鼠标、滚轮、键盘、触摸事件都会续期，超时自动回到识别界面。

## 5. 管理台

左侧 104px 自绘图标导航（窗口 < 1000px 时收窄到 84px），五个页面全部放在滚动区：

- **概览**：今日通行/通过/拒绝/在册人员四个指标、最近事件、实时画面、引擎与相机状态
- **人员**：搜索、录入人脸、删除、模板列表
- **参数**：比对阈值、活体模式与阈值、冷却时间、摄像头索引、画面镜像
- **外观**：四套主题（深空青 / 极光紫 / 熔金橙 / 晨雾白）+ 当前部署形态
- **系统**：版本、设备、布局、暴露模式、入口、引擎、数据库、管理员人脸；
  修改口令、录入/移除管理员人脸、自动锁定时间

「锁定并返回识别」在右上角，左侧栏底部也有锁定按钮。

## 6. 配置示例

```ini
[Terminal]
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
```

`layout`、`exposure`、`entry`、`entry_gesture` 在启动时读取，改完需重启终端；
主题、阈值、活体模式等运行期参数在管理台里改，立即生效并写回配置。

## 7. 运行与打包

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

## 8. 截图

`docs/screenshots/terminal/` 下为离屏渲染的走查图（示例姓名与数字均为演示数据）：

| 文件 | 内容 |
| --- | --- |
| `01-stage-hidden-pass.png` | 1440×900 沉浸横屏，识别通过 |
| `02-stage-pure-idle.png` | 同布局，纯识别待机（无入口） |
| `03-portrait-hidden-pass.png` | 720×1280 竖屏门禁机 |
| `04-compact-pure-idle.png` | 1024×600 紧凑横屏 |
| `05-minimal-pure-deny.png` | 800×480 极简屏，拒绝态 |
| `06-auth-sheet.png` | 隐藏入口认证弹层 |
| `07-admin-overview.png` | 管理台概览 |
| `08-admin-people.png` | 管理台人员 |
| `09-admin-appearance.png` | 管理台外观与部署信息 |

重新生成：

```powershell
python scripts/render_terminal_previews.py
```

脚本会复制一份真实 `config.ini` 到临时目录再渲染，不会改动现场配置；
离屏模式下动画不会自动跑完，脚本会把结果横幅与竖屏面板的 reveal 直接置 1。

## 9. 测试

```powershell
python -m pytest tests/test_terminal_ui.py -q
```

覆盖：布局选型、度量缩放、`pure` 不创建后台对象、`hidden` 创建入口与认证层、
口令哈希与旧明文升级、失败锁定、管理员人脸 1:1 比对、自动锁定计时。

## 10. 与旧 Kiosk 的关系

- 复用：`sideUI.kiosk.data`（配置、事件库、主体库）、`sideUI.kiosk.workers`
  （采集/推理/任务池）、`ui_kit`（主题与通用组件）、`biometrics`、`hardware`
- 不复用：`sideUI.kiosk.app` 的窗口与页面结构
- 旧入口 `python -m sideUI.kiosk.app` 与 `packaging/edge_kiosk.spec` 保持不变，
  可在同一台机器上并存，按现场需要选择启动哪一个
