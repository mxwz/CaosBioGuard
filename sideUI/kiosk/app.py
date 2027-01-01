"""Caos BioGuard Kiosk 主壳：顶栏 + Tab 导航 + 页面栈 + 线程编排。

替代旧 ``sideUI_unified.py`` 的单页堆叠 + 弹窗式交互；旧文件保留用于回退。
"""

from __future__ import annotations

import sys
import hashlib
import hmac
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple

import cv2
import numpy as np
from PySide6.QtCore import QRectF, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMainWindow, QMenu, QPushButton, QSizePolicy, QVBoxLayout,
                               QWidget)

from ui_kit import (AnimatedStackedWidget, Card, HoldToExitOverlay, IconTabBar, KioskBackground,
                    StatusPill, THEME_MANAGER, Toast, force_quit, handle_exit_key,
                    install_exit_shortcut, theme_names)
from hardware import HardwareManager
from version import CURRENT_VERSION

from .data import EdgeEvent, EventStore, KioskConfig, SubjectRepository
from .pages.admin import AdminPage
from .pages.enroll import EnrollPage
from .pages.multimodal import MultimodalPage
from .pages.recognize import RecognizePage
from .pages.records import RecordsPage
from .workers import CameraWorker, DemoStreamWorker, FaceResult, InferenceWorker, run_task


def hash_pin(pin: str, iterations: int = 200_000) -> str:
    salt = secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac(
        'sha256', pin.encode('utf-8'), bytes.fromhex(salt), iterations
    ).hex()
    return f'pbkdf2${iterations}${salt}${digest}'


def verify_pin(pin: str, stored: str) -> bool:
    if not stored.startswith('pbkdf2$'):
        return hmac.compare_digest(pin, stored)
    try:
        _algorithm, iterations, salt, digest = stored.split('$')
        expected = hashlib.pbkdf2_hmac(
            'sha256', pin.encode('utf-8'), bytes.fromhex(salt), int(iterations)
        ).hex()
        return hmac.compare_digest(digest, expected)
    except (TypeError, ValueError):
        return False


class AdminLoginOverlay(QWidget):
    unlocked = Signal()
    failed = Signal(str)

    def __init__(self, config: KioskConfig, parent=None):
        super().__init__(parent)
        self.config = config
        stored_pin = config.get('Kiosk', 'admin_pin', '').strip()
        self._first_time = not bool(stored_pin)
        self._legacy_pin = bool(stored_pin and not stored_pin.startswith('pbkdf2$'))
        self._attempts = 0
        self._locked_until = 0.0
        self.setAttribute(Qt.WA_StyledBackground, False)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addStretch(1)
        card = Card()
        card.setMaximumWidth(400)
        card.setMinimumWidth(360)
        cv = QVBoxLayout(card)
        cv.setContentsMargins(26, 24, 26, 24)
        cv.setSpacing(12)
        self.title = QLabel('设置管理员 PIN' if self._first_time else '管理员验证')
        self.title.setProperty('class', 'section')
        self.hint = QLabel('首次进入请设置 4–8 位 PIN，之后管理页仅管理员可见。'
                           if self._first_time else '输入 PIN 解锁人员、参数与系统设置。')
        self.hint.setProperty('class', 'faint')
        self.hint.setWordWrap(True)
        self.pin = QLineEdit()
        self.pin.setEchoMode(QLineEdit.Password)
        self.pin.setPlaceholderText('PIN')
        self.pin.setMaxLength(8)
        self.pin.setMinimumHeight(42)
        self.error = QLabel('')
        self.error.setStyleSheet('color:#ff5f6d;')
        row = QHBoxLayout()
        self.cancel = QPushButton('取消')
        self.cancel.setProperty('class', 'ghost')
        self.ok = QPushButton('解锁' if not self._first_time else '设置并进入')
        self.ok.setProperty('class', 'primary')
        row.addWidget(self.cancel)
        row.addWidget(self.ok)
        cv.addWidget(self.title)
        cv.addWidget(self.hint)
        cv.addWidget(self.pin)
        cv.addWidget(self.error)
        cv.addLayout(row)
        wrapper = QHBoxLayout()
        wrapper.addStretch(1)
        wrapper.addWidget(card)
        wrapper.addStretch(1)
        layout.addLayout(wrapper)
        layout.addStretch(1)
        self.ok.clicked.connect(self._submit)
        self.cancel.clicked.connect(self.hide)
        self.pin.returnPressed.connect(self._submit)

    def open(self) -> None:
        self.setGeometry(self.parentWidget().rect())
        self.error.setText('')
        self.pin.clear()
        self.show()
        self.raise_()
        self.pin.setFocus()

    def _submit(self) -> None:
        if time.time() < self._locked_until:
            self.error.setText('失败次数过多，请 30 秒后再试')
            self.failed.emit('rate_limited')
            return
        value = self.pin.text().strip()
        if not value:
            self.error.setText('请输入 PIN')
            return
        if self._first_time:
            if len(value) < 4:
                self.error.setText('PIN 至少 4 位')
                return
            self.config.set('Kiosk', 'admin_pin', hash_pin(value))
            self._first_time = False
            self._legacy_pin = False
            self.hide()
            self.unlocked.emit()
            return
        stored = self.config.get('Kiosk', 'admin_pin', '')
        if not verify_pin(value, stored):
            self._attempts += 1
            if self._attempts >= 5:
                self._locked_until = time.time() + 30
                self._attempts = 0
            self.error.setText('PIN 不正确')
            self.failed.emit('bad_pin')
            self.pin.clear()
            return
        if self._legacy_pin:
            self.config.set('Kiosk', 'admin_pin', hash_pin(value))
            self._legacy_pin = False
        self.hide()
        self.unlocked.emit()

    def paintEvent(self, event):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 180))


class KioskWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.config = KioskConfig()
        self.repo = SubjectRepository(self.config)
        self.events = EventStore()
        self._pool = QThreadPool.globalInstance()
        self._camera: Optional[CameraWorker] = None
        self._demo: Optional[DemoStreamWorker] = None
        self._inference: Optional[InferenceWorker] = None
        self.hardware: Optional[HardwareManager] = None
        self._admin_unlocked = False
        self._test_mode = False
        self._pending_page = 4
        self._shutting_down = False
        self._last_emit: Dict[str, float] = {}
        self._frame_count = 0
        self._camera_frames = 0
        self._demo_interim = False
        self._camera_live = False
        self._fps = 0.0
        self._result_clear_timer = QTimer(self)
        self._result_clear_timer.setSingleShot(True)
        self._result_clear_timer.timeout.connect(self._clear_result)
        self._demo_fallback = QTimer(self)
        self._demo_fallback.setSingleShot(True)
        self._demo_fallback.timeout.connect(self._fallback_demo)
        self._demo_kick = QTimer(self)
        self._demo_kick.setSingleShot(True)
        self._demo_kick.timeout.connect(self._start_demo)
        # 边缘机位对外可见的三件事：运行中的键、低帧率快照、云端「应用机位」通道。
        # 演示版与终端版走同一套，云端/后台不需要区分界面形态。
        self._camera_key: Optional[Tuple[str, int]] = None
        self._live_feed = None
        self._ipc_server = None
        self._remote_cmd_last_id = ''
        self._remote_cmd_timer = QTimer(self)
        self._remote_cmd_timer.setInterval(1200)
        self._remote_cmd_timer.timeout.connect(self._poll_remote_camera_cmd)
        # 演示模式下没有真实画面：只把“当前是演示”写进 active.json，不发假快照
        self._demo_announce_timer = QTimer(self)
        self._demo_announce_timer.setInterval(2000)
        self._demo_announce_timer.timeout.connect(self._announce_demo_mode)

        self.setWindowTitle('Caos BioGuard · 多模态门禁终端')
        self.resize(1440, 900)
        self._build_ui()
        self.recognize.set_focus_mode(True)
        install_exit_shortcut(self)
        if self.config.get_bool('Hardware', 'enabled', True):
            self.hardware = HardwareManager.from_config(self.config)
        self._apply_theme(self.config.get('UI', 'theme', 'obsidian'), persist=False)
        self._start_threads()

        self._clock = QTimer(self)
        self._clock.setInterval(1000)
        self._clock.timeout.connect(self._tick_clock)
        self._clock.start()
        self._tick_clock()

        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(2200)
        self._stats_timer.timeout.connect(self._refresh_stats)
        self._stats_timer.start()
        self._refresh_stats()

        self._fps_timer = QTimer(self)
        self._fps_timer.setInterval(1000)
        self._fps_timer.timeout.connect(self._tick_fps)
        self._fps_timer.start()
        self._last_fps_count = 0

    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = KioskBackground()
        central.setObjectName('KioskRoot')
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(20, 14, 20, 12)
        outer.setSpacing(12)

        top = QFrame()
        top.setProperty('class', 'cardAlt')
        top.setAttribute(Qt.WA_StyledBackground, True)
        top.setFixedHeight(76)
        th = QHBoxLayout(top)
        th.setContentsMargins(20, 10, 16, 10)
        th.setSpacing(14)
        brand = QVBoxLayout()
        brand.setSpacing(1)
        name = QLabel(f'CAOS <span style="color:{THEME_MANAGER.current.accent}">BIOGUARD</span>')
        name.setStyleSheet('font-size:22px; font-weight:800; letter-spacing:1px;')
        self.brand_name = name
        sub = QLabel('MULTIMODAL ACCESS TERMINAL · 多模态门禁终端')
        sub.setProperty('class', 'faint')
        brand.addWidget(name)
        brand.addWidget(sub)
        th.addLayout(brand)
        th.addStretch(1)

        clock_box = QVBoxLayout()
        clock_box.setSpacing(0)
        self.clock = QLabel('--:--:--')
        self.clock.setStyleSheet('font-size:26px; font-weight:700; letter-spacing:1px;')
        self.date = QLabel('')
        self.date.setProperty('class', 'faint')
        self.date.setAlignment(Qt.AlignRight)
        self.clock.setAlignment(Qt.AlignRight)
        clock_box.addWidget(self.clock)
        clock_box.addWidget(self.date)
        th.addLayout(clock_box)
        th.addSpacing(10)

        self.engine_pill = StatusPill('引擎加载中', 'busy')
        self.camera_pill = StatusPill('● 未连接摄像头', 'danger')
        self.cloud_pill = StatusPill('云边待连接', 'idle')
        th.addWidget(self.engine_pill)
        th.addWidget(self.camera_pill)
        th.addWidget(self.cloud_pill)

        self.theme_btn = QPushButton('主题')
        self.theme_btn.setMinimumWidth(64)
        self.theme_btn.setFixedHeight(38)
        self.theme_btn.setToolTip('切换主题')
        self.theme_btn.clicked.connect(self._theme_menu)
        self.lock_btn = QPushButton('管理员')
        self.lock_btn.setMinimumHeight(36)
        self.lock_btn.setToolTip('登录管理员（解锁管理页与识别测试）')
        self.lock_btn.clicked.connect(self._toggle_admin)
        th.addWidget(self.theme_btn)
        th.addWidget(self.lock_btn)
        if not self.config.get_bool('Kiosk', 'fullscreen', True):
            close = QPushButton('✕')
            close.setFixedSize(34, 34)
            close.setProperty('class', 'ghost')
            close.clicked.connect(self.close)
            th.addWidget(close)
        outer.addWidget(top)

        body = QHBoxLayout()
        body.setSpacing(14)
        nav_card = Card()
        nav_card.setFixedWidth(208)
        self.nav_card = nav_card
        nv = QVBoxLayout(nav_card)
        nv.setContentsMargins(6, 12, 6, 12)
        nv.setSpacing(8)
        nav_title = QLabel('导航')
        nav_title.setProperty('class', 'faint')
        nav_title.setContentsMargins(14, 0, 0, 0)
        nv.addWidget(nav_title)
        self.nav = IconTabBar([('◎', '识别'), ('＋', '注册'), ('◇', '多模态'),
                               ('≡', '记录'), ('⚙', '管理')])
        nv.addWidget(self.nav, 1)
        nav_footer = QLabel(f'v{CURRENT_VERSION}\n{self.config.get("Kiosk", "device_id", "EDGE-KIOSK-01")}\n'
                            f'本地模式 · 数据不出设备')
        nav_footer.setProperty('class', 'faint')
        nav_footer.setAlignment(Qt.AlignLeft)
        nav_footer.setContentsMargins(12, 0, 6, 4)
        nv.addWidget(nav_footer)
        body.addWidget(nav_card)
        # 默认（未解锁）不显示导航：整块宽度都给识别画面，人脸检测区域更大
        nav_card.setVisible(False)

        self.stack = QWidget()
        self.pages = AnimatedStackedWidget()
        self.recognize = RecognizePage()
        self.enroll = EnrollPage()
        self.multimodal = MultimodalPage(self.config, self.repo)
        self.records = RecordsPage(self.events)
        self.admin = AdminPage(self.config, self.repo)
        for page in (self.recognize, self.enroll, self.multimodal, self.records, self.admin):
            self.pages.addWidget(page)
        body.addWidget(self.pages, 1)
        outer.addLayout(body, 1)

        footer = QHBoxLayout()
        footer.setContentsMargins(6, 0, 6, 0)
        self.footer_left = QLabel('')
        self.footer_left.setProperty('class', 'faint')
        self.footer_right = QLabel('')
        self.footer_right.setProperty('class', 'faint')
        footer.addWidget(self.footer_left)
        footer.addStretch(1)
        footer.addWidget(self.footer_right)
        outer.addLayout(footer)

        self.nav.changed.connect(self._switch_page)
        self.nav._buttons[4].setVisible(False)
        self.enroll.enrollRequested.connect(self._enroll_face)
        self.enroll.message.connect(self.toast_message)
        self.multimodal.message.connect(self.toast_message)
        self.multimodal.enrolled.connect(self._after_enroll)
        self.records.message.connect(self.toast_message)
        self.admin.message.connect(self.toast_message)
        self.admin.themeRequested.connect(self._apply_theme)
        self.admin.subjectsChanged.connect(self._after_subjects_changed)
        self.admin.lockRequested.connect(self._lock_admin)
        self.admin.syncRequested.connect(lambda: self.toast_message('云边同步模块将在本批次后续接入', 'info'))
        self.admin.cameraSelected.connect(self._switch_camera_runtime)

        self.toast = Toast(central)
        # 角落里的强制退出热区：极小圆点、无文字，按住 10 秒才退出。
        # 挂在窗口上而不是中央控件上，布局超高时也不会被顶出屏幕。
        self.hold_exit = HoldToExitOverlay(self, hold_ms=10000)
        self.hold_exit.triggered.connect(lambda: force_quit(self))
        self.hold_exit.show()
        self.hold_exit.raise_()
        self.login = AdminLoginOverlay(self.config, central)
        self.login.unlocked.connect(self._on_unlocked)
        self.login.failed.connect(self._on_admin_login_failed)
        self.login.hide()

    # ------------------------------------------------------------------
    def _mind_emit(self, event_type: str, payload: Optional[Dict[str, object]] = None) -> None:
        """向认知运行时旁路桥追加 Qt 界面事件；只写本地 JSONL，失败不影响界面。"""
        try:
            from agent_tools.mind.qt_bridge import emit_qt_event
            node = ''
            try:
                node = self.config.get('Sync', 'device_id', '') or ''
            except Exception:  # noqa: BLE001
                node = ''
            emit_qt_event(event_type, payload or {}, node=node or 'edge-qt')
        except Exception:  # noqa: BLE001
            pass

    def _on_admin_login_failed(self, reason: str) -> None:
        self._mind_emit('qt.admin.login.failed', {'reason': str(reason or 'bad_pin')})

    # ------------------------------------------------------------------
    def _switch_page(self, index: int) -> None:
        if index in (1, 2, 3, 4) and not self._admin_unlocked:
            self._mind_emit('qt.admin.required', {'target_page': int(index)})
            self._ask_admin(index)
            self.nav.set_current(self.pages.currentIndex())
            return
        previous = int(self.pages.currentIndex())
        if previous != int(index):
            self._mind_emit('qt.page.switch', {'from': previous, 'to': int(index)})
        self.pages.fade_to(index)

    def _toggle_admin(self) -> None:
        """右上角按钮：解锁后点它 = 退出管理员模式，回默认识别界面。"""
        if self._admin_unlocked:
            self._lock_admin()
        else:
            self._ask_admin()

    def _ask_admin(self, target_page: int = 4) -> None:
        self._pending_page = target_page
        if self._admin_unlocked:
            self.nav.set_current(target_page)
            self.pages.fade_to(target_page)
            return
        self.login.open()

    def _on_unlocked(self) -> None:
        self._admin_unlocked = True
        self._mind_emit('qt.admin.login.success', {'target_page': int(self._pending_page)})
        # 只有管理员登录后才出现导航栏（也就是“图1”的管理工作台形态）
        self.nav_card.setVisible(True)
        self.lock_btn.setText('管理员已解锁')
        self.lock_btn.setToolTip('点击退出管理员模式，回到默认识别界面')
        self.login.hide()
        target = self._pending_page
        self.nav._buttons[4].setVisible(True)
        self.nav.set_current(target)
        self.pages.fade_to(target)
        self._set_test_mode(True)
        self.admin.refresh()
        self.toast_message('管理员已解锁 · 识别改为测试模式，不记通行', 'ok')

    def _lock_admin(self) -> None:
        if self._admin_unlocked:
            self._mind_emit('qt.admin.lock', {})
        self._admin_unlocked = False
        self._set_test_mode(False)
        self.nav_card.setVisible(False)
        self.nav._buttons[4].setVisible(False)
        self.nav.set_current(0)
        self.pages.fade_to(0)
        self.lock_btn.setText('管理员')
        self.lock_btn.setToolTip('登录管理员（解锁管理页与识别测试）')
        self.recognize.reset_result()
        self.toast_message('已退出管理员模式', 'info')

    def _set_test_mode(self, enabled: bool) -> None:
        """识别测试模式：只看“录没录上/像不像”，不写通行记录、不开门。"""
        self._test_mode = bool(enabled)
        self.recognize.set_test_mode(self._test_mode)
        self.recognize.set_focus_mode(not self._test_mode)
        if self._test_mode:
            self.camera_pill.setToolTip('测试模式：识别结果不计入考勤/门禁')

    def _theme_menu(self) -> None:
        menu = QMenu(self)
        for key, name in theme_names():
            action = QAction(name, menu)
            action.triggered.connect(lambda _=False, k=key: self._apply_theme(k))
            menu.addAction(action)
        menu.exec(self.theme_btn.mapToGlobal(self.theme_btn.rect().bottomLeft()))

    def _apply_theme(self, key: str, persist: bool = True) -> None:
        THEME_MANAGER.apply(QApplication.instance(), key)
        if persist:
            self.config.set('UI', 'theme', key)
        theme = THEME_MANAGER.current
        if getattr(self, 'brand_name', None):
            self.brand_name.setText(f'CAOS <span style="color:{theme.accent}">BIOGUARD</span>')
        if persist:
            self.toast_message(f'已切换主题：{theme.name}', 'info')

    # ------------------------------------------------------------------
    def _start_threads(self) -> None:
        self._inference = InferenceWorker(self.repo, self.config)
        self._inference.resultReady.connect(self._on_result)
        self._inference.statusChanged.connect(self._on_engine_status)
        self._inference.start()

        if self._camera_mode() == 'demo':
            # 默认形态：没有真实摄像头，直接播内置动画。不去试探设备，
            # 免得开机就为"可能不存在的 USB 摄像头"等 1.4 秒再回退。
            self._camera = None
            self._camera_key = ('demo', 0)
            self._start_edge_camera_io()
            self._start_demo()
            self._set_camera_state(False)
            return

        self._camera = CameraWorker(self.config.get_int('Kiosk', 'camera_index', 0),
                                    config=self.config)
        self._camera.frameReady.connect(self._on_frame)
        self._camera.statusChanged.connect(self._on_camera_status)
        self._camera.start()
        self._camera_key = self._resolve_camera_key(self._camera)
        self._start_edge_camera_io()
        self._demo_waits = 0
        self._demo_fallback.start(1400)

    def _camera_mode(self) -> str:
        """演示版默认走内置动画；只有显式配成 live 或云端应用过真实机位才开设备。"""
        mode = str(self.config.get('Kiosk', 'camera_mode', 'demo') or 'demo').strip().lower()
        return 'live' if mode == 'live' else 'demo'

    def _announce_demo_mode(self) -> None:
        """演示模式也对外声明状态：云端据此显示"演示中"，而不是以为有台相机在用。"""
        if self._live_feed is None:
            return
        try:
            self._live_feed.announce()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 边缘机位对外通道：快照 + 本机 IPC（演示版与终端版共用同一套）
    # ------------------------------------------------------------------
    def _resolve_camera_key(self, worker: Optional[CameraWorker]) -> Tuple[str, int]:
        """把配置里的 auto/空 backend 归一到实际枚举用的名字，供云端认机位。"""
        raw = ''
        if worker is not None:
            raw = str(getattr(worker, 'backend', '') or '').strip().lower()
        if not raw:
            raw = str(self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
        if raw in ('', 'auto'):
            raw = 'usb'
        index = int(getattr(worker, 'index', 0) or 0)
        return raw, 0 if raw == 'csi' else index

    def _start_edge_camera_io(self) -> None:
        """发布会话快照 + 开本机 IPC：云端预览不再去抢设备，「应用」有确定回执。"""
        try:
            from sideUI.terminal.livefeed import LiveSnapshot
            backend, index = self._camera_key or ('usb', 0)
            mode = 'demo' if backend == 'demo' else 'live'
            self._live_feed = LiveSnapshot(backend=backend, index=index, mode=mode,
                                           interval=0.8, width=480)
            if mode == 'demo':
                self._live_feed.announce()
                self._demo_announce_timer.start()
        except Exception as exc:
            self._live_feed = None
            print(f'[kiosk] 快照发布不可用，云端预览会退回临时取帧：{exc}', flush=True)
        try:
            from sideUI.terminal.ipc import CameraIpcServer
            self._ipc_server = CameraIpcServer(self._ipc_camera_apply)
            self._ipc_server.start()
        except Exception as exc:
            self._ipc_server = None
            print(f'[kiosk] 本机机位通道启动失败，云端只能走命令文件：{exc}', flush=True)
        self._remote_cmd_timer.start()

    def _persist_camera(self, backend: str, index: int) -> None:
        """云端下发视为持久意图：写 [Camera] / [Kiosk] camera_mode。

        切回演示时只改 camera_mode，保留 [Camera] 里最后一台真实机位，
        下次从演示切回真实时还有目标可选。
        """
        try:
            if backend == 'demo':
                self.config.set('Kiosk', 'camera_mode', 'demo')
                return
            self.config.set('Kiosk', 'camera_mode', 'live')
            self.config.set('Camera', 'backend', backend)
            self.config.set('Camera', 'index', str(int(index)))
            self.config.set('Kiosk', 'camera_index', str(int(index)))
        except Exception as exc:
            print(f'[kiosk] 机位配置写入失败：{exc}', flush=True)

    def _stop_camera_worker(self) -> None:
        """停掉当前采集线程（设备句柄只归本进程，必须先 join 再回收）。"""
        old, self._camera = getattr(self, '_camera', None), None
        if old is None:
            return
        # 按具体已连接槽函数断开，避免无参 disconnect() 触发 libpyside: Failed to disconnect (None)
        # 统一用 getattr 取槽函数：即使窗口构造中途异常缺少部分槽属性，也绝不打断采集线程停止与回收
        for sig_name, slots in (
            ('frameReady', (getattr(self, '_on_frame', None), getattr(self, '_on_demo_frame', None))),
            ('statusChanged', (getattr(self, '_on_camera_status', None),)),
        ):
            try:
                sig = getattr(old, sig_name, None)
            except Exception:
                sig = None
            if sig is None:
                continue
            for slot in slots:
                if slot is None:
                    continue
                try:
                    import warnings
                    with warnings.catch_warnings():
                        # 槽未连接时 PySide6 发 RuntimeWarning 而不抛异常，属预期无操作，局部静默即可
                        warnings.simplefilter('ignore', RuntimeWarning)
                        sig.disconnect(slot)
                except Exception:
                    continue
        try:
            old.stop()
            if not old.wait(3000):
                old.terminate()
                old.wait(1000)
        except Exception:
            pass
        try:
            old.deleteLater()
        except Exception:
            pass

    def _switch_camera_runtime(self, backend: str, index: int,
                               persist: bool = False) -> None:
        """换机位：``demo`` 走内置动画，其它值重启采集线程。

        本地按钮传 ``persist=False``（仅本次运行，演示完不污染现场配置）；
        云端「应用机位」传 ``persist=True``——云端点了应用，现场就该是最终状态。
        """
        if getattr(self, '_shutting_down', False):
            return
        backend = (backend or '').strip().lower()
        self._stop_camera_worker()
        self._stop_demo()
        self._camera_frames = 0
        self._set_camera_state(False)

        if backend == 'demo':
            self._camera_key = ('demo', 0)
            if self._live_feed is not None:
                self._live_feed.set_camera('demo', 0)
                self._live_feed.set_mode('demo')
                self._live_feed.announce()
            self._demo_announce_timer.start()
            self._start_demo()
            if persist:
                self._persist_camera('demo', 0)
            self.toast_message('当前为演示模式（内置动画，无真实摄像头）', 'info')
            return

        if self._live_feed is not None:
            self._live_feed.set_mode('live')
        self._demo_announce_timer.stop()
        worker = CameraWorker(int(index), config=self.config, backend=backend, parent=self)
        worker.frameReady.connect(self._on_frame)
        worker.statusChanged.connect(self._on_camera_status)
        self._camera = worker
        worker.start()
        self._camera_key = self._resolve_camera_key(worker)
        if self._live_feed is not None:
            self._live_feed.set_camera(*self._camera_key)
        if persist:
            self._persist_camera(self._camera_key[0], self._camera_key[1])
        self._demo_waits = 0
        self._demo_fallback.start(1600)
        if persist:
            self.toast_message(f'云端已应用机位 {self._camera_key[0]} #{self._camera_key[1]}'
                               '（已写入配置）', 'info')
        else:
            self.toast_message(f'本次运行已切换到 {backend or "auto"} #{index}（未写入配置）',
                               'info')

    def _ipc_camera_apply(self, cmd: Dict) -> Dict:
        """本机 IPC 入口（跑在 IPC 线程）：派回 UI 线程执行，等结果再回复。"""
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
            return {'ok': False, 'message': '演示版忙，5 秒内没完成切换'}
        return box.get('result') or {'ok': False, 'message': '没有拿到执行结果'}

    def _apply_camera_command(self, cmd: Dict) -> Dict:
        """在 UI 线程执行云端命令：校验 → 写配置 → 热切换；同机位不重复重启。"""
        backend = str(cmd.get('backend') or 'usb').strip().lower()
        if backend not in ('usb', 'csi', 'gstreamer', 'demo'):
            return {'ok': False, 'message': f'不支持的 backend: {backend}'}
        try:
            index = int(cmd.get('index') or 0)
        except (TypeError, ValueError):
            return {'ok': False, 'message': 'index 必须是整数'}
        if backend in ('csi', 'demo'):
            index = 0
        if getattr(self, '_shutting_down', False):
            return {'ok': False, 'message': '演示版正在退出，未执行切换'}
        camera = {'backend': backend, 'index': index}
        running = self._camera is not None and self._camera.isRunning()
        if backend == 'demo':
            running = running or self._demo is not None
        if (backend, index) == self._camera_key and running:
            self._persist_camera(backend, index)
            return {'ok': True, 'applied': False, 'camera': camera,
                    'message': f'已经是当前机位（{backend} #{index}），未重启采集'}
        self._switch_camera_runtime(backend, index, persist=True)
        return {'ok': True, 'applied': True, 'camera': camera,
                'message': f'已切换到 {backend} #{index}，采集线程重启中'}

    def _poll_remote_camera_cmd(self) -> None:
        """旧版降级通道的残留读取：边缘不再写命令文件，只防旧文件遗留。

        云端切换现在要求双方在线，只走本机 IPC；文件通道已停用。
        """
        if getattr(self, '_shutting_down', False):
            return
        try:
            from sideUI.terminal.livefeed import poll_command, write_ack
        except Exception:
            return
        try:
            cmd = poll_command(self._remote_cmd_last_id)
        except Exception:
            return
        if not cmd:
            return
        cmd_id = str(cmd.get('id') or '')
        self._remote_cmd_last_id = cmd_id
        result = self._apply_camera_command(cmd)
        try:
            write_ack(cmd_id, bool(result.get('ok')),
                      str(result.get('message') or ''),
                      str(result.get('camera', {}).get('backend') or cmd.get('backend') or ''),
                      int(result.get('camera', {}).get('index', cmd.get('index', 0)) or 0))
        except Exception:
            pass

    def _start_demo(self, interim: bool = False) -> None:
        """起内置演示画面。

        ``interim=True`` 表示摄像头还在打开（CSI 要 2s+），先用演示垫着，
        摄像头真出帧了立刻换掉；所以此时不能停摄像头线程。
        """
        if self._demo is not None:
            return
        if not interim and self._camera is not None:
            try:
                self._camera.frameReady.disconnect()
                self._camera.statusChanged.disconnect()
                self._camera.stop()
            except Exception:
                pass
        self._demo_interim = interim
        self._demo = DemoStreamWorker()
        self._demo.frameReady.connect(self._on_demo_frame)
        self._demo.statusChanged.connect(self._on_camera_status)
        self._demo.start()
        self._set_camera_state(False)

    def _stop_demo(self) -> None:
        if self._demo is None:
            return
        worker, self._demo = self._demo, None
        try:
            worker.frameReady.disconnect()
            worker.statusChanged.disconnect()
        except Exception:
            pass
        try:
            worker.stop()
            # 必须等线程真正退出：QThread 在运行中被回收会直接 abort 整个进程
            if not worker.wait(3000):
                worker.terminate()
                worker.wait(1000)
        except Exception:
            pass

    def _set_camera_state(self, live: bool) -> None:
        """统一摄像头在线/离线表现：绿=已连接、红=未连接，画面装饰只留离线时。"""
        self._camera_live = bool(live)
        if getattr(self, 'recognize', None) is not None:
            self.recognize.canvas.set_decor(not live)
        if live:
            self.camera_pill.set_state('ok', '● 已连接摄像头')
            self.camera_pill.setToolTip('摄像头已连接，画面为实时图像')
        else:
            self.camera_pill.set_state('danger', '● 未连接摄像头')
            self.camera_pill.setToolTip('未连接摄像头，显示内置演示画面')

    def _fallback_demo(self) -> None:
        """1.4 秒没画面就先垫演示，再给摄像头两轮机会；确认不来才停线程。"""
        if self._camera_frames > 0:
            return
        camera = self._camera
        opening = bool(camera is not None and camera.isRunning()
                       and getattr(camera, 'info', None) is None)
        if self._demo is None:
            self._start_demo(interim=opening)
        self._demo_waits = getattr(self, '_demo_waits', 0) + 1
        if opening and self._demo_waits < 3:
            self._demo_fallback.start(2500)
            return
        if camera is not None:
            try:
                camera.stop()
            except Exception:
                pass

    def _on_demo_frame(self, frame: np.ndarray) -> None:
        """演示帧：不跑推理、不进业务，只在没有摄像头画面时填充监控区。"""
        if getattr(self, '_shutting_down', False) or self._camera_frames > 0:
            return
        self.recognize.set_frame(frame)

    def _on_camera_status(self, text: str, ok: bool) -> None:
        sender = self.sender()
        if sender is self._demo:
            # 演示流永远代表“没有摄像头”，不要把它的状态当成在线
            self._set_camera_state(False)
            self.recognize.set_status('未连接摄像头', False)
            return
        # 摄像头线程收尾时的「已停止」不应覆盖已接管的演示流
        if sender is self._camera and self._demo is not None and not ok and '停止' in text:
            return
        if not ok and self._demo is not None:
            # 已经用演示垫着，就别让“打开失败”把画面打回空白
            self.recognize.set_status('未连接摄像头', False)
            return
        self._set_camera_state(bool(ok))
        self.recognize.set_status('已连接摄像头' if ok else '未连接摄像头', bool(ok))
        if not ok and sender is self._camera and ('不可用' in text or '中断' in text or '异常' in text):
            self._demo_kick.start(200)

    def _on_engine_status(self, text: str, ok: bool) -> None:
        short = '人脸引擎就绪' if ok else '人脸引擎降级'
        self.engine_pill.set_state('ok' if ok else 'warn', short)
        self.engine_pill.setToolTip(text)
        self.recognize.set_engine(text, ok)
        if not ok:
            self.footer_right.setToolTip(text)

    def _on_frame(self, frame: np.ndarray) -> None:
        """摄像头帧：真正连上后画面保持干净，同时撤掉垫场演示。"""
        if getattr(self, '_shutting_down', False):
            return
        self._camera_frames += 1
        if self._demo is not None:
            self._stop_demo()
            self._set_camera_state(True)
        if self._live_feed is not None:
            self._live_feed.publish(frame)
        self._frame_count += 1
        if self._frame_count % 2 == 0 and self._inference is not None:
            self._inference.submit(frame)
        self.recognize.set_frame(frame)
        self.enroll.set_frame(frame)
        self.multimodal.set_frame(frame)
        if self.enroll.preview.pixmap().isNull():
            self.enroll.set_preview(frame)

    def _on_result(self, result: FaceResult) -> None:
        if result.bbox is not None:
            self.recognize.set_detection(result.bbox)
        else:
            self.recognize.set_detection(None)
        if result.reason == '人脸引擎未加载':
            self.recognize.set_engine('人脸引擎未加载（可继续多模态）', False)
            return
        if result.faces == 0:
            return
        now = time.time()
        key = result.name or result.reason or 'unknown'
        cooldown = self.config.get_float('Kiosk', 'cooldown', 3.0)
        # 防旁路：Kiosk 演示端没有多因子核验弹窗，若人员配置了非纯人脸策略，绝不能仅凭刷脸直接开门。
        effective_passed = bool(result.passed)
        effective_reason = result.reason or ''
        if result.passed and result.name and not self._test_mode:
            try:
                ok_scope, scope_reason = (self.repo.subject_device_allowed(result.name)
                                          if callable(getattr(self.repo, 'subject_device_allowed', None))
                                          else (True, ''))
                if not ok_scope:
                    effective_passed = False
                    effective_reason = scope_reason or '当前设备无权使用该特征'
            except Exception as exc:
                effective_passed = False
                effective_reason = f'通行权限检查异常，拒绝放行（{exc}）'
            try:
                from biometrics.mfa import PolicyStore
                ps = getattr(self, '_mfa_policy_store', None)
                if ps is None:
                    ps = PolicyStore(self.repo.bio_store)
                    self._mfa_policy_store = ps
                pol = ps.effective(result.name) or {}
                factors = list(pol.get('factors') or [])
                if effective_passed and pol.get('configured') and pol.get('enabled') and factors and set(factors) != {'face'}:
                    effective_passed = False
                    effective_reason = (
                        f'该人员已配置多因子策略（{pol.get("rule", "all")}: {"+".join(factors)}），'
                        'Kiosk 演示端不支持多因子核验放行，请到主终端（terminal）完成核验'
                    )
            except Exception as exc:  # noqa: BLE001
                # fail-closed：策略库读取异常时不贸然放行门禁
                effective_passed = False
                effective_reason = f'多因子策略状态读取异常，拒绝仅凭人脸开门（{exc}）'
        shown = False
        if now - self._last_emit.get(key, 0) >= cooldown:
            self._last_emit[key] = now
            shown = True
        self.recognize.set_result(result.name, effective_passed, result.score,
                                  result.liveness, result.latency_ms, effective_reason,
                                  test=self._test_mode)
        # 测试模式只验证“录没录上、像不像”，不写通行库、不触发开门
        if not self._test_mode and shown and (effective_passed or result.name or result.liveness < 0.55):
            self.events.add(EdgeEvent(
                ts=now, subject=result.name or '未注册人员', modality='face',
                score=result.score, liveness=result.liveness, passed=effective_passed,
                device_id=self.config.get('Kiosk', 'device_id', ''),
                detail=effective_reason or ('活体 %.2f' % result.liveness)))
            self._refresh_stats()
            if effective_passed and self.hardware is not None:
                self.hardware.unlock()
        self._result_clear_timer.start(2600)

    def _clear_result(self) -> None:
        self.recognize.reset_result()

    # ------------------------------------------------------------------
    def _enroll_face(self, name: str, frame: np.ndarray) -> None:
        self.enroll.set_busy(True)
        self.enroll.set_preview(frame)

        def job():
            from biometrics import BioSample
            from biometrics.engines.face import FaceEngine
            engine = FaceEngine()
            engine.get_face_app()
            tmpl = engine.extract(BioSample.image(frame))
            if tmpl.quality < 0.45:
                raise ValueError(f'人脸质量不足（{tmpl.quality:.2f}），请正对光源重拍')
            bbox = tmpl.arrays['bbox'].reshape(-1).astype(int)
            crop = frame[max(0, bbox[1]):bbox[3], max(0, bbox[0]):bbox[2]].copy()
            if crop.size == 0:
                raise ValueError('未能截取有效人脸原图，请调整位置后重拍')
            emb = tmpl.arrays['embedding'].reshape(-1)
            self.repo.add_face(name, emb, crop, quality=tmpl.quality)
            return {'quality': tmpl.quality, 'crop': crop}

        def done(result):
            self.enroll.set_result(True, f'注册成功 · 质量 {result["quality"]:.2f}')
            self.toast_message(f'{name} 已注册人脸模板', 'ok')
            if result.get('crop'):
                self.enroll.set_preview(result['crop'])
            if self._inference:
                self._inference.refresh_gallery()
            self.admin.refresh()
            self.events.add(EdgeEvent(time.time(), name, 'face', 1.0, 1.0, True,
                                      self.config.get('Kiosk', 'device_id', ''), '管理员注册'))

        def failed(text: str):
            self.enroll.set_result(False, text)
            self.toast_message(text, 'danger')

        run_task(self._pool, job, done, failed)

    def _after_enroll(self, subject: str, modality: str) -> None:
        self.admin.refresh()
        self.toast_message(f'{subject} 的 {modality} 模板已入库', 'ok')

    def _after_subjects_changed(self) -> None:
        if self._inference:
            self._inference.refresh_gallery()
        self._refresh_stats()

    # ------------------------------------------------------------------
    def _tick_clock(self) -> None:
        now = datetime.now()
        self.clock.setText(now.strftime('%H:%M:%S'))
        self.date.setText(f'{now:%Y-%m-%d}  星期{"一二三四五六日"[now.weekday()]}')
        self.footer_left.setText(f'{self.config.get("Kiosk", "company", "Caos BioGuard")} · '
                                 f'{self.config.get("Kiosk", "device_id", "EDGE-KIOSK-01")} · '
                                 f'v{CURRENT_VERSION}')
        self.footer_right.setText(f'本地 SQLite WAL · 主题 {THEME_MANAGER.current.name} · FPS {self._fps:.0f}')

    def _tick_fps(self) -> None:
        self._fps = float(self._frame_count - self._last_fps_count)
        self._last_fps_count = self._frame_count

    def _refresh_stats(self) -> None:
        stats = self.events.stats_today()
        self.recognize.set_stats(stats)
        self.recognize.set_recent(self.events.recent(limit=4))
        self.records.refresh()
        self.admin.set_today(stats.get('total', 0))

    def toast_message(self, text: str, state: str = 'ok') -> None:
        self.toast.show_message(text, state)

    # ------------------------------------------------------------------
    def _place_hold_exit(self) -> None:
        """把退出热区钉在右下角、抬到底部状态文字上方；全屏切换/布局超高都不影响。"""
        widget = getattr(self, 'hold_exit', None)
        if widget is None:
            return
        widget.move(self.width() - widget.width() - 10,
                    self.height() - widget.height() - 34)
        widget.raise_()

    def showEvent(self, event):
        super().showEvent(event)
        self._place_hold_exit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cw = self.centralWidget()
        if cw is None:
            return
        self._place_hold_exit()
        if getattr(self, 'toast', None):
            self.toast.setGeometry(self.centralWidget().rect())
            self.toast._reposition()
        if getattr(self, 'login', None):
            self.login.setGeometry(self.centralWidget().rect())

    def keyPressEvent(self, event):
        if handle_exit_key(event):
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        self._shutting_down = True
        for timer in (self._demo_fallback, self._demo_kick, self._result_clear_timer,
                      self._stats_timer, self._fps_timer, self._clock,
                      getattr(self, '_remote_cmd_timer', None),
                      getattr(self, '_demo_announce_timer', None)):
            try:
                timer.stop()
            except Exception:
                pass
        if getattr(self, '_ipc_server', None) is not None:
            try:
                self._ipc_server.stop()
            except Exception:
                pass
            self._ipc_server = None
        if getattr(self, '_live_feed', None) is not None:
            try:
                self._live_feed.clear()
            except Exception:
                pass
        for worker in (self._inference, self._camera, self._demo):
            if worker is None:
                continue
            for sig in ('frameReady', 'resultReady', 'statusChanged'):
                try:
                    getattr(worker, sig).disconnect()
                except Exception:
                    pass
            try:
                worker.stop()
                if not worker.wait(5000):
                    worker.terminate()
                    worker.wait(1000)
            except Exception:
                pass
        try:
            QApplication.processEvents()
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
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName('Caos BioGuard Kiosk')
    app.setStyle('Fusion')
    config = KioskConfig()
    from sideUI.cursor_autohide import CursorAutoHide
    app._cursor_autohide = CursorAutoHide(
        app, config.get_int('UI', 'cursor_hide_timeout_ms', 5000))
    THEME_MANAGER.apply(app, config.get('UI', 'theme', 'obsidian'))
    window = KioskWindow()
    fullscreen = (config.get_bool('Startup', 'force_fullscreen', True)
                  or config.get_bool('Kiosk', 'fullscreen', True))
    if fullscreen:
        window.resize(window.screen().geometry().size() if window.screen() else window.size())
        window.showFullScreen()
    else:
        window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
