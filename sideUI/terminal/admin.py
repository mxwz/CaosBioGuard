"""全屏管理台：与识别画面完全分离，只在通过认证后整屏接管。

设计原则
--------
- **不在识别页里塞设置**：管理台是一整套独立界面，退出后回到纯识别；
- **整屏三栏**：左侧图标导航、顶部状态与自动锁定、右侧内容滚动区；
- **小屏可用**：1024×600 下导航收窄为 84px，内容全部放进 QScrollArea；
- **所有操作可回退**：参数保存后立即生效，人脸录入单帧采集并自动保存，删除需选中行。
"""

from __future__ import annotations

import os
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

import numpy as np
from PySide6.QtCore import QEvent, QPoint, QRectF, Qt, QTime, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QBoxLayout, QCheckBox, QComboBox,
                               QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QPushButton, QScrollArea,
                               QSizePolicy, QSlider, QSpinBox, QStackedWidget,
                               QTableWidget, QTableWidgetItem, QTimeEdit, QVBoxLayout,
                               QWidget)

from ui_kit import (THEMES, THEME_MANAGER, Card, MetricTile, SectionHeader, StatusPill,
                    theme_names)
from version import CURRENT_VERSION

from sideUI.cloud_sync import CloudSyncClient

from .auth import AdminAuth, AdminSession, face_template
from .camera import CameraOption, CameraPreviewWorker, CameraProbeWorker
from .fingerprint import FingerprintProbeWorker

# 慢退出的采集/探测线程强引用集合：防止 Python 侧提前丢引用导致
# Qt 在子线程仍运行时析构 QThread（QThread: Destroyed while thread is still running 崩溃）
_RETIRED_THREADS: set = set()
_RETIRED_LOCK = threading.Lock()


def _retire_qthread(worker, wait_ms: int = 800) -> None:
    """停止并回收 QThread；超时未退出则保活到 finished 再 deleteLater，绝不半途中析构。"""
    if worker is None:
        return
    for signal_name in ('frameReady', 'statusChanged', 'probed'):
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
            worker.deleteLater()
            return
    except Exception:
        pass
    with _RETIRED_LOCK:
        _RETIRED_THREADS.add(worker)

    def _done(w=worker):
        with _RETIRED_LOCK:
            _RETIRED_THREADS.discard(w)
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
from .tokens import LAYOUT_LABELS, EXPOSURE_LABELS, admin_metrics
from .widgets import CameraPreview, RailButton, _c, _font, _rgba


class AdminBackdrop(QWidget):
    """管理台背景：纯色 + 细网格 + 顶部一层极淡光晕，不跑动画。"""

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(theme.bg))
        p.setPen(QPen(_c(theme.accent, 10), 1))
        step = 56
        for x in range(0, self.width(), step):
            p.drawLine(x, 0, x, self.height())
        for y in range(0, self.height(), step):
            p.drawLine(0, y, self.width(), y)
        from PySide6.QtGui import QLinearGradient, QBrush
        grad = QLinearGradient(0, 0, 0, max(1, self.height() * 0.45))
        grad.setColorAt(0, _c(theme.accent, 18))
        grad.setColorAt(1, _c(theme.accent, 0))
        p.fillRect(self.rect(), QBrush(grad))
        p.end()


class ThemeSwatch(QPushButton):
    """可视化主题卡片：底色 + 主色条 + 名称。"""

    def __init__(self, key: str, name: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.theme_key = key
        self.theme_name = name
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumSize(150, 92)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setToolTip(f'切换为「{name}」')

    def paintEvent(self, event) -> None:
        theme = THEMES.get(self.theme_key, THEME_MANAGER.current)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(QPen(_c(THEME_MANAGER.current.accent if self.isChecked()
                         else THEME_MANAGER.current.border, 220), 2))
        p.setBrush(QColor(theme.bg))
        p.drawRoundedRect(rect, 14, 14)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(theme.accent))
        p.drawRoundedRect(QRectF(rect.left() + 12, rect.top() + 12, 30, 5), 2.5, 2.5)
        p.setBrush(QColor(theme.surface_2))
        p.drawRoundedRect(QRectF(rect.left() + 12, rect.top() + 26,
                                 rect.width() * 0.5, 10), 5, 5)
        p.setBrush(QColor(theme.border))
        p.drawRoundedRect(QRectF(rect.left() + 12, rect.top() + 42,
                                 rect.width() * 0.34, 8), 4, 4)
        p.setFont(_font(13, QFont.Weight.DemiBold))
        p.setPen(QColor(theme.text))
        p.drawText(QRectF(rect.left() + 12, rect.bottom() - 30, rect.width() - 24, 22),
                   Qt.AlignLeft | Qt.AlignVCenter, self.theme_name)
        if self.isChecked():
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(theme.accent))
            p.drawEllipse(QRectF(rect.right() - 22, rect.top() + 10, 10, 10))
        p.end()


class AdminConsole(QWidget):
    """整屏管理台。"""

    lockRequested = Signal()
    themeRequested = Signal(str)
    subjectsChanged = Signal()
    purposeChanged = Signal(str)
    message = Signal(str, str)
    # 云端测试/保存后的状态：ok / warn / danger / idle + 说明
    cloudStatus = Signal(str, str)
    # 摄像头机位切换：backend（usb/csi）+ index；由 shell 热重启主采集线程
    cameraChanged = Signal(str, int)
    # 浅待机参数保存后立即生效（由 shell 重新读取 [Terminal] standby_*）
    standbyChanged = Signal()

    def __init__(self, config, repo, events, auth: AdminAuth,
                 parent: Optional[QWidget] = None, attendance=None) -> None:
        super().__init__(parent)
        self.config = config
        self.repo = repo
        self.events = events
        self.auth = auth
        self.attendance = attendance
        self.cloud_client = CloudSyncClient(config)
        self._session: Optional[AdminSession] = None
        self._frame: Optional[np.ndarray] = None
        self._page_bodies: List[QWidget] = []
        self._engine = None
        self.model_provider = None
        self.pool = None
        # 摄像头切换：探测结果、探测线程、预览线程与「预览是否就是主视频流」
        self._camera_options: List[CameraOption] = []
        self._camera_scanned = False
        self._probe: Optional[CameraProbeWorker] = None
        self._cam_preview: Optional[CameraPreviewWorker] = None
        self._cam_preview_active = False
        # 指纹采集器（拔插式）：探测线程/最近快照/驱动参数控件
        self._fp_probe: Optional[FingerprintProbeWorker] = None
        self._fp_snapshot: Optional[Dict[str, Any]] = None
        self._fp_scanned = False
        self._fp_param_widgets: Dict[str, tuple] = {}
        self._fp_pending_prefer: Optional[tuple] = None
        # --preview 演示模式没有真实采集线程，管理台也不该去抢设备
        self._hardware_live = not bool(getattr(parent, 'preview', True))
        # 由 shell 注入：当前主识别视频流是否真的在采集、以及首选机位键（auto 下树莓派应解到 CSI）
        self.camera_key_provider = None
        self.main_stream_running_provider = None
        self._enroll_host: Optional[QWidget] = None
        self._enroll_panel: Optional['EnrollPanel'] = None
        self._mfa_modal_host: Optional[QWidget] = None
        self._mfa_modal_panel = None
        self._pending_whole_delete: tuple = ()
        self._nav_buttons: List[QPushButton] = []
        self.setAttribute(Qt.WA_StyledBackground, False)
        self._build()
        self._apply_responsive(self.width())
        self.refresh()

    # ------------------------------------------------------------------
    # 构建
    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.backdrop = AdminBackdrop(self)
        self.backdrop.lower()

        # 左侧导航
        self.rail = QFrame(self)
        self.rail.setObjectName('AdminRail')
        self.rail.setFixedWidth(104)
        rail_box = QVBoxLayout(self.rail)
        rail_box.setContentsMargins(10, 18, 10, 16)
        rail_box.setSpacing(8)
        self.logo = QLabel('CB')
        self.logo.setAlignment(Qt.AlignCenter)
        self.logo.setFixedSize(44, 44)
        self.logo.setStyleSheet(
            f'background:{_rgba(THEME_MANAGER.current.accent, 0.16)};'
            f'color:{THEME_MANAGER.current.accent}; border-radius:12px;'
            f'font-size:15px; font-weight:800; letter-spacing:1px;')
        rail_box.addWidget(self.logo, 0, Qt.AlignHCenter)
        rail_box.addSpacing(10)

        self.stack = QStackedWidget(self)
        items = (('overview', '概览'), ('people', '人员'), ('attendance', '考勤'),
                 ('params', '参数'), ('appearance', '外观'), ('cloud', '云端'),
                 ('system', '系统'))
        for idx, (kind, label) in enumerate(items):
            btn = RailButton(kind, label)
            btn.clicked.connect(lambda _=False, i=idx: self._show_page(i))
            rail_box.addWidget(btn)
            self._nav_buttons.append(btn)
        self._nav_buttons[0].setChecked(True)
        rail_box.addStretch(1)
        self.lock_btn = RailButton('lock', '锁定')
        self.lock_btn.clicked.connect(self.lockRequested.emit)
        rail_box.addWidget(self.lock_btn)
        root.addWidget(self.rail)

        # 右侧内容
        content = QWidget(self)
        content.setObjectName('AdminContent')
        root.addWidget(content, 1)
        outer = QVBoxLayout(content)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        header = QWidget(content)
        header.setFixedHeight(78)
        head = QHBoxLayout(header)
        head.setContentsMargins(26, 14, 24, 12)
        head.setSpacing(14)
        self._head = head
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = QLabel('管理中心')
        self.title.setProperty('class', 'h1')
        self.subtitle = QLabel('')
        self.subtitle.setProperty('class', 'cap')
        titles.addWidget(self.title)
        titles.addWidget(self.subtitle)
        head.addLayout(titles)
        head.addStretch(1)
        self.session_pill = StatusPill('已解锁', 'ok')
        head.addWidget(self.session_pill)
        self.countdown = QLabel('自动锁定 02:00')
        self.countdown.setProperty('class', 'cap')
        head.addWidget(self.countdown)
        self.back_btn = QPushButton('锁定并返回识别')
        self.back_btn.setProperty('class', 'primary')
        self.back_btn.setMinimumHeight(38)
        self.back_btn.clicked.connect(self.lockRequested.emit)
        head.addWidget(self.back_btn)
        outer.addWidget(header)

        self.pages = QStackedWidget(content)
        outer.addWidget(self.pages, 1)
        self.pages.addWidget(self._scroll(self._build_overview()))
        self.pages.addWidget(self._scroll(self._build_people()))
        self.pages.addWidget(self._scroll(self._build_attendance()))
        self.pages.addWidget(self._scroll(self._build_params()))
        self.pages.addWidget(self._scroll(self._build_appearance()))
        self.pages.addWidget(self._scroll(self._build_cloud()))
        self.pages.addWidget(self._scroll(self._build_system()))

        self.cloudStatus.connect(self._on_cloud_status)

        self._session_timer = QTimer(self)
        self._session_timer.setInterval(1000)
        self._session_timer.timeout.connect(self._tick_session)

    def _scroll(self, body: QWidget) -> QScrollArea:
        area = QScrollArea(self)
        area.setProperty('class', 'page')
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.setWidget(body)
        return area

    def _page(self) -> QWidget:
        page = QWidget()
        page.setProperty('class', 'pageBody')
        box = QVBoxLayout(page)
        box.setContentsMargins(26, 10, 26, 24)
        box.setSpacing(16)
        self._page_bodies.append(page)
        return page

    # ------------------------------------------------------------------
    # 概览
    # ------------------------------------------------------------------
    def _build_overview(self) -> QWidget:
        page = self._page()
        box = page.layout()
        tiles = QHBoxLayout()
        tiles.setSpacing(12)
        self.tile_total = MetricTile('今日通行', '0', '含拒绝')
        self.tile_pass = MetricTile('通过', '0', '已放行')
        self.tile_deny = MetricTile('拒绝', '0', '未匹配/活体失败')
        self.tile_subjects = MetricTile('在册人员', '0', '人脸 + 多模态')
        for tile in (self.tile_total, self.tile_pass, self.tile_deny, self.tile_subjects):
            tiles.addWidget(tile)
        box.addLayout(tiles)

        row = QHBoxLayout()
        row.setSpacing(14)
        recent = Card()
        rl = QVBoxLayout(recent)
        rl.setContentsMargins(18, 16, 18, 14)
        rl.setSpacing(10)
        bar = QHBoxLayout()
        bar.addWidget(SectionHeader('最近事件', '本机 SQLite · 断网不丢'))
        bar.addStretch(1)
        refresh = QPushButton('刷新')
        refresh.setProperty('class', 'ghost')
        refresh.clicked.connect(self.refresh)
        bar.addWidget(refresh)
        rl.addLayout(bar)
        self.recent_table = QTableWidget(0, 4)
        self.recent_table.setHorizontalHeaderLabels(['时间', '主体', '模态', '结果'])
        self._style_table(self.recent_table)
        header = self.recent_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        rl.addWidget(self.recent_table, 1)
        row.addWidget(recent, 3)

        preview_card = Card()
        pl = QVBoxLayout(preview_card)
        pl.setContentsMargins(16, 14, 16, 14)
        pl.setSpacing(10)
        pl.addWidget(SectionHeader('实时画面', '用于核对机位与识别质量'))
        self.preview = CameraPreview()
        self.preview.setMinimumHeight(190)
        self.preview.set_caption('PREVIEW')
        pl.addWidget(self.preview, 1)
        pills = QHBoxLayout()
        pills.setSpacing(8)
        self.engine_pill = StatusPill('引擎待检测', 'idle')
        self.camera_pill = StatusPill('视频流待检测', 'idle')
        pills.addWidget(self.engine_pill)
        pills.addWidget(self.camera_pill)
        pills.addStretch(1)
        pl.addLayout(pills)
        row.addWidget(preview_card, 2)
        box.addLayout(row, 1)
        page.setMinimumHeight(560)
        return page

    def _style_table(self, table: QTableWidget) -> None:
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setMinimumHeight(180)

    # ------------------------------------------------------------------
    # 人员
    # ------------------------------------------------------------------
    def _build_people(self) -> QWidget:
        page = self._page()
        box = page.layout()
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        bar = QHBoxLayout()
        self._people_bar = bar
        bar.setSpacing(10)
        bar.addWidget(SectionHeader('人员与模板', '可按单个特征删除（人脸/某根手指/NFC/签名/声纹），也可删除整人'))
        bar.addStretch(1)
        self.people_filter = QLineEdit()
        self.people_filter.setPlaceholderText('搜索姓名')
        self.people_filter.setProperty('class', 'search')
        self.people_filter.setFixedWidth(200)
        self.people_filter.textChanged.connect(self._filter_people)
        bar.addWidget(self.people_filter)
        layout.addLayout(bar)

        # 录入入口单独一行，避免在 1024×600 小屏被挤成看不清；指纹与其它特征都有明确按钮
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.enroll_btn = QPushButton('＋ 录入人脸')
        self.enroll_btn.setProperty('class', 'primary')
        self.enroll_btn.setMinimumHeight(36)
        self.enroll_btn.clicked.connect(self._open_enroll)
        actions.addWidget(self.enroll_btn)
        self.fp_enroll_btn = QPushButton('＋ 录入指纹')
        self.fp_enroll_btn.setMinimumHeight(36)
        self.fp_enroll_btn.setToolTip('打开指纹录入面板（当前生效的拔插式采集器，如 ZKTeco Live 20R），现场按压采集并保存模板')
        self.fp_enroll_btn.clicked.connect(self._open_fingerprint_enroll)
        actions.addWidget(self.fp_enroll_btn)
        self.factor_enroll_btn = QPushButton('更多特征（签名/声纹/NFC）')
        self.factor_enroll_btn.setMinimumHeight(36)
        self.factor_enroll_btn.setToolTip('录入手写签名、声纹（本机麦克风现场实采）、NFC 门禁卡；录入指纹请直接点左侧「＋ 录入指纹」')
        self.factor_enroll_btn.clicked.connect(self._open_feature_enroll)
        actions.addWidget(self.factor_enroll_btn)
        self.policy_btn = QPushButton('认证因子')
        self.policy_btn.setMinimumHeight(36)
        self.policy_btn.setToolTip('为选中人员配置单因子或多因子核验策略（all / any），不配置则默认人脸单因子')
        self.policy_btn.clicked.connect(self._open_policy_config)
        actions.addWidget(self.policy_btn)
        actions.addStretch(1)
        self.del_feature_btn = QPushButton('删除单个特征…')
        self.del_feature_btn.setProperty('class', 'danger')
        self.del_feature_btn.setMinimumHeight(36)
        self.del_feature_btn.setToolTip('选择人员后，勾选要删除的某一项特征（人脸、某一根手指、NFC 卡、签名或声纹），保留其他特征')
        self.del_feature_btn.clicked.connect(self._open_delete_features)
        actions.addWidget(self.del_feature_btn)
        self.del_btn = QPushButton('删除整人')
        self.del_btn.setProperty('class', 'danger')
        self.del_btn.setMinimumHeight(36)
        self.del_btn.setToolTip('删除该主体及其全部特征（需再次点击确认）')
        self.del_btn.clicked.connect(self._delete_selected)
        actions.addWidget(self.del_btn)
        layout.addLayout(actions)

        self.people_table = QTableWidget(0, 4)
        self.people_table.setHorizontalHeaderLabels(['主体', '人脸模板', '多模态模板', '最近更新'])
        self._style_table(self.people_table)
        header = self.people_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in (1, 2, 3):
            header.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        layout.addWidget(self.people_table, 1)

        self.people_empty = QLabel('还没有录入人员。点击「录入人脸」开始，单帧采集即可保存。')
        self.people_empty.setProperty('class', 'cap')
        self.people_empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.people_empty)
        box.addWidget(card, 1)
        page.setMinimumHeight(520)
        return page

    # ------------------------------------------------------------------
    # 考勤
    # ------------------------------------------------------------------
    def _build_attendance(self) -> QWidget:
        page = self._page()
        box = page.layout()

        mode_card = Card()
        self.mode_card = mode_card
        mode_card.setMaximumWidth(330)
        ml = QVBoxLayout(mode_card)
        ml.setContentsMargins(18, 16, 18, 16)
        ml.setSpacing(10)
        top = QHBoxLayout()
        top.addWidget(SectionHeader('运行用途', '切换立即生效，无需重启'))
        top.addStretch(1)
        self.purpose_pill = StatusPill('门禁模式', 'idle')
        top.addWidget(self.purpose_pill)
        ml.addLayout(top)

        modes = QVBoxLayout()
        modes.setSpacing(8)
        self.mode_buttons: Dict[str, QPushButton] = {}
        for key, title in (('access', '门禁模式'), ('attendance', '考勤模式')):
            btn = QPushButton(title)
            btn.setProperty('class', 'swatch')
            btn.setCheckable(True)
            btn.setMinimumHeight(40)
            btn.clicked.connect(lambda _=False, k=key: self._switch_purpose(k))
            self.mode_buttons[key] = btn
            modes.addWidget(btn)
        ml.addLayout(modes)
        cap = QLabel('门禁：识别通过即放行；考勤：按班次记录签到/签退/外出，可配置是否联动开闸。')
        cap.setProperty('class', 'cap')
        cap.setWordWrap(True)
        ml.addWidget(cap)
        ml.addStretch(1)

        rule_card = Card()
        rl = QVBoxLayout(rule_card)
        rl.setContentsMargins(22, 20, 22, 20)
        rl.setSpacing(14)
        rl.addWidget(SectionHeader(
            '班次制度',
            '签到只看上班窗内首次刷脸；签退看下班窗，窗外的刷脸只记出入'))
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(9)
        for column in (0, 1, 2, 3):
            grid.setColumnStretch(column, 0)
        grid.setColumnStretch(4, 1)

        def qtime(text: str, fallback: QTime) -> QTime:
            value = QTime.fromString(str(text), 'HH:mm:ss')
            if not value.isValid():
                value = QTime.fromString(str(text), 'HH:mm')
            return value if value.isValid() else fallback

        def time_edit(key: str, fallback: QTime) -> QTimeEdit:
            widget = QTimeEdit()
            widget.setDisplayFormat('HH:mm:ss')
            widget.setTime(qtime(self.config.get('Terminal', key, ''), fallback))
            return widget

        self.shift_combo = QComboBox()
        self.shift_combo.addItem('固定班次（按时点）', 'fixed')
        self.shift_combo.addItem('弹性班次（按满时长）', 'flexible')
        self.shift_combo.addItem('混合班次（时点+时长）', 'hybrid')
        current = self.config.get('Terminal', 'attendance_shift', 'fixed')
        index = {'fixed': 0, 'flexible': 1, 'hybrid': 2}.get(current, 0)
        self.shift_combo.setCurrentIndex(index)

        self.late_check = QCheckBox('超过最晚签到判迟到')
        self.late_check.setChecked(
            self.config.get_bool('Terminal', 'attendance_late_check',
                                 current != 'flexible'))

        self.in_open_edit = time_edit('attendance_in_open', QTime(7, 0))
        self.in_close_edit = time_edit('attendance_in_close', QTime(12, 0))
        self.in_deadline_edit = time_edit('attendance_in_deadline', QTime(9, 0))
        self.out_open_edit = time_edit('attendance_out_open', QTime(18, 0))
        self.out_close_edit = time_edit('attendance_out_close', QTime(23, 59))
        self.cutoff_edit = time_edit('attendance_day_cutoff', QTime(5, 0))

        self.grace_spin = QSpinBox()
        self.grace_spin.setRange(0, 120)
        self.grace_spin.setSuffix(' 分钟')
        self.grace_spin.setValue(
            self.config.get_int('Terminal', 'attendance_grace_minutes', 10))

        self.early_grace_spin = QSpinBox()
        self.early_grace_spin.setRange(0, 120)
        self.early_grace_spin.setSuffix(' 分钟')
        self.early_grace_spin.setValue(
            self.config.get_int('Terminal', 'attendance_early_grace_minutes', 0))

        self.req_hours = QDoubleSpinBox()
        self.req_hours.setRange(0.0, 24.0)
        self.req_hours.setSingleStep(0.5)
        self.req_hours.setDecimals(1)
        self.req_hours.setSuffix(' 小时')
        self.req_hours.setSpecialValueText('不计时长')
        self.req_hours.setValue(
            self.config.get_float('Terminal', 'attendance_required_hours',
                                  9.0 if current == 'flexible' else 0.0))

        self.second_check = QCheckBox('按秒判定（差 1 秒也算早退）')
        self.second_check.setChecked(
            self.config.get('Terminal', 'attendance_precision', 'second') != 'minute')

        self.unlock_check = QCheckBox('考勤模式下识别通过也驱动开闸')
        self.unlock_check.setChecked(
            self.config.get_bool('Terminal', 'attendance_unlock', False))

        self.att_grid = grid

        def pair(left_text: str, left_widget, right_text: str, right_widget):
            return (QLabel(left_text), left_widget, QLabel(right_text), right_widget)

        self._att_pairs = [
            pair('班次类型', self.shift_combo, '迟到判定', self.late_check),
            pair('上班窗开启', self.in_open_edit, '上班窗关闭', self.in_close_edit),
            pair('最晚签到', self.in_deadline_edit, '迟到宽限', self.grace_spin),
            pair('下班窗开启', self.out_open_edit, '下班窗关闭', self.out_close_edit),
            pair('应满足工时', self.req_hours, '早退宽限', self.early_grace_spin),
            pair('跨天切分', self.cutoff_edit, '计时精度', self.second_check),
        ]
        self._att_unlock_label = QLabel('门禁联动')
        self._att_narrow = False
        self._layout_attendance_grid(False)

        for widget in (self.shift_combo, self.in_open_edit, self.in_close_edit,
                       self.in_deadline_edit, self.out_open_edit, self.out_close_edit,
                       self.cutoff_edit, self.grace_spin, self.early_grace_spin,
                       self.req_hours):
            widget.setMaximumWidth(180)
            widget.setMinimumHeight(30)
        rl.addLayout(grid)

        self.rule_hint = QLabel('')
        self.rule_hint.setProperty('class', 'cap')
        self.rule_hint.setWordWrap(True)
        rl.addWidget(self.rule_hint)

        row = QHBoxLayout()
        row.setSpacing(12)
        save = QPushButton('保存班次规则')
        save.setProperty('class', 'primary')
        save.setMinimumHeight(36)
        save.setMaximumWidth(180)
        save.clicked.connect(self._save_attendance)
        row.addWidget(save)
        self.att_pill = StatusPill('规则未修改', 'idle')
        row.addWidget(self.att_pill)
        row.addStretch(1)
        rl.addLayout(row)
        top_row = QHBoxLayout()
        self._att_top_row = top_row
        top_row.setSpacing(16)
        top_row.addWidget(mode_card, 0, Qt.AlignTop)
        top_row.addWidget(rule_card, 1)
        box.addLayout(top_row)

        today_card = Card()
        tl = QVBoxLayout(today_card)
        tl.setContentsMargins(18, 16, 18, 16)
        tl.setSpacing(12)
        bar = QHBoxLayout()
        bar.addWidget(SectionHeader('今日考勤', '按本机 attendance.db 汇总'))
        bar.addStretch(1)
        refresh = QPushButton('刷新')
        refresh.setMinimumHeight(34)
        refresh.clicked.connect(self.refresh)
        bar.addWidget(refresh)
        tl.addLayout(bar)

        self.att_table = QTableWidget(0, 6)
        self.att_table.setHorizontalHeaderLabels(
            ['人员', '上班', '下班', '工时', '状态', '出入'])
        self._style_table(self.att_table)
        head = self.att_table.horizontalHeader()
        head.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in range(1, 6):
            head.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        tl.addWidget(self.att_table, 1)
        self.att_empty = QLabel('今天还没有打卡记录。切换到考勤模式后，识别通过即按规则打卡。')
        self.att_empty.setProperty('class', 'cap')
        self.att_empty.setAlignment(Qt.AlignCenter)
        tl.addWidget(self.att_empty)
        box.addWidget(today_card, 1)
        page.setMinimumHeight(560)
        for widget in (self.in_open_edit, self.in_close_edit, self.in_deadline_edit,
                       self.out_open_edit, self.out_close_edit, self.cutoff_edit):
            widget.timeChanged.connect(self._refresh_rule_hint)
        for widget in (self.grace_spin, self.early_grace_spin):
            widget.valueChanged.connect(self._refresh_rule_hint)
        self.req_hours.valueChanged.connect(self._refresh_rule_hint)
        self.shift_combo.currentIndexChanged.connect(self._refresh_rule_hint)
        self.late_check.toggled.connect(self._refresh_rule_hint)
        self.second_check.toggled.connect(self._refresh_rule_hint)
        self._refresh_rule_hint()
        return page

    def _layout_attendance_grid(self, narrow: bool) -> None:
        """双列紧凑；七寸屏改成单列，避免 4 列并排把页面撑到 900 宽。"""
        if getattr(self, 'att_grid', None) is None:
            return
        self._att_narrow = narrow
        grid = self.att_grid
        while grid.count():
            grid.takeAt(0)
        grid.setColumnStretch(2, 1 if narrow else 0)
        grid.setColumnStretch(4, 0 if narrow else 1)
        if narrow:
            row = 0
            for left_label, left_widget, right_label, right_widget in self._att_pairs:
                grid.addWidget(left_label, row, 0)
                grid.addWidget(left_widget, row, 1, 1, 2)
                row += 1
                grid.addWidget(right_label, row, 0)
                grid.addWidget(right_widget, row, 1, 1, 2)
                row += 1
            grid.addWidget(self._att_unlock_label, row, 0)
            grid.addWidget(self.unlock_check, row, 1, 1, 2)
            for widget in (self.shift_combo, self.in_open_edit, self.in_close_edit,
                           self.in_deadline_edit, self.out_open_edit,
                           self.out_close_edit, self.cutoff_edit, self.grace_spin,
                           self.early_grace_spin, self.req_hours):
                widget.setMaximumWidth(260)
        else:
            for row, (left_label, left_widget, right_label, right_widget) in enumerate(
                    self._att_pairs):
                grid.addWidget(left_label, row, 0)
                grid.addWidget(left_widget, row, 1)
                grid.addWidget(right_label, row, 2)
                grid.addWidget(right_widget, row, 3)
            grid.addWidget(self._att_unlock_label, len(self._att_pairs), 0)
            grid.addWidget(self.unlock_check, len(self._att_pairs), 1, 1, 3)
            for widget in (self.shift_combo, self.in_open_edit, self.in_close_edit,
                           self.in_deadline_edit, self.out_open_edit,
                           self.out_close_edit, self.cutoff_edit, self.grace_spin,
                           self.early_grace_spin, self.req_hours):
                widget.setMaximumWidth(180)

    def _refresh_rule_hint(self, *_args) -> None:
        if getattr(self, 'rule_hint', None) is None:
            return
        shift = self.shift_combo.currentData() or 'fixed'
        window = (f'签到窗 {self.in_open_edit.time().toString("HH:mm")}–'
                  f'{self.in_close_edit.time().toString("HH:mm")}')
        if self.late_check.isChecked():
            window += (f'（最晚 {self.in_deadline_edit.time().toString("HH:mm")}，'
                       f'宽限 {self.grace_spin.value()} 分）')
        out = (f'签退窗 {self.out_open_edit.time().toString("HH:mm")}–'
               f'{self.out_close_edit.time().toString("HH:mm")}')
        hours = self.req_hours.value()
        if shift == 'fixed' or hours <= 0:
            duration = '只看时点，不计时长'
        else:
            duration = f'应满 {hours:g} 小时'
        early_grace = self.early_grace_spin.value()
        self.rule_hint.setText(
            f'{window} · {out} · {duration} · 早退宽限 {early_grace} 分 · '
            f'跨天 {self.cutoff_edit.time().toString("HH:mm")} 切分 · '
            f'{"按秒" if self.second_check.isChecked() else "按分"}判定')

    def _switch_purpose(self, purpose: str) -> None:
        purpose = 'attendance' if purpose == 'attendance' else 'access'
        self.config.set('Terminal', 'purpose', purpose)
        self.purposeChanged.emit(purpose)
        self.refresh()

    def _save_attendance(self) -> None:
        settings = {
            'attendance_shift': self.shift_combo.currentData() or 'fixed',
            'attendance_in_open': self.in_open_edit.time().toString('HH:mm:ss'),
            'attendance_in_close': self.in_close_edit.time().toString('HH:mm:ss'),
            'attendance_in_deadline': self.in_deadline_edit.time().toString('HH:mm:ss'),
            'attendance_out_open': self.out_open_edit.time().toString('HH:mm:ss'),
            'attendance_out_close': self.out_close_edit.time().toString('HH:mm:ss'),
            'attendance_day_cutoff': self.cutoff_edit.time().toString('HH:mm:ss'),
            'attendance_required_hours': f'{self.req_hours.value():.1f}',
            'attendance_grace_minutes': str(self.grace_spin.value()),
            'attendance_early_grace_minutes': str(self.early_grace_spin.value()),
            'attendance_precision': 'second' if self.second_check.isChecked() else 'minute',
            'attendance_late_check': '1' if self.late_check.isChecked() else '0',
            'attendance_unlock': '1' if self.unlock_check.isChecked() else '0',
        }
        for key, value in settings.items():
            self.config.set('Terminal', key, value)
        if self.attendance is not None:
            self.attendance.reload(self.config)
        self._refresh_rule_hint()
        self.refresh()
        self.att_pill.set_state('ok', '已保存')
        self.message.emit('考勤规则已保存并生效', 'ok')

    # ------------------------------------------------------------------
    # 参数
    # ------------------------------------------------------------------
    def _build_params(self) -> QWidget:
        page = self._page()
        box = page.layout()
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(16)
        layout.addWidget(SectionHeader('识别参数', '修改保存后立即生效；阈值过低会增加误识风险'))
        grid = QGridLayout()
        grid.setHorizontalSpacing(28)
        grid.setVerticalSpacing(16)
        grid.setColumnStretch(1, 1)

        self.threshold_slider = QSlider(Qt.Horizontal)
        self.threshold_slider.setRange(20, 85)
        self.threshold_slider.setValue(int(self.config.get_float('Kiosk', 'threshold', 0.40) * 100))
        self.threshold_value = QLabel(f'{self.threshold_slider.value() / 100:.2f}')
        self.threshold_value.setProperty('class', 'code')
        grid.addWidget(QLabel('人脸 1:N 相似度阈值'), 0, 0)
        row = QHBoxLayout()
        row.addWidget(self.threshold_slider, 1)
        row.addWidget(self.threshold_value)
        grid.addLayout(row, 0, 1)

        self.live_combo = QComboBox()
        self.live_combo.addItems(['strict', 'degraded', 'off'])
        self.live_combo.setCurrentText(self.config.get('Kiosk', 'liveness_mode', 'strict'))
        grid.addWidget(QLabel('活体检测模式'), 1, 0)
        grid.addWidget(self.live_combo, 1, 1)

        self.live_threshold = QSlider(Qt.Horizontal)
        self.live_threshold.setRange(40, 95)
        self.live_threshold.setValue(
            int(self.config.get_float('Kiosk', 'liveness_threshold', 0.60) * 100))
        self.live_value = QLabel(f'{self.live_threshold.value() / 100:.2f}')
        self.live_value.setProperty('class', 'code')
        grid.addWidget(QLabel('活体阈值'), 2, 0)
        row2 = QHBoxLayout()
        row2.addWidget(self.live_threshold, 1)
        row2.addWidget(self.live_value)
        grid.addLayout(row2, 2, 1)

        self.cooldown_spin = QDoubleSpinBox()
        self.cooldown_spin.setRange(0.5, 30.0)
        self.cooldown_spin.setSingleStep(0.5)
        self.cooldown_spin.setValue(self.config.get_float('Kiosk', 'cooldown', 3.0))
        self.cooldown_spin.setSuffix(' 秒')
        grid.addWidget(QLabel('同一人重复识别冷却'), 3, 0)
        grid.addWidget(self.cooldown_spin, 3, 1)

        # 识别帧率：默认每帧都跑（响应最快、CPU 最高）；现场嫌热/卡可降到 5–10fps
        self.infer_combo = QComboBox()
        for label, value in (('每帧（默认）', '0'), ('15 fps', '15'), ('10 fps', '10'),
                             ('5 fps', '5'), ('3 fps', '3')):
            self.infer_combo.addItem(label, value)
        current_fps = str(int(self.config.get_float('Kiosk', 'infer_fps', 0) or 0))
        index = self.infer_combo.findData(current_fps)
        if index >= 0:
            self.infer_combo.setCurrentIndex(index)
        grid.addWidget(QLabel('识别帧率'), 4, 0)
        grid.addWidget(self.infer_combo, 4, 1)

        # 无人降频：10 秒没有检测到人脸后按这个帧率慢跑，有人靠近立即恢复
        self.idle_combo = QComboBox()
        for label, value in (('1 fps（推荐）', '1'), ('2 fps', '2'),
                             ('3 fps', '3'), ('不降频', '0')):
            self.idle_combo.addItem(label, value)
        current_idle = str(int(self.config.get_float('Kiosk', 'idle_fps', 1) or 0))
        idle_index = self.idle_combo.findData(current_idle)
        if idle_index >= 0:
            self.idle_combo.setCurrentIndex(idle_index)
        self.idle_combo.setToolTip('画面连续 10 秒没有人时降到该帧率，减少空载发热与占用。')
        grid.addWidget(QLabel('无人时帧率'), 5, 0)
        grid.addWidget(self.idle_combo, 5, 1)

        # 推理线程数：按 CPU 核数给上限与推荐值；会话级设置，重启后生效
        self.threads_combo = QComboBox()
        try:
            from inference_tuning import thread_limits
            cores, max_threads, recommended = thread_limits()
        except Exception:
            cores, max_threads, recommended = (os.cpu_count() or 4), (os.cpu_count() or 4), 2
        self.threads_combo.addItem(f'自动（推荐 {recommended} 线程）', '0')
        for n in range(1, max_threads + 1):
            suffix = '（推荐）' if n == recommended else ''
            self.threads_combo.addItem(f'{n} 线程{suffix}', str(n))
        current_threads = str(int(self.config.get_float('Kiosk', 'ort_threads', 0) or 0))
        index = self.threads_combo.findData(current_threads)
        if index >= 0:
            self.threads_combo.setCurrentIndex(index)
        self.threads_combo.setToolTip(
            f'本机 {cores} 核，上限 {max_threads}。线程越多单次推理越快，但越挤占后台；重启后生效。')
        grid.addWidget(QLabel('推理线程数'), 6, 0)
        grid.addWidget(self.threads_combo, 6, 1)

        # 摄像头序号不再手填：下面「摄像头机位」卡片负责检测、预览与切换，
        # 手填编号既不直观，也容易和 [Camera] index 打架。
        self.mirror_check = QCheckBox('前置摄像头镜像画面')
        self.mirror_check.setChecked(self.config.get_bool('Terminal', 'mirror', False))
        grid.addWidget(QLabel('画面方向'), 7, 0)
        grid.addWidget(self.mirror_check, 7, 1)
        layout.addLayout(grid)
        self.param_pill = StatusPill('参数未修改', 'idle')
        layout.addWidget(self.param_pill, alignment=Qt.AlignLeft)
        row3 = QHBoxLayout()
        save = QPushButton('保存并生效')
        save.setProperty('class', 'primary')
        save.setMaximumWidth(180)
        save.setMinimumHeight(38)
        save.clicked.connect(self._save_params)
        row3.addWidget(save)
        row3.addStretch(1)
        layout.addLayout(row3)
        layout.addStretch(1)
        box.addWidget(card)
        box.addWidget(self._build_camera_card())
        box.addWidget(self._build_fingerprint_card())
        box.addWidget(self._build_standby_card())
        box.addStretch(1)
        self.threshold_slider.valueChanged.connect(
            lambda v: self.threshold_value.setText(f'{v / 100:.2f}'))
        self.live_threshold.valueChanged.connect(
            lambda v: self.live_value.setText(f'{v / 100:.2f}'))
        return page

    # ------------------------------------------------------------------
    # 参数页 · 浅待机屏保
    # ------------------------------------------------------------------
    def _build_standby_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        layout.addWidget(SectionHeader(
            '浅待机屏保',
            '浅待机保持摄像头与引擎热机、低频巡检（不改动上方「无人时帧率」配置）；屏保期间不开门不打卡'))

        grid = QGridLayout()
        grid.setHorizontalSpacing(28)
        grid.setVerticalSpacing(12)
        grid.setColumnStretch(1, 1)

        self.standby_mode_combo = QComboBox()
        self.standby_mode_combo.addItem('浅待机（推荐）：全屏暗色光轨屏保，人脸 / 指纹按压 / 操作自动唤醒（摄像头常开）', 'light')
        self.standby_mode_combo.addItem('深待机（毫米波驱动）：释放摄像头 + 关闭背光/纯黑低亮，需 LD2410B 在线', 'standby')
        self.standby_mode_combo.addItem('无待机（常亮）：始终显示识别画面，不进入屏保', 'off')
        cur_mode = str(self.config.get('Terminal', 'standby_mode', 'light') or 'light').strip().lower()
        if cur_mode in ('standby', 'deep', 'deep_standby', '深待机'):
            norm_mode = 'standby'
        elif cur_mode == 'off':
            norm_mode = 'off'
        else:
            norm_mode = 'light'
        idx = self.standby_mode_combo.findData(norm_mode)
        if idx >= 0:
            self.standby_mode_combo.setCurrentIndex(idx)
        grid.addWidget(QLabel('待机模式'), 0, 0)
        grid.addWidget(self.standby_mode_combo, 0, 1)

        self.standby_sec_spin = QSpinBox()
        self.standby_sec_spin.setRange(5, 600)
        self.standby_sec_spin.setSuffix(' 秒')
        self.standby_sec_spin.setValue(max(5, min(600, self.config.get_int('Terminal', 'standby_enter_sec', 30))))
        grid.addWidget(QLabel('无操作进入屏保时间'), 1, 0)
        grid.addWidget(self.standby_sec_spin, 1, 1)

        self.standby_fps_spin = QDoubleSpinBox()
        self.standby_fps_spin.setRange(0.5, 10.0)
        self.standby_fps_spin.setSingleStep(0.5)
        self.standby_fps_spin.setSuffix(' fps')
        self.standby_fps_spin.setValue(max(0.5, min(10.0, self.config.get_float('Terminal', 'standby_fps', 2.0))))
        grid.addWidget(QLabel('待机巡检推理帧率'), 2, 0)
        grid.addWidget(self.standby_fps_spin, 2, 1)

        self.standby_anim_check = QCheckBox('屏保光轨微动效（低负载矢量光轨与呼吸光，关闭后切为静态时钟更省电）')
        self.standby_anim_check.setChecked(self.config.get_bool('Terminal', 'standby_anim', True))
        grid.addWidget(QLabel('屏保画面动效'), 3, 0)
        grid.addWidget(self.standby_anim_check, 3, 1)
        layout.addLayout(grid)

        row = QHBoxLayout()
        save = QPushButton('保存待机设置')
        save.setProperty('class', 'primary')
        save.setMinimumHeight(36)
        save.setMaximumWidth(180)
        save.clicked.connect(self._save_standby)
        row.addWidget(save)
        self.standby_reprobe_btn = QPushButton('重新检测人体传感器')
        self.standby_reprobe_btn.setToolTip('后台通过串口与 LD2410B 做一次协议握手并读取固件版本（只读，不改雷达参数）')
        self.standby_reprobe_btn.clicked.connect(self._reprobe_standby_sensor)
        row.addWidget(self.standby_reprobe_btn)
        row.addStretch(1)
        layout.addLayout(row)
        self.standby_sensor_label = QLabel('')
        self.standby_sensor_label.setObjectName('standbySensorLabel')
        self.standby_sensor_label.setWordWrap(True)
        layout.addWidget(self.standby_sensor_label)
        self.refresh_standby_sensor_ui()
        return card

    def _standby_host_window(self):
        w = self
        for _ in range(12):
            if w is None:
                break
            if hasattr(w, 'presence_hardware_ready'):
                return w
            w = w.parentWidget()
        win = self.window()
        if win is not None and hasattr(win, 'presence_hardware_ready'):
            return win
        return None

    def refresh_standby_sensor_ui(self) -> None:
        """按 LD2410B 是否在线握手实时刷新深待机选项可用性与说明；off/light 永不禁用。"""
        combo = getattr(self, 'standby_mode_combo', None)
        if combo is None:
            return
        host = self._standby_host_window()
        ready = False
        if host is not None:
            try:
                ready = bool(host.presence_hardware_ready())
            except Exception:
                ready = False
        try:
            idx = combo.findData('standby')
            if idx >= 0:
                item = combo.model().item(idx, 0)
                if item is not None:
                    item.setEnabled(ready)
        except Exception:
            pass
        label = getattr(self, 'standby_sensor_label', None)
        if label is not None:
            if host is None:
                text = '人体传感器状态：未关联主终端窗口（深待机不可选；浅待机 / 无待机不受影响）'
            else:
                try:
                    text = str(host.presence_status_text())
                except Exception as exc:
                    text = f'人体传感器状态读取异常：{exc}'
                note = str(getattr(host, '_standby_runtime_note', '') or '')
                if note and note not in text:
                    text = note + '；' + text
            label.setText(text)
        btn = getattr(self, 'standby_reprobe_btn', None)
        if btn is not None:
            probing = bool(getattr(host, '_presence_probe_running', False)) if host is not None else False
            btn.setEnabled(not probing)

    def _reprobe_standby_sensor(self) -> None:
        host = self._standby_host_window()
        label = getattr(self, 'standby_sensor_label', None)
        if host is None or not hasattr(host, 'redetect_presence_sensor'):
            if label is not None:
                label.setText('当前窗口不支持触发人体传感器后台检测')
            return
        if label is not None:
            label.setText('正在后台与 LD2410B 做协议握手并读取固件版本（只读，不改雷达参数）…')
        btn = getattr(self, 'standby_reprobe_btn', None)
        if btn is not None:
            btn.setEnabled(False)
        try:
            started = bool(host.redetect_presence_sensor())
        except Exception as exc:
            started = False
            if label is not None:
                label.setText(f'启动人体传感器检测失败：{exc}')
        if not started and btn is not None:
            btn.setEnabled(True)
            if label is not None and '失败' not in label.text():
                label.setText('上一次人体传感器检测仍在进行中或终端正在退出，请稍候')

    def _save_standby(self) -> None:
        mode = str(self.standby_mode_combo.currentData() or 'light')
        if mode == 'standby':
            host = self._standby_host_window()
            ready = False
            if host is not None:
                try:
                    ready = bool(host.presence_hardware_ready())
                except Exception:
                    ready = False
            if not ready:
                self.message.emit(
                    '未检测到在线握手通过的 LD2410B 人体传感器，深待机已拒绝启用（避免释放摄像头后无法唤醒）。'
                    '请接好传感器并点击「重新检测人体传感器」，或改用浅待机 / 无待机。',
                    'warn')
                self.refresh_standby_sensor_ui()
                return
        secs = int(self.standby_sec_spin.value())
        fps = float(self.standby_fps_spin.value())
        self.config.set('Terminal', 'standby_mode', mode)
        self.config.set('Terminal', 'standby_enter_sec', str(secs))
        self.config.set('Terminal', 'standby_fps', f'{fps:.2f}')
        self.config.set('Terminal', 'standby_anim',
                        '1' if self.standby_anim_check.isChecked() else '0')
        self.standbyChanged.emit()
        if mode == 'off':
            msg = '已切换为「无待机」模式，屏保关闭'
        elif mode == 'standby':
            msg = f'深待机已启用：持续无人 {secs} 秒进入深待机（释放摄像头与背光），有人靠近立即唤醒且不自动开门'
        else:
            msg = f'浅待机设置已保存：{secs} 秒无操作进入屏保，巡检 {fps:g} fps'
        self.message.emit(msg, 'ok')
        self.refresh_standby_sensor_ui()

    # ------------------------------------------------------------------
    # 参数页 · 摄像头机位
    # ------------------------------------------------------------------
    def _build_camera_card(self) -> QWidget:
        """多机位现场的「选一台 → 看画面 → 应用」卡片。

        下拉框里的设备是**真的打开过**的（枚举时逐个试帧），不是按序号猜的：
        插拔后编号漂移、树莓派 ISP 虚拟节点这些坑都在 kiosk.camera 里过滤掉了。
        """
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        bar = QHBoxLayout()
        bar.setSpacing(10)
        bar.addWidget(SectionHeader('摄像头机位', '检测到多台时可切换并预览；分辨率越低采集/预览开销越小，应用后主视频流自动重启'))
        bar.addStretch(1)
        self.camera_combo = QComboBox()
        self.camera_combo.setMinimumWidth(230)
        self.camera_combo.addItem('检测中…', None)
        self.camera_combo.currentIndexChanged.connect(self._on_camera_selected)
        bar.addWidget(self.camera_combo)
        self.camera_scan_btn = QPushButton('重新检测')
        self.camera_scan_btn.setProperty('class', 'ghost')
        self.camera_scan_btn.setMinimumHeight(32)
        self.camera_scan_btn.clicked.connect(lambda: self._scan_cameras(force=True))
        bar.addWidget(self.camera_scan_btn)
        # 采集分辨率：默认 1280x720，现场可降到更低（写 [Camera] width/height，应用时热重启）
        self.camera_res_combo = QComboBox()
        self.camera_res_combo.setMinimumWidth(140)
        self.camera_res_combo.addItem('1280×720（默认）', (1280, 720))
        self.camera_res_combo.addItem('960×540', (960, 540))
        self.camera_res_combo.addItem('640×480', (640, 480))
        self._sync_camera_resolution()
        bar.addWidget(self.camera_res_combo)
        layout.addLayout(bar)

        row = QHBoxLayout()
        row.setSpacing(14)
        self.cam_preview = CameraPreview()
        self.cam_preview.setMinimumSize(280, 180)
        self.cam_preview.set_caption('CAMERA')
        row.addWidget(self.cam_preview, 2)

        side = QVBoxLayout()
        side.setSpacing(10)
        self.camera_preview_pill = StatusPill('未检测', 'idle')
        side.addWidget(self.camera_preview_pill, 0, Qt.AlignLeft)
        self.camera_hint = QLabel('进入本页会自动检测一次本机摄像头。')
        self.camera_hint.setProperty('class', 'cap')
        self.camera_hint.setWordWrap(True)
        side.addWidget(self.camera_hint)
        side.addStretch(1)
        self.camera_apply_btn = QPushButton('应用此摄像头')
        self.camera_apply_btn.setProperty('class', 'primary')
        self.camera_apply_btn.setMinimumHeight(36)
        self.camera_apply_btn.clicked.connect(self._apply_camera)
        side.addWidget(self.camera_apply_btn)
        row.addLayout(side, 1)
        layout.addLayout(row)
        layout.addStretch(1)
        return card

    # ------------------------------------------------------------------
    # 参数页 · 指纹采集器（拔插式：探测 → 注册 → 选用 → 驱动参数）
    # ------------------------------------------------------------------
    def _build_fingerprint_card(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        bar = QHBoxLayout()
        bar.setSpacing(10)
        bar.addWidget(SectionHeader(
            '指纹采集器（拔插式）',
            '支持同时插入多台：选中一台 → 注册/选用 → 按驱动设置参数；配置写入 edge.ini [Fingerprint]，与 Web 端共享'))
        bar.addStretch(1)
        self.fp_combo = QComboBox()
        self.fp_combo.setMinimumWidth(280)
        self.fp_combo.addItem('检测中…', None)
        self.fp_combo.currentIndexChanged.connect(self._on_fp_selected)
        bar.addWidget(self.fp_combo)
        self.fp_scan_btn = QPushButton('重新检测')
        self.fp_scan_btn.setProperty('class', 'ghost')
        self.fp_scan_btn.setMinimumHeight(32)
        self.fp_scan_btn.clicked.connect(lambda: self._scan_fingerprint(force=True))
        bar.addWidget(self.fp_scan_btn)
        layout.addLayout(bar)

        self.fp_hint = QLabel('进入本页会自动检测一次本机指纹采集器。')
        self.fp_hint.setProperty('class', 'cap')
        self.fp_hint.setWordWrap(True)
        layout.addWidget(self.fp_hint)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.fp_use_btn = QPushButton('选用当前')
        self.fp_use_btn.setProperty('class', 'primary')
        self.fp_use_btn.setMinimumHeight(34)
        self.fp_use_btn.clicked.connect(self._fp_use_selected)
        btn_row.addWidget(self.fp_use_btn)
        self.fp_register_btn = QPushButton('注册当前设备')
        self.fp_register_btn.setProperty('class', 'ghost')
        self.fp_register_btn.setMinimumHeight(34)
        self.fp_register_btn.clicked.connect(self._fp_register_selected)
        btn_row.addWidget(self.fp_register_btn)
        self.fp_save_btn = QPushButton('保存参数')
        self.fp_save_btn.setProperty('class', 'ghost')
        self.fp_save_btn.setMinimumHeight(34)
        self.fp_save_btn.clicked.connect(self._fp_save_params)
        btn_row.addWidget(self.fp_save_btn)
        self.fp_unuse_btn = QPushButton('取消选用')
        self.fp_unuse_btn.setProperty('class', 'ghost')
        self.fp_unuse_btn.setMinimumHeight(34)
        self.fp_unuse_btn.clicked.connect(self._fp_unselect)
        btn_row.addWidget(self.fp_unuse_btn)
        btn_row.addStretch(1)
        layout.addLayout(btn_row)

        self.fp_params_host = QWidget()
        self.fp_params_layout = QGridLayout(self.fp_params_host)
        self.fp_params_layout.setContentsMargins(0, 0, 0, 0)
        self.fp_params_layout.setHorizontalSpacing(18)
        self.fp_params_layout.setVerticalSpacing(8)
        self.fp_params_layout.setColumnStretch(1, 1)
        layout.addWidget(self.fp_params_host)
        layout.addStretch(1)
        self._fp_rebuild_params(None)
        self._fp_update_buttons(None)
        return card

    def _fp_clear_params_layout(self) -> None:
        layout = getattr(self, 'fp_params_layout', None)
        if layout is None:
            return
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._fp_param_widgets = {}

    def _fp_driver_schema(self, driver_id: str) -> Optional[Dict[str, Any]]:
        snap = self._fp_snapshot or {}
        for drv in (snap.get('drivers') or []):
            if isinstance(drv, dict) and drv.get('driver_id') == driver_id:
                return drv
        return None

    def _fp_find_registered(self, cid: str) -> Optional[Dict[str, Any]]:
        snap = self._fp_snapshot or {}
        for c in (snap.get('registered') or []):
            if isinstance(c, dict) and c.get('id') == cid:
                return c
        return None

    def _fp_find_device(self, driver_id: str, device_key: str) -> Optional[Dict[str, Any]]:
        snap = self._fp_snapshot or {}
        for d in (snap.get('devices') or []):
            if (isinstance(d, dict) and d.get('driver_id') == driver_id
                    and d.get('key') == device_key):
                return d
        return None

    def _fp_item_key(self, data: Any) -> tuple:
        if not isinstance(data, dict):
            return ('none',)
        kind = data.get('kind')
        if kind == 'registered':
            return ('registered', data.get('id'))
        if kind == 'device':
            return ('device', data.get('driver_id'), data.get('device_key'))
        return (kind or 'auto',)

    def _fp_rebuild_params(self, data: Any) -> None:
        self._fp_clear_params_layout()
        layout = getattr(self, 'fp_params_layout', None)
        if layout is None:
            return
        snap = self._fp_snapshot or {}
        kind = data.get('kind') if isinstance(data, dict) else None
        driver_id = ''
        params: Dict[str, Any] = {}
        note = ''
        if kind == 'registered':
            c = self._fp_find_registered(data.get('id') or '')
            if c is not None:
                driver_id = str(c.get('driver_id') or '')
                params = dict(c.get('params') or {})
                note = '修改后点「保存参数」即可生效（下次采集使用新参数）。'
        elif kind == 'device':
            driver_id = str(data.get('driver_id') or '')
            drv0 = self._fp_driver_schema(driver_id)
            for p in ((drv0 or {}).get('params') or []):
                params[p.get('name')] = p.get('default')
            note = '当前设备尚未注册：修改参数后点「注册当前设备」或「选用当前」会一并保存。'
        if not driver_id:
            lbl = QLabel('自动模式：未绑定具体采集器。可在下拉框选用已注册采集器，或选中一台探测到的设备后注册。')
            lbl.setWordWrap(True)
            lbl.setProperty('class', 'cap')
            layout.addWidget(lbl, 0, 0, 1, 2)
            return
        drv = self._fp_driver_schema(driver_id)
        if drv is None:
            lbl = QLabel(f'驱动 {driver_id} 未安装或未返回参数定义，无法编辑参数。')
            lbl.setWordWrap(True)
            lbl.setProperty('class', 'cap')
            layout.addWidget(lbl, 0, 0, 1, 2)
            return
        row = 0
        for p in (drv.get('params') or []):
            if not isinstance(p, dict):
                continue
            name = str(p.get('name') or '')
            if not name:
                continue
            pkind = str(p.get('kind') or 'int')
            cur = params.get(name, p.get('default'))
            label = QLabel(str(p.get('label') or name))
            widget = None
            if pkind == 'select':
                combo = QComboBox()
                combo.setMinimumWidth(180)
                for opt in (p.get('options') or []):
                    if isinstance(opt, dict):
                        combo.addItem(str(opt.get('label') or opt.get('value')), str(opt.get('value')))
                idx = combo.findData(str(cur))
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                widget = combo
            elif pkind == 'bool':
                chk = QCheckBox()
                try:
                    chk.setChecked(bool(cur))
                except Exception:
                    pass
                widget = chk
            else:
                spin = QSpinBox()
                lo = p.get('min')
                hi = p.get('max')
                spin.setRange(int(lo) if lo is not None else 0, int(hi) if hi is not None else 9999)
                try:
                    spin.setValue(int(cur))
                except Exception:
                    spin.setValue(int(p.get('default') or 0))
                if name == 'timeout_sec':
                    spin.setSuffix(' 秒')
                spin.setMinimumWidth(140)
                widget = spin
            if widget is not None:
                if p.get('help'):
                    widget.setToolTip(str(p.get('help')))
                self._fp_param_widgets[name] = (pkind, widget)
                layout.addWidget(label, row, 0)
                layout.addWidget(widget, row, 1, 1, 1, Qt.AlignLeft)
                row += 1
        if note:
            lbl = QLabel(note)
            lbl.setWordWrap(True)
            lbl.setProperty('class', 'cap')
            layout.addWidget(lbl, row, 0, 1, 2)

    def _fp_collect_params(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for name, (pkind, widget) in list(self._fp_param_widgets.items()):
            try:
                if pkind == 'select':
                    out[name] = widget.currentData()
                elif pkind == 'bool':
                    out[name] = bool(widget.isChecked())
                else:
                    out[name] = int(widget.value())
            except Exception:
                continue
        return out

    def _fp_update_buttons(self, data: Any) -> None:
        snap = self._fp_snapshot or {}
        ok = bool(snap.get('ok'))
        kind = data.get('kind') if isinstance(data, dict) else None
        self.fp_use_btn.setEnabled(bool(ok and kind))
        online = False
        if kind == 'registered' and isinstance(data, dict):
            c = self._fp_find_registered(data.get('id') or '')
            online = bool(c and c.get('online'))
        elif kind == 'device' and isinstance(data, dict):
            d = self._fp_find_device(str(data.get('driver_id') or ''), str(data.get('device_key') or ''))
            online = bool(d and d.get('online'))
        if kind == 'registered':
            self.fp_use_btn.setEnabled(bool(ok and online))
        self.fp_register_btn.setEnabled(bool(ok and kind == 'device' and online))
        self.fp_save_btn.setEnabled(bool(ok and kind == 'registered'))
        self.fp_unuse_btn.setEnabled(bool(ok and snap.get('selected')))

    def _fp_update_hint(self) -> None:
        snap = self._fp_snapshot or {}
        if not snap.get('ok'):
            self.fp_hint.setText('指纹采集器服务异常：' + str(snap.get('error') or '未知错误'))
            return
        active = snap.get('active') or {}
        if active.get('ok'):
            src = {'selected': '已选用', 'registered_auto': '已注册采集器（自动）',
                   'auto': '自动识别（未注册）'}.get(str(active.get('source') or ''), '')
            dev = active.get('device') or {}
            text = f"当前生效：{active.get('name') or '指纹采集器'}" + (f"（{src}）" if src else '')
            if dev.get('detail'):
                text += f"\n{dev.get('detail')}"
            self.fp_hint.setText(text)
        else:
            self.fp_hint.setText('当前无可用采集器：' + str(active.get('reason') or '未探测到设备'))

    def _on_fp_selected(self, index: int = 0) -> None:
        data = self.fp_combo.currentData()
        self._fp_rebuild_params(data)
        self._fp_update_buttons(data)
        self._fp_update_hint()

    def _fp_populate_combo(self, prefer_key: tuple = None) -> None:
        snap = self._fp_snapshot or {}
        active = snap.get('active') or {}
        active_dev = active.get('device') or {}
        active_src = str(active.get('source') or '')
        self.fp_combo.blockSignals(True)
        self.fp_combo.clear()
        active_by_auto = active.get('ok') and active_src in ('auto', 'registered_auto')
        auto_label = '自动选择第一台在线设备'
        if active_by_auto and active.get('name'):
            auto_label += f" · 当前生效：{active.get('name')}"
        self.fp_combo.addItem(auto_label, {'kind': 'auto'})

        for c in (snap.get('registered') or []):
            if not isinstance(c, dict):
                continue
            bits = ['已注册', '在线' if c.get('online') else '离线']
            if snap.get('selected') == c.get('id'):
                bits.append('已选用')
            if c.get('active'):
                bits.append('当前生效')
            if not c.get('driver_ready'):
                bits.append('驱动库未就绪')
            self.fp_combo.addItem(f"{c.get('name') or c.get('id')}（{'·'.join(bits)}）",
                                  {'kind': 'registered', 'id': c.get('id')})

        for d in (snap.get('devices') or []):
            if not isinstance(d, dict) or d.get('registered_id'):
                continue
            label = f"[未注册] {d.get('name') or d.get('key')} · {'在线' if d.get('online') else '离线'}"
            if d.get('active'):
                label += ' · 当前生效'
            self.fp_combo.addItem(label, {
                'kind': 'device', 'driver_id': d.get('driver_id'),
                'device_key': d.get('key'), 'name': d.get('name'), 'online': bool(d.get('online')),
            })

        pick = 0
        if prefer_key and prefer_key != ('none',):
            for i in range(self.fp_combo.count()):
                if self._fp_item_key(self.fp_combo.itemData(i)) == prefer_key:
                    pick = i
                    break
        else:
            # 首次填充：优先定位当前选用的采集器 / 当前生效设备
            selected = str(snap.get('selected') or '')
            if selected:
                for i in range(self.fp_combo.count()):
                    if self._fp_item_key(self.fp_combo.itemData(i)) == ('registered', selected):
                        pick = i
                        break
            elif active.get('ok') and active_src == 'auto':
                act_key = active.get('device_key')
                for i in range(self.fp_combo.count()):
                    d = self.fp_combo.itemData(i)
                    if (isinstance(d, dict) and d.get('kind') == 'device'
                            and d.get('device_key') == act_key):
                        pick = i
                        break
        self.fp_combo.setCurrentIndex(max(0, min(pick, self.fp_combo.count() - 1)))
        self.fp_combo.blockSignals(False)
        self._on_fp_selected(self.fp_combo.currentIndex())

    def _start_fp_probe(self, force: bool) -> None:
        if self._fp_probe is not None and self._fp_probe.isRunning():
            return
        try:
            self.config.reload()
        except Exception:
            pass
        self.fp_scan_btn.setEnabled(False)
        self.fp_hint.setText('正在检测指纹采集器…')
        self.fp_combo.blockSignals(True)
        self.fp_combo.clear()
        self.fp_combo.addItem('检测中…', None)
        self.fp_combo.blockSignals(False)
        self._fp_update_buttons(None)
        self._fp_probe = FingerprintProbeWorker(self, force=force)
        self._fp_probe.probed.connect(self._on_fingerprint_probed)
        self._fp_probe.start()

    def _scan_fingerprint(self, force: bool = False) -> None:
        if self._fp_scanned and not force:
            return
        self._start_fp_probe(force=force)

    def _on_fingerprint_probed(self, snap) -> None:
        self._fp_probe = None
        self._fp_scanned = True
        self.fp_scan_btn.setEnabled(True)
        prefer = self._fp_pending_prefer or self._fp_item_key(self.fp_combo.currentData())
        self._fp_pending_prefer = None
        if not isinstance(snap, dict) or not snap.get('ok'):
            self._fp_snapshot = None
            self.fp_combo.blockSignals(True)
            self.fp_combo.clear()
            self.fp_combo.addItem('检测失败', None)
            self.fp_combo.blockSignals(False)
            self.fp_hint.setText('检测失败：' + str((snap or {}).get('error') or '未知错误'))
            self._fp_rebuild_params(None)
            self._fp_update_buttons(None)
            return
        self._fp_snapshot = snap
        self._fp_populate_combo(prefer_key=prefer)

    def _fp_after_change(self, msg: str, prefer_key: Optional[tuple] = None) -> None:
        self._fp_pending_prefer = prefer_key
        try:
            self.message.emit(msg, 'ok')
        except Exception:
            pass
        self._start_fp_probe(force=False)

    def _fp_use_selected(self) -> None:
        data = self.fp_combo.currentData()
        if not isinstance(data, dict):
            return
        kind = data.get('kind')
        try:
            from biometrics.fingerprint_collectors import registry
            if kind == 'auto':
                registry.select_collector('')
                self._fp_after_change('已切回自动选择指纹采集器', ('auto',))
            elif kind == 'registered':
                cid = str(data.get('id') or '')
                registry.select_collector(cid)
                c = self._fp_find_registered(cid) or {}
                self._fp_after_change(f"已选用指纹采集器：{c.get('name') or cid}",
                                      ('registered', cid))
            elif kind == 'device':
                coll = registry.register_collector(
                    str(data.get('driver_id') or ''), str(data.get('device_key') or ''),
                    name=data.get('name'), params=self._fp_collect_params(), select=True)
                self._fp_after_change(f"已注册并选用指纹采集器：{coll.get('name') or ''}",
                                      ('registered', coll.get('id')))
        except ValueError as exc:
            self.fp_hint.setText('操作失败：' + str(exc))
            try:
                self.message.emit(str(exc), 'warn')
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            self.fp_hint.setText('操作失败：' + str(exc))
            try:
                self.message.emit(f'指纹采集器操作失败：{exc}', 'warn')
            except Exception:
                pass

    def _fp_register_selected(self) -> None:
        data = self.fp_combo.currentData()
        if not isinstance(data, dict) or data.get('kind') != 'device':
            return
        try:
            from biometrics.fingerprint_collectors import registry
            coll = registry.register_collector(
                str(data.get('driver_id') or ''), str(data.get('device_key') or ''),
                name=data.get('name'), params=self._fp_collect_params(), select=False)
            self._fp_after_change(f"已注册指纹采集器：{coll.get('name') or ''}",
                                  ('registered', coll.get('id')))
        except Exception as exc:  # noqa: BLE001
            self.fp_hint.setText('注册失败：' + str(exc))
            try:
                self.message.emit(str(exc), 'warn')
            except Exception:
                pass

    def _fp_save_params(self) -> None:
        data = self.fp_combo.currentData()
        if not isinstance(data, dict) or data.get('kind') != 'registered':
            return
        cid = str(data.get('id') or '')
        try:
            from biometrics.fingerprint_collectors import registry
            registry.update_collector(cid, params=self._fp_collect_params())
            self._fp_after_change('指纹采集器参数已保存', ('registered', cid))
        except Exception as exc:  # noqa: BLE001
            self.fp_hint.setText('保存失败：' + str(exc))
            try:
                self.message.emit(str(exc), 'warn')
            except Exception:
                pass

    def _fp_unselect(self) -> None:
        try:
            from biometrics.fingerprint_collectors import registry
            registry.select_collector('')
            self._fp_after_change('已取消选用（自动选择第一台在线采集器）', ('auto',))
        except Exception as exc:  # noqa: BLE001
            self.fp_hint.setText('操作失败：' + str(exc))
            try:
                self.message.emit(str(exc), 'warn')
            except Exception:
                pass

    def _sync_camera_resolution(self) -> None:
        """把下拉框对齐到 config.ini 的 [Camera] width/height（后台改过也要跟上）。"""
        combo = getattr(self, 'camera_res_combo', None)
        if combo is None:
            return
        want = (self.config.get_int('Camera', 'width', 1280),
                self.config.get_int('Camera', 'height', 720))
        combo.blockSignals(True)
        for i in range(combo.count()):
            if combo.itemData(i) == want:
                combo.setCurrentIndex(i)
                break
        else:
            # 手工填过其它合法尺寸：临时加一项，避免下拉框显示错的档位
            combo.addItem(f'{want[0]}×{want[1]}', want)
            combo.setCurrentIndex(combo.count() - 1)
        combo.blockSignals(False)

    def _active_camera_key(self) -> Optional[tuple]:
        """当前主视频流实际占用的机位等价键。

        优先读实时快照元数据 ``active.json``：配置为 ``backend=auto`` 时底层可能自动
        选中了 CSI，按 USB 理解会误判当前机位并去二次打开抢占。
        """
        try:
            import json as _json
            import time as _time
            from .livefeed import META_PATH
            meta = _json.loads(META_PATH.read_text(encoding='utf-8'))
            if isinstance(meta, dict) and str(meta.get('mode', 'live')) != 'demo':
                if _time.time() - float(meta.get('ts', 0)) <= 12.0 and meta.get('backend'):
                    m_backend = str(meta['backend']).strip().lower()
                    m_index = int(meta.get('index', 0) or 0)
                    if m_backend == 'csi':
                        return ('csi', 0)
                    return (m_backend or 'usb', m_index)
        except Exception:
            pass
        fn = getattr(self, 'camera_key_provider', None)
        if callable(fn):
            try:
                key = fn()
                if key and str(key[0]) in ('csi', 'usb'):
                    return ('csi', 0) if str(key[0]) == 'csi' else ('usb', int(key[1]))
            except Exception:
                pass
        backend = (self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
        index = self.config.get_int('Camera', 'index',
                                    self.config.get_int('Kiosk', 'camera_index', 0))
        if backend == 'csi':
            return ('csi', 0)
        if backend in ('auto', ''):
            # 纯 auto 且没有活跃 live 元数据时：树莓派只有 CSI（无真实 V4L2 USB 节点）应判为 CSI，
            # 不能想当然当成 USB #0（否则会插一条假的「USB #0 · 使用中」到下拉框里）。
            try:
                from platform_utils import IS_LINUX
                from sideUI.kiosk.camera import _picamera2_available, real_video_devices
                if IS_LINUX and _picamera2_available() and not real_video_devices():
                    return ('csi', 0)
            except Exception:
                pass
        if backend in ('usb', 'gstreamer', 'auto', ''):
            return ('usb', int(index))
        return None

    def _main_stream_running(self) -> bool:
        """主识别视频流当前是否真的在采集并可供「当前机位」借用预览帧。

        管理台 ``enter_admin`` 会主动停掉主采集线程；演示兜底时主摄像头也是停的。
        这两种情况下绝不能走「借用主视频流帧」分支，否则预览区永远是黑的。
        """
        fn = getattr(self, 'main_stream_running_provider', None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return bool(self._hardware_live and self._frame is not None)

    def _scan_cameras(self, force: bool = False) -> None:
        """异步枚举；只在进入参数页时自动跑一次，之后靠「重新检测」手动触发。"""
        if not self._hardware_live or getattr(self, '_enroll_host', None) is not None:
            self._camera_options = []
            self._camera_scanned = False
            self.camera_combo.blockSignals(True)
            self.camera_combo.clear()
            self.camera_combo.addItem('演示模式：未接入摄像头', None)
            self.camera_combo.blockSignals(False)
            self.camera_preview_pill.set_state('idle', '演示模式')
            self.camera_hint.setText(
                '当前是 --preview 预览模式，不占用真实摄像头；真机启动后会列出全部可用机位。')
            self.camera_apply_btn.setEnabled(False)
            return
        if self._probe is not None and self._probe.isRunning():
            return
        if self._camera_scanned and not force:
            return
        self.camera_apply_btn.setEnabled(True)
        self.camera_scan_btn.setEnabled(False)
        self._stop_camera_preview()
        self.camera_combo.blockSignals(True)
        self.camera_combo.clear()
        self.camera_combo.addItem('检测中…（逐台试帧，约数秒）', None)
        self.camera_combo.blockSignals(False)
        self.camera_preview_pill.set_state('idle', '检测中')
        self.camera_hint.setText('正在探测本机摄像头（逐台试帧）…')
        # 只有主识别流真的在跑、占着设备时才跳过该机位；管理台里主摄像头已主动释放、
        # 或正处于演示兜底（未占用设备）时必须真实探测，否则下拉框只会剩一条推断的假机位。
        active = self._active_camera_key() if self._main_stream_running() else None
        skip = (active[1],) if active and active[0] == 'usb' else ()
        skip_backends = ('csi',) if active and active[0] == 'csi' else ()
        self._probe = CameraProbeWorker(max_index=4, parent=self, skip=skip,
                                       skip_backends=skip_backends)
        self._probe.probed.connect(self._on_cameras_probed)
        self._probe.start()

    def _on_cameras_probed(self, options) -> None:
        self._probe = None
        self._camera_scanned = True
        self.camera_scan_btn.setEnabled(True)
        self._camera_options = []
        for opt in (options or []):
            if not any(o.key == opt.key for o in self._camera_options):
                self._camera_options.append(opt)
        # 当前识别机位被主动跳过探测（主视频流确实在采集占用中），仍需补进下拉列表并标记「使用中」，
        # 避免现场误以为摄像头丢失；仅在主视频流真在跑时才借用主视频流帧预览。
        if self._hardware_live:
            active = self._active_camera_key()
            if (active and self._main_stream_running()
                    and not any(o.key == active for o in self._camera_options)):
                label = 'CSI 摄像头' if active[0] == 'csi' else f'USB #{active[1]}'
                self._camera_options.insert(
                    0, CameraOption(active[0], active[1], label,
                                    '主视频流占用中（未重复打开）'))
            elif active and not self._camera_options:
                # 探测为空且主视频流没在跑：只补当前目标机位供重试/应用，不谎称“主视频流占用中”
                label = 'CSI 摄像头' if active[0] == 'csi' else f'USB #{active[1]}'
                self._camera_options.append(
                    CameraOption(active[0], active[1], label,
                                 '当前目标机位（暂未取到帧，可点重新检测或应用重试）'))
        self._populate_camera_combo()
        count = len(self._camera_options)
        if count:
            self.camera_hint.setText(
                f'检测到 {count} 台设备：下拉框可直接切换并预览；确认画面无误后点「应用此摄像头」，'
                '主视频流会立刻换成这台，无需重启程序。')
        else:
            self.camera_preview_pill.set_state('warn', '未检测到')
            self.camera_hint.setText(
                '没有可用摄像头：检查 USB 连接/CSI 排线，或看「系统」页的摄像头诊断；'
                '也可以先点「重新检测」。')

    def _populate_camera_combo(self, prefer: Optional[tuple] = None) -> None:
        active = self._active_camera_key()
        self.camera_combo.blockSignals(True)
        self.camera_combo.clear()
        select = 0
        for item_index, option in enumerate(self._camera_options):
            mark = ' · 使用中' if option.key == active else ''
            self.camera_combo.addItem(f'{option.label}{mark}', option)
            if prefer is not None and option.key == prefer:
                select = item_index
            elif prefer is None and option.key == active:
                select = item_index
        if not self._camera_options:
            self.camera_combo.addItem('未检测到摄像头', None)
        self.camera_combo.setCurrentIndex(max(0, select))
        self.camera_combo.blockSignals(False)
        self._on_camera_selected(self.camera_combo.currentIndex())

    def _on_camera_selected(self, index: int) -> None:
        option = self.camera_combo.itemData(index)
        self._stop_camera_preview()
        if option is None:
            self._cam_preview_active = False
            self.cam_preview.clear()
            self.cam_preview.set_caption('CAMERA')
            return
        if option.key == self._active_camera_key() and self._main_stream_running():
            # 主视频流确实正在占着这台设备：直接借它的帧，另开一路必然打不开
            self._cam_preview_active = True
            self.cam_preview.set_caption(f'{option.label} · 主视频流')
            self.camera_preview_pill.set_state('ok', '当前机位（实时流）')
            self.camera_hint.setText('这就是正在使用的机位，画面直接取自识别相机。')
            if self._frame is not None:
                self.cam_preview.set_frame(self._frame)
            return
        if not self._hardware_live:
            self.camera_preview_pill.set_state('idle', '演示模式')
            return
        if getattr(self, '_enroll_host', None) is not None:
            # 录入面板正在独占摄像头，不在底下偷开预览抢设备
            return
        # 主视频流已释放（管理台正常状态）或在演示兜底：直接临时打开该机位做独立预览，
        # 即使它等于当前机位也能立刻看到真实镜头画面，不再因为“借主帧”而黑屏。
        self._cam_preview_active = False
        self.cam_preview.clear()
        self.cam_preview.set_caption(f'{option.label} · 预览')
        self._cam_preview = CameraPreviewWorker(option, 640, 480, parent=self)
        self._cam_preview.frameReady.connect(self._on_camera_frame)
        self._cam_preview.statusChanged.connect(self._on_camera_preview_status)
        self.camera_preview_pill.set_state('idle', '正在打开…')
        self.camera_hint.setText(f'正在打开 {option.describe()}，首帧通常需要 1–2 秒。')
        self._cam_preview.start()

    def _on_camera_frame(self, frame) -> None:
        # 切机位时旧线程可能还有排队帧：只认当前预览线程，别让旧机位画面冒出来
        if self._cam_preview_active or self.sender() is not self._cam_preview:
            return
        self.cam_preview.set_frame(frame)

    def _on_camera_preview_status(self, text: str, ok: bool) -> None:
        if self.sender() is not self._cam_preview:
            return
        self.camera_preview_pill.set_state('ok' if ok else 'warn',
                                           '预览在线' if ok else '预览异常')
        self.camera_hint.setText(text)

    def _stop_camera_preview(self) -> None:
        """放掉预览独占的设备句柄；应用/离开本页/退出管理台都要先走这里。"""
        worker = self._cam_preview
        self._cam_preview = None
        self._cam_preview_active = False
        if worker is None:
            return
        _retire_qthread(worker, 1200)

    def _apply_camera(self) -> None:
        option = self.camera_combo.currentData()
        if option is None:
            self.message.emit('当前没有可应用的摄像头', 'warn')
            return
        self._stop_camera_preview()
        # 换机位后旧帧已经属于上一台设备，先清掉，等新机位的帧进来
        self._frame = None
        self.cam_preview.clear()
        self.config.set('Camera', 'backend', option.backend)
        self.config.set('Camera', 'index', str(int(option.index)))
        self.config.set('Kiosk', 'camera_index', str(int(option.index)))
        width, height = self.camera_res_combo.currentData() or (1280, 720)
        self.config.set('Camera', 'width', str(int(width)))
        self.config.set('Camera', 'height', str(int(height)))
        self._populate_camera_combo(prefer=option.key)
        self.cameraChanged.emit(option.backend, int(option.index))
        self.param_pill.set_state('ok', '机位已切换')
        if self._main_stream_running():
            self.message.emit(f'已切换摄像头：{option.label} · {width}×{height}，主视频流重启中', 'ok')
        else:
            self.message.emit(
                f'已选定摄像头：{option.label} · {width}×{height}；本页可直接核对预览，'
                '返回识别界面后按此机位采集', 'ok')
        self.refresh()

    # ------------------------------------------------------------------
    # 外观
    # ------------------------------------------------------------------
    def _build_appearance(self) -> QWidget:
        page = self._page()
        box = page.layout()
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        layout.addWidget(SectionHeader('外观主题', '点击即时切换，写入配置后重启仍生效'))
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        self._swatches: List[ThemeSwatch] = []
        current = self.config.get('UI', 'theme', 'obsidian')
        for idx, (key, name) in enumerate(theme_names()):
            swatch = ThemeSwatch(key, name)
            swatch.setChecked(key == current)
            swatch.clicked.connect(lambda _=False, k=key: self._apply_theme(k))
            grid.addWidget(swatch, idx // 2, idx % 2)
            self._swatches.append(swatch)
        layout.addLayout(grid)
        hint = QLabel('深空青 / 极光紫 / 熔金橙适合门禁机常亮；晨雾白适合前台办公环境。'
                      '主题即时生效，管理台与识别界面同步。')
        hint.setProperty('class', 'cap')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch(1)
        box.addWidget(card)

        deploy = Card()
        dl = QVBoxLayout(deploy)
        dl.setContentsMargins(22, 20, 22, 18)
        dl.setSpacing(12)
        dl.addWidget(SectionHeader('部署形态', 'config.ini · [Terminal] 段，重启终端生效'))
        grid2 = QGridLayout()
        grid2.setHorizontalSpacing(30)
        grid2.setVerticalSpacing(9)
        self.deploy_labels: Dict[str, QLabel] = {}
        for row, key in enumerate(('运行用途', '界面布局', '暴露模式', '隐藏入口',
                                   '入口手势', '画面镜像')):
            cap = QLabel(key)
            cap.setProperty('class', 'cap')
            value = QLabel('—')
            value.setProperty('class', 'code')
            grid2.addWidget(cap, row, 0)
            grid2.addWidget(value, row, 1)
            self.deploy_labels[key] = value
        grid2.setColumnStretch(1, 1)
        dl.addLayout(grid2)
        note = QLabel('入口建议：触摸屏用 longpress（长按 1.1 秒），鼠标用 triple；'
                      '入口位置 statusbar 需要当前布局有底部状态栏。')
        note.setProperty('class', 'cap')
        note.setWordWrap(True)
        dl.addWidget(note)
        box.addWidget(deploy)
        box.addStretch(1)
        page.setMinimumHeight(420)
        return page

    # ------------------------------------------------------------------
    # 云端同步（边缘后台，不在这里填 MySQL）
    # ------------------------------------------------------------------
    def _build_cloud(self) -> QWidget:
        page = self._page()
        box = page.layout()

        state_card = Card()
        sl = QVBoxLayout(state_card)
        sl.setContentsMargins(22, 20, 22, 18)
        sl.setSpacing(10)
        head = QHBoxLayout()
        head.addWidget(SectionHeader('云端同步', '边缘只连云端 HTTP；云端数据库由云端自己连接'))
        head.addStretch(1)
        self.cloud_page_pill = StatusPill('未启用', 'idle')
        head.addWidget(self.cloud_page_pill)
        sl.addLayout(head)

        self.cloud_detail = QLabel('云端同步未启用')
        self.cloud_detail.setProperty('class', 'cap')
        self.cloud_detail.setWordWrap(True)
        sl.addWidget(self.cloud_detail)

        self.cloud_bound_label = QLabel('绑定状态：未绑定')
        self.cloud_bound_label.setProperty('class', 'code')
        sl.addWidget(self.cloud_bound_label)

        self.cloud_enabled_check = QCheckBox('启用云端同步')
        self.cloud_enabled_check.setToolTip('总开关；关闭后不发起连接，也不推送本机录入')
        sl.addWidget(self.cloud_enabled_check)

        form = QGridLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        form.addWidget(QLabel('协议'), 0, 0)
        self.cloud_scheme = QComboBox()
        self.cloud_scheme.addItems(['http', 'https'])
        self.cloud_scheme.setMinimumWidth(110)
        form.addWidget(self.cloud_scheme, 0, 1)

        form.addWidget(QLabel('云端地址'), 0, 2)
        self.cloud_host = QLineEdit()
        self.cloud_host.setPlaceholderText('localhost / IP / 域名')
        form.addWidget(self.cloud_host, 0, 3)

        form.addWidget(QLabel('端口'), 0, 4)
        self.cloud_port = QSpinBox()
        self.cloud_port.setRange(1, 65535)
        self.cloud_port.setValue(6100)
        self.cloud_port.setMinimumWidth(110)
        form.addWidget(self.cloud_port, 0, 5)

        form.addWidget(QLabel('设备 ID'), 1, 0)
        self.cloud_device = QLineEdit()
        self.cloud_device.setPlaceholderText('caos-terminal-01')
        form.addWidget(self.cloud_device, 1, 1, 1, 2)

        form.addWidget(QLabel('同步密钥'), 1, 3)
        self.cloud_secret = QLineEdit()
        self.cloud_secret.setEchoMode(QLineEdit.Password)
        self.cloud_secret.setPlaceholderText('留空表示不修改')
        form.addWidget(self.cloud_secret, 1, 4, 1, 2)

        self.cloud_secret_state = QLabel('密钥：未配置')
        self.cloud_secret_state.setProperty('class', 'cap')
        form.addWidget(self.cloud_secret_state, 2, 0, 1, 6)
        self.cloud_uid = QLabel('稳定 UID：—')
        self.cloud_uid.setProperty('class', 'cap')
        self.cloud_uid.setWordWrap(True)
        form.addWidget(self.cloud_uid, 3, 0, 1, 6)
        form.setColumnStretch(3, 1)
        sl.addLayout(form)

        actions = QHBoxLayout()
        self.cloud_reset_id_btn = QPushButton('重置显示 ID')
        self.cloud_reset_id_btn.setProperty('class', 'ghost')
        self.cloud_reset_id_btn.setMinimumHeight(36)
        self.cloud_reset_id_btn.clicked.connect(self._reset_cloud_display_id)
        actions.addWidget(self.cloud_reset_id_btn)
        actions.addStretch(1)
        self.cloud_test_btn = QPushButton('测试连接')
        self.cloud_test_btn.setProperty('class', 'ghost')
        self.cloud_test_btn.setMinimumHeight(36)
        self.cloud_test_btn.clicked.connect(self._test_cloud)
        actions.addWidget(self.cloud_test_btn)
        self.cloud_save_btn = QPushButton('保存并应用')
        self.cloud_save_btn.setProperty('class', 'primary')
        self.cloud_save_btn.setMinimumHeight(36)
        self.cloud_save_btn.clicked.connect(self._save_cloud)
        actions.addWidget(self.cloud_save_btn)
        sl.addLayout(actions)
        box.addWidget(state_card)

        note = Card()
        nl = QVBoxLayout(note)
        nl.setContentsMargins(22, 18, 22, 18)
        nl.setSpacing(8)
        nl.addWidget(SectionHeader('连接规则', '一个边缘只有一个云端地址'))
        for text in (
            '• 默认 http://127.0.0.1:6100；外部云端改成对应 IP/域名和端口。',
            '• 修改地址就是切换云端归属：旧云端连接自然断开，不需要在这里解绑。',
            '• 云端可达但未绑定/待审批时，第三颗云灯为黄色；绑定并同步后才变绿。',
            '• 重置“显示 ID”不改变稳定 UID，云端仍认得这台设备，不用重新审批；只有重置 UID 才等于换设备。',
            '• 边缘端不填写 MySQL；云端用 SQLite 还是 MySQL，由云端后台决定。',
        ):
            label = QLabel(text)
            label.setProperty('class', 'cap')
            label.setWordWrap(True)
            nl.addWidget(label)
        box.addWidget(note)
        box.addStretch(1)
        page.setMinimumHeight(430)
        self._load_cloud_fields()
        return page

    def _identity_text(self) -> str:
        client = self.cloud_client
        try:
            identity = client.identity()
            return (f'稳定 UID：{client.uid()}\n'
                    f'公钥：{identity.key_id()} · 机器：{identity.hardware_fingerprint()[:16]}\n'
                    f'主板：{identity.board_serial_hash()[:16] or "未读取到"}')
        except Exception as exc:  # noqa: BLE001
            return f'稳定 UID：{client.uid()} · 身份密钥异常：{exc}'

    def _reset_cloud_display_id(self) -> None:
        """只改显示名；稳定 UID 不变，因此不用重新审批。"""
        import uuid

        self.cloud_device.setText(f'edge-{uuid.uuid4().hex[:8]}')
        self.cloud_detail.setText('显示 ID 已重置，点“保存并应用”后生效；稳定 UID 不变，审批不丢。')

    def _load_cloud_fields(self) -> None:
        parts = self.cloud_client.parts()
        self.cloud_scheme.setCurrentText(parts.scheme)
        self.cloud_host.setText(parts.host)
        self.cloud_port.setValue(parts.port)
        self.cloud_device.setText(self.cloud_client.device_id())
        self.cloud_uid.setText(self._identity_text())
        self.cloud_enabled_check.setChecked(self.cloud_client.enabled())
        self.cloud_secret.clear()
        self.cloud_secret_state.setText(
            '密钥：已配置（留空不修改）' if self.cloud_client.secret() else '密钥：未配置')
        self._refresh_cloud_state()

    def _read_cloud_fields(self) -> Dict[str, Any]:
        device_id = self.cloud_device.text().strip() or self.cloud_client.device_id()
        return {
            'enabled': self.cloud_enabled_check.isChecked(),
            'scheme': self.cloud_scheme.currentText().strip().lower(),
            'host': self.cloud_host.text().strip(),
            'port': self.cloud_port.value(),
            'device_id': device_id,
            'secret': self.cloud_secret.text().strip(),
        }

    def _refresh_cloud_state(self) -> None:
        if not hasattr(self, 'cloud_page_pill'):
            return
        client = self.cloud_client
        if not client.enabled():
            state, text = 'idle', '云端同步未启用'
        elif client.bound():
            state, text = 'ok', '已启用 · 已绑定'
        else:
            state, text = 'warn', '已启用 · 未绑定（待审批）'
        self.cloud_page_pill.set_state(state, text)
        self.cloud_detail.setText(
            f'目标：{client.endpoint()} · 设备：{client.device_id()}')
        self.cloud_uid.setText(self._identity_text())
        self.cloud_bound_label.setText(
            '绑定状态：已绑定' if client.bound() else '绑定状态：未绑定（云端审批后变绿）')

    def _on_cloud_status(self, state: str, note: str) -> None:
        if not hasattr(self, 'cloud_page_pill'):
            return
        self.cloud_page_pill.set_state(state, {
            'ok': '已连接', 'warn': '可达未绑定',
            'danger': '连接失败', 'idle': '未启用',
        }.get(state, '状态未知'))
        self.cloud_detail.setText(note)

    def _test_cloud(self) -> None:
        fields = self._read_cloud_fields()
        self.cloud_test_btn.setEnabled(False)
        self.cloud_page_pill.set_state('busy', '测试中…')
        self.cloud_detail.setText('正在连接云端…')

        def job():
            from sideUI.cloud_sync import build_endpoint, parse_endpoint
            try:
                endpoint = build_endpoint(fields['scheme'], fields['host'], fields['port'])
                parts = parse_endpoint(endpoint)
                return self.cloud_client.probe(
                    parts, timeout=5, enabled=fields['enabled'],
                    secret=fields['secret'] or None)
            except Exception as exc:  # noqa: BLE001
                return 'danger', str(exc)

        def done(result):
            state, note = result
            self.cloudStatus.emit(state, note)
            self.cloud_test_btn.setEnabled(True)

        def failed(text):
            self.cloudStatus.emit('danger', str(text))
            self.cloud_test_btn.setEnabled(True)

        pool = getattr(self, 'pool', None)
        if pool is not None:
            from sideUI.kiosk.workers import run_task
            run_task(pool, job, done, failed)
        else:
            threading.Thread(target=lambda: done(job()), name='cloud-test', daemon=True).start()

    def _save_cloud(self) -> None:
        fields = self._read_cloud_fields()
        try:
            endpoint = self.cloud_client.save(
                fields['enabled'], fields['scheme'], fields['host'],
                fields['port'], fields['device_id'], fields['secret'])
        except Exception as exc:  # noqa: BLE001
            self.message.emit(f'云端配置保存失败：{exc}', 'error')
            return
        self.cloud_secret.clear()
        self.cloud_secret_state.setText(
            '密钥：已配置（留空不修改）' if self.cloud_client.secret() else '密钥：未配置')
        self._refresh_cloud_state()
        self.message.emit(f'云端配置已保存：{endpoint}', 'ok')
        # 保存后立即做一次只读探测；不改变绑定状态。
        self._test_cloud()

    # ------------------------------------------------------------------
    # 系统
    # ------------------------------------------------------------------
    def _build_system(self) -> QWidget:
        page = self._page()
        box = page.layout()

        info = Card()
        il = QVBoxLayout(info)
        il.setContentsMargins(22, 20, 22, 18)
        il.setSpacing(12)
        il.addWidget(SectionHeader('系统信息', '版本、设备与部署形态'))
        grid = QGridLayout()
        grid.setHorizontalSpacing(30)
        grid.setVerticalSpacing(9)
        self.sys_labels: Dict[str, QLabel] = {}
        for row, key in enumerate(('版本', '设备 ID', '界面布局', '暴露模式',
                                   '隐藏入口', '人脸引擎', '数据库', '管理员人脸', '摄像头')):
            cap = QLabel(key)
            cap.setProperty('class', 'cap')
            value = QLabel('—')
            value.setProperty('class', 'code')
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(cap, row, 0)
            grid.addWidget(value, row, 1)
            self.sys_labels[key] = value
        grid.setColumnStretch(1, 1)
        il.addLayout(grid)
        box.addWidget(info)

        security = Card()
        sl = QVBoxLayout(security)
        sl.setContentsMargins(22, 20, 22, 18)
        sl.setSpacing(12)
        sl.addWidget(SectionHeader('管理员安全', '口令用于隐藏入口，人脸只存在本机且不进通行库'))
        pin_row = QHBoxLayout()
        pin_row.setSpacing(10)
        self.new_pin = QLineEdit()
        self.new_pin.setPlaceholderText('新口令（4–8 位数字）')
        self.new_pin.setEchoMode(QLineEdit.Password)
        self.new_pin.setMaxLength(8)
        self.confirm_pin = QLineEdit()
        self.confirm_pin.setPlaceholderText('再次输入')
        self.confirm_pin.setEchoMode(QLineEdit.Password)
        self.confirm_pin.setMaxLength(8)
        save_pin = QPushButton('更新口令')
        save_pin.setMinimumHeight(36)
        save_pin.clicked.connect(self._save_pin)
        pin_row.addWidget(self.new_pin, 1)
        pin_row.addWidget(self.confirm_pin, 1)
        pin_row.addWidget(save_pin)
        sl.addLayout(pin_row)

        face_row = QHBoxLayout()
        face_row.setSpacing(10)
        self.face_state = QLabel('管理员人脸：未录入')
        self.face_state.setProperty('class', 'cap')
        face_row.addWidget(self.face_state, 1)
        enroll_face = QPushButton('录入管理员人脸')
        enroll_face.setMinimumHeight(36)
        enroll_face.clicked.connect(lambda: self._open_enroll(admin_face=True))
        remove_face = QPushButton('移除')
        remove_face.setProperty('class', 'danger')
        remove_face.setMinimumHeight(36)
        remove_face.clicked.connect(self._remove_admin_face)
        face_row.addWidget(enroll_face)
        face_row.addWidget(remove_face)
        sl.addLayout(face_row)
        box.addWidget(security)

        runtime = Card()
        rl = QVBoxLayout(runtime)
        rl.setContentsMargins(22, 20, 22, 18)
        rl.setSpacing(12)
        rl.addWidget(SectionHeader('运行配置', '本机 edge.ini；云端设备设置会同步覆盖这里'))
        run_row = QHBoxLayout()
        run_row.setSpacing(12)
        run_row.addWidget(QLabel('业务模式'))
        self.business_mode = QComboBox()
        for label, value in (('考勤 Attendance', 'Attendance'),
                             ('门禁 Access Control', 'Access Control'),
                             ('测试 Test', 'Test')):
            self.business_mode.addItem(label, value)
        current_business = str(self.config.get('General', 'Mode', 'Test') or 'Test')
        idx = self.business_mode.findData(current_business)
        self.business_mode.setCurrentIndex(idx if idx >= 0 else self.business_mode.count() - 1)
        run_row.addWidget(self.business_mode, 1)
        run_row.addWidget(QLabel('启动方式'))
        self.startup_mode = QComboBox()
        for label, value in (('同步 Sync', 'Sync'), ('异步 Async', 'Async')):
            self.startup_mode.addItem(label, value)
        current_startup = str(self.config.get('General', 'StartMode', 'Sync') or 'Sync')
        idx = self.startup_mode.findData(current_startup)
        self.startup_mode.setCurrentIndex(idx if idx >= 0 else 0)
        run_row.addWidget(self.startup_mode, 1)
        save_runtime = QPushButton('保存运行配置')
        save_runtime.setMinimumHeight(34)
        save_runtime.clicked.connect(self._save_runtime_config)
        run_row.addWidget(save_runtime)
        rl.addLayout(run_row)
        run_tip = QLabel('云端「设备设置」里的业务模式 / 启动方式会通过边缘同步下发；'
                         '这里保存后写入本机，重启终端或下次同步生效。')
        run_tip.setProperty('class', 'cap')
        run_tip.setWordWrap(True)
        rl.addWidget(run_tip)
        box.addWidget(runtime)

        behavior = Card()
        bl = QVBoxLayout(behavior)
        bl.setContentsMargins(22, 20, 22, 18)
        bl.setSpacing(12)
        bl.addWidget(SectionHeader('管理台行为', '无人操作时自动退回识别界面'))
        row = QHBoxLayout()
        row.setSpacing(12)
        row.addWidget(QLabel('自动锁定'))
        self.idle_spin = QSpinBox()
        self.idle_spin.setRange(30, 900)
        self.idle_spin.setSingleStep(30)
        self.idle_spin.setSuffix(' 秒')
        self.idle_spin.setValue(self.config.get_int('Terminal', 'admin_idle_timeout', 120))
        row.addWidget(self.idle_spin)
        save_idle = QPushButton('保存')
        save_idle.setMinimumHeight(34)
        save_idle.clicked.connect(self._save_idle)
        row.addWidget(save_idle)
        row.addStretch(1)
        bl.addLayout(row)
        auto_row = QHBoxLayout()
        auto_row.setSpacing(12)
        self.autostart_box = QCheckBox('开机自启（登录后自动运行）')
        self.autostart_box.toggled.connect(self._toggle_autostart)
        self.autostart_hint = QLabel('')
        self.autostart_hint.setProperty('class', 'cap')
        auto_row.addWidget(self.autostart_box)
        auto_row.addWidget(self.autostart_hint, 1)
        bl.addLayout(auto_row)
        tip = QLabel('部署形态（布局 / 暴露模式 / 隐藏入口）在 config.ini 的 [Terminal] 段修改，'
                     '重启终端生效；管理台只做运行期可安全调整的设置。')
        tip.setProperty('class', 'cap')
        tip.setWordWrap(True)
        bl.addWidget(tip)
        box.addWidget(behavior)
        box.addStretch(1)
        page.setMinimumHeight(600)
        return page

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def activate(self) -> None:
        self._session = self.auth.make_session()
        self._session_timer.start()
        self._tick_session()
        self.refresh()
        self.refresh_standby_sensor_ui()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    def deactivate(self) -> None:
        self._session_timer.stop()
        # 如果管理台被强制锁定，内部录入层也要一起关掉并释放摄像头
        panel = self._enroll_panel
        host = self._enroll_host
        self._enroll_panel = None
        self._enroll_host = None
        if panel is not None:
            panel.shutdown()
        if host is not None:
            host.hide()
            host.deleteLater()
        mfa_host = getattr(self, '_mfa_modal_host', None)
        mfa_panel = getattr(self, '_mfa_modal_panel', None)
        self._mfa_modal_host = None
        self._mfa_modal_panel = None
        if mfa_panel is not None and hasattr(mfa_panel, 'cleanup'):
            try:
                mfa_panel.cleanup()
            except Exception:
                pass
        if mfa_host is not None:
            mfa_host.hide()
            mfa_host.deleteLater()
        # 退出管理台必须释放预览设备，否则识别主视频流开同一台会失败
        self._stop_camera_preview()
        probe = self._probe
        self._probe = None
        if probe is not None:
            _retire_qthread(probe, 500)
        fp_probe = self._fp_probe
        self._fp_probe = None
        if fp_probe is not None:
            _retire_qthread(fp_probe, 500)
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)

    def eventFilter(self, obj, event) -> bool:
        if self._session is not None and event.type() in (
                QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress,
                QEvent.Type.Wheel, QEvent.Type.TouchBegin):
            self._session.touch()
        return super().eventFilter(obj, event)

    def _tick_session(self) -> None:
        if self._session is None:
            return
        remaining = int(self._session.remaining())
        self.countdown.setText(f'自动锁定 {remaining // 60:02d}:{remaining % 60:02d}')
        if self._session.expired():
            self._session_timer.stop()
            self.lockRequested.emit()

    def _show_page(self, index: int) -> None:
        for i, btn in enumerate(self._nav_buttons):
            btn.setChecked(i == index)
        self.pages.setCurrentIndex(index)
        titles = ('概览', '人员与模板', '考勤规则', '识别参数', '外观主题',
                  '云端同步', '系统与安全')
        self.title.setText(titles[index] if 0 <= index < len(titles) else '管理中心')
        # 预览要独占设备：只在「参数」页开，切到别的页立刻放掉
        if index == 3:
            if not self._hardware_live:
                self._scan_cameras()
            elif self._camera_scanned:
                self._on_camera_selected(self.camera_combo.currentIndex())
            else:
                self._scan_cameras()
            self._scan_fingerprint(force=False)
        else:
            self._stop_camera_preview()
        if self._session is not None:
            self._session.touch()

    # ------------------------------------------------------------------
    # 数据刷新
    # ------------------------------------------------------------------
    def set_frame(self, frame) -> None:
        self._frame = frame
        if frame is None:
            # 进入管理台/退出识别后主摄像头已释放，清掉旧帧，避免把最后一帧当成实时画面
            self.preview.clear()
            self.preview.set_caption('IDLE · 摄像头待命')
            if getattr(self, 'cam_preview', None):
                self.cam_preview.clear()
            return
        self.preview.set_caption('PREVIEW')
        self.preview.set_frame(frame)
        # 选中「当前机位」时预览直接复用主视频流的帧，避免两台线程抢同一个设备
        if getattr(self, '_cam_preview_active', False) and getattr(self, 'cam_preview', None):
            self.cam_preview.set_frame(frame)

    def set_camera_status(self, text: str, ok) -> None:
        state = ok if isinstance(ok, str) and ok in ('ok', 'warn', 'danger', 'idle') \
            else ('ok' if ok else 'warn')
        self.camera_pill.set_state(
            state, {'ok': '视频流在线', 'warn': '已检测未连接',
                    'danger': '视频流异常', 'idle': '未检测到摄像头'}.get(state, '视频流异常'))
        self.camera_pill.setToolTip(text)

    def set_engine_status(self, text: str, ok: bool) -> None:
        self.engine_pill.set_state('ok' if ok else 'warn', '引擎就绪' if ok else '引擎降级')
        self.engine_pill.setToolTip(text)

    def current_frame(self) -> Optional[np.ndarray]:
        return None if self._frame is None else self._frame.copy()

    def face_engine(self):
        if self._engine is None:
            from biometrics.engines.face import FaceEngine
            self._engine = FaceEngine()
        if self.model_provider is not None:
            model = self.model_provider()
            if model is not None and getattr(self._engine, '_app', None) is None:
                self._engine.set_model(model)
        return self._engine

    def refresh(self) -> None:
        self._sync_camera_resolution()
        self.refresh_standby_sensor_ui()
        stats = self.events.stats_today()
        names = self.repo.names()
        bio = self.repo.bio_summary() or {}
        self.tile_total.set_value(str(stats.get('total', 0)))
        self.tile_pass.set_value(str(stats.get('passed', 0)))
        self.tile_deny.set_value(str(stats.get('denied', 0)))
        self.tile_subjects.set_value(str(len(names)))

        events = self.events.recent(limit=12)
        self.recent_table.setRowCount(len(events))
        for row, event in enumerate(events):
            when = datetime.fromtimestamp(event.ts).strftime('%m-%d %H:%M:%S')
            values = [when, event.subject, event.modality,
                      '通过' if event.passed else '拒绝']
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignVCenter |
                                      (Qt.AlignLeft if col == 1 else Qt.AlignCenter))
                if col == 3:
                    item.setForeground(QColor(THEME_MANAGER.current.success if event.passed
                                              else THEME_MANAGER.current.danger))
                self.recent_table.setItem(row, col, item)

        table_names = list(names)
        try:
            from biometrics.mfa import PolicyStore
            for p in PolicyStore(self.repo.bio_store).list_all():
                if p['subject'] not in table_names:
                    table_names.append(p['subject'])
            table_names.sort()
        except Exception:
            pass
        self.people_table.setRowCount(len(table_names))
        for row, name in enumerate(table_names):
            features: List[Dict[str, Any]] = []
            try:
                features = self.repo.list_subject_features(name)
            except Exception:
                features = []
            has_face = any(f.get('kind') == 'face' for f in features)
            if not has_face:
                try:
                    has_face = self.repo.embedding(name) is not None
                except Exception:
                    has_face = False
            counts: Dict[str, int] = {}
            for f in features:
                if f.get('kind') == 'face':
                    continue
                mod = str(f.get('modality') or '')
                counts[mod] = counts.get(mod, 0) + 1
            parts: List[str] = []
            if counts.get('fingerprint'):
                parts.append(f"指纹×{counts['fingerprint']}")
            for mod in sorted(k for k in counts if k not in ('fingerprint', 'nfc')):
                label = self.repo.feature_modality_label(mod)
                parts.append(label if counts[mod] == 1 else f'{label}×{counts[mod]}')
            if counts.get('nfc'):
                parts.append('NFC')
            values = [name, '有' if has_face else '—',
                      ' · '.join(parts) if parts else '—', '—']
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignVCenter |
                                      (Qt.AlignLeft if col == 0 else Qt.AlignCenter))
                self.people_table.setItem(row, col, item)
        self.people_empty.setVisible(not names)
        self._filter_people(self.people_filter.text())

        self.sys_labels['版本'].setText(f'{CURRENT_VERSION}')
        self.sys_labels['设备 ID'].setText(self.config.get('Kiosk', 'device_id', 'EDGE-KIOSK-01'))
        layout_key = self.config.get('Terminal', 'layout', 'auto')
        self.sys_labels['界面布局'].setText(
            f'{layout_key} · {LAYOUT_LABELS.get(layout_key, "按窗口自动")}')
        exposure = self.config.get('Terminal', 'exposure', 'hidden')
        self.sys_labels['暴露模式'].setText(EXPOSURE_LABELS.get(exposure, exposure))
        entry = self.config.get('Terminal', 'entry', 'corner')
        gesture = self.config.get('Terminal', 'entry_gesture', 'longpress')
        self.sys_labels['隐藏入口'].setText(f'{entry} / {gesture}')
        self.sys_labels['人脸引擎'].setText('InsightFace buffalo_l（惰性加载）')
        self.sys_labels['数据库'].setText('SQLite WAL · dd/kiosk_events.db')
        self.sys_labels['管理员人脸'].setText('已录入' if self.auth.has_face() else '未录入')
        backend = self.config.get('Camera', 'backend', 'auto')
        index = self.config.get_int('Camera', 'index', 0)
        color = self.config.get('Camera', 'color', 'auto')
        width = self.config.get_int('Camera', 'width', 1280)
        height = self.config.get_int('Camera', 'height', 720)
        self.sys_labels['摄像头'].setText(f'{backend} #{index} · {width}x{height} · {color}')
        try:
            from autostart import status as autostart_status
            state = autostart_status()
            self.autostart_box.blockSignals(True)
            self.autostart_box.setChecked(bool(state.get('enabled')))
            self.autostart_box.setEnabled(bool(state.get('supported')))
            self.autostart_hint.setText(
                f'{state.get("method", "")} · {state.get("detail") or state.get("path", "")}')
            self.autostart_box.blockSignals(False)
        except Exception as exc:
            self.autostart_hint.setText(f'自启状态不可用：{exc}')
        self.face_state.setText(f'管理员人脸：{"已录入，可用于免口令进入" if self.auth.has_face() else "未录入"}')
        purpose = self.config.get('Terminal', 'purpose', 'access')
        if getattr(self, 'purpose_pill', None) is not None:
            att = purpose == 'attendance'
            self.purpose_pill.set_state('ok' if att else 'idle',
                                        '考勤模式' if att else '门禁模式')
            for key, btn in self.mode_buttons.items():
                btn.setChecked((key == 'attendance') == att)
        if getattr(self, 'att_table', None) is not None:
            rows = []
            if self.attendance is not None:
                try:
                    rows = self.attendance.today_rows()
                except Exception:
                    rows = []
            self.att_table.setRowCount(len(rows))
            for idx, row in enumerate(rows):
                check_in = row.get('check_in') or 0
                check_out = row.get('check_out') or 0
                worked = max(0.0, check_out - check_in) if check_out else 0.0
                minutes = int(worked // 60) if worked else 0
                values = [
                    str(row.get('subject') or '—'),
                    datetime.fromtimestamp(check_in).strftime('%H:%M') if check_in else '—',
                    datetime.fromtimestamp(check_out).strftime('%H:%M') if check_out else '—',
                    f'{minutes // 60}h{minutes % 60:02d}m' if worked else '—',
                    str(row.get('status_label') or '—'),
                    str(int(row.get('passes') or 0) or int(row.get('outs') or 0)),
                ]
                for col, text in enumerate(values):
                    item = QTableWidgetItem(text)
                    item.setTextAlignment(Qt.AlignVCenter |
                                          (Qt.AlignLeft if col == 0 else Qt.AlignCenter))
                    if col == 4 and row.get('status') in ('late', 'early',
                                                          'late_early', 'absent'):
                        item.setForeground(QColor(THEME_MANAGER.current.warning))
                    if col == 4 and row.get('status_detail'):
                        item.setToolTip(str(row.get('status_detail')))
                    self.att_table.setItem(idx, col, item)
            self.att_empty.setVisible(not rows)
        if getattr(self, 'deploy_labels', None):
            self.deploy_labels['运行用途'].setText(
                '考勤模式' if purpose == 'attendance' else '门禁模式')
        if getattr(self, 'deploy_labels', None):
            entry_visible = self.config.get_bool('Terminal', 'entry_visible', True)
            self.deploy_labels['界面布局'].setText(
                f'{layout_key} · {LAYOUT_LABELS.get(layout_key, "按窗口自动")}')
            self.deploy_labels['暴露模式'].setText(EXPOSURE_LABELS.get(exposure, exposure))
            self.deploy_labels['隐藏入口'].setText(
                f'{entry}' + ('（隐形热区）' if not entry_visible else ''))
            self.deploy_labels['入口手势'].setText(gesture)
            self.deploy_labels['画面镜像'].setText(
                '开启' if self.config.get_bool('Terminal', 'mirror', False) else '关闭')
        self.subtitle.setText(
            f'{self.config.get("Kiosk", "company", "Caos BioGuard")} · '
            f'{self.config.get("Kiosk", "device_id", "EDGE-KIOSK-01")} · '
            f'{LAYOUT_LABELS.get(layout_key, "自动布局")}')
        self._refresh_cloud_state()

    # ------------------------------------------------------------------
    # 操作
    # ------------------------------------------------------------------
    def _filter_people(self, text: str) -> None:
        needle = (text or '').strip().lower()
        for row in range(self.people_table.rowCount()):
            item = self.people_table.item(row, 0)
            self.people_table.setRowHidden(
                row, bool(needle) and (item is None or needle not in item.text().lower()))

    def _open_delete_features(self) -> None:
        """打开「删除单个特征」面板：只删所选模态/手指槽位，保留该人员其他特征。"""
        if self._mfa_modal_host is not None:
            return
        rows = sorted({index.row() for index in self.people_table.selectedIndexes()})
        if len(rows) > 1:
            self.message.emit('一次只能为一个人员删除特征，请只选中一行', 'warn')
            return
        subject = self._selected_subject()
        if not subject:
            self.message.emit('请先选中要删除特征的人员', 'warn')
            return
        from .mfa_widgets import FeatureDeletePanel
        self._stop_camera_preview()
        self._session_timer.stop()
        host = AdminModalHost(self)
        host.setGeometry(self.rect())
        host.setStyleSheet('QWidget#AdminModalHost { background: rgba(0, 0, 0, 130); }')
        layout = QVBoxLayout(host)
        layout.setContentsMargins(16, 16, 16, 16)
        panel = FeatureDeletePanel(self, subject, parent=host)
        panel.setMinimumHeight(min(600, max(460, self.height() - 60)))
        layout.addWidget(panel, 1, Qt.AlignCenter)
        host.show()
        host.raise_()
        self._mfa_modal_host = host
        self._mfa_modal_panel = panel
        panel.closed.connect(self._close_mfa_modal)

    def _delete_selected(self) -> None:
        rows = sorted({index.row() for index in self.people_table.selectedIndexes()})
        if not rows:
            self.message.emit('请先选择要删除的主体', 'warn')
            return
        names = []
        for row in rows:
            item = self.people_table.item(row, 0)
            if item is not None:
                names.append(item.text())
        if not names:
            self.message.emit('请先选择要删除的主体', 'warn')
            return
        # 整人会连同人脸与所有多模态模板一起清空，需在 4 秒内再次点击确认，避免误删。
        pending = tuple(names)
        if getattr(self, '_pending_whole_delete', ()) != pending:
            self._pending_whole_delete = pending
            self.del_btn.setText('再次点击确认删除整人')
            self.message.emit(
                f'将删除 {len(names)} 个主体的全部特征（人脸及所有多模态模板），再次点击「删除整人」确认；'
                '只删某个特征请用「删除单个特征…」', 'warn')
            QTimer.singleShot(4000, lambda p=pending: self._reset_whole_delete_confirm(p))
            return
        self._reset_whole_delete_confirm(None)
        for name in names:
            self.repo.remove(name)
        self.message.emit(f'已删除 {len(names)} 个主体及其全部模板', 'ok')
        self.refresh()
        self.subjectsChanged.emit()

    def _reset_whole_delete_confirm(self, pending: Optional[tuple]) -> None:
        if pending is not None and getattr(self, '_pending_whole_delete', ()) != pending:
            return
        self._pending_whole_delete = ()
        if getattr(self, 'del_btn', None) is not None:
            self.del_btn.setText('删除整人')

    def _save_params(self) -> None:
        self.config.set('Kiosk', 'threshold', f'{self.threshold_slider.value() / 100:.2f}')
        self.config.set('Kiosk', 'liveness_mode', self.live_combo.currentText())
        self.config.set('Kiosk', 'liveness_threshold',
                        f'{self.live_threshold.value() / 100:.2f}')
        self.config.set('Kiosk', 'cooldown', f'{self.cooldown_spin.value():.1f}')
        self.config.set('Kiosk', 'infer_fps', self.infer_combo.currentData() or '0')
        self.config.set('Kiosk', 'idle_fps', self.idle_combo.currentData() or '1')
        self.config.set('Kiosk', 'ort_threads', self.threads_combo.currentData() or '0')
        self.config.set('Terminal', 'mirror', '1' if self.mirror_check.isChecked() else '0')
        self.param_pill.set_state('ok', '已保存')
        self.message.emit('识别参数已保存并生效（线程数重启后生效）', 'ok')
        self.subjectsChanged.emit()

    def _save_pin(self) -> None:
        from .auth import validate_pin
        pin = self.new_pin.text().strip()
        confirm = self.confirm_pin.text().strip()
        error = validate_pin(pin)
        if error:
            self.message.emit(error, 'danger')
            return
        if pin != confirm:
            self.message.emit('两次输入的口令不一致', 'danger')
            return
        self.auth.set_pin(pin)
        self.new_pin.clear()
        self.confirm_pin.clear()
        self.message.emit('管理员口令已更新', 'ok')

    def _save_runtime_config(self) -> None:
        try:
            business = str(self.business_mode.currentData() or 'Test')
            startup = str(self.startup_mode.currentData() or 'Sync')
            self.config.set('General', 'Mode', business)
            self.config.set('General', 'StartMode', startup)
            self.message.emit('运行配置已保存：' + business + ' / ' + startup, 'ok')
        except Exception as exc:
            self.message.emit(f'运行配置保存失败：{exc}', 'danger')

    def _save_idle(self) -> None:
        self.config.set('Terminal', 'admin_idle_timeout', str(self.idle_spin.value()))
        if self._session is not None:
            self._session.timeout = float(self.idle_spin.value())
        self.message.emit('自动锁定时间已更新', 'ok')

    def _toggle_autostart(self, checked: bool) -> None:
        try:
            from autostart import disable, enable
            result = enable() if checked else disable()
        except Exception as exc:
            result = {'ok': False, 'error': str(exc)}
        if result.get('ok'):
            self.config.set('Startup', 'autostart', '1' if checked else '0')
            self.message.emit('已开启开机自启' if checked else '已关闭开机自启', 'ok')
            self.refresh()
        else:
            self.message.emit(f'自启设置失败：{result.get("error", "未知错误")}', 'danger')
            self.autostart_box.blockSignals(True)
            self.autostart_box.setChecked(not checked)
            self.autostart_box.blockSignals(False)

    def _remove_admin_face(self) -> None:
        if not self.auth.has_face():
            self.message.emit('尚未录入管理员人脸', 'info')
            return
        self.auth.clear_face()
        self.refresh()
        self.message.emit('管理员人脸已移除，之后仅可用口令进入', 'ok')

    def _apply_theme(self, key: str) -> None:
        for swatch in self._swatches:
            swatch.setChecked(swatch.theme_key == key)
        self.themeRequested.emit(key)

    def _open_enroll(self, admin_face: bool = False) -> None:
        if not self._hardware_live:
            self.message.emit('演示模式没有可用摄像头，无法录入', 'warn')
            return
        if self._enroll_host is not None:
            return
        # 参数页可能正开着预览线程；录入面板要独占设备，先释放它。
        self._stop_camera_preview()
        # 录入面板是管理台内部的模态层，不另开系统窗口；暂停自动锁定，避免
        # 后台在采集途中被会话计时器切回识别页。
        self._session_timer.stop()
        host = AdminModalHost(self)
        host.setGeometry(self.rect())
        host.setStyleSheet('QWidget#AdminModalHost { background: rgba(0, 0, 0, 115); }')
        layout = QVBoxLayout(host)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.addStretch(1)
        panel = EnrollPanel(self, admin_face=admin_face, parent=host)
        layout.addWidget(panel, 0, Qt.AlignCenter)
        layout.addStretch(1)
        self._enroll_host = host
        self._enroll_panel = panel
        panel.accepted.connect(lambda: self._finish_enroll(True))
        panel.rejected.connect(lambda: self._finish_enroll(False))
        host.show()
        host.raise_()
        panel.start()

    def _selected_subject(self) -> str:
        for idx in (self.people_table.currentIndex(),):
            if idx is not None and idx.isValid():
                item = self.people_table.item(idx.row(), 0)
                if item is not None:
                    return item.text().strip()
        rows = sorted({i.row() for i in self.people_table.selectedIndexes()})
        if rows:
            item = self.people_table.item(rows[0], 0)
            if item is not None:
                return item.text().strip()
        return ''

    def _open_feature_enroll(self, initial_modality: str = '') -> None:
        if self._mfa_modal_host is not None:
            return
        from .mfa_widgets import FeatureEnrollPanel
        self._stop_camera_preview()
        self._session_timer.stop()
        host = AdminModalHost(self)
        host.setGeometry(self.rect())
        host.setStyleSheet('QWidget#AdminModalHost { background: rgba(0, 0, 0, 130); }')
        layout = QVBoxLayout(host)
        layout.setContentsMargins(16, 16, 16, 16)
        panel = FeatureEnrollPanel(self, initial_subject=self._selected_subject(), parent=host,
                                   initial_modality=initial_modality)
        panel.setMinimumHeight(min(600, max(460, self.height() - 60)))
        layout.addWidget(panel, 1, Qt.AlignCenter)
        host.show()
        host.raise_()
        self._mfa_modal_host = host
        self._mfa_modal_panel = panel
        panel.closed.connect(self._close_mfa_modal)

    def _open_fingerprint_enroll(self) -> None:
        """人员页「＋ 录入指纹」：直接打开指纹模态，避免误以为只能录入签名。"""
        self._open_feature_enroll(initial_modality='fingerprint')

    def _open_policy_config(self) -> None:
        if self._mfa_modal_host is not None:
            return
        from .mfa_widgets import PolicyConfigPanel
        self._stop_camera_preview()
        self._session_timer.stop()
        host = AdminModalHost(self)
        host.setGeometry(self.rect())
        host.setStyleSheet('QWidget#AdminModalHost { background: rgba(0, 0, 0, 130); }')
        layout = QVBoxLayout(host)
        layout.setContentsMargins(16, 16, 16, 16)
        panel = PolicyConfigPanel(self, initial_subject=self._selected_subject(), parent=host)
        panel.setMinimumHeight(min(600, max(460, self.height() - 60)))
        layout.addWidget(panel, 1, Qt.AlignCenter)
        host.show()
        host.raise_()
        self._mfa_modal_host = host
        self._mfa_modal_panel = panel
        panel.closed.connect(self._close_mfa_modal)

    def _close_mfa_modal(self, changed: bool = False) -> None:
        panel = self._mfa_modal_panel
        host = self._mfa_modal_host
        self._mfa_modal_panel = None
        self._mfa_modal_host = None
        if panel is not None:
            try:
                if hasattr(panel, 'cleanup'):
                    panel.cleanup()
                elif hasattr(panel, 'voice_panel'):
                    panel.voice_panel.cleanup()
            except Exception:
                pass
        if host is not None:
            host.hide()
            host.deleteLater()
        if self._session is not None:
            self._session.touch()
            self._session_timer.start()
        if changed:
            self.refresh()
            self.subjectsChanged.emit()

    def _finish_enroll(self, accepted: bool) -> None:
        panel = self._enroll_panel
        host = self._enroll_host
        self._enroll_panel = None
        self._enroll_host = None
        if panel is not None:
            panel.shutdown()
        if host is not None:
            host.hide()
            host.deleteLater()
        if self._session is not None:
            self._session.touch()
        self._session_timer.start()
        if accepted:
            self.refresh()
            self.subjectsChanged.emit()
        # 录入弹窗关闭后归还设备：若正停在参数页，恢复机位预览，不留黑框
        if self._hardware_live and self.pages.currentIndex() == 3:
            self._on_camera_selected(self.camera_combo.currentIndex())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.backdrop.setGeometry(self.rect())
        self._apply_responsive(self.width())
        if self._enroll_host is not None:
            self._enroll_host.setGeometry(self.rect())
        if getattr(self, '_mfa_modal_host', None) is not None:
            self._mfa_modal_host.setGeometry(self.rect())

    # ------------------------------------------------------------------
    def _apply_responsive(self, width: int) -> None:
        narrow = width < 760
        compact = width < 1000
        self.rail.setFixedWidth(64 if narrow else (84 if compact else 104))
        # 600 宽的七寸屏放不下「品牌 · 设备 · 布局」这行副标题，
        # 窄屏直接收起，避免它把整个管理台的最小宽度撑到 700 以上。
        self.subtitle.setVisible(not narrow)
        if getattr(self, '_head', None) is not None:
            if narrow:
                self._head.setContentsMargins(14, 10, 12, 8)
                self._head.setSpacing(8)
            else:
                self._head.setContentsMargins(26, 14, 24, 12)
                self._head.setSpacing(14)
            self._head.invalidate()
        if getattr(self, 'att_grid', None) is not None:
            self._layout_attendance_grid(narrow)
            self._att_top_row.setDirection(
                QBoxLayout.Direction.TopToBottom if narrow
                else QBoxLayout.Direction.LeftToRight)
            self.mode_card.setMaximumWidth(16777215 if narrow else 330)
        for body in getattr(self, '_page_bodies', ()):
            body.layout().setContentsMargins(*(12, 8, 12, 16) if narrow
                                             else (26, 10, 26, 24))
        if getattr(self, '_people_bar', None) is not None:
            self._people_bar.setDirection(
                QBoxLayout.Direction.TopToBottom if narrow
                else QBoxLayout.Direction.LeftToRight)
        self.updateGeometry()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.backdrop.setGeometry(self.rect())
        self._apply_responsive(self.width())


class AdminModalHost(QWidget):
    """管理台内部的模态遮罩，不是另开的系统窗口。

    所有录入界面都覆盖在管理台画布上，避免任何情况下把识别页露在弹窗后面。
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName('AdminModalHost')
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFocusPolicy(Qt.StrongFocus)

    def mousePressEvent(self, event) -> None:
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:
        event.accept()

    def wheelEvent(self, event) -> None:
        event.accept()


class EnrollPanel(QFrame):
    """管理台内部的人脸录入面板：单帧采集并自动保存。"""

    accepted = Signal()
    rejected = Signal()

    def __init__(self, console: AdminConsole, admin_face: bool = False,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.console = console
        self.admin_face = admin_face
        self._camera = None
        self._camera_started = False
        self._latest_frame: Optional[np.ndarray] = None
        self._busy = False
        self._closed = False
        self.setObjectName('AdminEnrollPanel')
        self.setAttribute(Qt.WA_StyledBackground, True)
        theme = THEME_MANAGER.current
        self.setStyleSheet(
            f'QFrame#AdminEnrollPanel {{ background:{theme.bg}; '
            f'border:1px solid {theme.border}; border-radius:18px; }}')
        self.setMinimumWidth(520)
        self.setMaximumWidth(640)
        self._build()

    def _build(self) -> None:
        box = QVBoxLayout(self)
        box.setContentsMargins(24, 22, 24, 20)
        box.setSpacing(12)
        title = QLabel('录入管理员人脸' if self.admin_face else '录入人员人脸')
        title.setProperty('class', 'h1')
        box.addWidget(title)
        hint = QLabel('正对摄像头，点「采集并保存」；单帧合格即写入，管理员人脸不会进入通行库。'
                      if self.admin_face else
                      '输入姓名后正对摄像头，点「采集并保存」；单帧合格即写入，不需要再手动保存。')
        hint.setProperty('class', 'cap')
        hint.setWordWrap(True)
        box.addWidget(hint)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText('姓名（必填）')
        self.name_edit.setVisible(not self.admin_face)
        box.addWidget(self.name_edit)

        self.preview = CameraPreview()
        self.preview.setFixedSize(300, 300)
        self.preview.set_caption('CAPTURE')
        box.addWidget(self.preview, 0, Qt.AlignHCenter)

        self.progress = QLabel('摄像头启动中…')
        self.progress.setProperty('class', 'cap')
        self.progress.setAlignment(Qt.AlignCenter)
        box.addWidget(self.progress)
        self.status = QLabel('')
        self.status.setAlignment(Qt.AlignCenter)
        self.status.setWordWrap(True)
        box.addWidget(self.status)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.capture_btn = QPushButton('采集并保存')
        self.capture_btn.setProperty('class', 'primary')
        self.capture_btn.setMinimumHeight(40)
        self.capture_btn.setEnabled(False)
        self.capture_btn.clicked.connect(self._capture)
        cancel = QPushButton('取消')
        cancel.setProperty('class', 'ghost')
        cancel.setMinimumHeight(40)
        cancel.clicked.connect(self._reject)
        row.addWidget(self.capture_btn)
        row.addStretch(1)
        row.addWidget(cancel)
        box.addLayout(row)

    def start(self) -> None:
        self.setFocus(Qt.OtherFocusReason)
        if self.admin_face:
            self.capture_btn.setFocus(Qt.OtherFocusReason)
        else:
            self.name_edit.setFocus(Qt.OtherFocusReason)
        if not self._camera_started:
            self._start_camera()

    def _start_camera(self) -> None:
        """录入面板独占摄像头；主采集线程已在 enter_admin 时释放。"""
        self._camera_started = True
        try:
            from sideUI.kiosk.workers import CameraWorker
            worker = CameraWorker(config=self.console.config, parent=self)
            worker.frameReady.connect(self._on_camera_frame)
            worker.statusChanged.connect(self._on_camera_status)
            self._camera = worker
            worker.start()
        except Exception as exc:
            self._camera = None
            self._set_status(f'摄像头启动失败：{exc}', True)

    def _on_camera_frame(self, frame) -> None:
        if self._closed or frame is None or getattr(frame, 'size', 0) == 0:
            return
        self._latest_frame = frame.copy()
        self.preview.set_frame(frame)
        if not self._busy:
            self.capture_btn.setEnabled(True)
        if self.progress.text().startswith('摄像头启动中'):
            self.progress.setText('画面已就绪 · 点「采集并保存」')

    def _on_camera_status(self, text: str, ok: bool) -> None:
        if self._closed:
            return
        if not ok:
            self.capture_btn.setEnabled(False)
            self._set_status(text, True)
        else:
            self._set_status(text)

    def _set_status(self, text: str, error: bool = False) -> None:
        color = THEME_MANAGER.current.danger if error else THEME_MANAGER.current.text_muted
        self.status.setStyleSheet(f'color:{color}; font-size:12px;')
        self.status.setText(text)

    def _capture(self) -> None:
        if self._busy:
            return
        if not self.admin_face and not self.name_edit.text().strip():
            self._set_status('请先填写姓名', True)
            self.name_edit.setFocus()
            return
        frame = self._latest_frame
        if frame is None:
            self._set_status('摄像头还在启动，请稍候再试', True)
            return
        self._busy = True
        self.capture_btn.setEnabled(False)
        self._set_status('正在提取特征并保存…')
        from sideUI.kiosk.workers import run_task

        def job():
            engine = self.console.face_engine()
            return face_template(engine, frame)

        def done(result: Dict[str, Any]) -> None:
            self._busy = False
            quality = float(result.get('quality', 0))
            if quality < 0.40:
                self.capture_btn.setEnabled(True)
                self._set_status(f'质量不足（{quality:.2f}），请正对光源重试', True)
                return
            try:
                embedding = np.asarray(result['embedding'], dtype=np.float32)
                embedding /= (np.linalg.norm(embedding) or 1.0)
                crop = result.get('crop')
                if self.admin_face:
                    self.console.auth.save_face(embedding, quality)
                    self.console.message.emit('管理员人脸已更新，可在隐藏入口直接刷脸进入', 'ok')
                else:
                    name = self.name_edit.text().strip()
                    self.console.repo.add_face(name, embedding, crop, quality=quality)
                    self.console.message.emit(f'{name} 已录入人脸模板', 'ok')
                    self._push_face_to_cloud(name, embedding, crop)
            except Exception as exc:
                self.capture_btn.setEnabled(True)
                self._set_status(f'保存失败：{exc}', True)
                return
            self.progress.setText(f'已保存 · 质量 {quality:.2f}')
            self._set_status('已保存，正在返回…')
            QTimer.singleShot(250, self._accept)

        def failed(text: str) -> None:
            self._busy = False
            self.capture_btn.setEnabled(self._latest_frame is not None)
            self._set_status(text, True)

        pool = self.console.pool
        if pool is None:
            try:
                done(job())
            except Exception as exc:
                failed(str(exc))
            return
        run_task(pool, job, done, failed)

    def _push_face_to_cloud(self, name: str, embedding: np.ndarray,
                            crop: Optional[np.ndarray]) -> None:
        """本机写入成功后再推云端；失败只提示，不回滚本机模板。"""
        client = self.console.cloud_client
        if not client.enabled():
            return

        def job():
            return client.push_face(
                name, embedding, crop, metadata={'source': 'admin_console'})

        def done(result) -> None:
            ok, note = result
            self.console.message.emit(
                f'{name} 云端同步：{note}', 'ok' if ok else 'warn')

        threading.Thread(target=lambda: done(job()), name='cloud-push',
                         daemon=True).start()

    def _stop_camera(self) -> None:
        worker = self._camera
        self._camera = None
        self._camera_started = False
        if worker is None:
            return
        try:
            worker.frameReady.disconnect()
            worker.statusChanged.disconnect()
        except Exception:
            pass
        worker.stop()
        if not worker.wait(3000):
            print('[camera] 录入面板摄像头释放超时', flush=True)

    def shutdown(self) -> None:
        self._closed = True
        self._stop_camera()

    def _accept(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_camera()
        self.accepted.emit()

    def _reject(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_camera()
        self.rejected.emit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self._reject()
            event.accept()
            return
        super().keyPressEvent(event)
