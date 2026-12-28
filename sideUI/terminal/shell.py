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
from PySide6.QtCore import QPoint, QRect, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QApplication, QDialog, QMainWindow, QSizePolicy, QStackedWidget,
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
from .tokens import (LAYOUTS, TerminalTheme, admin_metrics, metrics_for, safe_layout)
from .tracking import TrackingWorker
from .view import build_view
from .widgets import AdminAuthSheet, ControlPill, PinDialog


class TerminalWindow(QMainWindow):
    """端侧终端窗口；``preview=True`` 时不启动任何采集/推理线程。"""

    # 跟踪线程 → UI：框、帧序号、该帧时间戳
    trackedBox = Signal(object, int, float)
    # 云边探测线程 → UI：ok / warn / danger / idle + 说明
    cloudProbe = Signal(str, str)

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
        # 进入管理台时主摄像头会被释放；记录恢复方式，避免退出后台后错误地拉起演示流
        self._admin_camera_mode = 'camera'
        self._shutting_down = False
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
        # 退出兜底：Ctrl+Q 立即退出；底部「退出」短按要口令、长按 10 秒强制退出
        install_exit_shortcut(self)

        # 演示流回退定时器要先于 _start_threads 建好，_start_threads 会立刻 arm 它
        self._demo_fallback = QTimer(self)
        self._demo_fallback.setSingleShot(True)
        self._demo_fallback.timeout.connect(self._fallback_demo)
        self._demo_kick = QTimer(self)
        self._demo_kick.setSingleShot(True)
        self._demo_kick.timeout.connect(self._start_demo)

        if not self.preview:
            if self.config.get_bool('Hardware', 'enabled', True):
                try:
                    self.hardware = HardwareManager.from_config(self.config)
                except Exception:
                    self.hardware = None
            self._start_threads()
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
            self.console.message.connect(self.toast_message)
            self.console.cloudStatus.connect(self._on_cloud_status)
            self.console.pool = self._pool
            self.console.model_provider = lambda: getattr(self._inference, '_model', None)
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
            pills = [w for w in (admin_pill, exit_pill) if w is not None]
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
        self._suspended = True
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
        demo = self._demo
        self._demo = None
        if demo is not None:
            try:
                demo.frameReady.disconnect()
                demo.statusChanged.disconnect()
            except Exception:
                pass
            demo.stop()
            demo.wait(900)
        camera = self._camera
        self._camera = None
        if camera is not None:
            try:
                camera.frameReady.disconnect()
                camera.statusChanged.disconnect()
            except Exception:
                pass
            camera.stop()
            if not camera.wait(3000):
                print('[camera] 管理台释放摄像头超时，录入弹窗可能打不开设备', flush=True)
        self._last_frame = None
        self._frame_count = 0
        self._last_fps_count = 0
        self._last_box = None
        self._last_box_seq = -1
        if self._live_feed is not None:
            self._live_feed.clear()
        return mode

    def _resume_camera_after_admin(self) -> None:
        if self.preview or self.recognize_source == 'x2000':
            return
        if self._admin_camera_mode == 'demo':
            self._start_demo()
        else:
            self._restart_camera(*self._camera_key)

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
        if self._live_feed is not None:
            backend = (self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
            index = self.config.get_int('Camera', 'index',
                                        self.config.get_int('Kiosk', 'camera_index', 0))
            self._live_feed.set_camera('csi' if backend == 'csi' else 'usb', index)
            self._camera_key = ('csi' if backend == 'csi' else 'usb', int(index))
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
        if self._shutting_down or self._suspended:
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
        if self._shutting_down or self._suspended:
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
        if self.preview:
            # --preview 演示模式本来就不跑采集线程，切机位只落配置，别把真设备拉起来
            print(f'[camera] 预览模式：仅写入配置 backend={backend} index={index}', flush=True)
            return
        demo = self._demo
        if demo is not None:
            self._demo = None
            try:
                demo.frameReady.disconnect()
                demo.statusChanged.disconnect()
            except Exception:
                pass
            demo.stop()
            demo.wait(600)
        old = self._camera
        self._camera = None
        if old is not None:
            try:
                old.frameReady.disconnect()
                old.statusChanged.disconnect()
            except Exception:
                pass
            old.stop()
            old.wait(900)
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
        self._camera = CameraWorker(int(index), config=self.config)
        self._camera.frameReady.connect(self._on_frame)
        self._camera.statusChanged.connect(self._on_camera_status)
        self._camera.start()
        # 不重新 arm 兜底定时器：CSI 首帧可能要 2s+，按时间判死会误杀刚接上的机位。
        # 真打开失败时 CameraWorker 会发「摄像头不可用/中断」，_on_camera_status 里有 _demo_kick。

    def _start_demo(self) -> None:
        if self._demo is not None:
            return
        if self._camera is not None:
            try:
                self._camera.frameReady.disconnect()
                self._camera.statusChanged.disconnect()
                self._camera.stop()
            except Exception:
                pass
            self._camera = None
        if self._live_feed is not None:
            # 演示画面不是真实摄像头画面：让云端知道当前是 demo，别把它当成 live 快照
            self._live_feed.set_mode('demo')
        self._demo = DemoStreamWorker()
        self._demo.frameReady.connect(self._on_frame)
        self._demo.statusChanged.connect(self._on_camera_status)
        self._demo.start()
        print('[camera] 未获取到摄像头画面，切换到演示流', flush=True)
        if self._loading is not None:
            self._set_loading_status('未检测到摄像头 · 使用演示画面')
            QTimer.singleShot(700, self._finish_loading)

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
        if self._suspended:
            # 管理台已经主动释放摄像头，停止/中断信号不应再触发演示流兜底
            return
        sender = self.sender()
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
        if sender is self._camera:
            print(f'[camera] {"OK" if ok else "FAIL"} {text}', flush=True)
        if ok:
            state = 'ok'
        else:
            detected = getattr(sender, 'detected', None)
            state = 'idle' if detected is False else 'warn'
        self.view.set_camera_status(text, state)
        if self.console is not None:
            self.console.set_camera_status(text, state)
        if self._loading is not None:
            self._set_loading_status('正在连接摄像头…' if not ok and '连接' in text else text)
        if not ok and sender is self._camera and any(k in text for k in ('不可用', '中断', '异常')):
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
        if self._shutting_down or self._suspended:
            # 管理台/录入弹窗期间主采集线程已经释放；残留的排队帧也不能再画检测界面
            return
        first = self._frame_count == 0
        self._frame_count += 1
        self._seq += 1
        seq = self._seq
        self._last_frame = frame
        self.view.set_frame(frame)
        if self._live_feed is not None:
            self._live_feed.publish(frame)
        # 跟踪在独立线程：这里只投最新帧，不等它算完，重绘不会被模板匹配拖住
        if not self._suspended:
            self._tracker.push(frame, seq, time.time())
        if first and self._loading is not None:
            self._set_loading_status('画面已就绪')
            QTimer.singleShot(180, self._finish_loading)
        if self.console is not None and self.console.isVisible() and self._frame_count % 3 == 0:
            self.console.set_frame(frame)
        # 推理只负责“是谁/活体”，队列只有 1 格，旧帧自动丢
        if not self._suspended and self._inference is not None:
            self._inference.submit(frame, seq, time.time())

    def _on_tracked(self, box, seq: int, ts: float) -> None:
        """跟踪线程的输出：只接受比已画过的更新的帧，避免回跳。"""
        if self._shutting_down or self._suspended:
            return
        if int(seq) < self._last_box_seq:
            return
        self._last_box_seq = int(seq)
        if box:
            self._last_box_ts = time.time()
            self._last_box = list(box)
            self.view.set_detection(box)
        else:
            self._last_box = None
            if time.time() - self._last_result_ts > 1.5:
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
        if self._suspended:
            return
        self._last_result_ts = time.time()
        if result.bbox:
            # 几何只由跟踪线程决定：推理结果最多在“框已经丢了”时补种一次，
            # 而且必须足够新鲜（旧帧的框会把跟得好好的框拽到别处，表现为乱飘）。
            age = max(0.0, time.time() - float(result.ts))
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
        now = time.time()
        key = result.name or result.reason or 'unknown'
        cooldown = self.config.get_float('Kiosk', 'cooldown', 3.0)
        shown = now - self._last_emit.get(key, 0.0) >= cooldown
        if shown:
            self._last_emit[key] = now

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
        self.view.camera.set_mirror(self.config.get_bool('Terminal', 'mirror', False))

    def _tick_clock(self) -> None:
        self.view.tick_clock()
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
                      getattr(self, '_remote_cmd_timer', None),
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



