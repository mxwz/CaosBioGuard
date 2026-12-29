"""端侧终端「浅待机屏保」：低亮全屏覆盖层 + 低频巡检，纯视觉人脸/触摸/鼠标/键盘唤醒。

与深度休眠的区别
----------------
- 浅待机**不释放摄像头、不停止推理线程**（``_suspended`` 保持 False），只把 ``InferenceWorker``
  的实例级限频调到默认 2 fps，并用全屏暗色屏保层盖住识别画面；
- 屏保期间**绝不触发开门或打卡**：识别结果在人脸唤醒那一步只负责退出屏保回到检测界面，
  后续正常帧再按该人员的认证策略（人脸单因子或配置的 MFA 策略）放行；
- 支持 ``mode='off'``（无待机）：永远不进屏保，主画面与推理帧率完全保持原状。

屏保视觉与性能预算
------------------
- 深曜蓝生物光基底 + 精密刻度盘 + 荧光青秒弧光珠 + 琥珀逆向细弧（Caos 品牌双色）；
- 每帧只做「1 次预渲染背景位图 blit + 1 次缓存时钟位图 blit + 数条几何圆弧/圆点」，
  不做每帧全屏径向渐变、不做每帧重画大号文字、不做 numpy 像素运算；
- 动画默认 20 fps（``[Terminal] standby_anim_fps`` 可调 5~30，``standby_anim = 0`` 退回
  2 秒一刷的纯静态时钟）；隐藏即停表，重复 ``show_overlay()`` 不会重启定时器；
- 触摸/鼠标/滚轮/按键唤醒逻辑完整保留且消费首次输入防穿透，但屏保界面**不写**
  「触摸屏幕 / 点击鼠标 / 按任意键」这类硬件操作提示文字。
"""

from __future__ import annotations

import math
import random
import time
from datetime import datetime
from typing import Any, Optional, Tuple

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap,
                          QRadialGradient)
from PySide6.QtWidgets import QWidget


def standby_texts(now: datetime) -> Tuple[str, str, str]:
    """返回屏保绘制的 ``(时钟, 日期, 底部状态)`` 三段文字（无任何唤醒硬件提示）。"""
    weekdays = ('星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日')
    return (
        now.strftime('%H:%M'),
        now.strftime('%Y年%m月%d日 ') + weekdays[now.weekday()],
        '待机中',
    )


class StandbyStateMachine:
    """浅待机纯逻辑状态机（不依赖 Qt，便于单测与跨线程调用）。"""

    def __init__(self, mode: str = 'light', enter_sec: float = 30.0, fps: float = 2.0,
                 now: float = 0.0) -> None:
        self.active = False
        self.suppressed = True
        self.last_activity = float(now)
        self.configure(mode, enter_sec, fps)

    @staticmethod
    def normalize_mode(mode: Any) -> str:
        m = str(mode or 'light').strip().lower()
        if m in ('off', 'none', '0', 'false', '无待机'):
            return 'off'
        if m in ('standby', 'deep', 'deep_standby', '深待机'):
            return 'standby'
        return 'light'

    def configure(self, mode: Any = None, enter_sec: Any = None, fps: Any = None) -> None:
        if mode is not None:
            self.mode = self.normalize_mode(mode)
        if enter_sec is not None:
            try:
                self.enter_sec = max(5.0, min(float(enter_sec), 3600.0))
            except Exception:
                self.enter_sec = 30.0
        if fps is not None:
            try:
                self.fps = max(0.5, min(float(fps), 10.0))
            except Exception:
                self.fps = 2.0
        if self.mode == 'off':
            self.active = False

    def touch(self, now: float) -> None:
        self.last_activity = float(now)

    def tick(self, now: float, suppressed: bool = False) -> bool:
        """推进状态机；返回当前是否应显示屏保层。"""
        now = float(now)
        if self.mode not in ('light', 'standby') or suppressed:
            self.active = False
            if suppressed:
                self.last_activity = now
            self.suppressed = bool(suppressed)
            return False
        self.suppressed = False
        if self.active:
            return True
        if (now - self.last_activity) >= self.enter_sec:
            self.active = True
        return self.active

    def wake(self, now: float) -> bool:
        """外部唤醒；返回 True 表示「确实从屏保中醒来」（调用方应消费这次唤醒输入）。"""
        was = self.active
        self.active = False
        self.last_activity = float(now)
        return was


class StandbyOverlay(QWidget):
    """覆盖在识别界面之上的全屏暗色屏保层（子控件，不另开系统窗口）。

    设计要点：背景/刻度盘/品牌字一次性预渲染到 ``_bg_pix``，大号时钟按分钟缓存到
    ``_clock_pix``；每帧只 blit 两张位图再画几条矢量圆弧，Pi 上 20 fps 也极省 CPU。
    """

    wakeRequested = Signal(str)

    def __init__(self, parent: Optional[QWidget] = None, anim_enabled: bool = True,
                 anim_fps: float = 20.0) -> None:
        super().__init__(parent)
        self.setObjectName('TerminalStandbyOverlay')
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.PointingHandCursor)
        self._anim_enabled = bool(anim_enabled)
        self._anim_fps = self._clamp_fps(anim_fps)
        self._deep_mode = False
        self._bg_pix = QPixmap()
        self._clock_pix = QPixmap()
        self._clock_key = ''
        self._cx = 0.0
        self._cy = 0.0
        self._radius = 0.0
        self._unit = 0.0
        # 注意：必须在 setVisible(False) 之前创建定时器；setVisible 会同步触发 QHideEvent → hideEvent
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._timer.timeout.connect(self._on_tick)
        self.setVisible(False)

    # ------------------------------------------------------------------
    # 生命周期与动画开关
    # ------------------------------------------------------------------
    @staticmethod
    def _clamp_fps(value) -> float:
        try:
            return max(5.0, min(30.0, float(value)))
        except Exception:
            return 20.0

    def _target_interval_ms(self) -> int:
        if self._deep_mode or not self._anim_enabled:
            return 2000
        return max(33, int(round(1000.0 / self._anim_fps)))

    def _ensure_timer(self) -> None:
        """只在可见且（未运行或周期间隔变化）时启动定时器，绝不重复重启。"""
        if not self.isVisible():
            if self._timer.isActive():
                self._timer.stop()
            return
        interval = self._target_interval_ms()
        if not self._timer.isActive() or self._timer.interval() != interval:
            self._timer.start(interval)

    def set_animation(self, enabled: bool, fps: Optional[float] = None) -> None:
        changed = (self._anim_enabled != bool(enabled))
        if fps is not None:
            nf = self._clamp_fps(fps)
            if nf != self._anim_fps:
                self._anim_fps = nf
                changed = True
        self._anim_enabled = bool(enabled)
        if self.isVisible():
            self._ensure_timer()
            if changed:
                self.update()

    def set_deep_mode(self, deep: bool) -> None:
        """切换深待机（纯黑底 + 低亮静态时钟，2 秒一刷）与浅待机（矢量光轨动效）视觉形态。"""
        deep = bool(deep)
        if self._deep_mode != deep:
            self._deep_mode = deep
            self._clock_key = ''
        if self.isVisible():
            self._ensure_timer()
            self.update()

    def show_overlay(self) -> None:
        was_hidden = not self.isVisible()
        if was_hidden:
            self.setVisible(True)
        self.raise_()
        self._ensure_timer()
        if was_hidden:
            self.update()

    def hide_overlay(self) -> None:
        self._timer.stop()
        self.setVisible(False)

    def hideEvent(self, event) -> None:
        timer = getattr(self, '_timer', None)
        if timer is not None:
            timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:
        self._rebuild_static_cache()
        super().resizeEvent(event)

    def _on_tick(self) -> None:
        if self.isVisible():
            self.update()

    # ------------------------------------------------------------------
    # 预渲染缓存（只在尺寸变化时执行一次）
    # ------------------------------------------------------------------
    def _rebuild_static_cache(self) -> None:
        w, h = max(1, self.width()), max(1, self.height())
        unit = float(min(w, h))
        self._unit = unit
        cx = w / 2.0
        cy = h * 0.465
        r = unit * 0.31
        self._cx, self._cy, self._radius = cx, cy, r

        bg = QPixmap(w, h)
        bg.fill(QColor('#070d17'))
        with QPainter(bg) as p:
            p.setRenderHint(QPainter.Antialiasing, True)
            # 1. 深海生物光晕（只画一次）
            grad = QRadialGradient(QPointF(cx, cy), r * 2.35)
            grad.setColorAt(0.0, QColor(22, 72, 78, 78))
            grad.setColorAt(0.45, QColor(14, 38, 56, 52))
            grad.setColorAt(1.0, QColor(7, 13, 23, 0))
            p.setPen(Qt.NoPen)
            p.setBrush(grad)
            glow_r = r * 2.35
            p.drawEllipse(QRectF(cx - glow_r, cy - glow_r, glow_r * 2, glow_r * 2))

            # 2. 极细星尘微粒（固定种子，稳定不闪烁）
            rng = random.Random(0xCA05)
            for _ in range(96):
                sx = rng.uniform(w * 0.03, w * 0.97)
                sy = rng.uniform(h * 0.04, h * 0.96)
                alpha = rng.randint(16, 52)
                rad = rng.choice((0.7, 0.85, 1.0, 1.25))
                p.setBrush(QColor(150, 212, 232, alpha))
                p.drawEllipse(QPointF(sx, sy), rad, rad)
            p.setBrush(Qt.NoBrush)

            # 3. 刻度盘底座与 60 刻度（烘进背景，零每帧开销）
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(110, 168, 190, 36), 1.0))
            p.drawEllipse(QPointF(cx, cy), r, r)
            p.setPen(QPen(QColor(110, 168, 190, 18), 1.0))
            p.drawEllipse(QPointF(cx, cy), r * 0.80, r * 0.80)

            minor_pen = QPen(QColor(120, 178, 198, 52), 1.1)
            major_pen = QPen(QColor(128, 196, 210, 96), 1.6)
            for i in range(60):
                ang = math.radians(i * 6.0 - 90.0)
                is_major = (i % 5 == 0)
                r_in = r + 9.0
                r_out = r + (21.0 if is_major else 15.0)
                p.setPen(major_pen if is_major else minor_pen)
                p.drawLine(QPointF(cx + r_in * math.cos(ang), cy + r_in * math.sin(ang)),
                           QPointF(cx + r_out * math.cos(ang), cy + r_out * math.sin(ang)))

            # 4. 顶部极淡仪器铭牌（静态）
            f_brand = QFont(self.font())
            f_brand.setPointSize(max(9, int(unit * 0.0145)))
            f_brand.setWeight(QFont.Weight.DemiBold)
            f_brand.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 220)
            p.setFont(f_brand)
            p.setPen(QColor(112, 158, 180, 118))
            brand_y = max(14.0, cy - r - 64.0)
            p.drawText(QRectF(0, brand_y, w, 24), Qt.AlignCenter, 'CAOS BIOGUARD')

        self._bg_pix = bg
        self._clock_key = ''  # 尺寸变化后强制重建时钟位图
        self._clock_pix = QPixmap()

    def _ensure_clock_pix(self, clock_str: str) -> None:
        cache_key = f'{"D" if self._deep_mode else "L"}:{clock_str}'
        if cache_key == self._clock_key and not self._clock_pix.isNull():
            return
        f_clock = QFont(self.font())
        f_clock.setWeight(QFont.Weight.DemiBold)
        f_clock.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 104)
        pt = max(40, int(self._unit * 0.118))
        f_clock.setPointSize(pt)
        fm = QFontMetricsF(f_clock)
        max_w = self._radius * 1.42
        while fm.horizontalAdvance(clock_str) > max_w and pt > 26:
            pt -= 1
            f_clock.setPointSize(pt)
            fm = QFontMetricsF(f_clock)
        tw = max(80, int(math.ceil(fm.horizontalAdvance(clock_str))) + 20)
        th = max(40, int(math.ceil(fm.height())) + 12)
        pm = QPixmap(tw, th)
        pm.fill(Qt.GlobalColor.transparent)
        with QPainter(pm) as p:
            p.setRenderHint(QPainter.TextAntialiasing, True)
            p.setFont(f_clock)
            p.setPen(QColor('#8ea7b8') if self._deep_mode else QColor('#e8f3fa'))
            p.drawText(pm.rect(), Qt.AlignCenter, clock_str)
        self._clock_pix = pm
        self._clock_key = cache_key

    # ------------------------------------------------------------------
    # 每帧绘制：纯位图 blit + 少量矢量图元
    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:
        if self.width() <= 0 or self.height() <= 0:
            return
        if self._bg_pix.isNull() or self._bg_pix.size() != self.size():
            self._rebuild_static_cache()

        now = datetime.now()
        clock_str, date_str, status_str = standby_texts(now)
        self._ensure_clock_pix(clock_str)

        cx, cy, r = self._cx, self._cy, self._radius
        unit = self._unit
        t_mono = time.monotonic()
        sec_pos = now.second + now.microsecond / 1_000_000.0

        with QPainter(self) as p:
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setRenderHint(QPainter.TextAntialiasing, True)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            if self._deep_mode:
                # 深待机：纯黑低功耗像素 + 低亮静态时钟（不画光晕/光轨/星尘，2 秒只重绘一次）
                p.fillRect(self.rect(), QColor('#000000'))
                cw, ch = self._clock_pix.width(), self._clock_pix.height()
                p.drawPixmap(int(round(self.width() / 2.0 - cw / 2.0)),
                             int(round(self.height() * 0.46 - ch / 2.0)), self._clock_pix)
                f_date = QFont(self.font())
                f_date.setPointSize(max(12, int(unit * 0.0205)))
                p.setFont(f_date)
                p.setPen(QColor('#5f7486'))
                p.drawText(QRectF(0, self.height() * 0.46 + ch * 0.5 + 18, self.width(), 30),
                           Qt.AlignCenter, date_str)
                f_status = QFont(self.font())
                f_status.setPointSize(max(11, int(unit * 0.0155)))
                p.setFont(f_status)
                p.setPen(QColor('#4a5d6e'))
                p.drawText(QRectF(0, self.height() * 0.46 + ch * 0.5 + 54, self.width(), 26),
                           Qt.AlignCenter, status_str)
                return
            p.drawPixmap(0, 0, self._bg_pix)

            # 动态柔光呼吸圈（仅动画模式；透明度极低，2 次 drawEllipse 极便宜）
            if self._anim_enabled:
                breath = 0.5 + 0.5 * math.sin(t_mono * 1.35)
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(QColor(62, 230, 190, int(8 + 14 * breath)), 8.0))
                pr = r + 31.0
                p.drawEllipse(QRectF(cx - pr, cy - pr, pr * 2, pr * 2))

            # 当前分钟内秒进度细弧（顺时针，自 12 点方向）
            p.setBrush(Qt.NoBrush)
            arc_pen = QPen(QColor(62, 230, 190, 190), 2.4)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(arc_pen)
            ring_rect = QRectF(cx - r, cy - r, r * 2, r * 2)
            p.drawArc(ring_rect, 90 * 16, -int(sec_pos * 6.0 * 16))

            if self._anim_enabled:
                # 荧光青彗星光珠 + 3 颗尾迹光点（只算 4 次三角函数 + 5 个小圆）
                for lag_deg, alpha, rad in ((0.0, 235, 3.4), (-1.8, 145, 2.6),
                                            (-3.6, 80, 2.0), (-5.4, 40, 1.5)):
                    ang = math.radians(sec_pos * 6.0 - 90.0 + lag_deg)
                    px = cx + r * math.cos(ang)
                    py = cy + r * math.sin(ang)
                    p.setPen(Qt.NoPen)
                    p.setBrush(QColor(62, 230, 190, alpha))
                    p.drawEllipse(QPointF(px, py), rad, rad)
                p.setBrush(QColor(220, 255, 245))
                ang0 = math.radians(sec_pos * 6.0 - 90.0)
                p.drawEllipse(QPointF(cx + r * math.cos(ang0), cy + r * math.sin(ang0)), 1.7, 1.7)

                # 外侧琥珀逆向慢转短弧（48 秒一圈，连续相位不跳变）
                span_deg = 42.0
                start_deg = -((t_mono % 48.0) / 48.0) * 360.0
                amber_pen = QPen(QColor(229, 167, 90, 118), 1.7)
                amber_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setBrush(Qt.NoBrush)
                p.setPen(amber_pen)
                ar = r + 31.0
                p.drawArc(QRectF(cx - ar, cy - ar, ar * 2, ar * 2),
                          int(start_deg * 16), int(span_deg * 16))

            # 大号时钟（缓存位图）
            cw, ch = self._clock_pix.width(), self._clock_pix.height()
            p.drawPixmap(int(round(cx - cw / 2.0)), int(round(cy - ch / 2.0 - 2)), self._clock_pix)

            # 日期
            f_date = QFont(self.font())
            f_date.setPointSize(max(12, int(unit * 0.0205)))
            p.setFont(f_date)
            p.setPen(QColor('#a3bdd4'))
            date_y = cy + r + 38.0
            p.drawText(QRectF(0, date_y, self.width(), 30), Qt.AlignCenter, date_str)

            # 底部：呼吸状态点 + 「待机中」（绝不写触摸/鼠标/按键提示）
            f_status = QFont(self.font())
            f_status.setPointSize(max(11, int(unit * 0.0165)))
            p.setFont(f_status)
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(status_str)
            status_y = cy + r + 74.0
            total_w = tw + 18.0
            gx = (self.width() - total_w) / 2.0
            dot_alpha = int(105 + 120 * (0.5 + 0.5 * math.sin(t_mono * 1.8))) if self._anim_enabled else 175
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(62, 230, 190, dot_alpha))
            p.drawEllipse(QPointF(gx + 4.0, status_y + 13.0), 3.0, 3.0)
            p.setPen(QColor('#6f8ca8'))
            p.drawText(QRectF(gx + 18.0, status_y, tw + 24.0, 26),
                       Qt.AlignLeft | Qt.AlignVCenter, status_str)

    # ------------------------------------------------------------------
    # 唤醒交互：功能全部保留且拦截首次输入防穿透
    # ------------------------------------------------------------------
    def event(self, event) -> bool:
        t = event.type()
        if t in (QEvent.Type.MouseButtonPress, QEvent.Type.TouchBegin, QEvent.Type.Wheel):
            self.wakeRequested.emit('触摸/鼠标唤醒')
            event.accept()
            return True
        if t == QEvent.Type.KeyPress:
            self.wakeRequested.emit('按键唤醒')
            event.accept()
            return True
        return super().event(event)
