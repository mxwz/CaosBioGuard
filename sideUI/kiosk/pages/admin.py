"""管理员页：人员、识别参数、外观、同步、系统诊断。

所有设置集中在这里，未解锁时导航项不可见；识别主页不再暴露任何配置项。

注意：本界面已定位为「演示 / 兼容」形态，不再新增功能页。设备类参数（例如
摄像头机位）只在终端管理台（sideUI/terminal）写入，本页只做只读展示；运行配置
（业务模式 / 启动方式）例外，需要与云端设备设置下发保持一致。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFrame,
                               QGridLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QPushButton, QSlider, QSpinBox, QStackedWidget, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ui_kit import Card, MetricTile, SectionHeader, StatusPill, theme_names
from ..data import KioskConfig, SubjectRepository


class AdminPage(QWidget):
    message = Signal(str, str)
    subjectsChanged = Signal()
    themeRequested = Signal(str)
    syncRequested = Signal()
    lockRequested = Signal()
    cameraSelected = Signal(str, int)

    def __init__(self, config: KioskConfig, repo: SubjectRepository, parent=None):
        super().__init__(parent)
        self.config = config
        self.repo = repo
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)

        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(SectionHeader('管理中心', '仅管理员可见 · 所有配置集中于此'))
        head.addStretch(1)
        self.mode_pill = StatusPill('演示 / 兼容 · 不再加新功能', 'warn')
        self.mode_pill.setToolTip('生产环境请用终端界面（sideUI.terminal）；'
                                  '本界面只作为演示与旧机器兼容保留')
        head.addWidget(self.mode_pill)
        self.lock_btn = QPushButton('锁定管理')
        self.lock_btn.setProperty('class', 'ghost')
        head.addWidget(self.lock_btn)
        root.addLayout(head)

        stats = QHBoxLayout()
        stats.setSpacing(10)
        self.tile_subjects = MetricTile('主体', '0', '人脸 + 多模态')
        self.tile_templates = MetricTile('模板', '0', '加密模板数')
        self.tile_today = MetricTile('今日通行', '0', '含拒绝')
        for t in (self.tile_subjects, self.tile_templates, self.tile_today):
            stats.addWidget(t)
        root.addLayout(stats)

        nav = QHBoxLayout()
        nav.setSpacing(8)
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        for idx, text in enumerate(('人员', '识别参数', '外观主题', '云边同步', '系统诊断')):
            btn = QPushButton(text)
            btn.setCheckable(True)
            btn.setProperty('class', 'chip')
            btn.setMinimumHeight(34)
            self._nav_group.addButton(btn, idx)
            nav.addWidget(btn)
        nav.addStretch(1)
        root.addLayout(nav)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.stack.addWidget(self._build_people())
        self.stack.addWidget(self._build_recognition())
        self.stack.addWidget(self._build_appearance())
        self.stack.addWidget(self._build_sync())
        self.stack.addWidget(self._build_system())
        self._nav_group.idClicked.connect(self.stack.setCurrentIndex)
        self._nav_group.button(0).setChecked(True)
        self.lock_btn.clicked.connect(self.lockRequested.emit)
        self.refresh()

    # ------------------------------------------------------------------
    def _build_people(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        bar = QHBoxLayout()
        bar.addWidget(SectionHeader('人员与模板', '删除会同时清理人脸库与多模态模板'))
        bar.addStretch(1)
        self.people_filter = QLineEdit()
        self.people_filter.setPlaceholderText('搜索姓名/工号')
        self.people_filter.setFixedWidth(200)
        self.refresh_btn = QPushButton('刷新')
        self.del_btn = QPushButton('删除选中')
        self.del_btn.setProperty('class', 'danger')
        bar.addWidget(self.people_filter)
        bar.addWidget(self.refresh_btn)
        bar.addWidget(self.del_btn)
        layout.addLayout(bar)

        self.people_table = QTableWidget(0, 4)
        self.people_table.setHorizontalHeaderLabels(['主体', '人脸模板', '多模态模板', '最近更新'])
        self.people_table.verticalHeader().setVisible(False)
        self.people_table.setShowGrid(False)
        self.people_table.setAlternatingRowColors(True)
        self.people_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.people_table.setEditTriggers(QTableWidget.NoEditTriggers)
        header = self.people_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for i in (1, 2, 3):
            header.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        layout.addWidget(self.people_table, 1)
        self.refresh_btn.clicked.connect(self.refresh)
        self.people_filter.textChanged.connect(self._filter_people)
        self.del_btn.clicked.connect(self._delete_selected)
        return card

    def _build_recognition(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(16)
        layout.addWidget(SectionHeader('识别参数', '修改后立即生效；阈值过低会增加误识风险'))
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(14)

        self.threshold_slider = QSlider(Qt.Horizontal)
        self.threshold_slider.setRange(20, 85)
        self.threshold_slider.setValue(int(self.config.get_float('Kiosk', 'threshold', 0.40) * 100))
        self.threshold_value = QLabel(f'{self.threshold_slider.value() / 100:.2f}')
        self.threshold_value.setProperty('class', 'mono')
        row = QHBoxLayout()
        row.addWidget(self.threshold_slider, 1)
        row.addWidget(self.threshold_value)
        grid.addWidget(QLabel('人脸 1:N 阈值'), 0, 0)
        grid.addLayout(row, 0, 1)

        self.live_combo = QComboBox()
        self.live_combo.addItems(['strict', 'degraded', 'off'])
        self.live_combo.setCurrentText(self.config.get('Kiosk', 'liveness_mode', 'strict'))
        grid.addWidget(QLabel('活体检测模式'), 1, 0)
        grid.addWidget(self.live_combo, 1, 1)

        self.live_threshold = QSlider(Qt.Horizontal)
        self.live_threshold.setRange(40, 95)
        self.live_threshold.setValue(int(self.config.get_float('Kiosk', 'liveness_threshold', 0.60) * 100))
        self.live_value = QLabel(f'{self.live_threshold.value() / 100:.2f}')
        self.live_value.setProperty('class', 'mono')
        row2 = QHBoxLayout()
        row2.addWidget(self.live_threshold, 1)
        row2.addWidget(self.live_value)
        grid.addWidget(QLabel('活体阈值'), 2, 0)
        grid.addLayout(row2, 2, 1)

        self.cooldown_spin = QDoubleSpinBox()
        self.cooldown_spin.setRange(0.5, 30.0)
        self.cooldown_spin.setSingleStep(0.5)
        self.cooldown_spin.setValue(self.config.get_float('Kiosk', 'cooldown', 3.0))
        self.cooldown_spin.setSuffix(' 秒')
        grid.addWidget(QLabel('同一人重复识别冷却'), 3, 0)
        grid.addWidget(self.cooldown_spin, 3, 1)

        self.camera_combo = QComboBox()
        self.camera_combo.setMinimumWidth(150)
        self._camera_options: list = []
        self._probe_worker = None
        self.camera_detect_btn = QPushButton('检测机位')
        self.camera_detect_btn.setProperty('class', 'ghost')
        self.camera_detect_btn.setMinimumHeight(32)
        self.camera_detect_btn.setToolTip('逐个打开摄像头枚举真实机位（演示模式下不占用设备）')
        self.camera_detect_btn.clicked.connect(self._detect_cameras)
        self.camera_switch_btn = QPushButton('切换（仅本次运行）')
        self.camera_switch_btn.setProperty('class', 'ghost')
        self.camera_switch_btn.setMinimumHeight(32)
        self.camera_switch_btn.clicked.connect(self._request_camera_switch)
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(self.camera_combo, 1)
        row.addWidget(self.camera_detect_btn)
        row.addWidget(self.camera_switch_btn)
        grid.addWidget(QLabel('摄像头机位'), 4, 0)
        grid.addLayout(row, 4, 1)
        self.camera_label = QLabel(self._camera_summary())
        self.camera_label.setProperty('class', 'cap')
        self.camera_label.setWordWrap(True)
        grid.addWidget(self.camera_label, 5, 0, 1, 2)
        self._build_camera_combo(self._current_camera_key())
        layout.addLayout(grid)
        self.param_status = StatusPill('参数未修改', 'idle')
        layout.addWidget(self.param_status, alignment=Qt.AlignLeft)
        save = QPushButton('保存识别参数')
        save.setProperty('class', 'primary')
        save.setMaximumWidth(180)
        save.clicked.connect(self._save_params)
        layout.addWidget(save)
        layout.addStretch(1)
        self.threshold_slider.valueChanged.connect(
            lambda v: self.threshold_value.setText(f'{v / 100:.2f}'))
        self.live_threshold.valueChanged.connect(
            lambda v: self.live_value.setText(f'{v / 100:.2f}'))
        return card

    def _build_appearance(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        layout.addWidget(SectionHeader('外观主题', '主题即时切换并写入 config.ini'))
        self.theme_combo = QComboBox()
        for key, name in theme_names():
            self.theme_combo.addItem(name, key)
        current = self.config.get('UI', 'theme', 'obsidian')
        idx = self.theme_combo.findData(current)
        if idx >= 0:
            self.theme_combo.setCurrentIndex(idx)
        layout.addWidget(self.theme_combo)
        apply_btn = QPushButton('应用主题')
        apply_btn.setProperty('class', 'primary')
        apply_btn.setMaximumWidth(160)
        layout.addWidget(apply_btn)
        hint = QLabel('深空青 / 极光紫 / 熔金橙适合门禁机常亮；晨雾白适合前台办公环境。')
        hint.setProperty('class', 'faint')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addStretch(1)
        apply_btn.clicked.connect(self._apply_theme)
        return card

    def _build_sync(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(14)
        layout.addWidget(SectionHeader('云边同步', 'Outbox + 幂等键 + 指数退避（协议见 docs/cloud-edge-protocol.md）'))
        form = QGridLayout()
        form.setHorizontalSpacing(20)
        form.setVerticalSpacing(12)
        self.sync_interval = QSpinBox()
        self.sync_interval.setRange(5, 3600)
        self.sync_interval.setSuffix(' 秒')
        self.sync_interval.setValue(30)
        form.addWidget(QLabel('同步周期'), 0, 0)
        form.addWidget(self.sync_interval, 0, 1)
        endpoint = QLabel(self.config.get('Sync', 'endpoint', '未配置'))
        endpoint.setProperty('class', 'mono')
        form.addWidget(QLabel('云端地址'), 1, 0)
        form.addWidget(endpoint, 1, 1)
        self.sync_pill = StatusPill('待连接', 'idle')
        form.addWidget(QLabel('连接状态'), 2, 0)
        form.addWidget(self.sync_pill, 2, 1, alignment=Qt.AlignLeft)
        layout.addLayout(form)
        row = QHBoxLayout()
        self.sync_now = QPushButton('立即同步')
        self.sync_now.setProperty('class', 'primary')
        self.sync_now.setMaximumWidth(150)
        self.outbox_btn = QPushButton('查看待发送队列')
        row.addWidget(self.sync_now)
        row.addWidget(self.outbox_btn)
        row.addStretch(1)
        layout.addLayout(row)
        note = QLabel('断网时事件先落本地 Outbox，恢复后按幂等键补传；人脸/模板只同步摘要与模板，不传原图。')
        note.setProperty('class', 'faint')
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addStretch(1)
        self.sync_now.clicked.connect(self.syncRequested.emit)
        self.outbox_btn.clicked.connect(lambda: self.message.emit('Outbox 队列将在同步模块接入后显示', 'info'))
        return card

    def _build_system(self) -> QWidget:
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(12)
        layout.addWidget(SectionHeader('系统诊断', '版本、设备标识与运行环境'))
        self.sys_labels = {}
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(9)
        for row, key in enumerate(('版本', '设备 ID', '运行模式', '人脸引擎', '模板库', '数据库', '摄像头')):
            cap = QLabel(key)
            cap.setProperty('class', 'faint')
            val = QLabel('—')
            val.setProperty('class', 'mono')
            val.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(cap, row, 0)
            grid.addWidget(val, row, 1)
            self.sys_labels[key] = val
        layout.addLayout(grid)

        # 开机自启：写的是当前用户目录下的启动项，不需要管理员权限
        auto_row = QHBoxLayout()
        auto_row.setSpacing(10)
        self.autostart_box = QCheckBox('开机自启（登录后自动运行）')
        self.autostart_box.toggled.connect(self._toggle_autostart)
        self.autostart_hint = QLabel('')
        self.autostart_hint.setProperty('class', 'faint')
        auto_row.addWidget(self.autostart_box)
        auto_row.addWidget(self.autostart_hint, 1)
        layout.addLayout(auto_row)

        run_row = QHBoxLayout()
        run_row.setSpacing(10)
        run_row.addWidget(QLabel('业务模式'))
        self.business_mode = QComboBox()
        for label, value in (('考勤 Attendance', 'Attendance'),
                             ('门禁 Access Control', 'Access Control'),
                             ('测试 Test', 'Test')):
            self.business_mode.addItem(label, value)
        run_row.addWidget(self.business_mode, 1)
        run_row.addWidget(QLabel('启动方式'))
        self.startup_mode = QComboBox()
        for label, value in (('同步 Sync', 'Sync'), ('异步 Async', 'Async')):
            self.startup_mode.addItem(label, value)
        run_row.addWidget(self.startup_mode, 1)
        save_runtime = QPushButton('保存运行配置')
        save_runtime.setMaximumWidth(140)
        save_runtime.clicked.connect(self._save_runtime_config)
        run_row.addWidget(save_runtime)
        layout.addLayout(run_row)
        self.pin_edit = QLineEdit()
        self.pin_edit.setPlaceholderText('修改管理员 PIN（留空则不修改）')
        self.pin_edit.setEchoMode(QLineEdit.Password)
        layout.addWidget(self.pin_edit)
        save_pin = QPushButton('更新 PIN')
        save_pin.setMaximumWidth(140)
        layout.addWidget(save_pin)
        layout.addStretch(1)
        save_pin.clicked.connect(self._save_pin)
        return card

    # ------------------------------------------------------------------
    def refresh(self) -> None:
        names = self.repo.names()
        bio = self.repo.bio_summary()
        self.tile_subjects.set_value(str(len(names)))
        total_templates = int(sum(bio.values())) if bio else len([n for n in names if self.repo.embedding(n) is not None])
        self.tile_templates.set_value(str(total_templates))
        self.people_table.setRowCount(len(names))
        for row, name in enumerate(names):
            emb = self.repo.embedding(name)
            mods = 0
            if self.repo.bio_store:
                try:
                    mods = len(self.repo.bio_store.modalities_of(name))
                except Exception:
                    mods = 0
            values = [name, '有' if emb is not None else '—', str(mods), '—']
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setTextAlignment(Qt.AlignVCenter | (Qt.AlignLeft if col == 0 else Qt.AlignCenter))
                self.people_table.setItem(row, col, item)
        self._filter_people(self.people_filter.text())
        try:
            from version import CURRENT_VERSION
            self.sys_labels['版本'].setText(f'v{CURRENT_VERSION}')
        except Exception:
            self.sys_labels['版本'].setText('未知')
        self.sys_labels['设备 ID'].setText(self.config.get('Kiosk', 'device_id', 'EDGE-KIOSK-01'))
        current_business = self.config.get('General', 'Mode', 'Test')
        idx = self.business_mode.findData(current_business)
        if idx >= 0:
            self.business_mode.setCurrentIndex(idx)
        current_startup = self.config.get('General', 'StartMode', 'Sync')
        idx = self.startup_mode.findData(current_startup)
        if idx >= 0:
            self.startup_mode.setCurrentIndex(idx)
        self.sys_labels['运行模式'].setText('Kiosk' if self.config.get_bool('Kiosk', 'fullscreen', True) else '窗口')
        self.sys_labels['人脸引擎'].setText('InsightFace buffalo_l（惰性加载）')
        self.sys_labels['模板库'].setText(str(self.repo.bio_store is not None))
        self.sys_labels['数据库'].setText('SQLite WAL · dd/kiosk_events.db')
        backend = self.config.get('Camera', 'backend', 'auto')
        index = self.config.get_int('Camera', 'index', 0)
        color = self.config.get('Camera', 'color', 'auto')
        width = self.config.get_int('Camera', 'width', 1280)
        height = self.config.get_int('Camera', 'height', 720)
        try:
            from sideUI.kiosk.camera import environment_hint
            hint = environment_hint()
        except Exception:
            hint = ''
        self.sys_labels['摄像头'].setText(
            f'{backend} #{index} · {width}x{height} · {color}' + (f' · {hint}' if hint else ''))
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

    def _save_runtime_config(self) -> None:
        try:
            business = str(self.business_mode.currentData() or 'Test')
            startup = str(self.startup_mode.currentData() or 'Sync')
            self.config.set('General', 'Mode', business)
            self.config.set('General', 'StartMode', startup)
            self.message.emit('运行配置已保存：' + business + ' / ' + startup, 'ok')
        except Exception as exc:
            self.message.emit(f'运行配置保存失败：{exc}', 'danger')

    def set_today(self, total: int) -> None:
        self.tile_today.set_value(str(total))

    def set_sync_state(self, text: str, state: str) -> None:
        self.sync_pill.set_state(state, text)

    def _filter_people(self, text: str) -> None:
        text = (text or '').strip().lower()
        for row in range(self.people_table.rowCount()):
            item = self.people_table.item(row, 0)
            self.people_table.setRowHidden(row, bool(text) and text not in item.text().lower())

    def _delete_selected(self) -> None:
        rows = sorted({idx.row() for idx in self.people_table.selectedIndexes()})
        if not rows:
            self.message.emit('请先选择要删除的主体', 'warn')
            return
        names = [self.people_table.item(r, 0).text() for r in rows]
        for name in names:
            self.repo.remove(name)
        self.message.emit(f'已删除 {len(names)} 个主体及其模板', 'ok')
        self.refresh()
        self.subjectsChanged.emit()

    # ---------------------------------------------------------- 摄像头机位
    def _current_camera_key(self) -> str:
        """当前生效机位：演示模式固定 ``demo``，否则取 [Camera] backend:index。"""
        mode = str(self.config.get('Kiosk', 'camera_mode', 'demo') or 'demo').strip().lower()
        if mode != 'live':
            return 'demo'
        backend = (self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
        backend = 'usb' if backend in ('', 'auto') else backend
        index = self.config.get_int('Camera', 'index',
                                    self.config.get_int('Kiosk', 'camera_index', 0))
        return f'{backend}:{0 if backend == "csi" else int(index)}'

    def _build_camera_combo(self, current: str = '') -> None:
        """第一项永远是「演示（内置动画）」；真实机位来自探测，探测不到才列 USB 序号。"""
        self.camera_combo.blockSignals(True)
        self.camera_combo.clear()
        self.camera_combo.addItem('演示（内置动画，无真实摄像头）', 'demo')
        for opt in self._camera_options:
            self.camera_combo.addItem(opt.describe(), f'{opt.backend}:{int(opt.index)}')
        if not self._camera_options:
            for i in range(8):
                self.camera_combo.addItem(f'USB #{i}（未探测）', f'usb:{i}')
        self.camera_combo.blockSignals(False)
        self._sync_camera_combo(str(current or self._current_camera_key()))

    def _sync_camera_combo(self, key: str) -> None:
        idx = self.camera_combo.findData(str(key))
        if idx < 0:
            self.camera_combo.addItem(f'{key}（当前配置）', str(key))
            idx = self.camera_combo.count() - 1
        self.camera_combo.setCurrentIndex(idx)

    def _detect_cameras(self) -> None:
        """后台枚举真实机位；演示模式下设备是空闲的，不会抢采集。"""
        if self._probe_worker is not None and self._probe_worker.isRunning():
            return
        try:
            from sideUI.terminal.camera import CameraProbeWorker
        except Exception as exc:
            self.camera_label.setText(f'机位探测不可用：{exc}')
            return
        self.camera_detect_btn.setEnabled(False)
        self.camera_label.setText('正在逐个打开摄像头枚举机位…')
        worker = CameraProbeWorker(max_index=4, parent=self)
        worker.probed.connect(self._on_cameras_probed)
        worker.finished.connect(lambda: self.camera_detect_btn.setEnabled(True))
        self._probe_worker = worker
        worker.start()

    def _on_cameras_probed(self, options) -> None:
        self._camera_options = list(options or [])
        current = self.camera_combo.currentData()
        self._build_camera_combo(str(current or self._current_camera_key()))
        if self._camera_options:
            self.camera_label.setText(
                f'探测到 {len(self._camera_options)} 台真实机位 · 默认仍是演示动画 · '
                f'配置侧：{self._camera_summary()}')
        else:
            self.camera_label.setText('没探测到真实摄像头 · 当前为演示动画模式')

    def _request_camera_switch(self) -> None:
        """演示场景的临时换机位：只切本进程采集线程，**不写 config.ini**。

        这样既满足“演示时想换一台”的需求，又不会和 terminal 的单一写入口打架：
        重启程序后仍回到配置里那台，长期切换必须去终端管理台。
        """
        key = str(self.camera_combo.currentData() or 'demo')
        if key == 'demo':
            self.cameraSelected.emit('demo', 0)
            self.camera_label.setText('本次运行已切到演示动画（无真实摄像头）· 未写入配置')
            return
        backend, _, raw_index = key.partition(':')
        try:
            index = int(raw_index or 0)
        except ValueError:
            index = 0
        self.cameraSelected.emit(backend or 'usb', index)
        self.camera_label.setText(
            f'本次运行已切到 {backend or "usb"} #{index} · 未写入配置，重启后回到 '
            f'{self._camera_summary()}')

    def _camera_summary(self) -> str:
        """只读展示当前生效机位：[Camera] 优先，缺省沿用旧键 [Kiosk] camera_index。"""
        if self._current_camera_key() == 'demo':
            backend = (self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
            index = self.config.get_int('Camera', 'index', 0)
            return (f'演示模式（内置动画，无真实摄像头）· 配置机位 USB #{int(index)}'
                    ' · 长期切换请到终端管理台「参数」页')
        backend = (self.config.get('Camera', 'backend', 'auto') or 'auto').strip().lower()
        index = self.config.get_int('Camera', 'index',
                                    self.config.get_int('Kiosk', 'camera_index', 0))
        if backend == 'csi':
            return 'CSI 摄像头 · 只读（切换/预览请用终端管理台的「参数」页）'
        if backend in ('gstreamer',):
            return 'GStreamer 管线 · 只读（切换/预览请用终端管理台的「参数」页）'
        return (f'USB #{int(index)} · 只读 · 切换与预览请到终端管理台「参数」页的'
                '「摄像头机位」卡片')

    def _save_params(self) -> None:
        self.config.set('Kiosk', 'threshold', f'{self.threshold_slider.value() / 100:.2f}')
        self.config.set('Kiosk', 'liveness_mode', self.live_combo.currentText())
        self.config.set('Kiosk', 'liveness_threshold', f'{self.live_threshold.value() / 100:.2f}')
        self.config.set('Kiosk', 'cooldown', f'{self.cooldown_spin.value():.1f}')
        # 不再写 [Kiosk] camera_index：机位单一真源是 [Camera] backend/index（终端管理台写入）
        self.camera_label.setText(self._camera_summary())
        self.param_status.set_state('ok', '已保存')
        self.message.emit('识别参数已保存并生效（机位请到终端管理台切换）', 'ok')

    def _apply_theme(self) -> None:
        key = self.theme_combo.currentData()
        self.config.set('UI', 'theme', key)
        self.themeRequested.emit(key)

    def _save_pin(self) -> None:
        pin = self.pin_edit.text().strip()
        if not pin:
            return
        self.config.set('Kiosk', 'admin_pin', pin)
        self.pin_edit.clear()
        self.message.emit('管理员 PIN 已更新', 'ok')
