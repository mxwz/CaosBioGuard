"""端侧终端主壳：识别界面 + 隐藏入口 + 全屏管理台 + 采集/推理线程。

与旧 ``sideUI.kiosk`` 的关系
----------------------------
数据层（配置、事件库、主体库）与线程模型（采集/推理/任务池）直接复用，
UI 与交互完全重写：识别页面不再承载任何设置项，管理台是独立整屏。
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Dict, Optional

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QRect, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QDialogButtonBox,
                               QLabel, QMainWindow, QSizePolicy, QStackedWidget,
                               QVBoxLayout, QWidget)

from hardware import HardwareManager
from ui_kit import (LoadingScreen, Toast, THEME_MANAGER, force_quit, handle_exit_key,
                    install_exit_shortcut)
from version import CURRENT_VERSION

from sideUI.kiosk.data import EventStore, SubjectRepository
from sideUI.kiosk.workers import (CameraWorker, DemoStreamWorker, FaceResult,
                                  InferenceWorker, run_task)

from .attendance import AttendanceService
from .auth import AdminAuth, check_liveness, face_template
from .config import TerminalConfig
from .edition import current_edition, is_pure_edition
from .ipc import CameraIpcServer
from .livefeed import LiveSnapshot
from biometrics import presence as presence_mod
from biometrics.backlight import BacklightController
from .standby import StandbyOverlay, StandbyStateMachine
from .tokens import (LAYOUTS, TerminalTheme, admin_metrics, metrics_for, safe_layout)
from .tracking import TrackingWorker
from .seamless_auth import (
    ACTIVE_FACTORS, FingerprintWatchThread, HidBurstDecoder, NfcPollThread, SeamlessAuthEngine,
    passive_policy_expr, policy_needs_passive_factor,
)
from .view import build_view
from .widgets import AdminAuthSheet, ControlPill, PinDialog


class TerminalWindow(QMainWindow):
    """端侧终端窗口；``preview=True`` 时不启动任何采集/推理线程。"""

    # 跟踪线程 → UI：框、帧序号、该帧时间戳
    trackedBox = Signal(object, int, float)
    # 云边探测线程 → UI：ok / warn / danger / idle + 说明
    cloudProbe = Signal(str, str)
    # 人体存在传感器监测线程 → UI：掉线原因（Queued 到 Qt 主线程恢复摄像头与降级）
    presenceOffline = Signal(str)
    # 人体传感器手动重测完成 → UI
    presenceProbeDone = Signal(object)
    # 加密 NFC 卡后台读取扇区密钥完成 → UI（密钥对象只经此信号传递并立即用完丢弃）
    passiveNfcSecret = Signal(object)

    def __init__(self, config: Optional[TerminalConfig] = None,
                 layout: Optional[str] = None,
                 exposure: Optional[str] = None,
                 preview: bool = False,
                 theme: Optional[TerminalTheme] = None,
                 allow_escape: bool = False) -> None:
        super().__init__()
        self.config = config or TerminalConfig()
        self.preview = bool(preview)
        self.allow_escape = bool(allow_escape)
        self.edition = current_edition()
        # 纯识别构建是硬闸门：即使配置/命令行写了 hidden，也不会创建后台
        self.exposure = 'pure' if is_pure_edition() else (exposure or self.config.exposure)
        self.layout_fallback = None
        self.layout_key = self._resolve_layout(layout)
        self.purpose = self.config.purpose
        # 识别源：camera=本地摄像头+InsightFace；x2000=模组内部采集/比对（无视频帧）
        self.recognize_source = (self.config.get('Terminal', 'recognize_source', 'camera')
                                 or 'camera').strip().lower()
        if self.recognize_source not in ('camera', 'x2000'):
            self.recognize_source = 'camera'
        self._x2000: Optional['X2000SourceWorker'] = None
        self.repo = SubjectRepository(self.config)
        self.events = EventStore()
        self.attendance = AttendanceService(self.config)
        self.auth = AdminAuth(self.config)
        self._pool = QThreadPool.globalInstance()
        self._theme = theme or TerminalTheme(QApplication.instance())
        self._camera: Optional[CameraWorker] = None
        self._demo: Optional[DemoStreamWorker] = None
        self._inference: Optional[InferenceWorker] = None
        # 低帧率快照：只给同机 Web 后台/云端只读核对机位，不影响识别主链路
        self._live_feed: Optional[LiveSnapshot] = None
        if not self.preview:
            self._live_feed = LiveSnapshot(interval=0.8, width=480)
        self._face_engine_obj = None
        self.hardware: Optional[HardwareManager] = None
        self._last_frame: Optional[np.ndarray] = None
        self._frame_count = 0
        self._last_result_ts = 0.0
        self._tracker = TrackingWorker(scale=0.5)
        self._seq = 0
        self._last_box_seq = -1
        self._last_box_ts = 0.0
        self._last_box = None
        self._fps = 0.0
        self._last_fps_count = 0
        self._last_emit: Dict[str, float] = {}
        self._suspended = False
        # 浅待机与多因子状态
        self._standby_sm = StandbyStateMachine(
            mode=self.config.get('Terminal', 'standby_mode', 'light'),
            enter_sec=self.config.get_float('Terminal', 'standby_enter_sec', 30.0),
            fps=self.config.get_float('Terminal', 'standby_fps', 2.0),
            now=time.time(),
        )
        self._standby_overlay: Optional[StandbyOverlay] = None
        self._standby_timer: Optional[QTimer] = None
        self._standby_entered_ts = 0.0
        self._standby_face_hits = 0
        self._standby_last_face_ts = 0.0
        self._mfa_dialog = None
        self._policy_store = None
        self._bio_service = None
        self._in_preview_dialog = False
        # 主屏无感认证（单一/嵌套组合策略自动采集判定；无弹窗、无按钮确认）
        self._seamless_engine = None
        self._seamless_timer: Optional[QTimer] = None
        self._seamless_fp_thread = None
        self._seamless_nfc_thread = None
        self._seamless_fp_next_try = 0.0
        self._seamless_fp_backoff = 4.0
        self._seamless_fp_last_err = ''
        self._seamless_fp_err_notice_ts = 0.0
        self._seamless_nfc_next_probe = 0.0
        self._seamless_hid = HidBurstDecoder()
        self._seamless_override_text = ''
        self._seamless_override_tone = 'idle'
        self._seamless_override_until = 0.0
        self._seamless_guide_was_active = False
        self._seamless_pill_visible = False
        # 进入管理台时主摄像头会被释放；记录恢复方式，避免退出后台后错误地拉起演示流
        self._admin_camera_mode = 'camera'
        # 演示兜底自动恢复状态：演示只是临时垫场，摄像头被释放后必须能自动回到真实画面
        self._retired_threads: set = set()
        self._last_live_camera_key: Optional[tuple] = None
        self._camera_retry_base = 5.0
        self._camera_retry_interval = 5.0
        self._camera_retry_max = 30.0
        self._camera_next_retry_ts = 0.0
        self._camera_attempt_ts = 0.0
        self._camera_fail_streak = 0
        self._shutting_down = False
        # 深待机（毫米波人体存在传感器）与背光控制状态：
        # 注意绝不能用 _suspended 表示深待机（_is_standby_suppressed 会把 _suspended=True 视为立即唤醒）
        self._deep_standby_camera_stopped = False
        self._deep_camera_mode = 'camera'
        self._deep_resume_grace_until = 0.0
        self._deep_resume_count = 0
        self._sb_forced_light = False
        self._standby_runtime_note = ''
        self._presence_probe_running = False
        self._backlight = BacklightController(config_manager=self.config)
        self._presence_monitor = presence_mod.PresenceMonitor(
            config_manager=self.config,
            on_offline=self._on_presence_offline_from_thread,
        )
        self.presenceOffline.connect(self._on_presence_offline_ui, Qt.QueuedConnection)
        self.presenceProbeDone.connect(self._on_presence_probe_done_ui, Qt.QueuedConnection)
        # 云边同步：本地 outbox + 后台定时 flush（不阻塞 UI）
        self._outbox = None
        self._sync = None
        self._sync_stop = threading.Event()
        self._sync_enqueued = 0
        self._sync_sig = None
        # 云端「应用机位」的进程间通道：Web 后台写文件，这里轮询执行并回执
        self._camera_key = ('usb', 0)
        self._remote_cmd_last_id = ''
        self._remote_cmd_timer = QTimer(self)
        self._remote_cmd_timer.setInterval(1200)
        self._remote_cmd_timer.timeout.connect(self._poll_remote_camera_cmd)
        # 本机 IPC：同机 Web 后台可以直接调（有确定回执），命令文件只作降级
        self._ipc_server: Optional[CameraIpcServer] = None

        self.setWindowTitle('Caos BioGuard · 端侧终端')
        self._build()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            app.aboutToQuit.connect(self._on_app_about_to_quit)
        # 退出兜底：Ctrl+Q 立即退出；底部「退出」短按要口令、长按 10 秒强制退出
        install_exit_shortcut(self)

        # 演示流回退定时器要先于 _start_threads 建好，_start_threads 会立刻 arm 它
        self._demo_fallback = QTimer(self)
        self._demo_fallback.setSingleShot(True)
        self._demo_fallback.timeout.connect(self._fallback_demo)
        self._demo_kick = QTimer(self)
        self._demo_kick.setSingleShot(True)
        self._demo_kick.timeout.connect(self._start_demo)
        # 演示兜底期间每 2s 检查一次是否到期，到期则后台静默重开真实摄像头（演示画面不中断）
        self._camera_retry_timer = QTimer(self)
        self._camera_retry_timer.setInterval(2000)
        self._camera_retry_timer.timeout.connect(self._tick_camera_retry)
        self._camera_retry_timer.start()

        if not self.preview:
            if self.config.get_bool('Hardware', 'enabled', True):
                try:
                    self.hardware = HardwareManager.from_config(self.config)
                except Exception:
                    self.hardware = None
            self._start_threads()
        self._init_seamless_auth()
        self._start_presence_monitor_if_configured()
        self._apply_theme(self.config.get('UI', 'theme', 'obsidian'), persist=False)

        self._clock = QTimer(self)
        self._clock.setInterval(1000)
        self._clock.timeout.connect(self._tick_clock)
        self._clock.start()
        self._tick_clock()

        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(3000)
        self._stats_timer.timeout.connect(self._refresh_stats)
        self._stats_timer.start()
        self._refresh_stats()

        self._fps_timer = QTimer(self)
        self._fps_timer.setInterval(1000)
        self._fps_timer.timeout.connect(self._tick_fps)
        self._fps_timer.start()

        # 启动加载层：引擎/摄像头就绪前顶在最上层，避免先看到半成品界面。
        # 预览模式不需要（截图要的是成品画面）。
        self._loading: Optional[LoadingScreen] = None
        if not self.preview:
            self._loading = LoadingScreen(self)
            self._loading.setGeometry(self.rect())
            self._loading.set_status('正在加载人脸引擎…')
            self._loading.show()
            self._loading.raise_()
            self._loading_timeout = QTimer(self)
            self._loading_timeout.setSingleShot(True)
            self._loading_timeout.timeout.connect(self._finish_loading)
            self._loading_timeout.start(30000)

    # ------------------------------------------------------------------
    def _finish_loading(self) -> None:
        """首帧到达 / 超时后收起加载层；重复调用安全。"""
        loading = getattr(self, '_loading', None)
        if loading is None:
            return
        self._loading = None
        timer = getattr(self, '_loading_timeout', None)
        if timer is not None:
            timer.stop()
        loading.finish()
        if self._standby_sm is not None:
            self._standby_sm.touch(time.time())

    def _set_loading_status(self, text: str) -> None:
        loading = getattr(self, '_loading', None)
        if loading is not None:
            loading.set_status(text)

    # ------------------------------------------------------------------
    def _resolve_layout(self, override: Optional[str]) -> str:
        key = (override or self.config.layout or 'auto').strip().lower()
        screen = QGuiApplication.primaryScreen()
        geometry = screen.availableGeometry() if screen is not None else None
        if geometry is None:
            return 'stage' if key not in LAYOUTS else key
        width, height = geometry.width(), geometry.height()
        if key in LAYOUTS:
            effective = safe_layout(key, width, height)
            if effective != key:
                # 显式布局放不下时记录回退原因，管理台“系统”页/日志可查
                self.layout_fallback = (key, effective, width, height)
            return effective
        return safe_layout('auto', width, height)

    def _build(self) -> None:
        central = QWidget(self)
        central.setObjectName('TerminalRoot')
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.stack = QStackedWidget(central)
        outer.addWidget(self.stack)

        self.view = build_view(self.config, self.layout_key)
        self.view.camera.set_mirror(self.config.get_bool('Terminal', 'mirror', False))
        self.view.set_purpose(self.purpose)
        self.stack.addWidget(self.view)

        self.toast = Toast(central)
        self.console: Optional[AdminConsole] = None
        self.entry: Optional[SecretEntry] = None
        self.sheet: Optional[AdminAuthSheet] = None

        if self.exposure == 'hidden':
            # 延迟导入，纯识别构建可以把整个 admin 模块裁掉
            from .admin import AdminConsole
            self.console = AdminConsole(self.config, self.repo, self.events,
                                        self.auth, self, attendance=self.attendance)
            self.console.lockRequested.connect(self.leave_admin)
            self.console.themeRequested.connect(self._apply_theme)
            self.console.cameraChanged.connect(self._restart_camera)
            self.console.purposeChanged.connect(self.set_purpose)
            self.console.subjectsChanged.connect(self._on_subjects_changed)
            self.console.standbyChanged.connect(self._reload_standby_config)
            self.console.message.connect(self.toast_message)
            self.console.cloudStatus.connect(self._on_cloud_status)
            self.console.pool = self._pool
            self.console.model_provider = lambda: getattr(self._inference, '_model', None)
            self.console.camera_key_provider = self._preferred_camera_key
            self.console.main_stream_running_provider = self._is_main_stream_running
            # 管理台各页有自己的最小高度（约 664px），若不忽略会被 QStackedWidget
            # 当成本页的最小尺寸，把整个窗口撑到 664 高，1024×600 小屏下底部会被裁掉。
            self.console.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            self.stack.addWidget(self.console)

            # 隐藏入口不再用状态栏那颗“看不见的点”，统一走底部的「管理员」按钮
            self.entry = None
            self.sheet = AdminAuthSheet(self.auth, self.config, central)
            self.sheet.unlocked.connect(self.enter_admin)
            self.sheet.faceRequested.connect(self._verify_admin_face)

        # 底部常驻的两个小按钮：都看得见、都不显眼。
        # 「管理员」只认长按 1.1 秒；「退出」短按要口令，长按 10 秒强制退出。
        self.admin_pill: Optional[ControlPill] = None
        if self.console is not None:
            self.admin_pill = ControlPill('管理员', hold_ms=1100, parent=self.view)
            self.admin_pill.tapped.connect(
                lambda: self.toast_message('长按「管理员」1 秒进入管理台', 'info'))
            self.admin_pill.held.connect(self._on_entry)
            self.admin_pill.show()
        self.exit_pill = ControlPill('退出', hold_ms=10000, parent=self.view)
        self.exit_pill.tapped.connect(self._request_exit)
        self.exit_pill.held.connect(lambda: force_quit(self))
        self.exit_pill.show()

        self.mfa_pill: Optional[ControlPill] = ControlPill('其他核验', hold_ms=0, parent=self.view, min_width=110, height=44)
        self.mfa_pill.tapped.connect(self._open_other_verify)
        self.mfa_pill.setVisible(self._has_manual_verify_policies())

        self._standby_overlay = StandbyOverlay(
            central,
            anim_enabled=self.config.get_bool('Terminal', 'standby_anim', True),
            anim_fps=self.config.get_float('Terminal', 'standby_anim_fps', 20.0),
        )
        self._standby_overlay.wakeRequested.connect(self._exit_standby)
        self._standby_timer = QTimer(self)
        self._standby_timer.setInterval(500)
        self._standby_timer.timeout.connect(self._tick_standby)
        self._standby_timer.start()

        self._place_overlays()

        # 跟踪专用线程：每帧只把最新的框投回 UI，UI 线程不再跑模板匹配
        self.trackedBox.connect(self._on_tracked, Qt.QueuedConnection)
        self._tracker.start(lambda box, seq, ts: self.trackedBox.emit(box, seq, ts))

        # 云边状态：别一直挂灰点，真去探一次（不启用/连不上就说明原因）
        self.cloudProbe.connect(self._on_cloud_status)
        self._cloud_timer = QTimer(self)
        self._cloud_timer.setInterval(60000)
        self._cloud_timer.timeout.connect(self._probe_cloud)
        if not self.preview:
            self._cloud_timer.start()
            QTimer.singleShot(1200, self._probe_cloud)

        # 现场自检钩子：CAOS_SELFTEST_EXIT_SEC=N 时 N 秒后走真实强制退出路径，
        # 用来在没有键盘/鼠标触屏的环境下验证“退出不卡死”。生产默认不设置即无影响。
        selftest = os.environ.get('CAOS_SELFTEST_EXIT_SEC', '').strip()
        if selftest:
            try:
                delay_ms = max(1, int(float(selftest) * 1000))
                print(f'[selftest] {delay_ms}ms 后触发 force_quit', flush=True)
                QTimer.singleShot(delay_ms, lambda: force_quit(self))
            except ValueError:
                print(f'[selftest] 忽略非法值 {selftest!r}', flush=True)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._place_overlays()
        if self.view is not None:
            self.view.apply_metrics()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        QTimer.singleShot(0, self._place_overlays)

    def _place_overlays(self) -> None:
        central = self.centralWidget()
        if central is None:
            return
        hold = getattr(self, '_hold_exit', None)
        if hold is not None:
            # 钉在右下角、抬到状态栏文字上方，避免压住版本号/FPS
            hold.move(central.width() - hold.width() - 10,
                      central.height() - hold.height() - 36)
            hold.raise_()
        if self.entry is not None and self.view is not None:
            self.entry.setGeometry(self.view.entry_anchor())
            self.entry.raise_()
        # 底部两个常驻按钮：贴着状态栏上沿、靠右排列
        view = self.view
        if view is not None:
            bar = getattr(view, 'bar', None)
            bar_on = bar is not None and bar.isVisible() and bar.height() >= 30
            exit_pill = getattr(self, 'exit_pill', None)
            admin_pill = getattr(self, 'admin_pill', None)
            mfa_pill = getattr(self, 'mfa_pill', None)
            pills = [w for w in (mfa_pill, admin_pill, exit_pill) if w is not None and not w.isHidden()]
            reserve = 0
            if pills:
                reserve = sum(w.width() for w in pills) + 10 * (len(pills) - 1) + 14
            if bar is not None and hasattr(bar, 'set_right_reserved'):
                bar.set_right_reserved(reserve if bar_on else 0)
            if bar_on:
                # 直接落在状态灯那一行里：与三颗灯同一水平带，右对齐
                row_h = bar.height()
                pill_h = max(w.height() for w in pills) if pills else 0
                bottom_pad = max(3, (row_h - pill_h) // 2) if pills else 4
                right = view.width() - 12
                for w in reversed(pills):
                    y = view.height() - row_h + bottom_pad
                    # 紧凑布局状态栏只有 34px，按钮高 44px：底边会被屏幕下沿裁掉，
                    # 超过窗口底部时向上收进 2px。
                    if y + w.height() > view.height() - 2:
                        y = view.height() - w.height() - 2
                    w.move(right - w.width(), y)
                    w.raise_()
                    right = w.x() - 10
            else:
                # 无状态栏的布局：贴在底部，右侧留出版本号位置
                right = view.width() - 12
                bottom = view.height() - 12
                for w in reversed(pills):
                    w.move(right - w.width(), bottom - w.height())
                    w.raise_()
                    right = w.x() - 10
        if self.sheet is not None:
            self.sheet.setGeometry(central.rect())
            self.sheet.apply_metrics(admin_metrics(central.width(), central.height()))
        if getattr(self, 'toast', None) is not None:
            self.toast.setGeometry(central.rect())
            self.toast._reposition()
        loading = getattr(self, '_loading', None)
        if loading is not None:
            loading.setGeometry(central.rect())
            loading.raise_()
        ov = getattr(self, '_standby_overlay', None)
        if ov is not None and ov.isVisible():
            ov.setGeometry(central.rect())
            ov.raise_()

    # ------------------------------------------------------------------
    # 隐藏入口与认证
    # ------------------------------------------------------------------
    def _on_entry(self) -> None:
        if self.console is not None and self.console.isVisible():
            return
        if self.sheet is None or self.sheet.isVisible():
            return
        self.sheet.set_face_available(self.auth.has_face())
        self.sheet.open_sheet(self.centralWidget().rect())
        self.sheet.raise_()

    def _request_exit(self) -> None:
        """短按「退出」：必须管理员口令。"""
        if not self.auth.has_pin():
            self.toast_message('未设置管理员口令，请先进入管理台设置口令', 'warn')
            return
        locked = self.auth.locked_for()
        if locked > 0:
            self.toast_message(f'口令已锁定，{int(locked)} 秒后再试', 'warn')
            return
        dialog = PinDialog(self.auth, self.centralWidget())
        dialog.move(self.centralWidget().rect().center() - dialog.rect().center())
        if dialog.exec() == QDialog.DialogCode.Accepted:
            force_quit(self)

    def enter_admin(self) -> None:
        if self.console is None:
            return
        self._exit_standby('进入管理台')
        if self._mfa_dialog is not None:
            try:
                self._mfa_dialog.reject()
            except Exception:
                pass
        self._suspended = True
        # 管理台录入弹窗可能要用指纹采集器/读卡器：进入前立刻释放主屏无感监听进程与半截会话
        self._stop_fp_watch()
        self._stop_nfc_watch()
        if self._seamless_engine is not None:
            self._seamless_engine.reset()
        self._seamless_override_text = ''
        self._seamless_override_until = 0.0
        self._seamless_hid.reset()
        self._tracker.clear()
        self._last_box = None
        self.view.reset_result()
        # 管理台不再借用识别主摄像头的帧：先真正释放设备，录入弹窗才能独占打开。
        self._admin_camera_mode = self._stop_camera_for_admin()
        self.console.pool = self._pool
        self.console.activate()
        self.console.set_frame(None)
        self.stack.setCurrentWidget(self.console)
        self.toast_message('管理员模式 · 摄像头已交给录入弹窗，后台检测已停止', 'info')

    def leave_admin(self) -> None:
        if self.console is None:
            return
        self.console.deactivate()
        self.stack.setCurrentWidget(self.view)
        self._suspended = False
        self.view.reset_result()
        if self._seamless_engine is not None:
            self._seamless_engine.reset()
        self._seamless_override_text = ''
        self._seamless_override_until = 0.0
        self._seamless_hid.reset()
        self._seamless_fp_next_try = 0.0
        self._seamless_nfc_next_probe = 0.0
        if not self.preview and not self._shutting_down:
            QTimer.singleShot(80, self._seamless_tick)
        if self._standby_sm is not None:
            self._standby_sm.touch(time.time())
        self._resume_camera_after_admin()
        self._refresh_stats()
        self.toast_message('已锁定，返回识别界面', 'info')

    def _stop_camera_for_admin(self) -> str:
        """释放识别摄像头/演示流，返回退出管理台后应恢复的模式。

        管理台录入人脸必须独占摄像头：如果这里还留着主采集线程，弹窗再开一路
        只会拿到黑帧或直接打开失败。停止后 ``_suspended`` 会拦掉残留帧，
        后台不会再继续画检测框。
        """
        if self.recognize_source == 'x2000':
            # X2000 没有主机侧视频流；串口保持在线，管理台只改配置
            return 'x2000'
        mode = 'demo' if self._demo is not None else 'camera'
        self._demo_kick.stop()
        self._demo_fallback.stop()
        self._stop_demo_worker(900)
        if not self._stop_camera_worker(3000):
            print('[camera] 管理台释放摄像头超时，录入弹窗可能打不开设备', flush=True)
        self._last_frame = None
        self._frame_count = 0
        self._last_fps_count = 0
        self._last_box = None
        self._last_box_seq = -1
        if self._live_feed is not None:
            self._live_feed.clear()
        return mode

    def _retire_thread(self, worker, wait_ms: int = 800) -> bool:
        """安全停止并回收子线程；若超时未退出则保活到 finished 后再 deleteLater。

        绝不让一个仍在运行的 QThread 失去最后一个 Python 引用（会触发 Qt C++ 层
        ``QThread: Destroyed while thread is still running`` 直接 abort）。
        返回 True 表示调用返回前线程已经结束。
        """
        if worker is None:
            return True
        for signal_name in ('frameReady', 'statusChanged', 'resultReady'):
            try:
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter('ignore', RuntimeWarning)
                    getattr(worker, signal_name).disconnect()
            except Exception:
                pass
        try:
            worker.stop()
        except Exception:
            pass
        try:
            if worker.wait(wait_ms):
                try:
                    worker.deleteLater()
                except Exception:
                    pass
                return True
        except Exception:
            pass
        retired = getattr(self, '_retired_threads', None)
        if retired is None:
            retired = self._retired_threads = set()
        retired.add(worker)

        def _done(w=worker):
            cur = getattr(self, '_retired_threads', None)
            if cur is not None:
                cur.discard(w)
            try:
                w.deleteLater()
            except Exception:
                pass

        try:
            worker.finished.connect(_done)
        except Exception:
            pass
        try:
            if worker.isFinished():
                _done()
        except Exception:
            pass
        return False

    def _stop_demo_worker(self, wait_ms: int = 800) -> None:
        demo = self._demo
        self._demo = None
        if demo is not None:
            self._retire_thread(demo, wait_ms)

    def _stop_camera_worker(self, wait_ms: int = 1200) -> bool:
        camera = self._camera
        self._camera = None
        if camera is not None:
            return self._retire_thread(camera, wait_ms)
        return True

    def _preferred_camera_key(self) -> tuple:
        """当前配置下应优先打开的真实机位键（``auto`` 在纯 CSI 树莓派上解为 ``('csi', 0)``）。"""
        backend = (self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
        index = self.config.get_int(
            'Camera', 'index', self.config.get_int('Kiosk', 'camera_index', 0))
        if backend == 'csi':
            return ('csi', 0)
        if backend in ('usb', 'gstreamer'):
            return ('usb', int(index))
        last = getattr(self, '_last_live_camera_key', None)
        if last and last[0] == 'csi':
            return last
        try:
            from platform_utils import IS_LINUX
            from sideUI.kiosk.camera import _picamera2_available, real_video_devices
            if IS_LINUX and _picamera2_available() and not real_video_devices():
                return ('csi', 0)
        except Exception:
            pass
        return ('usb', int(index))

    def _is_main_stream_running(self) -> bool:
        """主识别流是否真的在出真实画面（演示兜底、管理台释放状态都返回 False）。"""
        return bool(not getattr(self, '_suspended', False)
                    and self._demo is None
                    and self._camera is not None
                    and self._camera.isRunning()
                    and self._frame_count > 0)

    def _resume_camera_after_admin(self) -> None:
        if self.preview or self.recognize_source == 'x2000':
            return
        # 进管理台时可能正处于演示兜底；退出时必须重新尝试真实摄像头（用户在管理台里
        # 可能已释放了被占设备，或点过「应用此摄像头」），失败再由演示+自动重试接管。
        self._camera_fail_streak = 0
        self._camera_retry_interval = self._camera_retry_base
        self._restart_camera(*self._preferred_camera_key())

    def _verify_admin_face(self) -> None:
        if self.sheet is None:
            return
        frame = None if self._last_frame is None else self._last_frame.copy()
        if frame is None:
            self.sheet.face_result(False, '视频流未就绪，请使用口令')
            return
        mode = self.config.get('Terminal', 'admin_face_liveness', 'degraded')

        def job():
            engine = self._face_engine()
            template = face_template(engine, frame)
            ok_live, live_score, reason = check_liveness(
                frame, template['bbox'], mode,
                self.config.get_float('Terminal', 'admin_face_liveness_threshold', 0.50))
            if not ok_live:
                return False, 0.0, f'活体未通过（{live_score:.2f}），请正对镜头'
            ok, score = self.auth.verify_face(template['embedding'])
            return ok, score, ''

        def done(result) -> None:
            ok, score, text = result
            if ok:
                self.toast_message(f'人脸验证通过 · 相似度 {score:.2f}', 'ok')
            self.sheet.face_result(bool(ok), text or f'人脸不匹配（{score:.2f}）')

        def failed(text: str) -> None:
            self.sheet.face_result(False, text)

        run_task(self._pool, job, done, failed)

    def _face_engine(self):
        if self._face_engine_obj is None:
            from biometrics.engines.face import FaceEngine
            self._face_engine_obj = FaceEngine()
        model = getattr(self._inference, '_model', None) if self._inference else None
        if model is not None and getattr(self._face_engine_obj, '_app', None) is None:
            self._face_engine_obj.set_model(model)
        return self._face_engine_obj

    # ------------------------------------------------------------------
    # 采集与推理
    # ------------------------------------------------------------------
    def _start_threads(self) -> None:
        if self.recognize_source == 'x2000':
            self._start_x2000()
            return
        self._inference = InferenceWorker(self.repo, self.config)
        self._inference.resultReady.connect(self._on_result)
        self._inference.statusChanged.connect(self._on_engine_status)
        self._inference.start()

        self._camera = CameraWorker(self.config.get_int('Kiosk', 'camera_index', 0),
                                    config=self.config)
        self._camera.frameReady.connect(self._on_frame)
        self._camera.statusChanged.connect(self._on_camera_status)
        self._camera.start()
        self._camera_key = self._preferred_camera_key()
        if self._live_feed is not None:
            self._live_feed.set_camera(self._camera_key[0], self._camera_key[1])
        self._remote_cmd_timer.start()
        if not self.preview:
            try:
                self._ipc_server = CameraIpcServer(
                    self._ipc_camera_apply,
                    routes={'/admin/pin/reset': self._ipc_admin_pin_reset},
                )
                self._ipc_server.start()
            except Exception as exc:
                self._ipc_server = None
                print(f'[ipc] 本机机位通道启动失败，退回命令文件：{exc}', flush=True)
        self._demo_waits = 0
        self._demo_fallback.start(1600)
        self._start_sync()

    # ------------------------------------------------------------------
    # X2000 模组识别源：模组内部采集/比对，主机不抓帧
    # ------------------------------------------------------------------
    def _start_x2000(self) -> None:
        from .x2000_source import X2000SourceWorker

        self.view.set_idle_guide('请正对 X2000 模组 · 人脸 / 掌静脉')
        self.view.set_idle_text('请正对模组', '人脸 35–100cm · 掌静脉 15–35cm')
        self.view.set_offline_guide('X2000 模组未连接 · 检查串口与供电')
        self.view.set_camera_status('正在连接 X2000 模组…', False)
        self.view.set_engine_status('X2000 模组内置识别（主机不采集视频）', True)
        self._set_loading_status('正在连接 X2000 模组…')

        worker = X2000SourceWorker(self.config, self)
        worker.guideChanged.connect(self._on_x2000_guide)
        worker.statusChanged.connect(self._on_x2000_status)
        worker.resultReady.connect(self._on_x2000_result)
        self._x2000 = worker
        worker.start()
        # 模组连接可能要 1–3 秒；先兜底收加载层，连上后状态回调会再确认
        QTimer.singleShot(2500, self._finish_loading)
        self._start_sync()

    def _on_x2000_status(self, text: str, ok: bool) -> None:
        if self._shutting_down:
            return
        self.view.set_camera_status(text, ok)
        if self.console is not None:
            self.console.set_camera_status(text, ok)
        self._set_loading_status(text)
        if ok:
            QTimer.singleShot(300, self._finish_loading)
        else:
            QTimer.singleShot(1200, self._finish_loading)

    def _on_x2000_guide(self, text: str, tone: str) -> None:
        if self._shutting_down or self._suspended or self._deep_standby_camera_stopped:
            return
        if getattr(self.view, '_showing_result', False):
            return
        self.view.set_guide(text, tone)
        try:
            # 有人脸/手掌时让画面边框进入“跟踪”态，否则回空闲
            self.view.camera.set_state('track' if tone == 'ok' else 'idle')
        except Exception:
            pass

    def _on_x2000_result(self, result) -> None:
        if self._shutting_down or self._suspended or self._deep_standby_camera_stopped:
            return
        # 考勤、门禁、事件入库、开门、冷却全部复用摄像头结果链路
        self._on_result(result)

    def _stop_x2000(self) -> None:
        worker, self._x2000 = self._x2000, None
        if worker is None:
            return
        try:
            worker.stop()
            worker.wait(1500)
        except Exception:
            pass
        print('[x2000] 识别源已停止', flush=True)

    # ------------------------------------------------------------------
    # 云边同步：事件先入 outbox，后台线程批量推到 [Sync] endpoint
    # ------------------------------------------------------------------
    def _apply_sync_config(self, log: bool = False) -> None:
        """按当前 config.ini 重建同步客户端；后台改完 endpoint/密钥后自动生效。"""
        from biometrics.sync import SyncClient, SyncConfig, SyncOutbox
        device = self.config.get('Kiosk', 'device_id', '') or 'caos-terminal'
        cfg = SyncConfig.from_config(self.config, device)
        sig = (cfg.endpoint, cfg.secret, cfg.device_id)
        if sig == getattr(self, '_sync_sig', None):
            return
        self._sync_sig = sig
        if not cfg.endpoint:
            self._outbox = None
            self._sync = None
            if log:
                print('[sync] 未配置 [Sync] endpoint，跳过', flush=True)
            return
        if self._outbox is None:
            self._outbox = SyncOutbox(os.path.join('dd', 'sync_outbox.db'))
        self._sync = SyncClient(cfg, self._outbox) if cfg.secret else None
        if log:
            print(f'[sync] 已启用 endpoint={cfg.endpoint} device={cfg.device_id} '
                  f'secret={"已配置" if cfg.secret else "缺失（仅入队）"}', flush=True)

    def _start_sync(self) -> None:
        try:
            self._apply_sync_config(log=True)
            threading.Thread(target=self._sync_loop, name='sync-flush', daemon=True).start()
        except Exception as exc:
            print(f'[sync] 初始化失败：{exc}', flush=True)
            self._outbox = None
            self._sync = None

    def _sync_loop(self) -> None:
        ticks = 0
        while not self._sync_stop.wait(10.0):
            ticks += 1
            if ticks % 3 == 0:  # 每 30 秒重读一次配置，后台改完不用重启终端
                try:
                    self.config.reload()
                    self._apply_sync_config(log=True)
                except Exception as exc:
                    print(f'[sync] 热加载配置失败：{exc}', flush=True)
            if self._sync is None:
                continue
            try:
                result = self._sync.flush()
            except Exception as exc:
                print(f'[sync] flush 异常：{exc}', flush=True)
                continue
            if result.get('sent') or result.get('error'):
                print(f'[sync] {result}', flush=True)

    def _record_event(self, event) -> None:
        """本地事件入库 + 同步入队；同步失败不影响本地记录。"""
        self.events.add(event)
        if self._outbox is None:
            return
        try:
            payload = {
                'ts': event.ts, 'subject': event.subject, 'modality': event.modality,
                'score': event.score, 'liveness': event.liveness, 'passed': event.passed,
                'device_id': event.device_id, 'detail': event.detail,
                'purpose': self.purpose,
            }
            key = (f'{event.device_id or "edge"}:{int(event.ts * 1000)}:'
                   f'{event.subject}:{event.modality}:{int(bool(event.passed))}')
            self._outbox.enqueue('attendance' if self.purpose == 'attendance' else 'access',
                                 payload, key)
            self._sync_enqueued += 1
        except Exception as exc:
            print(f'[sync] 入队失败：{exc}', flush=True)

    def _ipc_camera_apply(self, cmd: Dict) -> Dict:
        """本机 IPC 入口（跑在 IPC 线程）：派回 UI 线程执行，等它有结果再回复。

        设备句柄、QThread 都在 UI 线程手里，跨线程直接起线程不安全，所以这里
        用 QTimer.singleShot 把活派过去，调用方最多等 5 秒——返回的就是确定结果，
        不会出现"投递成功但不知道切没切"。
        """
        done = threading.Event()
        box: Dict = {}

        def run() -> None:
            try:
                box['result'] = self._apply_camera_command(cmd)
            except Exception as exc:
                box['result'] = {'ok': False, 'message': f'执行失败：{exc}'}
            finally:
                done.set()

        QTimer.singleShot(0, self, run)
        if not done.wait(timeout=5.0):
            return {'ok': False, 'message': '终端忙，5 秒内没完成切换'}
        return box.get('result') or {'ok': False, 'message': '没有拿到执行结果'}

    def _ipc_admin_pin_reset(self, cmd: Dict) -> Dict:
        """本机 IPC：清空端侧管理员 PIN（权限由调用方校验，这里只负责执行）。

        和机位切换一样派回 UI 线程：config.ini 的写入只由 UI 线程做，避免两个
        线程同时写。这里只清空、不代设 PIN——下次进入仍由现场那个人自己定，
        远程不会长期持有一个能进管理台的固定口令。
        """
        done = threading.Event()
        box: Dict = {}

        def run() -> None:
            try:
                box['result'] = self._clear_admin_pin()
            except Exception as exc:
                box['result'] = {'ok': False, 'message': f'执行失败：{exc}'}
            finally:
                done.set()

        QTimer.singleShot(0, self, run)
        if not done.wait(timeout=6.0):
            return {'ok': False, 'message': '终端忙，6 秒内没完成'}
        return box.get('result') or {'ok': False, 'message': '没有拿到执行结果'}

    def _clear_admin_pin(self) -> Dict:
        """清 ``[Terminal]``（同时清 ``[Kiosk]``，否则读配置会回退到旧版 PIN）。"""
        for section in ('Terminal', 'Kiosk'):
            try:
                self.config.set(section, 'admin_pin', '')
            except Exception:
                pass
        self.auth.reset_attempts()
        return {'ok': True, 'applied': True,
                'message': '端侧管理员 PIN 已清空，下次进入需重新设置'}

    def _write_camera_config(self, backend: str, index: int,
                             width: Optional[int] = None, height: Optional[int] = None) -> None:
        """机位配置的唯一写入者就是终端：IPC 成功时后台不再碰 config.ini。"""
        self.config.set('Camera', 'backend', backend)
        self.config.set('Camera', 'index', str(int(index)))
        self.config.set('Kiosk', 'camera_index', str(int(index)))
        if width is not None:
            self.config.set('Camera', 'width', str(int(width)))
        if height is not None:
            self.config.set('Camera', 'height', str(int(height)))

    def _apply_camera_command(self, cmd: Dict) -> Dict:
        """在 UI 线程执行：校验 → 写配置 → 热重启；同机位直接返回"未重启"。"""
        backend = str(cmd.get('backend') or 'usb').strip().lower()
        if backend not in ('usb', 'csi', 'gstreamer'):
            return {'ok': False, 'message': f'不支持的 backend: {backend}'}
        try:
            index = int(cmd.get('index') or 0)
        except (TypeError, ValueError):
            return {'ok': False, 'message': 'index 必须是整数'}
        if backend == 'csi':
            index = 0
        if self._shutting_down:
            return {'ok': False, 'message': '终端正在退出，未执行切换'}
        if self.preview:
            return {'ok': False, 'message': '终端处于 --preview 模式，不切换真实设备'}
        # 分辨率可选：默认沿用当前配置；只接受合理范围，避免写成 0 或离谱尺寸
        try:
            width = int(cmd.get('width') or self.config.get_int('Camera', 'width', 1280))
            height = int(cmd.get('height') or self.config.get_int('Camera', 'height', 720))
        except (TypeError, ValueError):
            return {'ok': False, 'message': 'width/height 必须是整数'}
        if not (160 <= width <= 1920 and 120 <= height <= 1080):
            return {'ok': False, 'message': f'分辨率超出范围：{width}x{height}'}
        current_width = self.config.get_int('Camera', 'width', 1280)
        current_height = self.config.get_int('Camera', 'height', 720)
        key = ('csi', 0) if backend == 'csi' else ('usb', index)
        running = self._camera is not None and self._camera.isRunning()
        same_target = (key == self._camera_key and running
                       and (width, height) == (current_width, current_height))
        # backend=auto 归一后看起来是 usb，但绝不能把 auto 写成 usb：
        # 树莓派上 auto 走 picamera2，写成 usb 会去抢 ISP 虚拟节点，采集直接失败。
        cfg_backend = (self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
        cfg_index = self.config.get_int(
            'Camera', 'index', self.config.get_int('Kiosk', 'camera_index', 0))
        same_position = (key == ('csi', 0) if cfg_backend == 'csi'
                         else key == ('usb', int(cfg_index)))
        if same_position and cfg_backend in ('auto', '', 'gstreamer'):
            self._write_camera_config('auto', int(cfg_index), width, height)
        else:
            self._write_camera_config(backend, index, width, height)
        camera = {'backend': backend, 'index': index,
                  'width': width, 'height': height}
        if same_target:
            return {'ok': True, 'applied': False,
                    'message': f'已经是当前机位与分辨率（{backend} #{index} · '
                               f'{width}x{height}），未重启采集',
                    'camera': camera}
        self._restart_camera(backend, index)
        return {'ok': True, 'applied': True,
                'message': f'已应用 {backend} #{index} · {width}x{height}，采集线程重启中',
                'camera': camera}

    def _poll_remote_camera_cmd(self) -> None:
        """旧版降级通道的残留读取：新版边缘不再写命令文件，这里只防旧文件遗留。

        云端「应用机位」现在要求双方在线、只走本机 IPC；文件通道已停用，
        不会再出现“写了配置却没人执行”的情况。
        """
        if self._shutting_down or self.preview:
            return
        from .livefeed import poll_command, write_ack
        try:
            cmd = poll_command(self._remote_cmd_last_id)
        except Exception:
            return
        if not cmd:
            return
        cmd_id = str(cmd.get('id') or '')
        self._remote_cmd_last_id = cmd_id
        backend = str(cmd.get('backend') or 'usb').strip().lower()
        try:
            index = int(cmd.get('index') or 0)
        except (TypeError, ValueError):
            write_ack(cmd_id, False, '命令里的 index 不是整数')
            return
        key = ('csi', 0) if backend == 'csi' else ('usb', index)
        running = self._camera is not None and self._camera.isRunning()
        if key == self._camera_key and running:
            write_ack(cmd_id, True, f'已经是当前机位（{backend} #{index}），未重启采集',
                      *key)
            return
        try:
            self.config.reload()
            self._restart_camera(backend, index)
            write_ack(cmd_id, True, f'已切换到 {backend} #{index}，采集线程重启中',
                      *key)
        except Exception as exc:
            write_ack(cmd_id, False, f'切换失败：{exc}', *key)

    def _restart_camera(self, backend: str, index: int) -> None:
        """管理台切换机位后热重启主采集线程：停旧线程 → 让位演示流 → 起新线程。

        预览线程已经在管理台里先 ``stop()`` 放掉设备，这里再停主线程，
        保证同一台设备任何时刻只有一个采集者。
        """
        if self._shutting_down:
            return
        if self.recognize_source == 'x2000':
            self.toast_message('X2000 模式不使用 USB/CSI 摄像头，机位设置已保存但不会启动', 'info')
            print(f'[x2000] 忽略机位切换 backend={backend} index={index}', flush=True)
            return
        if self._suspended:
            # 管理台里主摄像头已经是释放状态，换机位只记下来；退出后台再启动。
            self._camera_key = ('csi', 0) if backend == 'csi' else ('usb', int(index))
            self._admin_camera_mode = 'camera'
            print(f'[camera] 管理台模式：记录机位 backend={backend} index={index}，暂不启动', flush=True)
            return
        if self._deep_standby_camera_stopped:
            # 深待机释放了摄像头：仅记录新机位，唤醒后再启动
            self._camera_key = ('csi', 0) if backend == 'csi' else ('usb', int(index))
            self._deep_camera_mode = 'camera'
            print(f'[camera] 深待机中：记录机位 backend={backend} index={index}，唤醒后启动', flush=True)
            return
        if self.preview:
            # --preview 演示模式本来就不跑采集线程，切机位只落配置，别把真设备拉起来
            print(f'[camera] 预览模式：仅写入配置 backend={backend} index={index}', flush=True)
            return
        self._stop_demo_worker(600)
        self._stop_camera_worker(1200)
        self._last_frame = None
        self._frame_count = 0
        self._last_fps_count = 0
        self._last_box = None
        self._last_box_seq = -1
        self._demo_waits = 0
        self.view.reset_result()
        self.view.set_detection(None)
        if self._live_feed is not None:
            self._live_feed.set_camera('csi' if backend == 'csi' else 'usb', int(index))
        self._camera_key = ('csi' if backend == 'csi' else 'usb', int(index))
        print(f'[camera] 管理台切换机位 backend={backend} index={index}，重启采集线程', flush=True)
        self._camera_attempt_ts = time.time()
        self._camera = CameraWorker(int(index), config=self.config)
        self._camera.frameReady.connect(self._on_frame)
        self._camera.statusChanged.connect(self._on_camera_status)
        self._camera.start()

    def _start_demo(self) -> None:
        if self._deep_standby_camera_stopped or self._shutting_down or self._suspended:
            return
        if self._demo is not None:
            return
        self._demo_kick.stop()
        self._stop_camera_worker(1000)
        if self._live_feed is not None:
            # 演示画面不是真实摄像头画面：让云端知道当前是 demo，别把它当成 live 快照；
            # 同时记录目标机位，云端机位下拉能显示真实的 CSI/USB 而不是误猜的 USB #0。
            target = self._camera_key if self._camera_key else self._preferred_camera_key()
            self._live_feed.set_camera(target[0], target[1])
            self._live_feed.set_mode('demo')
            self._live_feed.announce(min_interval=0)
        self._last_frame = None
        self._frame_count = 0
        demo = DemoStreamWorker()
        demo.frameReady.connect(self._on_demo_frame)
        demo.statusChanged.connect(self._on_demo_status)
        self._demo = demo
        demo.start()
        print('[camera] 未获取到摄像头画面，切换到演示流（后台将自动重试真实摄像头）', flush=True)
        self.view.set_camera_status('未连接摄像头 · 演示画面（自动重试）', 'idle')
        self.view.set_guide('未连接摄像头 · 当前为演示画面', 'warn')
        if self.console is not None:
            self.console.set_camera_status('未连接摄像头 · 演示画面（自动重试）', 'idle')
        if self._camera_next_retry_ts <= time.time():
            self._camera_next_retry_ts = time.time() + max(2.0, self._camera_retry_interval)
        if self._loading is not None:
            self._set_loading_status('未检测到摄像头 · 使用演示画面')
            QTimer.singleShot(700, self._finish_loading)

    def _on_demo_frame(self, frame: np.ndarray) -> None:
        """演示帧只填充监控背景：不进推理、不更新人脸框/活体分数、不写 ``_last_frame``。

        ``_last_frame`` 留给真实摄像头帧（管理台人脸验证等场景绝不能拿合成演示图去比对）。
        """
        if self._shutting_down or self._suspended or self._deep_standby_camera_stopped:
            return
        sender = self.sender()
        if sender is not None and sender is not self._demo:
            return
        if self._demo is None:
            return
        self.view.set_frame(frame)
        self._frame_count += 1

    def _on_demo_status(self, text: str, ok) -> None:
        """演示流状态永远代表“当前没有真实摄像头画面”，绝不能把状态灯标绿。"""
        sender = self.sender()
        if sender is not None and sender is not self._demo:
            return
        if self._demo is None or self._suspended or self._deep_standby_camera_stopped:
            return
        self.view.set_camera_status('未连接摄像头 · 演示画面（自动重试）', 'idle')
        self.view.set_guide('未连接摄像头 · 当前为演示画面', 'warn')

    def _tick_camera_retry(self) -> None:
        self._recover_camera_step(force=False)

    def _recover_camera_step(self, force: bool = False) -> None:
        """演示兜底期间后台尝试恢复真实摄像头。

        关键原则：**重试期间不先杀演示流**——真实 ``CameraWorker`` 出第一帧后才撤掉演示，
        因此重试失败时屏幕平滑保持演示画面，绝不每隔几秒黑屏闪一下。
        """
        if (self._shutting_down or self.preview or self.recognize_source == 'x2000'
                or self._suspended or self._deep_standby_camera_stopped
                or getattr(self, '_in_preview_dialog', False)):
            return
        if self.console is not None and self.stack.currentWidget() is self.console:
            return
        if self.console is not None and (
                getattr(self.console, '_enroll_host', None) is not None
                or getattr(self.console, '_cam_preview', None) is not None
                or getattr(self.console, '_probe', None) is not None):
            # 管理台预览/探测/录入弹窗独占设备，后台重试绝不与它们抢摄像头
            return
        if self._demo is None:
            return
        now = time.time()
        if now < getattr(self, '_deep_resume_grace_until', 0.0):
            return
        if self._camera is not None:
            if self._camera.isRunning():
                # 卡死保护：单次尝试超过 22s 还没结果则回收本轮，稍后再试
                if now - self._camera_attempt_ts > 22.0:
                    print('[camera] 后台重试摄像头超时未就绪，回收本轮尝试', flush=True)
                    self._stop_camera_worker(0)
                    self._camera_fail_streak += 1
                    self._camera_retry_interval = min(
                        self._camera_retry_max,
                        self._camera_retry_base * (2 ** min(self._camera_fail_streak, 3)))
                    self._camera_next_retry_ts = now + self._camera_retry_interval
                return
            self._stop_camera_worker(1000)
            if self._demo is None:
                return
        if not force and now < self._camera_next_retry_ts:
            return
        target = self._preferred_camera_key()
        self._camera_key = target
        self._camera_attempt_ts = now
        print(f'[camera] 演示兜底中，后台尝试恢复真实摄像头 {target[0]} #{target[1]}', flush=True)
        cam = CameraWorker(int(target[1]), config=self.config)
        cam.frameReady.connect(self._on_frame)
        cam.statusChanged.connect(self._on_camera_status)
        self._camera = cam
        self._camera_next_retry_ts = now + self._camera_retry_interval
        cam.start()

    def _schedule_camera_retry_backoff(self) -> None:
        self._camera_fail_streak = int(getattr(self, '_camera_fail_streak', 0)) + 1
        self._camera_retry_interval = min(
            self._camera_retry_max,
            self._camera_retry_base * (2 ** min(self._camera_fail_streak - 1, 3)))
        self._camera_next_retry_ts = time.time() + self._camera_retry_interval

    def _fallback_demo(self) -> None:
        if self._frame_count > 0:
            return
        # 摄像头还在打开（CSI 初始化 2s+ / USB 首帧慢）就先再等一轮，别把还在启动的线程停掉。
        # 只有系统明确判定“没有摄像头”才较快切演示；否则给 30s，避免后台重启/模型加载时误杀。
        camera = self._camera
        if camera is not None and camera.isRunning():
            detected = getattr(camera, 'detected', None)
            limit = 4 if detected is False else 20
            self._demo_waits = getattr(self, '_demo_waits', 0) + 1
            if self._demo_waits <= limit:
                self._demo_fallback.start(1500)
                return
            print(f'[camera] 等待首帧超时（{limit * 1.5:.0f}s），切换演示流', flush=True)
        if camera is not None:
            camera.stop()
        self._start_demo()

    def _on_camera_status(self, text: str, ok) -> None:
        sender = self.sender()
        if sender is self._demo:
            self._on_demo_status(text, ok)
            return
        # 已经被回收/替换的旧采集线程迟到状态一律忽略，不能覆盖新线程或演示状态
        if sender is not None and sender is not self._camera:
            return
        if self._suspended or self._deep_standby_camera_stopped:
            # 管理台/深待机已经主动释放摄像头，停止/中断信号不应再触发演示流兜底
            return
        if sender is self._camera and self._demo is not None and not ok and '停止' in text:
            return
        if ok and sender is self._camera:
            # 把实际打开的后端写进快照元数据：配置 auto 时实际可能是 CSI，
            # 不能一直对外报 USB #0，否则云端“应用机位”会拿错当前机位。
            info = getattr(sender, 'info', None)
            if info is not None:
                actual = 'csi' if getattr(info, 'backend', '') == 'csi' else 'usb'
                index = 0 if actual == 'csi' else int(getattr(sender, 'index', 0))
                if self._live_feed is not None:
                    self._live_feed.set_camera(actual, index)
                    self._live_feed.set_mode('live')
                self._camera_key = (actual, index)
                self._last_live_camera_key = (actual, index)
            self._camera_fail_streak = 0
            self._camera_retry_interval = self._camera_retry_base
            print(f'[camera] OK {text}', flush=True)
            if self._demo is None:
                self.view.set_camera_status(text, 'ok')
                if self.console is not None:
                    self.console.set_camera_status(text, 'ok')
                if self._loading is not None:
                    self._set_loading_status('摄像头已连接，正在获取画面…')
            # 若演示还在垫场，保持演示不闪屏，等 _on_frame 第一帧真实画面到达再撤演示
            return

        # not ok：采集线程报错/中断
        if sender is self._camera or sender is None:
            print(f'[camera] FAIL {text}', flush=True)
        if self._demo is not None:
            # 演示仍在垫场：只清理失败的后台尝试并安排退避重试，屏幕继续平滑显示演示
            if self._camera is not None and (sender is self._camera or sender is None):
                self._stop_camera_worker(0)
            detected = getattr(sender, 'detected', None) if sender is not None else None
            state = 'idle' if detected is False else 'warn'
            self.view.set_camera_status('未连接摄像头 · 演示画面（自动重试）', state)
            self.view.set_guide('未连接摄像头 · 当前为演示画面', 'warn')
            self._schedule_camera_retry_backoff()
            if self._loading is not None:
                self._set_loading_status('未检测到摄像头 · 使用演示画面')
                QTimer.singleShot(700, self._finish_loading)
            return

        detected = getattr(sender, 'detected', None) if sender is not None else None
        state = 'idle' if detected is False else 'warn'
        self.view.set_camera_status(text, state)
        if self.console is not None:
            self.console.set_camera_status(text, state)
        if self._loading is not None:
            self._set_loading_status('正在连接摄像头…' if not ok and '连接' in text else text)
        if (not ok and sender is self._camera and time.time() >= self._deep_resume_grace_until
                and any(k in text for k in ('不可用', '中断', '异常'))):
            self._demo_kick.start(200)

    def _on_engine_status(self, text: str, ok: bool) -> None:
        self.view.set_engine_status(text, ok)
        if self.console is not None:
            self.console.set_engine_status(text, ok)
        if self._loading is not None and not ok:
            self._set_loading_status(text)
        elif self._loading is not None and ok:
            self._set_loading_status('人脸引擎就绪，正在等待画面…')

    def _on_frame(self, frame: np.ndarray) -> None:
        sender = self.sender()
        if sender is not None and sender is not self._camera:
            # 忽略已回收旧摄像头线程迟到的排队帧
            return
        if self._shutting_down or self._suspended or self._deep_standby_camera_stopped:
            # 管理台/录入弹窗/深待机期间主采集线程已经释放；残留的排队帧也不能再画检测界面
            return
        if self._demo is not None:
            # 第一帧真实摄像头画面到达：此刻才撤演示，状态转绿、引导恢复“请正对屏幕”
            self._stop_demo_worker(600)
            self._camera_fail_streak = 0
            self._camera_retry_interval = self._camera_retry_base
            self.view.set_camera_status('摄像头已连接', 'ok')
            if self.console is not None:
                self.console.set_camera_status('摄像头已连接', 'ok')
            self.view.reset_result()
            if self._live_feed is not None:
                self._live_feed.set_mode('live')
            print('[camera] 真实摄像头画面已恢复，退出演示流', flush=True)
        self._frame_count += 1
        self._seq += 1
        seq = self._seq
        self._last_frame = frame
        # 浅待机时全屏不透明屏保层盖在最上方，底层 view/console 画面刷新完全不可见：
        # 跳过逐帧 BGR->QImage/QPixmap 转换与重绘（树莓派主线程 CPU 大头），
        # 摄像头抓帧、跟踪、低频活体/人脸唤醒与 Web 实时流照常运行；唤醒后下一帧立即恢复绘制。
        in_light_standby = bool(
            self._standby_sm is not None and self._standby_sm.active
            and not self._deep_standby_camera_stopped)
        if not in_light_standby:
            self.view.set_frame(frame)
        if self._live_feed is not None:
            self._live_feed.publish(frame)
        # 跟踪在独立线程：浅待机屏保盖住画面且不画框，暂停投递减少空转；唤醒后下一帧立即恢复
        if not self._suspended and self._tracker is not None and not in_light_standby:
            self._tracker.push(frame, seq, time.time())
        if self._loading is not None:
            self._set_loading_status('画面已就绪')
            QTimer.singleShot(180, self._finish_loading)
        if self.console is not None and not in_light_standby and self.console.isVisible() and self._frame_count % 3 == 0:
            self.console.set_frame(frame)
        # 推理只负责“是谁/活体”，队列只有 1 格，旧帧自动丢
        if not self._suspended and self._inference is not None:
            self._inference.submit(frame, seq, time.time())

    def _on_tracked(self, box, seq: int, ts: float) -> None:
        """跟踪线程的输出：只接受比已画过的更新的帧，避免回跳。"""
        if self._shutting_down or self._suspended or self._deep_standby_camera_stopped:
            return
        if int(seq) < self._last_box_seq:
            return
        self._last_box_seq = int(seq)
        if box:
            self._last_box_ts = time.time()
            self._last_box = list(box)
            if not (self._standby_sm is not None and self._standby_sm.active):
                self.view.set_detection(box)
        else:
            self._last_box = None
            if time.time() - self._last_result_ts > 1.5 and not (
                    self._standby_sm is not None and self._standby_sm.active):
                self.view.set_detection(None)

    def _probe_cloud(self) -> None:
        """云边灯：按 AdminConsole 的云端地址探测，区分未启用/不可达/未绑定/已连接。"""
        if getattr(self, 'preview', False) or getattr(self, '_shutting_down', False):
            return
        from sideUI.cloud_sync import CloudSyncClient

        client = CloudSyncClient(self.config)
        if not client.enabled():
            self.cloudProbe.emit('idle', '云端同步未启用')
            return

        def job() -> None:
            try:
                state, note = client.probe(timeout=3)
            except Exception as exc:  # noqa: BLE001
                state, note = 'danger', f'云端不可达（{exc}）'
            self.cloudProbe.emit(state, note)

        import threading
        threading.Thread(target=job, name='cloud-probe', daemon=True).start()

    def _on_cloud_status(self, state: str, note: str) -> None:
        if getattr(self, 'view', None) is not None:
            self.view.set_cloud_status(note, state)
        if getattr(self, '_cloud_note', None) != note:
            self._cloud_note = note
            print(f'[cloud] {state} · {note}', flush=True)

    def _box_iou(self, bbox) -> float:
        a = self._last_box
        if not a or not bbox:
            return 0.0
        ax1, ay1, ax2, ay2 = [float(v) for v in a[:4]]
        bx1, by1, bx2, by2 = [float(v) for v in bbox[:4]]
        ix1, iy1 = max(ax1, bx1), max(ay1, by1)
        ix2, iy2 = min(ax2, bx2), min(ay2, by2)
        inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
        union = max(1e-6, (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter)
        return inter / union

    def _on_result(self, result: FaceResult) -> None:
        if self._suspended or self._deep_standby_camera_stopped:
            return
        now = time.time()
        # 浅待机屏保：只负责「有人靠近 → 唤醒回检测界面」，屏保期间绝不打卡/开门
        if self._standby_sm is not None and self._standby_sm.active:
            age = abs(now - float(getattr(result, 'ts', 0.0) or now))
            if result.faces > 0 and age < 2.5 and (now - self._standby_entered_ts) >= 1.2:
                if now - self._standby_last_face_ts >= 0.35:
                    self._standby_face_hits += 1
                    self._standby_last_face_ts = now
                if self._standby_face_hits >= 2:
                    self._exit_standby('检测到人脸自动唤醒')
            else:
                self._standby_face_hits = 0
            return
        self._last_result_ts = now
        if result.bbox:
            # 几何只由跟踪线程决定：推理结果最多在“框已经丢了”时补种一次，
            # 而且必须足够新鲜（旧帧的框会把跟得好好的框拽到别处，表现为乱飘）。
            age = max(0.0, now - float(result.ts))
            if not self._tracker.active and age < 0.35:
                self._tracker.reseed(result.bbox)
                print(f'[track] 用推理结果补种模板 age={age*1000:.0f}ms', flush=True)
        else:
            if result.faces == 0 and not self._tracker.active:
                self._tracker.clear()
                self.view.set_detection(None)
        if result.reason == '人脸引擎未加载':
            self.view.set_engine_status('人脸引擎未加载（可继续本机记录）', False)
            return
        if result.faces == 0:
            return
        if self._standby_sm is not None:
            self._standby_sm.touch(now)
        # 多因子会话弹窗打开期间，忽略背景人脸扫描，避免打断当前会话或并发开门
        if self._mfa_dialog is not None:
            return
        key = result.name or result.reason or 'unknown'
        cooldown = self.config.get_float('Kiosk', 'cooldown', 3.0)
        shown = now - self._last_emit.get(key, 0.0) >= cooldown
        if shown:
            self._last_emit[key] = now

        # 黑名单与设备范围前置门禁：命中即拒绝，绝不进入 MFA 放行、考勤打卡或硬件开锁
        if result.name and not self._in_preview_dialog:
            gate_ok, gate_reason = self._subject_local_gate(result.name)
            if not gate_ok:
                if shown:
                    self.view.set_result(result.name, False, result.score, result.liveness,
                                         result.latency_ms, gate_reason)
                    from sideUI.kiosk.data import EdgeEvent
                    self._record_event(EdgeEvent(
                        ts=now, subject=result.name, modality=getattr(result, 'modality', 'face'),
                        score=result.score, liveness=result.liveness, passed=False,
                        device_id=self.config.get('Kiosk', 'device_id', ''),
                        detail=gate_reason))
                    self._refresh_stats()
                return

        # 多因子/组合策略路由：
        # - 仅含被动因子（人脸 / NFC / 指纹）的策略走主屏无感认证：不弹窗、不点按钮，
        #   按策略任意顺序采集自动判定；人脸只是其中一个因子时，在这里把人脸结果交给引擎。
        # - 含签名 / 声纹口令等必须交互因子的策略仍保留显式核验面板（兜底）。
        # - 未配置策略者继续走原人脸单因子流程。
        if result.name and result.passed and not self._in_preview_dialog:
            pol = self._effective_policy(result.name)
            if pol and pol.get('configured'):
                passive_expr = passive_policy_expr(pol)
                if passive_expr is not None:
                    if policy_needs_passive_factor(pol, 'face'):
                        if not shown:
                            return
                        self._seamless_face_result(result.name, result)
                    else:
                        # 纯指纹 / NFC+指纹 等不含人脸的组合：绝不凭人脸放行，只给温和指引
                        if shown:
                            self._show_seamless_policy_hint(result.name, pol)
                    return
                non_face_factors = [f for f in pol['factors'] if f != 'face']
                if non_face_factors:
                    if not shown:
                        return
                    if 'face' in pol['factors']:
                        # 策略含人脸：刷脸已通过人脸这一项，继续完成其余非人脸因子
                        pre = {'face': {'factor': 'face', 'label': '人脸', 'state': 'pass',
                                        'passed': True, 'score': float(result.score),
                                        'threshold': 0.0, 'reason': '主屏人脸识别已通过'}}
                        self._start_mfa_session(result.name, pre_results=pre)
                    else:
                        # 纯非人脸因子策略：绝不凭人脸放行，仅给出温和指引（不写拒绝流水）
                        self.view.set_result(result.name, False, result.score, result.liveness,
                                             result.latency_ms, '该人员需使用非人脸方式核验，请点下方「其他核验」')
                    return

        # 考勤模式：识别通过后先算打卡结论，再决定是否开闸
        if self.purpose == 'attendance' and result.passed and result.name:
            if not shown:
                return
            punch = self.attendance.punch(result.name, now)
            self.view.show_attendance(result.name, punch)
            if punch.kind != 'too_early':
                from sideUI.kiosk.data import EdgeEvent
                self._record_event(EdgeEvent(
                    ts=now, subject=result.name, modality=getattr(result, 'modality', 'face'),
                    score=result.score, liveness=result.liveness, passed=True,
                    device_id=self.config.get('Kiosk', 'device_id', ''),
                    detail=f'考勤 {punch.title}：{punch.subtitle}'))
                self._refresh_stats()
            if punch.unlock and self.hardware is not None:
                try:
                    self.hardware.unlock()
                except Exception:
                    pass
            return

        self.view.set_result(result.name, result.passed, result.score,
                             result.liveness, result.latency_ms, result.reason)
        if shown and (result.passed or result.name or result.liveness < 0.55):
            from sideUI.kiosk.data import EdgeEvent
            self._record_event(EdgeEvent(
                ts=now, subject=result.name or '未注册人员',
                modality=getattr(result, 'modality', 'face'),
                score=result.score, liveness=result.liveness, passed=result.passed,
                device_id=self.config.get('Kiosk', 'device_id', ''),
                detail=result.reason or f'活体 {result.liveness:.2f}'))
            self._refresh_stats()
            if result.passed and self.hardware is not None:
                try:
                    self.hardware.unlock()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # 用途切换：门禁 / 考勤
    # ------------------------------------------------------------------
    def set_purpose(self, purpose: str) -> None:
        purpose = 'attendance' if purpose == 'attendance' else 'access'
        if purpose == self.purpose:
            if self.console is not None:
                self.console.refresh()
            return
        self.purpose = purpose
        self.config.set('Terminal', 'purpose', purpose)
        if self.view is not None:
            self.view.reset_result()
            self.view.set_purpose(purpose)
        self._refresh_stats()
        self._tick_clock()
        if self.console is not None:
            self.console.refresh()
        self.toast_message('已切换为考勤模式' if purpose == 'attendance'
                           else '已切换为门禁模式', 'ok')

    # ------------------------------------------------------------------
    # 主题与状态
    # ------------------------------------------------------------------
    def _apply_theme(self, key: str, persist: bool = True) -> None:
        self._theme.apply(key)
        if persist:
            self.config.set('UI', 'theme', key)
            self.toast_message(f'已切换主题：{THEME_MANAGER.current.name}', 'info')
        if self.view is not None:
            self.view.update()
        if self.console is not None:
            self.console.refresh()

    def _on_subjects_changed(self) -> None:
        if self._inference is not None:
            self._inference.refresh_gallery()
        if getattr(self, 'mfa_pill', None) is not None:
            self.mfa_pill.setVisible(self._has_manual_verify_policies())
            self._place_overlays()
        self.view.camera.set_mirror(self.config.get_bool('Terminal', 'mirror', False))
        if not self.preview and not self._shutting_down:
            QTimer.singleShot(0, self._seamless_tick)

    # ------------------------------------------------------------------
    # 多因子策略与浅待机
    # ------------------------------------------------------------------
    def _policy_store_obj(self):
        if self._policy_store is None:
            from biometrics.mfa import PolicyStore
            self._policy_store = PolicyStore(self.repo.bio_store)
        return self._policy_store

    def _subject_local_gate(self, name: str):
        """返回 (是否允许在本机放行, 拒绝原因)，带 1 秒短缓存避免每帧查询。"""
        now = time.time()
        cache = getattr(self, '_local_gate_cache', None)
        if cache is None:
            cache = {}
            self._local_gate_cache = cache
        repo_v = getattr(getattr(self, 'repo', None), '_faces_version', None)
        if repo_v is not None and cache.get('__v__') != repo_v:
            cache.clear()
            cache['__v__'] = repo_v
        hit = cache.get(name)
        if hit and now - hit[0] < 0.5:
            return bool(hit[1]), hit[2]
        try:
            repo = getattr(self, 'repo', None)
            if repo is not None and callable(getattr(repo, 'subject_device_allowed', None)):
                res = repo.subject_device_allowed(name)
            else:
                from biometrics.device_scope import is_blacklisted_subject
                bl = is_blacklisted_subject(name, config_manager=self.config)
                res = (not bl, '黑名单人员，禁止通行' if bl else '')
        except Exception as exc:
            res = (False, f'通行权限状态读取异常，拒绝放行（{exc}）')
        cache[name] = (now, bool(res[0]), str(res[1] or ''))
        if len(cache) > 1024:
            cache.clear()
        return bool(res[0]), str(res[1] or '')

    def _effective_policy(self, subject: str) -> Optional[Dict]:
        try:
            return self._policy_store_obj().effective(subject)
        except Exception:
            return None

    def _has_nonface_policies(self) -> bool:
        try:
            for p in self._policy_store_obj().list_all():
                if p.get('enabled') and any(f != 'face' for f in (p.get('factors') or [])):
                    return True
        except Exception:
            return False
        return False

    def _has_manual_verify_policies(self) -> bool:
        """是否存在必须人工到屏操作的因子（签名 / 声纹口令）。

        仅含 face / fingerprint / nfc 的策略（单一或任意嵌套组合）已全部由主屏无感认证
        自动采集判定，不应再显示「其他核验」按钮；只有含签名 / 声纹口令等无法被动采集
        因子的策略才保留显式核验入口作为兜底。
        """
        try:
            for p in self._policy_store_obj().list_all():
                if not p.get('enabled') or not p.get('factors'):
                    continue
                if any(policy_needs_passive_factor(p, f) for f in ACTIVE_FACTORS):
                    return True
        except Exception:
            return False
        return False

    def _get_bio_service(self):
        if self._bio_service is None:
            from .mfa_widgets import get_bio_service
            self._bio_service = get_bio_service(self.repo.bio_store, self.config)
        return self._bio_service

    # ------------------------------------------------------------------
    # 主屏无感认证：按策略自动采集人脸 / NFC / 指纹，任意顺序自动判定放行
    # ------------------------------------------------------------------
    def _init_seamless_auth(self) -> None:
        if self.preview or self._shutting_down:
            return
        try:
            self.passiveNfcSecret.connect(self._on_passive_nfc_secret)
        except Exception:
            pass
        self._seamless_timer = QTimer(self)
        self._seamless_timer.setInterval(900)
        self._seamless_timer.timeout.connect(self._seamless_tick)
        self._seamless_timer.start()
        QTimer.singleShot(1200, self._seamless_tick)

    def _get_seamless_engine(self) -> SeamlessAuthEngine:
        if self._seamless_engine is None:
            self._seamless_engine = SeamlessAuthEngine(
                self.repo.bio_store, self._get_bio_service(),
                self._policy_store_obj(), self.config,
            )
        return self._seamless_engine

    def _stack_is_main(self) -> bool:
        try:
            return self.stack.currentWidget() is self.view
        except Exception:
            return True

    def _seamless_can_accept(self) -> bool:
        if self.preview or self._shutting_down or self._suspended or self._mfa_dialog is not None:
            return False
        if getattr(self, '_in_preview_dialog', False):
            return False
        if getattr(self, '_loading', None) is not None:
            return False
        return self._stack_is_main()

    def _seamless_watchers_allowed(self) -> bool:
        if not self._seamless_can_accept():
            return False
        # 深待机（LD2410 无人）会释放摄像头等资源，无感监听也一并暂停，唤醒后下一个 tick 自动恢复
        if getattr(self, '_deep_standby_camera_stopped', False):
            return False
        return True

    def _seamless_policies_needing(self, factor: str) -> bool:
        try:
            for p in self._policy_store_obj().list_all():
                if not p.get('enabled'):
                    continue
                if passive_policy_expr(p) is None:
                    continue
                if policy_needs_passive_factor(p, factor):
                    return True
        except Exception:
            return False
        return False

    def _seamless_set_override(self, text: str, tone: str = 'idle', ms: int = 2600) -> None:
        self._seamless_override_text = str(text or '')
        self._seamless_override_tone = tone
        self._seamless_override_until = time.time() + max(0.2, ms / 1000.0)
        self._seamless_guide_was_active = True
        if self.view is not None and self._seamless_override_text:
            try:
                self.view.set_guide(self._seamless_override_text, tone)
            except Exception:
                pass

    def _seamless_refresh_guide(self, now: float) -> None:
        if self.view is None:
            return
        if now < self._seamless_override_until:
            try:
                self.view.set_guide(self._seamless_override_text, self._seamless_override_tone)
            except Exception:
                pass
            self._seamless_guide_was_active = True
            return
        if self._seamless_override_text:
            self._seamless_override_text = ''
            self._seamless_override_tone = 'idle'
        engine = self._seamless_engine
        prog = engine.current_progress() if engine is not None else {}
        if prog and prog.get('subject') and engine.state.active:
            show = prog.get('last_passed') is not False
            tone = 'idle' if show else 'warn'
            guide = str(prog.get('guide') or '请按策略完成核验')
            try:
                self.view.set_guide(guide, tone)
            except Exception:
                pass
            self._seamless_guide_was_active = True
            return
        if self._seamless_guide_was_active:
            self._seamless_guide_was_active = False
            if self._seamless_can_accept():
                sb = self._standby_sm
                if sb is None or not sb.active:
                    try:
                        self.view.reset_result()
                    except Exception:
                        pass

    def _seamless_tick(self) -> None:
        if self._shutting_down or self.preview:
            return
        engine = self._seamless_engine
        if engine is not None:
            try:
                if engine.expire_if_needed():
                    print('[seamless] 组合核验超时，已清空半截因子', flush=True)
            except Exception:
                pass
        self._seamless_sync_watchers()
        self._refresh_mfa_pill_visibility()
        self._seamless_refresh_guide(time.time())

    def _refresh_mfa_pill_visibility(self) -> None:
        pill = getattr(self, 'mfa_pill', None)
        if pill is None:
            return
        try:
            want = bool(self._has_manual_verify_policies()) and not self.preview
            if bool(pill.isVisible()) != want:
                pill.setVisible(want)
                self._place_overlays()
        except Exception:
            pass

    # ---- 被动采集器进程/线程管理 ----
    def _seamless_sync_watchers(self) -> None:
        allowed = self._seamless_watchers_allowed()
        need_fp = allowed and self._seamless_policies_needing('fingerprint')
        if need_fp:
            if self._seamless_fp_thread is None and time.monotonic() >= self._seamless_fp_next_try:
                self._start_fp_watch()
        elif self._seamless_fp_thread is not None:
            self._stop_fp_watch()

        need_nfc = allowed and self._seamless_policies_needing('nfc')
        if need_nfc:
            if self._seamless_nfc_thread is None:
                nowm = time.monotonic()
                if nowm >= self._seamless_nfc_next_probe:
                    self._seamless_nfc_next_probe = nowm + 6.0
                    self._seamless_ensure_nfc_poll()
        else:
            if self._seamless_nfc_thread is not None:
                self._stop_nfc_watch()
            self._seamless_nfc_next_probe = 0.0

    def _fingerprint_watch_args(self):
        if str(os.environ.get('CAOS_DISABLE_SEAMLESS_FP_WATCH', '')).strip() == '1':
            return None, '已禁用主屏指纹常驻监听'
        try:
            from biometrics.fingerprint_collectors import registry as reg
            act = reg.resolve_active(force=True)
        except Exception as exc:  # noqa: BLE001
            return None, f'采集器探测异常：{exc}'
        if not act.get('ok'):
            return None, str(act.get('reason') or '未检测到可用的指纹采集器')
        coll = dict(act.get('collector') or {})
        did = str(act.get('driver_id') or coll.get('driver_id') or '')
        if did != 'zkteco_live20r':
            name = coll.get('name') or did or '未知采集器'
            return None, f'当前采集器（{name}）暂不支持主屏常驻无感监听；请更换受支持的指纹采集器（如 Live 20R）'
        args = []
        key = str(coll.get('device_key') or '')
        serial = ''
        if key.startswith('usb:'):
            serial = key[4:]
        elif key.startswith('pnp:'):
            tail = key.split('\\')[-1]
            if len(tail) >= 4 and '&' not in tail:
                serial = tail
        if serial:
            args += ['--serial', serial]
        else:
            params = dict(coll.get('params') or {})
            try:
                idx = int(params.get('device_index', 0))
            except (TypeError, ValueError):
                idx = 0
            args += ['--index', str(max(0, min(7, idx)))]
        mode = str((coll.get('params') or {}).get('capture_mode', '0') or '0')
        if mode not in ('', '0'):
            args += ['--mode', mode]
        try:
            from biometrics.fingerprint_perf import fetch_watch_release_sec
            rel = float(fetch_watch_release_sec(self.config))
        except Exception:
            rel = 0.5
        args += ['--release-sec', f'{max(0.0, min(10.0, rel)):.2f}']
        return args, ''

    def _start_fp_watch(self) -> None:
        if self._seamless_fp_thread is not None:
            return
        extra, reason = self._fingerprint_watch_args()
        if extra is None:
            self._seamless_fp_next_try = time.monotonic() + 15.0
            self._notify_fp_watch_error(reason)
            return
        try:
            th = FingerprintWatchThread(extra_args=extra)
            th.capture_ready.connect(self._on_passive_fp_capture)
            th.watch_error.connect(self._on_fp_watch_error)
            self._seamless_fp_thread = th
            th.start()
        except Exception as exc:  # noqa: BLE001
            self._seamless_fp_thread = None
            self._seamless_fp_next_try = time.monotonic() + 10.0
            self._notify_fp_watch_error(f'启动异常：{exc}')

    def _stop_fp_watch(self) -> None:
        th = self._seamless_fp_thread
        self._seamless_fp_thread = None
        self._seamless_fp_busy = False
        if th is None:
            return
        for name in ('capture_ready', 'watch_error'):
            try:
                getattr(th, name).disconnect()
            except Exception:
                pass
        try:
            th.stop()
            th.wait(2500)
            th.deleteLater()
        except Exception:
            pass

    def _notify_fp_watch_error(self, msg: str) -> None:
        msg = str(msg or '指纹监听不可用')
        now = time.time()
        if msg == self._seamless_fp_last_err and now - self._seamless_fp_err_notice_ts < 120.0:
            return
        self._seamless_fp_last_err = msg
        self._seamless_fp_err_notice_ts = now
        print(f'[seamless] 指纹无感监听未就绪：{msg}', flush=True)
        try:
            self.toast_message(f'指纹无感监听未就绪：{msg}', 'warn')
        except Exception:
            pass

    def _on_fp_watch_error(self, msg: str) -> None:
        sender = None
        try:
            sender = self.sender()
        except Exception:
            sender = None
        if sender is not None and sender is not self._seamless_fp_thread:
            return
        th = self._seamless_fp_thread
        self._seamless_fp_thread = None
        self._seamless_fp_busy = False
        if th is not None:
            for name in ('capture_ready', 'watch_error'):
                try:
                    getattr(th, name).disconnect()
                except Exception:
                    pass
            try:
                th.stop()
                th.wait(1500)
                th.deleteLater()
            except Exception:
                pass
        self._seamless_fp_next_try = time.monotonic() + 12.0
        self._notify_fp_watch_error(str(msg or '指纹监听退出'))

    def _seamless_ensure_nfc_poll(self) -> None:
        if self._seamless_nfc_thread is not None:
            return
        try:
            from biometrics import nfc_reader as _nr
            probe = _nr.probe_nfc_cached(self.config, ttl=5.0) or {}
            if not probe.get('ok'):
                return  # 没有 PC/SC/PN532 自动读卡器：免驱 HID 键盘读卡器由 eventFilter 解码
        except Exception:
            return
        try:
            th = NfcPollThread(self.config)
            th.uid_read.connect(self._on_passive_nfc_uid)
            self._seamless_nfc_thread = th
            th.start()
        except Exception as exc:  # noqa: BLE001
            self._seamless_nfc_thread = None
            print(f'[seamless] NFC 自动读卡轮询启动失败：{exc}', flush=True)

    def _stop_nfc_watch(self) -> None:
        th = self._seamless_nfc_thread
        self._seamless_nfc_thread = None
        if th is None:
            return
        try:
            th.uid_read.disconnect()
        except Exception:
            pass
        try:
            th.stop()
            th.wait(3000)
            th.deleteLater()
        except Exception:
            pass

    # ---- 指纹事件：1:N 识别主体 → 策略评估 ----
    def _on_passive_fp_capture(self, payload: object) -> None:
        if not self._seamless_can_accept():
            return
        try:
            sender = self.sender()
        except Exception:
            sender = None
        if sender is not None and sender is not self._seamless_fp_thread:
            return
        data = payload if isinstance(payload, dict) else {}
        try:
            w, h = int(data.get('width') or 0), int(data.get('height') or 0)
            raw = data.get('raw') or b''
            if w <= 0 or h <= 0 or len(raw) != w * h:
                return
            img = np.frombuffer(raw, dtype=np.uint8).reshape((h, w)).copy()
        except Exception:
            return
        # 浅待机时用户按下指纹就立即退出屏保并显示核验反馈，无需等 1:N 比对结束
        self._exit_standby('检测到指纹按压')
        if getattr(self, '_seamless_fp_busy', False):
            return
        self._seamless_set_override('检测到指纹，正在核验…', 'idle', 2600)
        self._seamless_fp_busy = True
        service = self._get_bio_service()

        def _match():
            from biometrics.types import BioSample
            sdk_b64 = str(data.get('template_b64') or '').strip()
            sample = BioSample.image(img, sdk_template_b64=sdk_b64) if sdk_b64 else BioSample.image(img)
            return service.verify_1n('fingerprint', sample, require_liveness=False)

        def _done(res):
            self._seamless_fp_busy = False
            self._on_passive_fp_match(res)

        def _err(msg):
            self._seamless_fp_busy = False
            if self._seamless_can_accept():
                self._seamless_set_override(f'指纹核验异常：{msg}', 'warn', 3000)

        try:
            try:
                from biometrics.fingerprint_perf import load_perf_config
                fp_prio = (getattr(QThreadPool, 'HighPriority', None)
                           if bool(load_perf_config(self.config).get('fingerprint_task_priority', True)) else None)
            except Exception:
                fp_prio = None
            run_task(self._pool, _match, _done, _err, priority=fp_prio)
        except Exception as exc:  # noqa: BLE001
            self._seamless_fp_busy = False
            self._seamless_set_override(f'指纹核验异常：{exc}', 'warn', 3000)

    def _on_passive_fp_match(self, res: object) -> None:
        if not self._seamless_can_accept():
            return
        data = res if isinstance(res, dict) else {}
        match = data.get('match') if isinstance(data.get('match'), dict) else {}
        subject = str(match.get('subject') or '').strip()
        if not data.get('passed') or not subject:
            if match and subject:
                # 1:N 找到最相似的人但未过阈值：按未匹配处理，不建立/污染任何人的会话
                self._seamless_set_override('指纹未匹配，请重新按压已录入的手指', 'warn', 2600)
            else:
                self._seamless_set_override('指纹未匹配，请重新按压已录入的手指', 'warn', 2600)
            return
        factor_result = {
            'factor': 'fingerprint', 'label': '指纹', 'state': 'pass', 'passed': True,
            'score': float(match.get('score') or 0.0),
            'threshold': float(match.get('threshold') or 0.0),
            'quality': float(match.get('quality') or 0.0),
            'reason': '主屏指纹匹配通过',
            'details': match.get('details') if isinstance(match.get('details'), dict) else {},
        }
        self._exit_standby('检测到指纹')
        try:
            out = self._get_seamless_engine().submit_factor(subject, 'fingerprint', factor_result)
        except Exception as exc:  # noqa: BLE001
            print(f'[seamless] 指纹判定异常：{exc}', flush=True)
            return
        self._handle_seamless_result(out)

    # ---- NFC 事件：免驱 HID 刷卡 / PC-SC 自动轮询 / 加密卡扇区读取 ----
    def _on_passive_nfc_uid(self, uid: object, source: str = 'pcsc') -> None:
        if not self._seamless_can_accept():
            return
        self._exit_standby('检测到 NFC 刷卡')
        try:
            from biometrics import nfc as nfc_mod
            norm = nfc_mod.normalize_uid(str(uid or ''))
            owners = nfc_mod.card_owner_subjects(self.repo.bio_store, norm)
        except Exception:
            return
        candidates = []
        for owner in owners:
            try:
                pol = self._effective_policy(owner)
            except Exception:
                pol = None
            expr = passive_policy_expr(pol)
            if expr is not None and policy_needs_passive_factor(pol, 'nfc'):
                candidates.append((owner, pol))
        if not candidates:
            return
        owner, _pol = candidates[0]
        encrypted = False
        try:
            cards = nfc_mod.list_nfc_cards(self.repo.bio_store, owner)
            encrypted = any(str(c.get('security_mode') or '') == 'sector_hmac' for c in (cards or []))
        except Exception:
            encrypted = False
        if not encrypted:
            self._submit_passive_nfc(owner, norm, None)
            return
        if str(source) == 'hid':
            self._seamless_set_override('该 NFC 卡为加密卡，请用本机 PC/SC 读卡器贴卡核验', 'warn', 3200)
            return
        nowm = time.monotonic()
        if nowm - float(getattr(self, '_passive_nfc_secret_ts', 0.0) or 0.0) < 2.0:
            return
        self._passive_nfc_secret_ts = nowm
        self._seamless_set_override('检测到加密卡，正在读取卡内密钥…', 'warn', 2500)

        def _worker(owner_name=owner, uid_hex=norm):
            try:
                from biometrics import nfc_crypto
                r = nfc_crypto.read_live_card_secret(self.config, timeout_sec=5.0)
            except Exception as exc:  # noqa: BLE001
                r = {'ok': False, 'error': str(exc)}
            sec = r.pop('card_secret', None) if isinstance(r, dict) else None
            r_uid = str((r or {}).get('uid') or '')
            try:
                self.passiveNfcSecret.emit({
                    'owner': owner_name, 'uid': uid_hex, 'read_uid': r_uid,
                    'ok': bool((r or {}).get('ok')) and sec is not None,
                    'secret': sec, 'error': str((r or {}).get('error') or ''),
                })
            except Exception:
                sec = None

        threading.Thread(target=_worker, daemon=True, name='seamless-nfc-sector').start()

    def _on_passive_nfc_secret(self, payload: object) -> None:
        data = payload if isinstance(payload, dict) else {}
        sec = data.get('secret')
        owner = str(data.get('owner') or '')
        uid = str(data.get('uid') or '')
        try:
            if not self._seamless_can_accept():
                return
            if not data.get('ok') or not isinstance(sec, (bytes, bytearray)) or not owner:
                self._seamless_set_override(f"加密卡读取失败：{data.get('error') or '请重试'}", 'warn', 3200)
                return
            try:
                from biometrics import nfc as nfc_mod
                read_uid = nfc_mod.normalize_uid(str(data.get('read_uid') or ''))
                want_uid = nfc_mod.normalize_uid(uid)
            except Exception:
                read_uid, want_uid = '', ''
            if read_uid and want_uid and read_uid != want_uid:
                self._seamless_set_override('加密卡读取到的卡号与刚才不一致，请保持卡片贴稳重试', 'warn', 3200)
                return
            self._submit_passive_nfc(owner, uid, bytes(sec))
        finally:
            sec = None
            if isinstance(payload, dict):
                try:
                    payload['secret'] = None
                except Exception:
                    pass

    def _submit_passive_nfc(self, subject: str, uid: str, secret: Optional[bytes]) -> None:
        if not self._seamless_can_accept():
            return
        try:
            from biometrics import nfc as nfc_mod
            from biometrics.types import BioSample
            sample = BioSample('nfc', {'uid': nfc_mod.normalize_uid(uid)})
            out = self._get_seamless_engine().submit_sample(
                subject, 'nfc', sample, nfc_live_secret=secret)
        except Exception as exc:  # noqa: BLE001
            print(f'[seamless] NFC 判定异常：{exc}', flush=True)
            return
        finally:
            secret = None
        if out.get('action') == 'ignore':
            return
        if out.get('action') == 'grant':
            self._handle_seamless_result(out)
            return
        if out.get('factor_passed') is False:
            # 加密卡仅靠 UID 或 UID 不匹配等：给出具体失败原因（不记拒绝流水，允许重试）
            ev = out.get('evaluation') or {}
            reason = str(out.get('reason') or '')
            if '加密卡' in reason or '扇区' in reason or '密钥' in reason:
                self._seamless_set_override('该 NFC 卡为加密卡，需用 PC/SC 读卡器读取卡内密钥后再贴卡', 'warn', 3600)
        self._handle_seamless_result(out)

    # ---- 统一处理引擎结果 ----
    def _handle_seamless_result(self, payload: object) -> None:
        data = payload if isinstance(payload, dict) else {}
        action = str(data.get('action') or 'ignore')
        if action == 'ignore':
            return
        if action == 'grant':
            subject = str(data.get('subject') or '')
            if not subject:
                return
            self._exit_standby('组合认证通过')
            self._seamless_override_text = ''
            self._seamless_override_until = 0.0
            self._seamless_guide_was_active = False
            self._grant_mfa_pass({
                'subject': subject,
                'summary': str(data.get('summary') or '组合认证'),
                'score': float(data.get('score') or 1.0),
                'results': data.get('results') or {},
            })
            return
        if action in ('progress', 'failed'):
            self._exit_standby('继续组合核验')
            try:
                self.view.reset_result()
            except Exception:
                pass
            guide = str(data.get('guide') or '请按策略完成核验')
            tone = 'idle' if data.get('factor_passed') else 'warn'
            try:
                self.view.set_guide(guide, tone)
            except Exception:
                pass
            self._seamless_guide_was_active = True

    def _seamless_face_result(self, subject: str, result: Any) -> bool:
        """主屏刷脸识别到已配置无感策略的人员：把「人脸已通过」交给无感引擎评估。"""
        if not self._seamless_can_accept():
            return False
        res = {
            'factor': 'face', 'label': '人脸', 'state': 'pass', 'passed': True,
            'score': float(getattr(result, 'score', 0.0) or 0.0),
            'threshold': 0.0, 'reason': '主屏人脸识别已通过',
        }
        try:
            out = self._get_seamless_engine().submit_factor(subject, 'face', res)
        except Exception as exc:  # noqa: BLE001
            print(f'[seamless] 人脸判定异常：{exc}', flush=True)
            return False
        if out.get('action') == 'ignore':
            return False
        self._handle_seamless_result(out)
        return True

    def _show_seamless_policy_hint(self, subject: str, pol: Dict) -> None:
        """未刷脸时（如纯指纹策略）识别到人员后只给温和指引，绝不放行。"""
        try:
            from biometrics.mfa import policy_expr, remaining_options, options_hint
            expr = passive_policy_expr(pol)
            if expr is None:
                return
            opts = remaining_options(expr, [])
            hint = options_hint(opts)
            if hint:
                self._seamless_set_override(f'{subject} · 请完成：{hint}', 'idle', 4200)
        except Exception:
            pass

    def _start_mfa_session(self, subject: str, pre_results: Optional[Dict] = None) -> bool:
        """打开主屏多因子会话弹窗（非阻塞 WindowModal，避免嵌套 exec 卡死后台定时器）。"""
        if self._mfa_dialog is not None or self._suspended:
            return False
        pol = self._effective_policy(subject)
        if not pol or not pol.get('configured'):
            return False
        # 结构安全底线：自由声纹 / 可仅凭 NFC 满足的脏策略在预通过直放与弹窗之前统一拒绝
        try:
            if pol.get('expr') is not None:
                struct_errs = self._policy_store_obj().validate(
                    enforce_live_drivers=False, expr=pol.get('expr'))
            else:
                rule_val = pol.get('rule') if pol.get('rule') in ('all', 'any') else 'all'
                struct_errs = self._policy_store_obj().validate(
                    list(pol.get('factors') or []), rule=rule_val, enforce_live_drivers=False)
        except Exception as exc:
            struct_errs = [str(exc)]
        if struct_errs:
            if self.view is not None:
                self.view.set_result(subject, False, 0.0, 1.0, 0,
                                     '认证策略包含已禁用组合，请联系管理员重新配置')
            self.toast_message('认证策略含禁用项，已拒绝放行：' + '；'.join(struct_errs), 'error')
            return False
        # 预通过因子已满足整个组合（嵌套表达式也按语义判断）时无需再弹窗
        from biometrics.mfa import FACTOR_MAP, policy_expr, expr_rule, eval_expr
        factors = [f for f in (pol.get('factors') or []) if f in FACTOR_MAP]
        try:
            expr_obj = policy_expr(pol)
            rule = expr_rule(expr_obj)
        except Exception:
            expr_obj, rule = None, 'all'
        pre_passed = {k for k, v in (pre_results or {}).items()
                      if k in factors and isinstance(v, dict) and v.get('passed')}
        pre_satisfied = False
        if factors and pre_passed:
            if expr_obj is not None:
                pre_satisfied = eval_expr(expr_obj, lambda f: f in pre_passed)
            else:
                pre_satisfied = (rule == 'any' or len(pre_passed) == len(set(factors)))
        if pre_satisfied:
            labels = ' + '.join(FACTOR_MAP.get(k, {}).get('label', k) for k in factors if k in pre_passed)
            self._exit_standby('会话内已通过所需多因子')
            self._grant_mfa_pass({
                'subject': subject, 'summary': labels, 'score': 1.0,
                'results': {k: (pre_results or {})[k] for k in pre_passed},
            })
            return True
        # 弹窗人工核验期间释放指纹常驻监听（Live 20R 为独占设备，否则弹窗内无法现场按压）
        self._stop_fp_watch()
        self._stop_nfc_watch()
        self._seamless_override_text = ''
        self._seamless_override_until = 0.0
        if self._seamless_engine is not None:
            self._seamless_engine.reset()
        self._exit_standby('开始多因子核验')
        from .mfa_widgets import MfaSessionDialog
        dlg = MfaSessionDialog(
            self, subject, self._get_bio_service(), self.repo.bio_store, self.config,
            pre_results=pre_results, timeout_sec=90.0,
            face_frame_provider=lambda: (self._last_frame.copy()
                                         if self._last_frame is not None else None),
        )
        dlg.verified.connect(self._on_mfa_verified)
        dlg.finished.connect(self._on_mfa_dialog_finished)
        self._mfa_dialog = dlg
        # 居中放在主窗口上方
        c = self.centralWidget().rect().center()
        dlg.move(c.x() - dlg.width() // 2, c.y() - dlg.height() // 2)
        dlg.open()
        dlg.raise_()
        return True

    def _on_mfa_dialog_finished(self, _code: int = 0) -> None:
        dlg = self._mfa_dialog
        self._mfa_dialog = None
        if self._standby_sm is not None:
            self._standby_sm.touch(time.time())
        if dlg is not None:
            dlg.deleteLater()
        if not self.preview and not self._shutting_down:
            self._seamless_fp_next_try = 0.0
            QTimer.singleShot(120, self._seamless_tick)

    def _on_mfa_verified(self, payload: object) -> None:
        data = dict(payload) if isinstance(payload, dict) else {}
        if not data.get('subject'):
            return
        # 延后到弹窗 accept/finished 清理完 _mfa_dialog 之后再执行放行
        QTimer.singleShot(0, lambda d=data: self._grant_mfa_pass(d))

    def _grant_mfa_pass(self, data: Dict) -> None:
        """多因子全部通过后，复用原考勤/门禁打卡、事件入库与硬件开锁链路（含去重冷却）。"""
        name = str(data.get('subject') or '')
        if not name or self._suspended:
            return
        now = time.time()
        gate_ok, gate_reason = self._subject_local_gate(name)
        if not gate_ok:
            cd = self.config.get_float('Kiosk', 'cooldown', 3.0)
            last_ts0 = float(self._last_emit.get(name, 0.0) or 0.0)
            self.view.set_result(name, False, float(data.get('score') or 0.0), 1.0, 0.0, gate_reason)
            if now - last_ts0 >= cd:
                from sideUI.kiosk.data import EdgeEvent
                self._record_event(EdgeEvent(
                    ts=now, subject=name, modality='mfa',
                    score=float(data.get('score') or 0.0), liveness=1.0, passed=False,
                    device_id=self.config.get('Kiosk', 'device_id', ''), detail=gate_reason))
                self._refresh_stats()
                self._last_emit[name] = now
            return
        cooldown = self.config.get_float('Kiosk', 'cooldown', 3.0)
        # 同人冷却窗口内不重复弹多因子/不重复打卡开门
        last_ts = float(self._last_emit.get(name, 0.0) or 0.0)
        summary = str(data.get('summary') or '多因子')
        score = float(data.get('score') or 1.0)
        device_id = self.config.get('Kiosk', 'device_id', '')
        if self.purpose == 'attendance':
            punch = self.attendance.punch(name, now)
            self.view.show_attendance(name, punch)
            if punch.kind != 'too_early':
                from sideUI.kiosk.data import EdgeEvent
                self._record_event(EdgeEvent(
                    ts=now, subject=name, modality='mfa',
                    score=score, liveness=1.0, passed=True, device_id=device_id,
                    detail=f'多因子考勤（{summary}）：{punch.title} {punch.subtitle}'))
                self._refresh_stats()
                self._last_emit[name] = now
            if punch.unlock and self.hardware is not None:
                try:
                    self.hardware.unlock()
                except Exception:
                    pass
            return

        self.view.set_result(name, True, score, 1.0, 0.0, f'多因子核验通过（{summary}）')
        from sideUI.kiosk.data import EdgeEvent
        self._record_event(EdgeEvent(
            ts=now, subject=name, modality='mfa',
            score=score, liveness=1.0, passed=True, device_id=device_id,
            detail=f'多因子核验通过：{summary}'))
        self._refresh_stats()
        self._last_emit[name] = max(now, last_ts)
        if self.hardware is not None:
            try:
                self.hardware.unlock()
            except Exception:
                pass

    def _open_other_verify(self) -> None:
        """纯非人脸因子（如仅签名/仅声纹）人员的显式入口：选人或唯一候选直接进入 1:1 核验。"""
        if self._suspended or self._mfa_dialog is not None:
            return
        self._exit_standby('打开其他核验')
        candidates = []
        try:
            for p in self._policy_store_obj().list_all():
                if (p.get('enabled') and p.get('factors')
                        and any(policy_needs_passive_factor(p, f) for f in ACTIVE_FACTORS)):
                    candidates.append(p)
        except Exception:
            pass
        candidates.sort(key=lambda x: x['subject'])
        if not candidates:
            self.toast_message('暂未配置含签名或声纹口令等需人工核验的人员；人脸/指纹/NFC 组合已在主屏无感认证', 'info')
            return
        if len(candidates) == 1:
            self._start_mfa_session(candidates[0]['subject'])
            return

        from biometrics.mfa import FACTOR_MAP
        chooser = QDialog(self)
        chooser.setWindowTitle('选择核验人员')
        chooser.setWindowModality(Qt.WindowModal)
        lay = QVBoxLayout(chooser)
        lay.setContentsMargins(24, 22, 24, 20)
        lay.setSpacing(14)
        lay.addWidget(QLabel('选择本次要进行多因子核验的人员（将按该人员配置的因子规则核验）：'))
        combo = QComboBox(chooser)
        for p in candidates:
            labels = '+'.join(FACTOR_MAP.get(k, {}).get('label', k) for k in p['factors'])
            rule_label = p.get('expr_text') or ('全部通过' if p['rule'] == 'all' else '任一通过')
            combo.addItem(f"{p['subject']}  [{rule_label}：{labels}]", p['subject'])
        combo.setMinimumHeight(38)
        lay.addWidget(combo)
        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=chooser)
        btns.button(QDialogButtonBox.Ok).setText('开始核验')
        btns.button(QDialogButtonBox.Cancel).setText('取消')
        btns.accepted.connect(chooser.accept)
        btns.rejected.connect(chooser.reject)
        lay.addWidget(btns)
        self._in_preview_dialog = True
        try:
            code = chooser.exec()
            chosen = str(combo.currentData() or '')
        finally:
            self._in_preview_dialog = False
        if code == QDialog.DialogCode.Accepted and chosen:
            self._start_mfa_session(chosen)

    # ------------------------------------------------------------------
    # 人体存在传感器与背光协同（深待机准入、降级、恢复）
    # ------------------------------------------------------------------
    def _start_presence_monitor_if_configured(self) -> None:
        try:
            cfg = presence_mod.presence_config(self.config)
            mon = getattr(self, '_presence_monitor', None)
            if cfg.get('port') and mon is not None and not self.preview:
                mon.start()
        except Exception as exc:
            print(f'[presence] 启动人体传感器监测失败：{exc}', flush=True)

    def presence_hardware_ready(self) -> bool:
        mon = getattr(self, '_presence_monitor', None)
        if mon is None:
            return False
        try:
            return bool(mon.hardware_ready())
        except Exception:
            return False

    def presence_is_present(self) -> bool:
        mon = getattr(self, '_presence_monitor', None)
        if mon is None:
            return False
        try:
            return bool(mon.is_present())
        except Exception:
            return False

    def presence_status_text(self) -> str:
        mon = getattr(self, '_presence_monitor', None)
        if mon is None:
            return '未创建人体存在传感器监测器'
        try:
            st = mon.snapshot()
        except Exception as exc:
            return f'人体存在传感器状态读取异常：{exc}'
        if not st.get('configured'):
            return '未配置人体存在传感器串口（edge.ini [Presence] port，如 /dev/ttyUSB0）——深待机不可选'
        if not st.get('online'):
            return str(st.get('detail') or '人体存在传感器离线（未通过协议握手或未收到周期数据帧）——深待机不可选')
        dist = st.get('distance_cm') or 0
        who = f'有人（约 {dist} cm）' if st.get('present') else '当前无人'
        return f'LD2410B 在线 · {who} · {st.get("port") or ""}（{st.get("firmware") or "固件已识别"}）'

    def _on_presence_offline_from_thread(self, reason: str) -> None:
        # 运行线程回调里只发 Qt Signal，绝不直接操作 Qt 控件
        try:
            self.presenceOffline.emit(str(reason or '人体存在传感器离线'))
        except Exception:
            pass

    def _on_presence_offline_ui(self, reason: str) -> None:
        if self._shutting_down:
            return
        # 运行中传感器掉线：立即恢复摄像头/背光，并把深待机降级为浅待机（不改写 edge.ini）
        if self._standby_sm is not None and (self._standby_sm.mode == 'standby' or self._deep_standby_camera_stopped):
            self._sb_forced_light = True
            self._standby_runtime_note = f'人体存在传感器离线，已恢复摄像头并降级浅待机（{reason}）'
            self._exit_standby('人体传感器离线，立即恢复摄像头')
            self._exit_deep_standby_resources('传感器离线')
            self._standby_sm.configure(mode='light')
            self._standby_sm.touch(time.time())
        self._sync_console_standby_ui()
        try:
            if getattr(self, 'toast', None) is not None and self.isVisible() and not self._suspended:
                self.toast_message('人体传感器已断开，已自动恢复摄像头并切为浅待机', 'warn')
        except Exception:
            pass

    def redetect_presence_sensor(self) -> bool:
        """管理台「重新检测人体传感器」：后台线程协议握手，防并发重复触发，结果回主线程刷新 UI。"""
        if self._shutting_down or self._presence_probe_running:
            return False
        self._presence_probe_running = True
        try:
            self.config.reload()
        except Exception:
            pass
        self._start_presence_monitor_if_configured()

        def job() -> None:
            try:
                res = presence_mod.probe_presence(self.config, probe_handshake=True)
            except Exception as exc:
                res = {'ok': False, 'supported': False, 'online': False, 'present': False,
                       'detail': f'人体存在传感器检测异常：{exc}'}
            try:
                self.presenceProbeDone.emit(res)
            except Exception:
                pass

        threading.Thread(target=job, name='presence-redetect', daemon=True).start()
        return True

    def _on_presence_probe_done_ui(self, res: dict) -> None:
        self._presence_probe_running = False
        if self._shutting_down:
            return
        res = res if isinstance(res, dict) else {'ok': False, 'detail': str(res)}
        # 若在线就绪（监测线程可能刚启动、快照 1 秒内转 online），清掉临时降级标记并刷新状态机
        mon_ready = self.presence_hardware_ready()
        if res.get('ok') and res.get('supported'):
            self._sb_forced_light = False
        if self._standby_sm is not None and self._standby_sm.mode != 'standby' and mon_ready:
            # 如果 ini 配的是 standby 且传感器现在已就绪，恢复深待机模式可用性
            try:
                if StandbyStateMachine.normalize_mode(self.config.get('Terminal', 'standby_mode', 'light')) == 'standby':
                    self._sb_forced_light = False
                    self._reload_standby_config()
            except Exception:
                pass
        self._sync_console_standby_ui()
        try:
            if getattr(self, 'toast', None) is not None:
                detail = str(res.get('detail') or ('人体传感器在线' if res.get('ok') else '未检测到人体传感器'))
                self.toast_message(detail[:90], 'ok' if (res.get('ok') and (res.get('online') or mon_ready)) else 'warn')
        except Exception:
            pass

    def _sync_console_standby_ui(self) -> None:
        console = getattr(self, 'console', None)
        if console is not None and hasattr(console, 'refresh_standby_sensor_ui'):
            try:
                console.refresh_standby_sensor_ui()
            except Exception:
                pass

    def _enter_deep_standby_resources(self) -> None:
        """进入深待机：释放识别摄像头/演示流并关闭或调低背光（不影响 X2000 串口，绝不触发打卡/解锁）。"""
        if not self._deep_standby_camera_stopped and self.recognize_source != 'x2000':
            for tname in ('_demo_kick', '_demo_fallback'):
                t = getattr(self, tname, None)
                if t is not None:
                    t.stop()
            mode = self._stop_camera_for_admin()
            self._deep_camera_mode = mode if mode in ('camera', 'demo', 'x2000') else 'camera'
            self._deep_standby_camera_stopped = True
        elif not self._deep_standby_camera_stopped:
            self._deep_camera_mode = 'x2000'
            self._deep_standby_camera_stopped = True
        self._sb_paced = False
        try:
            self._backlight.dim_for_standby('standby')
        except Exception as exc:
            print(f'[standby] 背光控制调用失败（已降级纯黑屏保）：{exc}', flush=True)

    def _exit_deep_standby_resources(self, reason: str = '唤醒') -> None:
        """退出深待机并恢复摄像头与背光；关机阶段只恢复背光与关闭覆盖层，不重启摄像头。"""
        stopped = bool(getattr(self, '_deep_standby_camera_stopped', False))
        self._deep_standby_camera_stopped = False
        try:
            self._backlight.restore()
        except Exception:
            pass
        if not stopped:
            return
        # 给重新打开的摄像头 4 秒首帧宽限期，防止 CSI/USB 首帧 2s+ 期间被误切成演示流
        self._deep_resume_grace_until = time.time() + 4.0
        for tname in ('_demo_kick', '_demo_fallback'):
            t = getattr(self, tname, None)
            if t is not None:
                t.stop()
        ov = getattr(self, '_standby_overlay', None)
        if ov is not None:
            ov.hide_overlay()
        if self._inference is not None:
            try:
                self._inference.set_standby_pacing(False)
            except Exception:
                pass
        self._sb_paced = False
        self._deep_resume_count = int(getattr(self, '_deep_resume_count', 0)) + 1
        if not self._shutting_down and not self._suspended and not self.preview and self.recognize_source != 'x2000':
            try:
                # 即使进深待机前处于演示兜底，唤醒时也重新尝试真实摄像头（释放后可直接恢复）
                self._camera_fail_streak = 0
                self._camera_retry_interval = self._camera_retry_base
                self._restart_camera(*self._preferred_camera_key())
            except Exception as exc:
                print(f'[standby] 深待机恢复摄像头异常：{exc}', flush=True)
        print(f'[standby] 已恢复摄像头与背光（{reason}）', flush=True)

    def _cleanup_standby_on_shutdown(self) -> None:
        """关机/应用退出幂等清理：恢复背光、隐藏屏保、停止雷达监测线程并释放串口锁（不重启摄像头）。"""
        try:
            self._backlight.restore()
        except Exception:
            pass
        self._deep_standby_camera_stopped = False
        try:
            ov = getattr(self, '_standby_overlay', None)
            if ov is not None:
                ov.set_deep_mode(False)
                ov.hide_overlay()
        except Exception:
            pass
        mon = getattr(self, '_presence_monitor', None)
        if mon is not None:
            try:
                mon.stop(timeout=2.0)
            except Exception:
                pass

    def _reload_standby_config(self) -> None:
        self._sb_forced_light = False
        want_mode = StandbyStateMachine.normalize_mode(self.config.get('Terminal', 'standby_mode', 'light'))
        if want_mode == 'standby' and not self.presence_hardware_ready():
            eff_mode = 'light'
            self._standby_runtime_note = '未检测到在线 LD2410B 人体传感器，深待机已自动降级为浅待机'
            print(f'[standby] {self._standby_runtime_note}', flush=True)
        else:
            eff_mode = want_mode
            self._standby_runtime_note = ''
        if eff_mode != 'standby' and self._deep_standby_camera_stopped:
            was_deep_active = bool(self._standby_sm.active)
            self._exit_deep_standby_resources('待机模式已切换')
            self._standby_sm.active = False
            if was_deep_active:
                self._standby_sm.last_activity = time.time()
        self._standby_sm.configure(
            mode=eff_mode,
            enter_sec=self.config.get_float('Terminal', 'standby_enter_sec', 30.0),
            fps=self.config.get_float('Terminal', 'standby_fps', 2.0),
        )
        if getattr(self, '_standby_overlay', None) is not None:
            self._standby_overlay.set_deep_mode(eff_mode == 'standby')
            self._standby_overlay.set_animation(
                self.config.get_bool('Terminal', 'standby_anim', True),
                self.config.get_float('Terminal', 'standby_anim_fps', 20.0),
            )
        self._standby_sm.touch(time.time())
        self._tick_standby()

    def _is_standby_suppressed(self) -> bool:
        if self._shutting_down or self._suspended or self._in_preview_dialog:
            return True
        if getattr(self, '_loading', None) is not None:
            return True
        if self.console is not None and self.stack.currentWidget() is self.console:
            return True
        if self.sheet is not None and self.sheet.isVisible():
            return True
        if self._mfa_dialog is not None or not self.isVisible():
            return True
        if QApplication.activeModalWidget() is not None:
            return True
        return False

    def _tick_standby(self) -> None:
        now = time.time()
        sm = self._standby_sm
        if sm is None:
            return
        # 运行期深待机准入守护：传感器掉线/握手丢失时立即退出深待机、恢复摄像头并降级浅待机
        if sm.mode == 'standby' and not self.presence_hardware_ready():
            self._sb_forced_light = True
            self._standby_runtime_note = '人体存在传感器离线或未通过握手，已恢复摄像头并临时降级为浅待机'
            if self._deep_standby_camera_stopped or sm.active:
                self._exit_standby('人体传感器不可用，恢复摄像头')
            self._exit_deep_standby_resources('传感器不可用')
            sm.configure(mode='light')
            sm.touch(now)
            self._apply_standby_state(False, False)
            self._sync_console_standby_ui()
            return
        suppressed = self._is_standby_suppressed()
        if sm.mode == 'standby' and not suppressed:
            # 深待机：只有持续无人 enter_sec 秒才进入（有人在场持续 touch 防抖动循环）；有人靠近立即唤醒
            if self.presence_is_present():
                sm.touch(now)
                if sm.active:
                    self._exit_standby('人体存在传感器检测到人员靠近，自动唤醒')
                    return
        was = sm.active
        want = sm.tick(now, suppressed)
        self._apply_standby_state(want, was)

    def _apply_standby_state(self, active: bool, was_active: bool) -> None:
        ov = getattr(self, '_standby_overlay', None)
        changed = (active != was_active)
        if active:
            is_deep = bool(
                self._standby_sm.mode == 'standby'
                and self.presence_hardware_ready()
                and not self._is_standby_suppressed()
            )
            if not is_deep and self._deep_standby_camera_stopped:
                self._exit_deep_standby_resources('转入浅待机')
            if ov is not None:
                ov.set_deep_mode(is_deep)
                ov.setGeometry(self.centralWidget().rect())
                ov.show_overlay()
            if is_deep:
                self._enter_deep_standby_resources()
            else:
                if self._inference is not None and (changed or getattr(self, '_sb_paced', False) is False):
                    self._inference.set_standby_pacing(True, self._standby_sm.fps)
                self._sb_paced = True
                try:
                    self._backlight.dim_for_standby('light')
                except Exception:
                    pass
            if changed:
                self._standby_entered_ts = time.time()
                self._standby_face_hits = 0
                self._standby_last_face_ts = 0.0
                self.view.reset_result()
                if is_deep:
                    print('[standby] 进入深待机屏保（摄像头已释放、背光关闭/纯黑低亮，雷达监测唤醒）', flush=True)
                else:
                    print(f'[standby] 进入浅待机屏保（巡检 {self._standby_sm.fps:g} fps）', flush=True)
        else:
            if self._deep_standby_camera_stopped:
                self._exit_deep_standby_resources('退出深待机')
            try:
                self._backlight.restore()
            except Exception:
                pass
            if changed or getattr(self, '_sb_paced', False) or was_active:
                if ov is not None:
                    ov.hide_overlay()
                if self._inference is not None:
                    self._inference.set_standby_pacing(False)
                self._sb_paced = False
                if changed:
                    self.view.reset_result()
                    print('[standby] 退出屏保，恢复检测画面', flush=True)

    def _exit_standby(self, reason: str = '唤醒') -> bool:
        now = time.time()
        was = self._standby_sm.wake(now)
        if was or self._deep_standby_camera_stopped or getattr(self, '_sb_paced', False):
            self._apply_standby_state(False, was)
            try:
                self._backlight.restore()
            except Exception:
                pass
            if was:
                print(f'[standby] {reason}', flush=True)
        # 浅待机本身不释放摄像头；若待机期间处于演示兜底，人一回来立即触发一次真实摄像头重试
        if (self._demo is not None and not self._suspended
                and not self._deep_standby_camera_stopped and not self.preview):
            self._recover_camera_step(force=True)
        return was

    def _shutdown_seamless(self) -> None:
        """退出/关窗时释放无感监听线程并停止定时器（确保指纹采集子进程不残留占用 USB）。"""
        timer = getattr(self, '_seamless_timer', None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        try:
            self._stop_fp_watch()
        except Exception:
            pass
        try:
            self._stop_nfc_watch()
        except Exception:
            pass
        eng = getattr(self, '_seamless_engine', None)
        if eng is not None:
            try:
                eng.reset()
            except Exception:
                pass

    def _on_app_about_to_quit(self) -> None:
        """应用退出前解除全局事件过滤器并停止待机轮询（不依赖窗口 closeEvent 一定被调用）。"""
        self._shutting_down = True
        self._shutdown_seamless()
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
        if self._standby_timer is not None:
            self._standby_timer.stop()
        self._cleanup_standby_on_shutdown()

    def eventFilter(self, obj, event) -> bool:
        # 屏保激活时：鼠标/触摸/滚轮/按键一碰即醒，并消费该事件（防止穿透点到下方按钮或误触退出）
        if self._standby_sm is not None and self._standby_sm.active:
            if event.type() in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress,
                               QEvent.Type.TouchBegin, QEvent.Type.Wheel):
                self._exit_standby('触摸/鼠标/按键唤醒')
                return True
        # 免驱 USB-HID 键盘读卡器：主屏无输入框焦点时，把高速十六进制卡号+回车解码为 NFC 刷卡
        if event.type() == QEvent.Type.KeyPress and not getattr(event, 'isAutoRepeat', lambda: False)():
            try:
                if self._seamless_watchers_allowed() and self._seamless_policies_needing('nfc'):
                    ch = self._hid_nfc_char(event)
                    if ch:
                        uid = self._seamless_hid.feed_char(ch, time.monotonic())
                        if uid:
                            self._on_passive_nfc_uid(uid, source='hid')
                            return True
            except Exception:
                pass
        return super().eventFilter(obj, event)

    @staticmethod
    def _hid_nfc_char(event) -> str:
        try:
            key = event.key()
            if key in (Qt.Key_Return, Qt.Key_Enter):
                return '\r'
            mods = event.modifiers()
            if mods & (Qt.KeyboardModifier.ControlModifier
                       | Qt.KeyboardModifier.AltModifier
                       | Qt.KeyboardModifier.MetaModifier):
                return ''
            text = str(event.text() or '')
            if len(text) == 1 and text.upper() in '0123456789ABCDEF':
                return text
        except Exception:
            pass
        return ''

    def _tick_clock(self) -> None:
        self.view.tick_clock()
        # 演示模式没有 publish 帧写 meta：靠时钟定期 announce 保持 active.json 新鲜，
        # 云端 Web 的「机位」页才不会 12 秒后把演示误报成普通 live 无快照。
        if self._demo is not None and self._live_feed is not None and not self._shutting_down:
            try:
                self._live_feed.announce()
            except Exception:
                pass
        device = self.config.get('Kiosk', 'device_id', 'EDGE-KIOSK-01')
        company = self.config.get('Kiosk', 'company', 'Caos BioGuard')
        mode = '考勤模式' if self.purpose == 'attendance' else '本地模式'
        self.view.set_footer(f'{company} · {device} · {mode}',
                             f'{CURRENT_VERSION} · FPS {self._fps:.0f}')

    def _tick_fps(self) -> None:
        self._fps = float(self._frame_count - self._last_fps_count)
        self._last_fps_count = self._frame_count

    def _refresh_stats(self) -> None:
        try:
            stats = self.events.stats_today()
        except Exception:
            stats = {}
        labels = None
        if self.purpose == 'attendance':
            try:
                rows = self.attendance.today_rows()
            except Exception:
                rows = []
            stats = {
                'total': len(rows),
                'passed': sum(1 for r in rows if r.get('check_in')),
                'denied': sum(1 for r in rows if r.get('check_out')),
            }
            labels = {'total': '今日打卡', 'passed': '已签到', 'denied': '已签退'}
        self.view.set_stats(stats, labels)

    def toast_message(self, text: str, state: str = 'ok') -> None:
        self.toast.show_message(text, state)
        self.toast.raise_()

    # ------------------------------------------------------------------
    def keyPressEvent(self, event) -> None:
        if self._standby_sm is not None and self._standby_sm.active:
            self._exit_standby('按键唤醒')
            event.accept()
            return
        if handle_exit_key(event):
            return
        if event.key() == Qt.Key_Escape and self.allow_escape:
            self.close()
            return
        if event.key() == Qt.Key_F11:
            if self.isFullScreen():
                self.showNormal()
            else:
                self.showFullScreen()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        self._shutting_down = True
        self._suspended = True
        self._shutdown_seamless()
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
        if self._standby_timer is not None:
            self._standby_timer.stop()
        if self._standby_overlay is not None:
            self._standby_overlay.hide_overlay()
        self._cleanup_standby_on_shutdown()
        if self._mfa_dialog is not None:
            try:
                self._mfa_dialog.reject()
            except Exception:
                pass
            self._mfa_dialog = None
        self._stop_x2000()
        self._sync_stop.set()
        self._tracker.stop()
        if self._ipc_server is not None:
            try:
                self._ipc_server.stop()
            except Exception:
                pass
            self._ipc_server = None
        if self._live_feed is not None:
            self._live_feed.close()
        for timer in (getattr(self, '_demo_fallback', None), getattr(self, '_demo_kick', None),
                      getattr(self, '_camera_retry_timer', None),
                      getattr(self, '_remote_cmd_timer', None), getattr(self, '_standby_timer', None),
                      getattr(self, '_stats_timer', None), getattr(self, '_fps_timer', None),
                      getattr(self, '_clock', None), getattr(self, '_cloud_timer', None)):
            if timer is not None:
                timer.stop()
        if self.console is not None:
            try:
                self.console.deactivate()
            except Exception:
                pass
        for worker in (self._inference, self._camera, self._demo):
            if worker is None:
                continue
            for signal_name in ('frameReady', 'resultReady', 'statusChanged'):
                try:
                    getattr(worker, signal_name).disconnect()
                except Exception:
                    pass
            try:
                worker.stop()
                # 只等很短的时间：推理可能正卡在 onnxruntime 里，terminate 会拖死进程。
                # 真收不干净也没关系，force_quit 的硬兜底会直接结束进程。
                worker.wait(600)
            except Exception:
                pass
        try:
            if self.hardware is not None:
                self.hardware.shutdown()
        except Exception:
            pass
        try:
            self.events.close()
        except Exception:
            pass
        try:
            self.attendance.close()
        except Exception:
            pass
        super().closeEvent(event)



