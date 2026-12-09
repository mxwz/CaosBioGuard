"""四种端侧识别界面：沉浸横屏、竖屏门禁机、紧凑横屏、极简小屏。

共同点
------
- **识别画面永远占满可用空间**，设置只在独立的管理模式里出现；
- 结果、引导、统计都是浮层或独立面板，不与人脸画面抢横向空间；
- 所有字号/留白由 ``Metrics`` 推导，窗口缩放时实时重排。

差异
----
============  ==============================  =========================
布局          典型设备                        构图
============  ==============================  =========================
stage         15.6–21.5 寸横屏壁挂/立式       全屏画面 + 底部结果横幅
portrait      8–10.1 寸竖装门禁机             上 58% 画面 + 下 42% 结果面板
compact       7–10.1 寸横屏/桌面机            全屏画面 + 紧凑横幅 + 状态栏
minimal       4–5 寸嵌入屏 / 低配主板         仅画面 + 单行结果
============  ==============================  =========================
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtWidgets import QGridLayout, QVBoxLayout, QWidget

from ui_kit import THEME_MANAGER

from .tokens import Metrics, metrics_for, pick_layout
from .widgets import (CameraStage, HudLayer, PortraitPanel, StatusBar)


class RecognitionView(QWidget):
    """识别界面基类，统一对外 API，具体构图由子类决定。"""

    ENTRY_SIZE = 56

    def __init__(self, config, layout: str = 'auto', parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.config = config
        self._ui_scale = config.get_float('Terminal', 'ui_scale', 1.0) if config else 1.0
        self._requested_layout = layout
        self._showing_result = False
        self._engine_ok = True
        self._camera_ok = True
        self._cloud_ok = False
        self._engine_state = 'ok'
        self._camera_state = 'ok'
        self._cloud_state = 'idle'
        # 识别源可能不是摄像头（X2000 模组内部采集），空闲/离线文案由外部覆盖
        self._idle_guide_text = ''
        self._offline_guide_text = '视频流未连接 · 请检查摄像头'
        self._metrics = Metrics()
        self._result_timer = QTimer(self)
        self._result_timer.setSingleShot(True)
        self._result_timer.timeout.connect(self.reset_result)
        self._build(layout)

    # ------------------------------------------------------------------
    def _build(self, layout: str) -> None:
        raise NotImplementedError

    def _layout_name(self) -> str:
        return metrics_for(max(1, self.width()), max(1, self.height()),
                           'stage').layout

    def apply_metrics(self, metrics: Optional[Metrics] = None) -> None:
        m = metrics or metrics_for(max(1, self.width()), max(1, self.height()),
                                   self._requested_layout if self._requested_layout in
                                   ('stage', 'portrait', 'compact', 'minimal')
                                   else pick_layout(self.width(), self.height()),
                                   self._ui_scale)
        self._metrics = m
        self.camera.set_metrics(m)
        self.hud.apply_metrics(m)
        if getattr(self, 'bar', None) is not None:
            self.bar.set_metrics(m)
        if getattr(self, 'panel', None) is not None:
            self.panel.set_metrics(m)
        self._after_metrics(m)

    def _after_metrics(self, m: Metrics) -> None:
        pass

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.apply_metrics()

    # ------------------------------------------------------------------
    # 统一 API
    # ------------------------------------------------------------------
    def set_frame(self, frame) -> None:
        self.camera.set_frame(frame)

    def set_guide(self, text: str, tone: str = 'idle') -> None:
        self.hud.set_guide(text, tone)

    def set_detection(self, bbox) -> None:
        self.camera.set_detection(bbox)

    def set_camera_status(self, text: str, ok) -> None:
        state = ok if isinstance(ok, str) and ok in ('ok', 'warn', 'danger', 'idle') \
            else ('ok' if ok else 'warn')
        self._camera_state = state
        self._camera_ok = state == 'ok'
        self.camera.set_hint(text)
        if getattr(self, 'bar', None) is not None:
            self.bar.set_dots(engine=self._engine_state, camera=state, cloud=None)
        if state != 'ok' and not self._showing_result:
            self.set_guide(self._offline_guide_text, 'warn')

    def set_engine_status(self, text: str, ok) -> None:
        state = ok if isinstance(ok, str) and ok in ('ok', 'warn', 'danger', 'idle') \
            else ('ok' if ok else 'warn')
        self._engine_state = state
        self._engine_ok = state == 'ok'
        if getattr(self, 'bar', None) is not None:
            self.bar.set_dots(engine=state, camera=self._camera_state, cloud=None)
        if state != 'ok' and not self._showing_result:
            self.set_guide('识别引擎降级 · 仍可维持本机记录', 'warn')

    def set_idle_guide(self, text: str) -> None:
        """覆盖空闲引导（X2000 没有视频流，仍要给距离/位置提示）。"""
        self._idle_guide_text = str(text or '')
        if not self._showing_result and self._camera_ok:
            self.set_guide(self._idle_guide(), 'idle')

    def set_idle_text(self, name: str, hint: str) -> None:
        """竖屏下方大面板的空闲主文案（避免 X2000 模式仍写“摄像头”）。"""
        panel = getattr(self, 'panel', None)
        if panel is not None and hasattr(panel, 'set_idle_text'):
            panel.set_idle_text(name, hint)

    def set_offline_guide(self, text: str) -> None:
        """覆盖离线文案：不要对 X2000 说“请检查摄像头”。"""
        self._offline_guide_text = str(text or '') or '视频流未连接 · 请检查摄像头'
        if not self._showing_result and not self._camera_ok:
            self.set_guide(self._offline_guide_text, 'warn')

    def set_cloud_status(self, text: str, ok) -> None:
        """云边同步那颗灯：绿=已启用且已绑定，黄=可达未绑定，灰=未启用，红=不可达。"""
        state = ok if isinstance(ok, str) and ok in ('ok', 'warn', 'danger', 'idle') \
            else ('ok' if ok else 'warn')
        self._cloud_state = state
        self._cloud_ok = state == 'ok'
        if getattr(self, 'bar', None) is not None:
            self.bar.set_dots(cloud=state)
            tip = ('状态灯（左→右）：人脸引擎 · 摄像头 · 云边；'
                   '绿=正常，黄=检测到但未就绪/未绑定，灰=未启用，红=故障')
            self.bar.setToolTip(f'{tip}\n云边：{text}')

    def set_result(self, name: str, passed: bool, score: float, liveness: float,
                   latency: float, reason: str = '') -> None:
        self._showing_result = True
        self.camera.set_state('pass' if passed else 'deny')
        try:
            self.camera.flash(THEME_MANAGER.current.success if passed
                              else THEME_MANAGER.current.danger, 0.9)
        except Exception:
            pass
        self.hud.hide_guide()
        self.hud.banner.show_result(name, passed, reason, score, liveness, latency)
        self._result_timer.start(3200)

    def show_attendance(self, subject: str, punch) -> None:
        """考勤打卡结果：进门/出门/外出/重算由 ``punch.state`` 决定。"""
        self._showing_result = True
        state = getattr(punch, 'state', 'away')
        self.camera.set_state(state)
        try:
            self.camera.flash(THEME_MANAGER.current.success
                              if state in ('in', 'out')
                              else THEME_MANAGER.current.warning, 0.7)
        except Exception:
            pass
        self.hud.hide_guide()
        stamp = datetime.fromtimestamp(punch.ts).strftime('%H:%M:%S')
        name = subject or '未识别人员'
        hint = f'{punch.title} · {punch.subtitle}'
        self.hud.banner.show_result(
            name, punch.kind != 'too_early', '', 0, 0, 0,
            state=state, hint=hint,
            detail=f'{stamp} · 考勤模式 · 今日外出 {punch.outs} 次',
            caption=getattr(punch, 'caption', ''))
        self._result_timer.start(3400)

    def set_purpose(self, purpose: str) -> None:
        self._purpose = 'attendance' if purpose == 'attendance' else 'access'
        if not self._showing_result:
            self.set_guide(self._idle_guide())

    def _idle_guide(self) -> str:
        if self._idle_guide_text:
            return self._idle_guide_text
        if getattr(self, '_purpose', 'access') == 'attendance':
            return '请正对屏幕 · 刷脸打卡'
        return '请正对屏幕 · 保持 0.5–1.2 米'

    def reset_result(self) -> None:
        self._showing_result = False
        self.camera.set_state('idle')
        self.camera.set_detection(None)
        self.hud.banner.clear()
        if self._camera_ok:
            self.set_guide(self._idle_guide())
        else:
            self.set_guide(self._offline_guide_text, 'warn')

    def set_stats(self, stats: dict, labels: Optional[dict] = None) -> None:
        self.hud.stats.set_stats(stats, labels)

    def tick_clock(self, now=None) -> None:
        self.hud.clock.tick(now)

    def set_footer(self, left: str, right: str) -> None:
        if getattr(self, 'bar', None) is not None:
            self.bar.set_text(left, right)
        if getattr(self, 'panel', None) is not None:
            self.panel.set_footer(right)

    def entry_anchor(self) -> QRect:
        """隐藏入口的推荐矩形（本控件坐标系）。"""
        size = self.ENTRY_SIZE
        bar = getattr(self, 'bar', None)
        if bar is not None and bar.isVisible() and bar.height() > 0:
            zone = bar.entry_rect()
            origin = bar.mapTo(self, QPoint(0, 0))
            width = max(size, zone.width())
            x = min(max(0, origin.x() + zone.x()), max(0, self.width() - width - 2))
            y = max(0, origin.y() + zone.y())
            height = max(24, min(max(44, zone.height()), self.height() - y - 2))
            return QRect(x, y, width, height)
        if getattr(self, 'panel', None) is not None:
            origin = self.panel.mapTo(self, QPoint(0, 0))
            return QRect(origin.x() + self.panel.width() - size - 10,
                         origin.y() + self.panel.height() - size - 10, size, size)
        return QRect(self.width() - size - 8, self.height() - size - 8, size, size)


class StageView(RecognitionView):
    """沉浸横屏：全屏画面 + 底部结果横幅 + 48px 状态栏。"""

    def _build(self, layout: str) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        wrap = QWidget(self)
        grid = QGridLayout(wrap)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        self.camera = CameraStage(wrap)
        self.hud = HudLayer(parent=wrap)
        grid.addWidget(self.camera, 0, 0)
        grid.addWidget(self.hud, 0, 0)
        self.camera.lower()
        root.addWidget(wrap, 1)

        self.bar = StatusBar(self)
        root.addWidget(self.bar, 0)
        self.panel = None
        self.apply_metrics()


class CompactView(RecognitionView):
    """紧凑横屏：画面占满，结果横幅与状态栏压到最低高度。"""

    def _build(self, layout: str) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        wrap = QWidget(self)
        grid = QGridLayout(wrap)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        self.camera = CameraStage(wrap)
        self.hud = HudLayer(parent=wrap)
        grid.addWidget(self.camera, 0, 0)
        grid.addWidget(self.hud, 0, 0)
        self.camera.lower()
        root.addWidget(wrap, 1)

        self.bar = StatusBar(self)
        root.addWidget(self.bar, 0)
        self.panel = None
        self.apply_metrics()


class MinimalView(RecognitionView):
    """极简小屏：只保留画面、时钟与单行结果，命中最低配硬件。"""

    def _build(self, layout: str) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        wrap = QWidget(self)
        grid = QGridLayout(wrap)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        self.camera = CameraStage(wrap)
        self.hud = HudLayer(brand=False, clock=True, guide=True, banner=True,
                            stats=False, parent=wrap)
        grid.addWidget(self.camera, 0, 0)
        grid.addWidget(self.hud, 0, 0)
        self.camera.lower()
        root.addWidget(wrap, 1)
        self.bar = None
        self.panel = None
        self.apply_metrics()

    def _after_metrics(self, m: Metrics) -> None:
        self.camera.set_scrim(80, 170)


class PortraitView(RecognitionView):
    """竖屏门禁机：上方画面、下方独立结果面板，小屏也不挤压画面。"""

    def _build(self, layout: str) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        wrap = QWidget(self)
        grid = QGridLayout(wrap)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        self.camera = CameraStage(wrap)
        self.hud = HudLayer(brand=True, clock=True, guide=True, banner=False,
                            stats=False, parent=wrap)
        grid.addWidget(self.camera, 0, 0)
        grid.addWidget(self.hud, 0, 0)
        self.camera.lower()
        root.addWidget(wrap, 58)

        self.panel = PortraitPanel(self)
        root.addWidget(self.panel, 42)
        self.bar = None
        self.apply_metrics()

    def _after_metrics(self, m: Metrics) -> None:
        self.camera.set_scrim(120, 90)
        if not self._showing_result and self.panel.width() < 660:
            self.hud.hide_guide()

    def set_guide(self, text: str, tone: str = 'idle') -> None:
        # 七寸紧凑面板下方已经有大字提示，画面上再挂引导胶囊就是重复
        if tone == 'idle' and self.panel.width() < 660:
            self.hud.hide_guide()
            return
        super().set_guide(text, tone)

    def set_result(self, name: str, passed: bool, score: float, liveness: float,
                   latency: float, reason: str = '') -> None:
        self._showing_result = True
        self.camera.set_state('pass' if passed else 'deny')
        self.camera.flash(THEME_MANAGER.current.success if passed
                          else THEME_MANAGER.current.danger, 0.8)
        self.hud.hide_guide()
        self.panel.show_result(name, passed, reason, score, liveness, latency)
        self._result_timer.start(3600)

    def show_attendance(self, subject: str, punch) -> None:
        self._showing_result = True
        state = getattr(punch, 'state', 'away')
        self.camera.set_state(state)
        try:
            self.camera.flash(THEME_MANAGER.current.success
                              if state in ('in', 'out')
                              else THEME_MANAGER.current.warning, 0.7)
        except Exception:
            pass
        self.hud.hide_guide()
        self.panel.show_result(
            subject or '未识别人员', punch.kind != 'too_early', '',
            0, 0, 0, state=state,
            hint=f'{punch.title} · {punch.subtitle}',
            columns=punch.columns())
        self._result_timer.start(3600)

    def reset_result(self) -> None:
        self._showing_result = False
        self.camera.set_state('idle')
        self.camera.set_detection(None)
        self.panel.set_idle()
        if self._camera_ok:
            self.set_guide(self._idle_guide())
        else:
            self.set_guide(self._offline_guide_text, 'warn')

    def set_stats(self, stats: dict, labels: Optional[dict] = None) -> None:
        self.panel.set_stats(stats, labels)


_VIEWS = {
    'stage': StageView,
    'compact': CompactView,
    'minimal': MinimalView,
    'portrait': PortraitView,
}


def build_view(config, layout: str = 'auto', parent: Optional[QWidget] = None) -> RecognitionView:
    """按配置/尺寸创建识别界面；``auto`` 会在首次 resize 时选型。

    为了在构造时就确定构图，``auto`` 会先读取配置里的 ``window_size``（如果有），
    否则默认按 1280×800 选 ``stage``，随后 ``resizeEvent`` 只做度量重排。
    真正需要自动换布局的部署，建议显式写 ``layout = stage|portrait|compact|minimal``。
    """
    chosen = layout if layout in _VIEWS else 'auto'
    if chosen == 'auto':
        chosen = pick_layout(1280, 800)
    return _VIEWS[chosen](config, chosen, parent)
