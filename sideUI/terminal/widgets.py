"""端侧终端的可视组件：全屏舞台、HUD、隐藏入口、管理员认证弹层。

这些组件刻意不复用旧 Kiosk 的 ``VideoCanvas``：旧组件带固定圆角、固定字号
和半屏信息栏，无法做到「识别画面独占整屏」。这里所有尺寸都来自
:class:`~sideUI.terminal.tokens.Metrics`，同一套代码适配 4–21.5 寸屏。
"""

from __future__ import annotations

import time
from typing import List, Optional, Sequence

import numpy as np
from PySide6.QtCore import (QEasingCurve, Property, QPropertyAnimation, QRect, QRectF, QSize,
                            Qt, QTimer, Signal)
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetrics, QImage, QLinearGradient,
                           QPainter, QPainterPath, QPen, QPixmap, QRadialGradient)
from PySide6.QtWidgets import (QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from ui_kit import THEME_MANAGER

from .tokens import Metrics

STATUS_COLORS = {
    'ok': 'success', 'warn': 'warning', 'danger': 'danger',
    'busy': 'accent_2', 'idle': 'text_faint',
}


def _c(color: str, alpha: int = 255) -> QColor:
    c = QColor(color)
    c.setAlpha(max(0, min(255, alpha)))
    return c


def _rgba(color: str, alpha: float) -> str:
    c = QColor(color)
    return f'rgba({c.red()}, {c.green()}, {c.blue()}, {max(0.0, min(1.0, alpha)):.3f})'


def _font(px: int, weight: QFont.Weight = QFont.Weight.Normal,
          spacing: float = 0.0) -> QFont:
    f = QFont()
    f.setPixelSize(max(7, int(px)))
    f.setWeight(weight)
    if spacing:
        f.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, float(spacing))
    return f


def _state_color(state: str) -> str:
    theme = THEME_MANAGER.current
    return {
        'pass': theme.success, 'deny': theme.danger, 'track': theme.accent,
        'idle': theme.accent, 'ok': theme.success, 'warn': theme.warning,
        'danger': theme.danger, 'busy': theme.accent_2,
        'in': theme.success, 'out': theme.accent, 'away': theme.warning,
        'reset': theme.warning,
    }.get(state, theme.text_faint)


class CameraStage(QWidget):
    """全屏视频舞台：等比裁切铺满、镜像、扫描线、检测框、结果闪光。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(200, 140)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self._pixmap: Optional[QPixmap] = None
        self._bbox: Optional[Sequence[float]] = None
        self._crop: Optional[QRectF] = None
        self._mirror = False
        self._state = 'idle'
        self._phase = 0.0
        self._flash = 0.0
        self._flash_color = THEME_MANAGER.current.success
        self._hint = '正在连接视频流'
        self._metrics = Metrics()
        self._top_scrim = 150
        self._bottom_scrim = 200
        self._frame_shape = (0, 0)
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)
        # 定时器仅在舞台可见时运行：避免隐藏/关闭窗口残留 25Hz 空转定时器
        # （降低树莓派待机/管理台期间 CPU 唤醒，并杜绝进程退出期无窗口态回调析构风险）。
        if self.isVisible():
            self._timer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    def set_metrics(self, metrics: Metrics) -> None:
        self._metrics = metrics
        self.update()

    def set_mirror(self, mirror: bool) -> None:
        self._mirror = bool(mirror)
        self.update()

    def set_scrim(self, top: int, bottom: int) -> None:
        self._top_scrim = int(top)
        self._bottom_scrim = int(bottom)
        self.update()

    def set_state(self, state: str) -> None:
        self._state = state
        self.update()

    def set_hint(self, text: str) -> None:
        self._hint = text
        self.update()

    def set_frame(self, frame: Optional[np.ndarray]) -> None:
        if frame is None or getattr(frame, 'size', 0) == 0:
            return
        # 预览降帧上限：避免 30/60fps USB 摄像头把主线程拖进高频重绘（CSI ~15fps 不受影响）
        import time as _time
        now_m = _time.monotonic()
        last_m = getattr(self, '_last_frame_mono', 0.0)
        if (self._bbox is None and self._flash <= 0
                and self._pixmap is not None and now_m - last_m < (1.0 / 24.0)):
            return
        self._last_frame_mono = now_m
        if frame.ndim == 3 and frame.shape[2] == 3:
            try:
                import cv2
                # SIMD 加速 BGR->RGB（比负步长切片 [..., ::-1] 快数倍），输出天然连续
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            except Exception:
                rgb = np.ascontiguousarray(frame[:, :, ::-1])
        elif frame.ndim == 2:
            rgb = np.ascontiguousarray(np.repeat(frame[:, :, None], 3, axis=2))
        else:
            rgb = np.ascontiguousarray(frame)
        height, width = rgb.shape[:2]
        # 缓冲挂到 self 上保活，QImage 直接引用该缓冲，省掉一次整帧 2.7MB 的 .copy()；
        # QPixmap.fromImage 会立即生成平台自有的位图，不依赖外部 numpy 生命周期。
        self._rgb_buffer = rgb
        image = QImage(rgb.data, width, height, width * 3, QImage.Format_RGB888)
        self._pixmap = QPixmap.fromImage(image)
        self._frame_shape = (height, width)
        self.update()

    def set_detection(self, bbox: Optional[Sequence[float]]) -> None:
        self._bbox = list(bbox) if bbox is not None and len(bbox) >= 4 else None
        self.update()

    def flash(self, color: str, strength: float = 1.0) -> None:
        self._flash = max(self._flash, max(0.0, min(1.0, strength)))
        self._flash_color = color
        self.update()

    def has_frame(self) -> bool:
        return self._pixmap is not None

    # ------------------------------------------------------------------
    def _tick(self) -> None:
        if not self.isVisible():
            return
        self._phase = (self._phase + 0.012) % 1.0
        if self._flash > 0:
            self._flash = max(0.0, self._flash - 0.07)
        if self._bbox is not None or self._flash > 0:
            self.update()

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        rect = QRectF(self.rect())
        p.fillRect(rect, QColor('#04060b'))

        if self._pixmap is None:
            self._paint_placeholder(p, rect)
        else:
            self._paint_frame(p, rect)

        self._paint_scrims(p, rect)
        self._paint_brackets(p, rect)

        if self._bbox is not None:
            self._paint_bbox(p, rect)

        if self._flash > 0.001:
            p.fillRect(rect, _c(self._flash_color, int(16 * self._flash)))
        p.end()

    # ------------------------------------------------------------------
    def _paint_frame(self, p: QPainter, rect: QRectF) -> None:
        pm = self._pixmap
        sw, sh = max(1, pm.width()), max(1, pm.height())
        tw, th = max(1, self.width()), max(1, self.height())
        src_ratio, dst_ratio = sw / sh, tw / th
        if src_ratio > dst_ratio:
            ch, cw = float(sh), sh * dst_ratio
            sx, sy = (sw - cw) / 2.0, 0.0
        else:
            cw, ch = float(sw), sw / dst_ratio
            sx, sy = 0.0, (sh - ch) / 2.0
        # 镜像必须真的把像素翻过来。原来只改了取样起点，中心裁切时起点恰好不变，
        # 等于“画面没镜像、检测框却按镜像映射”，框就跑到人脸的另一侧。
        p.save()
        if self._mirror:
            p.translate(rect.left() + rect.width(), rect.top())
            p.scale(-1.0, 1.0)
            target = QRectF(0.0, 0.0, rect.width(), rect.height())
        else:
            target = rect
        p.drawPixmap(target, pm, QRectF(sx, sy, cw, ch))
        p.restore()
        self._crop = QRectF(sx, sy, cw, ch)

    def _paint_placeholder(self, p: QPainter, rect: QRectF) -> None:
        theme = THEME_MANAGER.current
        grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        grad.setColorAt(0, _c(theme.bg_alt))
        grad.setColorAt(1, _c(theme.bg))
        p.fillRect(rect, QBrush(grad))
        p.setPen(QPen(_c(theme.accent, 12), 1))
        step = max(36, int(self._metrics.vmin * 0.07))
        x = int(rect.left())
        while x < rect.right():
            p.drawLine(x, int(rect.top()), x, int(rect.bottom()))
            x += step
        y = int(rect.top())
        while y < rect.bottom():
            p.drawLine(int(rect.left()), y, int(rect.right()), y)
            y += step
        glow = QRadialGradient(rect.center(), max(rect.width(), rect.height()) * 0.45)
        glow.setColorAt(0, _c(theme.accent, 24))
        glow.setColorAt(1, _c(theme.accent, 0))
        p.fillRect(rect, QBrush(glow))
        p.setPen(_c(theme.text_faint))
        p.setFont(_font(self._metrics.guide))
        p.drawText(rect, Qt.AlignCenter, self._hint)

    def _paint_scrims(self, p: QPainter, rect: QRectF) -> None:
        if self._top_scrim > 0:
            span = rect.height() * 0.26
            top = QLinearGradient(0, rect.top(), 0, rect.top() + span)
            # 顶部品牌/时钟区（约前 9% 屏高）需要暗度托底，避免亮墙/逆光实景下文字融进背景；
            # 只调整同一渐变带的停靠点，不扩大填充面积（零额外像素开销）。
            top.setColorAt(0, _c('#000000', min(210, max(self._top_scrim, int(self._top_scrim * 1.55)))))
            top.setColorAt(0.42, _c('#000000', min(190, max(self._top_scrim, int(self._top_scrim * 1.25)))))
            top.setColorAt(1, _c('#000000', 0))
            p.fillRect(QRectF(rect.left(), rect.top(), rect.width(), span), QBrush(top))
        if self._bottom_scrim > 0:
            start = rect.top() + rect.height() * 0.52
            bottom = QLinearGradient(0, start, 0, rect.bottom())
            bottom.setColorAt(0, _c('#000000', 0))
            bottom.setColorAt(1, _c('#000000', self._bottom_scrim))
            p.fillRect(QRectF(rect.left(), start, rect.width(), rect.bottom() - start),
                       QBrush(bottom))

    def _paint_brackets(self, p: QPainter, rect: QRectF) -> None:
        theme = THEME_MANAGER.current
        color = _state_color(self._state)
        # 取景框居中框住人脸区，而不是贴屏幕四角，避免与品牌/时钟重叠
        side = min(rect.width() * 0.34, rect.height() * 0.46)
        if side < 40:
            return
        cx = rect.center().x()
        top = rect.top() + rect.height() * 0.10
        left = cx - side / 2
        right = cx + side / 2
        bottom = min(rect.bottom() - 12, top + side * 1.30)
        length = max(16.0, side * 0.13)
        p.setPen(QPen(_c(color if self._state != 'idle' else theme.accent, 150), 2,
                      Qt.SolidLine, Qt.RoundCap))
        for (x, y, dx, dy) in ((left, top, 1, 1), (right, top, -1, 1),
                               (left, bottom, 1, -1), (right, bottom, -1, -1)):
            p.drawLine(float(x), float(y), float(x + dx * length), float(y))
            p.drawLine(float(x), float(y), float(x), float(y + dy * length))

    def _map_bbox(self, bbox: Sequence[float]) -> Optional[QRectF]:
        if self._crop is None:
            return None
        crop = self._crop
        if crop.width() <= 0 or crop.height() <= 0:
            return None
        scale = self.width() / crop.width()
        x1 = (float(bbox[0]) - crop.x()) * scale
        y1 = (float(bbox[1]) - crop.y()) * scale
        w = (float(bbox[2]) - float(bbox[0])) * scale
        h = (float(bbox[3]) - float(bbox[1])) * scale
        if self._mirror:
            x1 = self.width() - (x1 + w)
        return QRectF(x1, y1, w, h)

    def _paint_bbox(self, p: QPainter, rect: QRectF) -> None:
        box = self._map_bbox(self._bbox or [])
        if box is None or box.width() < 4 or box.height() < 4:
            return
        color = _state_color(self._state)
        p.setPen(QPen(_c(color, 210), 2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawRoundedRect(box, 10, 10)
        tick = min(box.width(), box.height()) * 0.18
        p.setPen(QPen(_c(color, 240), 3, Qt.SolidLine, Qt.RoundCap))
        for (x, y, dx, dy) in ((box.left(), box.top(), 1, 1), (box.right(), box.top(), -1, 1),
                               (box.left(), box.bottom(), 1, -1), (box.right(), box.bottom(), -1, -1)):
            p.drawLine(x, y, x + dx * tick, y)
            p.drawLine(x, y, x, y + dy * tick)
        if self._state == 'track':
            y = box.top() + (self._phase * box.height())
            grad = QLinearGradient(box.left(), 0, box.right(), 0)
            grad.setColorAt(0, _c(color, 0))
            grad.setColorAt(0.5, _c(color, 120))
            grad.setColorAt(1, _c(color, 0))
            p.setPen(QPen(QBrush(grad), 2))
            p.drawLine(box.left() + 4, y, box.right() - 4, y)


def _draw_with_halo(p: QPainter, rect: QRectF, text: str, align: int, color,
                    halo_alpha: int = 190) -> None:
    """带 1px 深色光晕绘制文字：摄像头实景为亮墙/逆光时也能保证文字从背景中脱出。"""
    p.setPen(_c('#000000', halo_alpha))
    for dx, dy in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
        p.drawText(rect.translated(dx, dy), align, text)
    p.setPen(color)
    p.drawText(rect, align, text)


class BrandMark(QWidget):
    """CAOS BIOGUARD 字标，字距由 QFont 控制，缩放时保持比例。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._metrics = Metrics()

    def set_metrics(self, metrics: Metrics) -> None:
        self._metrics = metrics
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        m = self._metrics
        title_font = _font(m.brand, QFont.Weight.Bold, 2.4)
        sub_font = _font(max(8, m.tiny), QFont.Weight.Medium, 1.2)
        title_w = (QFontMetrics(title_font).horizontalAdvance('CAOS ') +
                   QFontMetrics(title_font).horizontalAdvance('BIOGUARD'))
        sub_w = QFontMetrics(sub_font).horizontalAdvance('MULTIMODAL ACCESS TERMINAL')
        return QSize(int(max(title_w, sub_w) + 10), int(m.brand * 1.35 + m.tiny * 2.0))

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        m = self._metrics
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        base = _font(m.brand, QFont.Weight.Bold, 2.4)
        p.setFont(base)
        title_rect = QRectF(0, 0, self.width(), m.brand * 1.25)
        _draw_with_halo(p, title_rect, 'CAOS', Qt.AlignLeft | Qt.AlignVCenter, _c(theme.text, 240))
        offset = QFontMetrics(base).horizontalAdvance('CAOS ')
        _draw_with_halo(p, title_rect.translated(offset, 0), 'BIOGUARD',
                        Qt.AlignLeft | Qt.AlignVCenter, _c(theme.accent, 248))
        p.setFont(_font(max(8, m.tiny), QFont.Weight.Medium, 1.2))
        # 副标题用暖亮铜 text_muted 取代暗色 text_faint：暗背景不喧宾夺主，亮墙实景也不与背景同亮度
        _draw_with_halo(p, QRectF(1, m.brand * 1.22, self.width(), m.tiny * 2.0),
                        'MULTIMODAL ACCESS TERMINAL', Qt.AlignLeft | Qt.AlignVCenter,
                        _c(theme.text_muted, 245), halo_alpha=205)
        p.end()


class _HaloLabel(QLabel):
    """叠在实时摄像头画面上的标签：先垫 1px 深色描边光晕再走原生 QLabel 绘制。

    保留 QLabel 全部接口与样式表颜色（super().paintEvent 负责绘制最终文字颜色），
    只在文字改变时重绘（时钟每秒一次），不使用高开销的 QGraphicsDropShadowEffect。
    """

    def paintEvent(self, event) -> None:
        text = self.text()
        if text:
            p = QPainter(self)
            p.setFont(self.font())
            rect = QRectF(self.rect())
            p.setPen(_c('#000000', 195))
            for dx, dy in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
                p.drawText(rect.translated(dx, dy), self.alignment(), text)
            p.end()
        super().paintEvent(event)


class ClockBlock(QWidget):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        self.time = _HaloLabel('--:--:--')
        self.date = _HaloLabel('')
        self.time.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.date.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        box.addWidget(self.time)
        box.addWidget(self.date)
        self._metrics = Metrics()

    def set_metrics(self, metrics: Metrics) -> None:
        theme = THEME_MANAGER.current
        self._metrics = metrics
        self.time.setFont(_font(metrics.clock, QFont.Weight.DemiBold, 1.2))
        self.date.setFont(_font(metrics.date))
        self.time.setStyleSheet(f'color:{_rgba(theme.text, 0.96)};')
        self.date.setStyleSheet(f'color:{_rgba(theme.text, 0.85)};')
        self.updateGeometry()

    def tick(self, now=None) -> None:
        from datetime import datetime
        now = now or datetime.now()
        self.time.setText(now.strftime('%H:%M:%S'))
        self.date.setText(f'{now:%m-%d}  周{"一二三四五六日"[now.weekday()]}')


class StatusDot(QWidget):
    """一个状态灯：圆点 + 可选文字；小屏只留圆点。"""

    def __init__(self, text: str = '', parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._text = text
        self._state = 'idle'
        self._px = 11
        self._label = True

    def set_state(self, state: str, text: Optional[str] = None) -> None:
        self._state = state
        if text is not None:
            self._text = text
        self.setToolTip(self._text)
        self.updateGeometry()
        self.update()

    def set_px(self, px: int, label: bool) -> None:
        self._px = max(8, int(px))
        self._label = bool(label)
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        if not self._label:
            return QSize(self._px * 2, self._px * 2)
        fm = QFontMetrics(_font(self._px))
        return QSize(int(fm.horizontalAdvance(self._text) + self._px * 2.4),
                     int(self._px * 2))

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        color = getattr(theme, STATUS_COLORS.get(self._state, 'text_faint'))
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        d = self._px
        cy = self.height() / 2
        p.setPen(Qt.NoPen)
        p.setBrush(_c(color, 50))
        p.drawEllipse(QRectF(0, cy - d * 0.8, d * 1.6, d * 1.6))
        p.setBrush(_c(color))
        p.drawEllipse(QRectF(d * 0.3, cy - d * 0.5, d, d))
        if self._label:
            p.setFont(_font(max(8, int(d * 0.92))))
            p.setPen(_c(theme.text_muted, 230))
            p.drawText(QRectF(d * 2.0, 0, self.width() - d * 2.0, self.height()),
                       Qt.AlignLeft | Qt.AlignVCenter, self._text)
        p.end()


class PillLabel(QWidget):
    """引导提示胶囊：小圆点 + 文案，宽度随文案伸缩。"""

    def __init__(self, text: str = '', tone: str = 'idle',
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._text = text
        self._tone = tone
        self._metrics = Metrics()

    def set_text(self, text: str, tone: Optional[str] = None) -> None:
        self._text = text
        if tone:
            self._tone = tone
        self.updateGeometry()
        self.update()

    def set_metrics(self, metrics: Metrics) -> None:
        self._metrics = metrics
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        m = self._metrics
        fm = QFontMetrics(_font(m.guide, QFont.Weight.Medium))
        return QSize(int(fm.horizontalAdvance(self._text) + m.guide * 3.0),
                     int(m.guide * 2.15))

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        color = _state_color(self._tone)
        m = self._metrics
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(_c(color, 70), 1))
        p.setBrush(_c(theme.surface, 205))
        p.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        d = max(5.0, m.guide * 0.30)
        cx = rect.left() + m.guide * 0.95
        cy = rect.center().y()
        p.setPen(Qt.NoPen)
        p.setBrush(_c(color, 55))
        p.drawEllipse(QRectF(cx - d, cy - d, d * 2, d * 2))
        p.setBrush(_c(color))
        p.drawEllipse(QRectF(cx - d * 0.42, cy - d * 0.42, d * 0.84, d * 0.84))
        p.setFont(_font(m.guide, QFont.Weight.Medium, 0.4))
        p.setPen(_c(theme.text, 240))
        p.drawText(rect.adjusted(m.guide * 1.8, 0, -m.guide * 0.9, 0),
                   Qt.AlignLeft | Qt.AlignVCenter, self._text)
        p.end()


class ResultBanner(QWidget):
    """识别结果横幅：玻璃底、状态色条、姓名、原因、指标。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._metrics = Metrics()
        self._state = 'idle'
        self._name = ''
        self._hint = ''
        self._score = 0.0
        self._liveness = 0.0
        self._latency = 0.0
        self._detail: Optional[str] = None
        self._caption = ''
        self._reveal = 0.0
        self._anim: Optional[QPropertyAnimation] = None
        self.setVisible(False)
        self.setFixedHeight(self._metrics.banner_h)

    # reveal 属性用于滑入动画 --------------------------------------------
    def _get_reveal(self) -> float:
        return self._reveal

    def _set_reveal(self, value: float) -> None:
        self._reveal = max(0.0, min(1.0, float(value)))
        self.update()

    reveal = Property(float, _get_reveal, _set_reveal)

    def set_metrics(self, metrics: Metrics) -> None:
        self._metrics = metrics
        self.setFixedHeight(max(0, metrics.banner_h))
        if metrics.banner_w > 0:
            self.setFixedWidth(metrics.banner_w)
        self.update()

    def show_result(self, name: str, passed: bool, reason: str,
                    score: float = 0.0, liveness: float = 0.0,
                    latency: float = 0.0, state: Optional[str] = None,
                    hint: Optional[str] = None, detail: Optional[str] = None,
                    caption: Optional[str] = None) -> None:
        self._state = state or ('pass' if passed else 'deny')
        self._name = name if passed else (name or '未通过')
        default_hint = ('通行已开启 · 门禁已放行' if passed
                        else (reason or '请调整姿态后重试'))
        self._hint = hint if hint is not None else default_hint
        self._score, self._liveness, self._latency = score, liveness, latency
        self._detail = detail
        self._caption = caption or ('通过' if self._state == 'pass' else '拒绝')
        self.setVisible(True)
        self.raise_()
        self._animate(0.0, 1.0)

    def clear(self) -> None:
        self.setVisible(False)
        self._state = 'idle'
        self._reveal = 0.0

    def _animate(self, start: float, end: float) -> None:
        anim = QPropertyAnimation(self, b'reveal', self)
        anim.setDuration(220)
        anim.setStartValue(start)
        anim.setEndValue(end)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.start(QPropertyAnimation.DeleteWhenStopped)
        self._anim = anim

    # ------------------------------------------------------------------
    def paintEvent(self, event) -> None:
        if self._state == 'idle' or self._metrics.banner_h <= 0:
            return
        theme = THEME_MANAGER.current
        m = self._metrics
        color = _state_color(self._state)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self._reveal)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        rect.translate(0, (1.0 - self._reveal) * max(10, m.banner_h * 0.12))

        # 外发光 + 玻璃底
        for i, alpha in enumerate((10, 7, 4)):
            p.setPen(Qt.NoPen)
            p.setBrush(_c(color, alpha))
            p.drawRoundedRect(rect.adjusted(-i * 2, -i * 2, i * 2, i * 2),
                              m.radius + 4 + i * 2, m.radius + 4 + i * 2)
        p.setPen(QPen(_c(color, 130), 1.2))
        p.setBrush(_c(theme.surface, 238))
        p.drawRoundedRect(rect, m.radius + 4, m.radius + 4)

        bar_w = max(4.0, m.banner_h * 0.032)
        bar = QRectF(rect.left() + m.banner_h * 0.10,
                     rect.top() + m.banner_h * 0.20,
                     bar_w, rect.height() - m.banner_h * 0.40)
        p.setPen(Qt.NoPen)
        p.setBrush(_c(color))
        p.drawRoundedRect(bar, bar_w / 2, bar_w / 2)

        # 头像
        avatar_d = rect.height() - m.banner_h * 0.34
        avatar = QRectF(bar.right() + m.banner_h * 0.14,
                        rect.center().y() - avatar_d / 2, avatar_d, avatar_d)
        p.setPen(QPen(_c(color, 95), 1))
        p.setBrush(_c(theme.accent_soft, 220))
        p.drawEllipse(avatar)
        p.setFont(_font(avatar_d * 0.42, QFont.Weight.Bold))
        p.setPen(_c(color, 240))
        p.drawText(avatar, Qt.AlignCenter, (self._name or '?')[:1])

        # 右侧状态图形
        glyph_d = min(rect.height() * 0.52, m.banner_h * 0.56)
        glyph_box = QRectF(rect.right() - glyph_d - m.banner_h * 0.16,
                           rect.center().y() - glyph_d * 0.62, glyph_d, glyph_d)
        _draw_glyph(p, glyph_box, self._state, color, max(2.0, glyph_d * 0.055))
        p.setFont(_font(m.tiny, QFont.Weight.Medium))
        p.setPen(_c(color, 240))
        p.drawText(QRectF(glyph_box.left() - 20, glyph_box.bottom() + 4,
                          glyph_box.width() + 40, m.tiny * 1.6),
                   Qt.AlignHCenter | Qt.AlignTop,
                   self._caption or ('通过' if self._state in ('pass', 'in') else '拒绝'))

        text_x = avatar.right() + m.banner_h * 0.13
        text_w = glyph_box.left() - text_x - m.banner_h * 0.06
        compact = rect.height() < 120
        name_size = min(m.name, rect.height() * (0.36 if compact else 0.34))
        p.setFont(_font(name_size, QFont.Weight.Bold, 0.6))
        p.setPen(_c(theme.text, 248))
        name_y = rect.top() + rect.height() * (0.10 if compact else 0.16)
        p.drawText(QRectF(text_x, name_y, text_w, name_size * 1.2),
                   Qt.AlignLeft | Qt.AlignVCenter, self._name)
        hint_size = max(10, min(int(m.metric * 1.12), int(rect.height() * 0.17)))
        p.setFont(_font(hint_size, QFont.Weight.Medium))
        p.setPen(_c(color, 235))
        p.drawText(QRectF(text_x, name_y + name_size * 1.18, text_w,
                          max(12.0, rect.bottom() - (name_y + name_size * 1.18) - 4)),
                   Qt.AlignLeft | Qt.AlignTop, self._hint)
        if not compact:
            p.setFont(_font(m.tiny, QFont.Weight.Normal, 0.3))
            p.setPen(_c(theme.text_faint, 235))
            detail = self._detail if self._detail is not None else (
                f'相似度 {self._score:.2f} · 活体 {self._liveness:.2f}'
                f' · {self._latency:.0f} ms')
            p.drawText(QRectF(text_x, rect.bottom() - m.tiny * 2.4, text_w, m.tiny * 1.8),
                       Qt.AlignLeft | Qt.AlignBottom, detail)
        p.end()


def _draw_glyph(p: QPainter, box: QRectF, state: str, color: str, width: float) -> None:
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    r = min(box.width(), box.height()) / 2.0
    c = box.center()
    p.setPen(QPen(_c(color, 225), width))
    p.setBrush(_c(color, 24))
    p.drawEllipse(c, r, r)
    pen = QPen(_c(color, 245), width * 1.15, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    p.setPen(pen)
    if state in ('pass', 'ok'):
        path = QPainterPath()
        path.moveTo(c.x() - r * 0.44, c.y() + r * 0.02)
        path.lineTo(c.x() - r * 0.10, c.y() + r * 0.36)
        path.lineTo(c.x() + r * 0.46, c.y() - r * 0.34)
        p.drawPath(path)
    elif state in ('deny', 'danger'):
        p.drawLine(c.x() - r * 0.34, c.y() - r * 0.34, c.x() + r * 0.34, c.y() + r * 0.34)
        p.drawLine(c.x() + r * 0.34, c.y() - r * 0.34, c.x() - r * 0.34, c.y() + r * 0.34)
    elif state in ('in', 'out'):
        # 门框 + 向右的入/出箭头：签到箭头朝门内，签退箭头从门内离开
        entering = state == 'in'
        door = QRectF(c.x() + (r * 0.16 if entering else -r * 0.58),
                      c.y() - r * 0.52, r * 0.42, r * 1.04)
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(door, 2, 2)
        start = c.x() - r * 0.52 if entering else c.x() - r * 0.08
        tip = c.x() + r * 0.10 if entering else c.x() + r * 0.52
        p.drawLine(start, c.y(), tip, c.y())
        p.drawLine(tip, c.y(), tip - r * 0.22, c.y() - r * 0.20)
        p.drawLine(tip, c.y(), tip - r * 0.22, c.y() + r * 0.20)
    elif state == 'away':
        # 双向箭头：临时外出
        p.drawLine(c.x() - r * 0.52, c.y() - r * 0.22, c.x() + r * 0.52, c.y() - r * 0.22)
        p.drawLine(c.x() + r * 0.52, c.y() - r * 0.22,
                   c.x() + r * 0.28, c.y() - r * 0.44)
        p.drawLine(c.x() + r * 0.52, c.y() - r * 0.22,
                   c.x() + r * 0.28, c.y())
        p.drawLine(c.x() + r * 0.52, c.y() + r * 0.24, c.x() - r * 0.52, c.y() + r * 0.24)
        p.drawLine(c.x() - r * 0.52, c.y() + r * 0.24,
                   c.x() - r * 0.28, c.y() + r * 0.02)
        p.drawLine(c.x() - r * 0.52, c.y() + r * 0.24,
                   c.x() - r * 0.28, c.y() + r * 0.46)
    elif state == 'reset':
        # 环形箭头：下班时间重算
        p.drawArc(QRectF(c.x() - r * 0.46, c.y() - r * 0.46, r * 0.92, r * 0.92),
                  40 * 16, 280 * 16)
        p.drawLine(c.x() + r * 0.30, c.y() - r * 0.52,
                   c.x() + r * 0.52, c.y() - r * 0.28)
        p.drawLine(c.x() + r * 0.30, c.y() - r * 0.52,
                   c.x() + r * 0.06, c.y() - r * 0.44)
    else:
        p.setBrush(_c(color, 210))
        p.setPen(Qt.NoPen)
        p.drawEllipse(c, r * 0.24, r * 0.24)
    p.restore()


class StatsLine(QLabel):
    def __init__(self, text: str = '', parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignCenter)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._metrics = Metrics()

    def set_metrics(self, metrics: Metrics) -> None:
        self._metrics = metrics
        theme = THEME_MANAGER.current
        self.setFont(_font(metrics.tiny, QFont.Weight.Medium, 0.4))
        self.setStyleSheet(
            f'color:{theme.text_muted};'
            f'background:{_rgba(theme.bg, 0.62)};'
            'border-radius:9px; padding:2px 10px;')

    def set_stats(self, stats: dict, labels: Optional[dict] = None) -> None:
        names = {'total': '今日通行', 'passed': '通过', 'denied': '拒绝'}
        if labels:
            names.update(labels)
        self.setText(f'{names["total"]} {stats.get("total", 0)}'
                     f' · {names["passed"]} {stats.get("passed", 0)}'
                     f' · {names["denied"]} {stats.get("denied", 0)}')


class RailButton(QPushButton):
    """管理台左侧图标导航：自绘线性图标 + 中文标签，避免依赖系统字形。"""

    def __init__(self, kind: str, label: str, parent: Optional[QWidget] = None) -> None:
        super().__init__('', parent)
        self._kind = kind
        self._label = label
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(64)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setStyleSheet('background: transparent; border: none;')

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        if self.isChecked():
            p.setPen(Qt.NoPen)
            p.setBrush(_c(theme.accent_soft, 235))
            p.drawRoundedRect(rect, 14, 14)
        elif self.underMouse():
            p.setPen(Qt.NoPen)
            p.setBrush(_c(theme.surface_2, 200))
            p.drawRoundedRect(rect, 14, 14)
        color = theme.accent if self.isChecked() else theme.text_muted
        self._paint_icon(p, rect.center().x(), rect.top() + 22, color)
        p.setFont(_font(11, QFont.Weight.DemiBold if self.isChecked() else QFont.Weight.Normal))
        p.setPen(_c(color, 245 if self.isChecked() else 225))
        p.drawText(QRectF(rect.left(), rect.bottom() - 24, rect.width(), 20),
                   Qt.AlignHCenter | Qt.AlignVCenter, self._label)
        p.end()

    def _paint_icon(self, p: QPainter, cx: float, cy: float, color: str) -> None:
        pen = QPen(_c(color, 235), 1.7, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        kind = self._kind
        if kind == 'overview':
            for dx in (-7, 1):
                for dy in (-7, 1):
                    p.drawRoundedRect(QRectF(cx + dx, cy + dy, 6, 6), 1.6, 1.6)
        elif kind == 'people':
            p.drawEllipse(QRectF(cx - 4, cy - 8, 8, 8))
            p.drawArc(QRectF(cx - 9, cy - 1, 18, 14), 200 * 16, 140 * 16)
        elif kind == 'attendance':
            p.drawEllipse(QRectF(cx - 8.5, cy - 8.5, 17, 17))
            p.drawLine(cx, cy - 4.5, cx, cy + 0.5)
            p.drawLine(cx, cy + 0.5, cx + 4, cy + 3)
        elif kind == 'params':
            for i, (y, knob) in enumerate(((-7, -4), (0, 4), (7, -1))):
                p.drawLine(cx - 9, cy + y, cx + 9, cy + y)
                p.setBrush(_c(THEME_MANAGER.current.surface, 255))
                p.drawEllipse(QRectF(cx + knob - 2.4, cy + y - 2.4, 4.8, 4.8))
        elif kind == 'appearance':
            p.drawEllipse(QRectF(cx - 8, cy - 8, 16, 16))
            p.setBrush(_c(color, 90))
            p.drawPie(QRectF(cx - 8, cy - 8, 16, 16), 90 * 16, 180 * 16)
        elif kind == 'cloud':
            p.drawEllipse(QRectF(cx - 7.5, cy - 1, 7, 6))
            p.drawEllipse(QRectF(cx + 0.5, cy - 6, 7, 6))
            p.drawEllipse(QRectF(cx + 2.5, cy + 1, 7, 6))
            p.drawLine(cx - 7, cy + 7, cx + 10, cy + 7)
        elif kind == 'system':
            p.drawEllipse(QRectF(cx - 8, cy - 8, 16, 16))
            p.setBrush(_c(color, 235))
            p.setPen(Qt.NoPen)
            p.drawEllipse(QRectF(cx - 1.2, cy - 4.6, 2.4, 2.4))
            p.setPen(pen)
            p.drawLine(cx, cy - 1, cx, cy + 4.5)
        elif kind == 'lock':
            p.drawRoundedRect(QRectF(cx - 7, cy - 1, 14, 10), 2.4, 2.4)
            p.drawArc(QRectF(cx - 5, cy - 8, 10, 12), 0, 180 * 16)


class StatusBar(QWidget):
    """细状态栏：左设备、右版本，中间三颗状态灯；右端可作隐藏入口。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self._metrics = Metrics()
        self._left = ''
        self._right = ''
        self._right_reserved = 0
        self._dots_state = {'engine': 'idle', 'camera': 'idle', 'cloud': 'idle'}
        self.setToolTip('状态灯（左→右）：人脸引擎 · 摄像头 · 云边；'
                        '绿=正常，黄=检测到但未就绪/未绑定，灰=未启用，红=故障')

    def set_metrics(self, metrics: Metrics) -> None:
        self._metrics = metrics
        self.setFixedHeight(max(0, metrics.bar_h))
        self.setVisible(metrics.bar_h > 0)
        self.update()

    def set_text(self, left: str, right: str) -> None:
        self._left, self._right = left, right
        self.update()

    def set_right_reserved(self, px: int) -> None:
        """给右侧按钮留位：版本号/FPS 文字整体左移，不被按钮压住。"""
        px = max(0, int(px))
        if px != self._right_reserved:
            self._right_reserved = px
            self.update()

    def set_dots(self, engine: Optional[object] = None,
                 camera: Optional[object] = None,
                 cloud: Optional[object] = None) -> None:
        """状态可传 bool（True=绿，False=黄）或 ok/warn/danger/idle。"""
        for key, value in (('engine', engine), ('camera', camera), ('cloud', cloud)):
            if value is None:
                continue
            if isinstance(value, str) and value in STATUS_COLORS:
                self._dots_state[key] = value
            else:
                self._dots_state[key] = 'ok' if value else 'warn'
        self.update()

    def entry_rect(self) -> QRect:
        m = self._metrics
        width = min(150, max(96, self.width() // 8))
        return QRect(self.width() - width - 4, 2, max(1, width - 4),
                     max(1, m.bar_h - 4))

    def paintEvent(self, event) -> None:
        m = self._metrics
        if m.bar_h <= 0:
            return
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.fillRect(self.rect(), _c(theme.bg_alt, 235))
        p.setPen(QPen(_c(theme.border_soft), 1))
        p.drawLine(0, 0, self.width(), 0)
        p.setFont(_font(max(8, m.tiny - 1), QFont.Weight.Normal, 0.3))
        p.setPen(_c(theme.text_faint, 235))
        p.drawText(QRectF(14, 0, self.width() * 0.42, self.height()),
                   Qt.AlignLeft | Qt.AlignVCenter, self._left)
        p.drawText(QRectF(self.width() * 0.38, 0,
                          max(40, self.width() * 0.62 - 14 - self._right_reserved),
                          self.height()),
                   Qt.AlignRight | Qt.AlignVCenter, self._right)
        # 中间状态灯：引擎 / 相机 / 云边（灯下各一个字，现场一眼对上）
        if self.width() > 520:
            labels = {'engine': '脸', 'camera': '摄', 'cloud': '云'}
            spacing = 26
            cx = self.width() * 0.5 - spacing
            cy = self.height() * 0.40
            p.setFont(_font(max(7, m.tiny - 2), QFont.Weight.Normal, 0.2))
            for key in ('engine', 'camera', 'cloud'):
                state = self._dots_state.get(key, 'idle')
                color = getattr(theme, STATUS_COLORS.get(state, 'text_faint'))
                p.setPen(Qt.NoPen)
                p.setBrush(_c(color, 50))
                p.drawEllipse(QRectF(cx - 4, cy - 4, 8, 8))
                p.setBrush(_c(color, 230))
                p.drawEllipse(QRectF(cx - 2.2, cy - 2.2, 4.4, 4.4))
                p.setPen(_c(theme.text_faint, 215))
                p.drawText(QRectF(cx - 12, cy + 5, 24, max(1, self.height() - cy - 6)),
                           Qt.AlignHCenter | Qt.AlignTop, labels[key])
                cx += spacing
        p.end()


class PortraitPanel(QWidget):
    """竖屏门禁机的下半屏：结果主体，不用浮层，不会被画面挤压。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self._metrics = Metrics()
        self._state = 'idle'
        self._idle_name = '请正对屏幕'
        self._idle_hint = '保持 0.5–1.2 米，正对摄像头'
        self._name = self._idle_name
        self._hint = self._idle_hint
        self._score = 0.0
        self._liveness = 0.0
        self._latency = 0.0
        self._columns: Optional[tuple] = None
        self._stats = {'total': 0, 'passed': 0, 'denied': 0}
        self._stats_labels: dict = {}
        self._footer = ''
        self._reveal = 1.0
        self._anim: Optional[QPropertyAnimation] = None
        self._compact = False

    def _get_reveal(self) -> float:
        return self._reveal

    def _set_reveal(self, value: float) -> None:
        self._reveal = max(0.0, min(1.0, float(value)))
        self.update()

    reveal = Property(float, _get_reveal, _set_reveal)

    def set_metrics(self, metrics: Metrics) -> None:
        self._metrics = metrics
        self.update()

    def set_stats(self, stats: dict, labels: Optional[dict] = None) -> None:
        self._stats = stats
        self._stats_labels = labels or {}
        self.update()

    def set_idle_text(self, name: str, hint: str) -> None:
        """X2000 等非摄像头识别源的空闲文案。"""
        self._idle_name = str(name or '请正对屏幕')
        self._idle_hint = str(hint or '')
        if self._state == 'idle':
            self._name = self._idle_name
            self._hint = self._idle_hint
            self.update()

    def set_idle(self, hint: str = '') -> None:
        self._state = 'idle'
        self._name = self._idle_name
        self._hint = hint or self._idle_hint
        self._score = self._liveness = self._latency = 0.0
        self._columns = None
        self._animate()

    def show_result(self, name: str, passed: bool, reason: str,
                    score: float, liveness: float, latency: float,
                    state: Optional[str] = None, hint: Optional[str] = None,
                    columns: Optional[tuple] = None) -> None:
        self._state = state or ('pass' if passed else 'deny')
        self._name = name if passed else (name or '未通过')
        self._hint = hint if hint is not None else (
            '通行已开启 · 门禁已放行' if passed else (reason or '请调整姿态后重试'))
        self._score, self._liveness, self._latency = score, liveness, latency
        self._columns = columns
        self._animate()

    def _animate(self) -> None:
        anim = QPropertyAnimation(self, b'reveal', self)
        anim.setDuration(240)
        anim.setStartValue(0.35)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.start(QPropertyAnimation.DeleteWhenStopped)
        self._anim = anim

    def resizeEvent(self, event) -> None:
        # 7 寸竖屏（600×1024 一类）面板只有 400 多像素高，三列指标会挤成一团，
        # 这里切成「姓名 + 状态大字 + 工时」的紧凑版式。
        self._compact = self.width() < 660
        super().resizeEvent(event)

    def _state_word(self) -> str:
        return {
            'in': '签到', 'out': '签退', 'away': '外出', 'reset': '更新',
            'pass': '通过', 'deny': '未通过', 'idle': '待识别',
        }.get(self._state, '—')

    def _paint_compact(self, p: QPainter) -> None:
        theme = THEME_MANAGER.current
        color = _state_color(self._state)
        w, h = float(self.width()), float(self.height())
        pad = max(14.0, w * 0.055)
        idle = self._state == 'idle'

        p.fillRect(QRectF(pad, h * 0.07, max(4.0, w * 0.009), h * 0.20), color)

        if not idle:
            p.setFont(_font(min(self._metrics.name, w * 0.098), QFont.Weight.Bold, 0.5))
            p.setPen(_c(theme.text, 250))
            p.drawText(QRectF(pad + w * 0.035, h * 0.05, w - pad * 2, h * 0.17),
                       Qt.AlignLeft | Qt.AlignVCenter, self._name)

        word = self._idle_name if idle else self._state_word()
        p.setFont(_font(min(w * (0.12 if idle else 0.165), h * 0.235),
                        QFont.Weight.Bold, 0.6))
        p.setPen(_c(color, 245))
        p.drawText(QRectF(pad, h * (0.30 if idle else 0.235), w - pad * 2, h * 0.25),
                   Qt.AlignLeft | Qt.AlignVCenter, word)

        hint = self._hint or ''
        if '·' in hint:
            hint = hint.split('·', 1)[1].strip()
        p.setFont(_font(max(11, min(w * 0.033, 19)), QFont.Weight.Medium))
        p.setPen(_c(theme.text_muted, 235))
        p.drawText(QRectF(pad, h * (0.555 if idle else 0.495), w - pad * 2, h * 0.075),
                   Qt.AlignLeft | Qt.AlignVCenter, hint)

        if not idle:
            p.setPen(QPen(_c(theme.border_soft), 1))
            p.drawLine(int(pad), int(h * 0.605), int(w - pad), int(h * 0.605))

        cols = self._columns or ()
        if cols and cols[0][0] == '上班':
            label, value = '工时', cols[2][1]
            if value == '—':
                value = '0h00m'
        elif self._state in ('pass', 'deny'):
            label, value = '相似度', f'{self._score:.2f}'
        elif self._state == 'idle':
            label, value = '', ''
        else:
            label, value = '工时', '0h00m'

        if label:
            p.setFont(_font(max(10, min(w * 0.026, 15)), QFont.Weight.Normal, 0.3))
            p.setPen(_c(theme.text_faint))
            p.drawText(QRectF(pad, h * 0.63, w - pad * 2, h * 0.06),
                       Qt.AlignLeft | Qt.AlignVCenter, label)
            p.setFont(_font(min(w * 0.095, h * 0.15), QFont.Weight.DemiBold, 0.4))
            p.setPen(_c(theme.text, 245))
            p.drawText(QRectF(pad, h * 0.685, w - pad * 2, h * 0.14),
                       Qt.AlignLeft | Qt.AlignVCenter, value)

        stats = self._stats or {}
        names = {'total': '今日通行', 'passed': '通过', 'denied': '拒绝'}
        names.update(self._stats_labels or {})
        p.setFont(_font(max(9, min(w * 0.020, 12)), QFont.Weight.Normal, 0.2))
        p.setPen(_c(theme.text_muted, 235))
        p.drawText(QRectF(pad, h * 0.875, w * 0.72, h * 0.08),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   f'{names["total"]} {stats.get("total", 0)}'
                   f' · {names["passed"]} {stats.get("passed", 0)}'
                   f' · {names["denied"]} {stats.get("denied", 0)}')
        p.setPen(_c(theme.text_faint, 225))
        p.drawText(QRectF(w * 0.55, h * 0.875, w * 0.45 - pad, h * 0.08),
                   Qt.AlignRight | Qt.AlignVCenter, self._footer)

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        m = self._metrics
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self._reveal)
        rect = QRectF(self.rect())
        p.fillRect(rect, _c(theme.bg_alt))
        line = QLinearGradient(rect.left(), 0, rect.right(), 0)
        line.setColorAt(0, _c(theme.accent, 0))
        line.setColorAt(0.5, _c(_state_color(self._state), 220))
        line.setColorAt(1, _c(theme.accent, 0))
        p.fillRect(QRectF(rect.left(), 0, rect.width(), 3), QBrush(line))

        if self._compact:
            self._paint_compact(p)
            p.end()
            return

        color = _state_color(self._state)
        w, h = rect.width(), rect.height()
        pad = max(14.0, w * 0.055)
        main_h = h * 0.58

        # 主块：状态图形 + 姓名 + 提示，在 58% 高度内垂直居中
        d = min(main_h * 0.52, w * 0.21, 168.0)
        glyph = QRectF(pad, (main_h - d) / 2, d, d)
        _draw_glyph(p, glyph, self._state, color, max(2.0, d * 0.045))

        text_x = glyph.right() + pad * 0.55
        text_w = max(10.0, w - text_x - pad)
        name_h = m.name * 1.15
        name_y = main_h * 0.5 - name_h * 0.72
        p.setFont(_font(m.name, QFont.Weight.Bold, 0.5))
        p.setPen(_c(theme.text, 250))
        p.drawText(QRectF(text_x, name_y, text_w, name_h),
                   Qt.AlignLeft | Qt.AlignVCenter, self._name)
        p.setFont(_font(max(12, m.metric + 2), QFont.Weight.Medium))
        p.setPen(_c(color, 235))
        p.drawText(QRectF(text_x, name_y + name_h * 0.92, text_w, m.metric * 2.0),
                   Qt.AlignLeft | Qt.AlignVCenter, self._hint)

        # 指标带：58%–78% 之间，与主块用细线分隔
        band_top = h * 0.585
        p.setPen(QPen(_c(theme.border_soft), 1))
        p.drawLine(int(pad), int(band_top), int(w - pad), int(band_top))
        cols = self._columns or (
            ('相似度', f'{self._score:.2f}' if self._score else '—'),
            ('活体分', f'{self._liveness:.2f}' if self._liveness else '—'),
            ('耗时', f'{self._latency:.0f} ms' if self._latency else '—'))
        col_w = (w - pad * 2) / 3
        for i, (label, value) in enumerate(cols):
            x = pad + i * col_w
            p.setFont(_font(max(9, m.tiny), QFont.Weight.Normal, 0.4))
            p.setPen(_c(theme.text_faint))
            p.drawText(QRectF(x, band_top + 10, col_w, m.tiny * 1.6),
                       Qt.AlignLeft | Qt.AlignVCenter, label)
            p.setFont(_font(max(14, m.metric + 4), QFont.Weight.DemiBold))
            p.setPen(_c(theme.text, 240))
            p.drawText(QRectF(x, band_top + 10 + m.tiny * 1.9, col_w, m.metric * 2.1),
                       Qt.AlignLeft | Qt.AlignVCenter, value)

        # 结果补充说明：填充面板中段，同时交代「记录已落库」
        if self._state in ('pass', 'deny') and h > 360:
            text = {
                'pass': '门禁已放行 · 本次记录已写入本机',
                'in': '签到已记录 · 本次打卡已写入本机',
                'out': '工时已累计 · 下班时自动结算',
                'away': '外出已登记 · 返回时再次刷脸',
                'reset': '下班时间已更新 · 按最新刷脸重算',
                'deny': '未放行 · 已写入异常记录',
            }.get(self._state, '记录已写入本机')
            p.setFont(_font(max(10, m.tiny + 1), QFont.Weight.Normal, 0.3))
            p.setPen(_c(color, 180))
            p.drawText(QRectF(pad, h * 0.72, w - pad * 2, m.tiny * 2.0),
                       Qt.AlignHCenter | Qt.AlignVCenter, text)

        # 底部：今日统计 + 设备版本
        stats = self._stats or {}
        stats_y = h * 0.80
        p.setPen(QPen(_c(theme.border_soft), 1))
        p.drawLine(int(pad), int(stats_y - 12), int(w - pad), int(stats_y - 12))
        p.setFont(_font(max(9, m.tiny), QFont.Weight.Normal, 0.3))
        p.setPen(_c(theme.text_muted, 235))
        names = {'total': '今日通行', 'passed': '通过', 'denied': '拒绝'}
        names.update(self._stats_labels or {})
        p.drawText(QRectF(pad, stats_y, w * 0.62, m.tiny * 2.0),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   f'{names["total"]} {stats.get("total", 0)}'
                   f' · {names["passed"]} {stats.get("passed", 0)}'
                   f' · {names["denied"]} {stats.get("denied", 0)}')
        p.setPen(_c(theme.text_faint, 225))
        p.drawText(QRectF(w * 0.42, stats_y, w * 0.58 - pad, m.tiny * 2.0),
                   Qt.AlignRight | Qt.AlignVCenter, self._footer)
        p.end()

    def set_footer(self, text: str) -> None:
        self._footer = text
        self.update()


class HudLayer(QWidget):
    """浮在视频上的 HUD 层；鼠标事件全部穿透给下层舞台。"""

    def __init__(self, *, brand: bool = True, clock: bool = True,
                 guide: bool = True, banner: bool = True, stats: bool = True,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_NoSystemBackground)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(16)
        self.brand = BrandMark()
        self.brand.setVisible(brand)
        self.clock = ClockBlock()
        self.clock.setVisible(clock)
        top.addWidget(self.brand, 0, Qt.AlignTop)
        top.addStretch(1)
        top.addWidget(self.clock, 0, Qt.AlignTop)
        root.addLayout(top)
        root.addStretch(1)
        self.guide = PillLabel('请正对屏幕 · 0.5–1.2 m')
        self.guide.setVisible(guide)
        root.addWidget(self.guide, 0, Qt.AlignHCenter)
        root.addSpacing(10)
        self.banner = ResultBanner()
        self.banner.setVisible(False)
        root.addWidget(self.banner, 0, Qt.AlignHCenter)
        self.stats = StatsLine('')
        self.stats.setVisible(stats)
        root.addWidget(self.stats, 0, Qt.AlignHCenter)

    def apply_metrics(self, m: Metrics) -> None:
        self.layout().setContentsMargins(m.pad, max(10, int(m.pad * 0.7)),
                                         m.pad, max(8, int(m.pad * 0.45)))
        self.brand.set_metrics(m)
        self.clock.set_metrics(m)
        self.guide.set_metrics(m)
        self.banner.set_metrics(m)
        self.stats.set_metrics(m)
        self.layout().setSpacing(max(4, m.gap // 2))

    def set_guide(self, text: str, tone: str = 'idle') -> None:
        self.guide.set_text(text, tone)
        self.guide.setVisible(True)

    def hide_guide(self) -> None:
        self.guide.setVisible(False)


# ---------------------------------------------------------------------------
# 隐藏入口
# ---------------------------------------------------------------------------
class SecretEntry(QWidget):
    """角落/状态栏里的隐藏入口。

    - ``gesture='longpress'``：按住 1.1 秒触发（推荐触摸屏，防误触）；
    - ``'tap'``：单击即触发；
    - ``'double'`` / ``'triple'``：1.4 秒内连点 N 次；
    - ``visible=False``：完全隐形，仅保留热区（适合 minimal 布局）。
    """

    triggered = Signal()

    def __init__(self, gesture: str = 'longpress', visible: bool = True,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._gesture = gesture
        self._visible = visible
        self._hover = False
        self._pressed = False
        self._progress = 0.0
        self._taps = 0
        self._last_tap = 0.0
        self._long_fired = False
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)
        self._touch_timer = QTimer(self)
        self._touch_timer.setSingleShot(True)
        self._touch_timer.setInterval(1400)
        self._touch_timer.timeout.connect(self._reset_taps)

    def configure(self, gesture: str, visible: bool) -> None:
        self._gesture = gesture or 'longpress'
        self._visible = bool(visible)
        self.update()

    def _tick(self) -> None:
        if not self._pressed:
            return
        elapsed = time.time() - self._press_at
        span = 1.1
        self._progress = min(1.0, elapsed / span)
        self.update()
        if self._progress >= 1.0 and not self._long_fired:
            self._long_fired = True
            self._timer.stop()
            self._fire()

    def _fire(self) -> None:
        self._reset()
        self.triggered.emit()

    def _reset(self) -> None:
        self._pressed = False
        self._progress = 0.0
        self._long_fired = False
        self._timer.stop()
        self.update()

    def _reset_taps(self) -> None:
        self._taps = 0
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        self._pressed = True
        self._press_at = time.time()
        self._long_fired = False
        if self._gesture == 'longpress':
            self._progress = 0.0
            self._timer.start()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        was_pressed = self._pressed
        long_fired = self._long_fired
        self._pressed = False
        self._timer.stop()
        self._progress = 0.0
        self.update()
        if not was_pressed or long_fired:
            self._long_fired = False
            return
        if self._gesture == 'tap':
            self._fire()
        elif self._gesture in ('double', 'triple'):
            need = 2 if self._gesture == 'double' else 3
            now = time.time()
            if now - self._last_tap > 1.4:
                self._taps = 0
            self._last_tap = now
            self._taps += 1
            self._touch_timer.start()
            if self._taps >= need:
                self._reset_taps()
                self._fire()
        # longpress 的短按不触发

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()

    def paintEvent(self, event) -> None:
        if not self._visible:
            return
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect())
        alpha = 0.16 + (0.44 if self._hover else 0.0) + (0.3 if self._pressed else 0.0)
        d = min(rect.width(), rect.height()) * 0.42
        circle = QRectF(rect.center().x() - d / 2, rect.center().y() - d / 2, d, d)
        p.setPen(QPen(_c(theme.text_faint, int(255 * min(1.0, alpha + 0.15))), 1.2))
        p.setBrush(_c(theme.surface, int(90 * min(1.0, alpha + 0.2))))
        p.drawEllipse(circle)
        p.setPen(Qt.NoPen)
        p.setBrush(_c(theme.text_muted, int(255 * min(1.0, alpha + 0.2))))
        p.drawEllipse(circle.center(), d * 0.10, d * 0.10)
        if self._pressed and self._progress > 0:
            p.setPen(QPen(_c(theme.accent, 230), 2.2, Qt.SolidLine, Qt.RoundCap))
            p.setBrush(Qt.NoBrush)
            p.drawArc(circle.adjusted(-4, -4, 4, 4), 90 * 16,
                      -int(360 * 16 * self._progress))
        p.end()


# ---------------------------------------------------------------------------
# 管理台通用小组件
# ---------------------------------------------------------------------------
class CameraPreview(QWidget):
    """管理台/录入弹窗里的小预览，等比裁切 + 圆角。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(220, 150)
        self._pixmap: Optional[QPixmap] = None
        self._bbox: Optional[Sequence[float]] = None
        self._radius = 14
        self._caption = ''

    def set_frame(self, frame: Optional[np.ndarray]) -> None:
        if frame is None or getattr(frame, 'size', 0) == 0:
            return
        rgb = np.ascontiguousarray(frame[:, :, ::-1]) if frame.ndim == 3 else frame
        height, width = rgb.shape[:2]
        image = QImage(rgb.data, width, height, width * 3, QImage.Format_RGB888).copy()
        self._pixmap = QPixmap.fromImage(image)
        self.update()

    def clear(self) -> None:
        """丢掉上一路画面。切换机位时不清屏，旧帧会冒充成新机位的预览。"""
        if self._pixmap is None and self._bbox is None:
            return
        self._pixmap = None
        self._bbox = None
        self.update()

    def set_bbox(self, bbox: Optional[Sequence[float]]) -> None:
        self._bbox = list(bbox) if bbox is not None and len(bbox) >= 4 else None
        self.update()

    def set_caption(self, text: str) -> None:
        self._caption = text
        self.update()

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(rect, self._radius, self._radius)
        p.setClipPath(path)
        p.fillRect(rect, _c(theme.bg))
        if self._pixmap is not None:
            pm = self._pixmap
            sw, sh = pm.width(), pm.height()
            tw, th = self.width(), self.height()
            if sw / sh > tw / th:
                ch, cw = sh, sh * tw / th
                sx, sy = (sw - cw) / 2, 0
            else:
                cw, ch = sw, sw * th / tw
                sx, sy = 0, (sh - ch) / 2
            p.drawPixmap(rect, pm, QRectF(sx, sy, cw, ch))
            if self._bbox:
                k = tw / cw
                x1 = (self._bbox[0] - sx) * k
                y1 = (self._bbox[1] - sy) * k
                box = QRectF(x1, y1, (self._bbox[2] - self._bbox[0]) * k,
                             (self._bbox[3] - self._bbox[1]) * k)
                p.setPen(QPen(_c(theme.accent, 220), 2))
                p.drawRoundedRect(box, 8, 8)
        else:
            p.setPen(_c(theme.text_faint))
            p.setFont(_font(12))
            p.drawText(rect, Qt.AlignCenter, '等待视频流')
        p.setClipping(False)
        p.setPen(QPen(_c(theme.border), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, self._radius, self._radius)
        if self._caption:
            p.setFont(_font(10, QFont.Weight.DemiBold))
            fm = QFontMetrics(p.font())
            w = fm.horizontalAdvance(self._caption) + 16
            chip = QRectF(rect.left() + 10, rect.top() + 10, w, 22)
            p.setPen(Qt.NoPen)
            p.setBrush(_c(theme.surface_2, 220))
            p.drawRoundedRect(chip, 11, 11)
            p.setPen(_c(theme.accent))
            p.drawText(chip, Qt.AlignCenter, self._caption)
        p.end()


class DotsRow(QWidget):
    """口令输入点阵，8 个槽位。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._count = 0
        self._slots = 8
        self._px = 12
        self.setFixedHeight(34)

    def set_count(self, count: int) -> None:
        self._count = max(0, min(self._slots, int(count)))
        self.update()

    def set_px(self, px: int) -> None:
        self._px = max(8, int(px))
        self.setFixedHeight(int(self._px * 2.8))
        self.update()

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        gap = self._px * 1.05
        total = self._slots * self._px + (self._slots - 1) * gap
        start = (self.width() - total) / 2
        cy = self.height() / 2
        for i in range(self._slots):
            cx = start + i * (self._px + gap) + self._px / 2
            box = QRectF(cx - self._px / 2, cy - self._px / 2, self._px, self._px)
            if i < self._count:
                p.setPen(Qt.NoPen)
                p.setBrush(_c(theme.accent))
                p.drawEllipse(box)
            else:
                p.setPen(QPen(_c(theme.border), 1.2))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(box)
        p.end()


class AdminAuthSheet(QWidget):
    """全屏遮罩 + 数字键盘 + 人脸验证；首次使用即引导设置口令。"""

    unlocked = Signal()
    cancelled = Signal()
    faceRequested = Signal()

    def __init__(self, auth, config, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.auth = auth
        self.config = config
        self._digits: List[str] = []
        self._stage = 'verify'
        self._setup_pin = ''
        self._face_available = False
        self._error = ''
        self._hint = ''
        self.setVisible(False)
        self.setFocusPolicy(Qt.StrongFocus)
        self._lock_timer = QTimer(self)
        self._lock_timer.setInterval(500)
        self._lock_timer.timeout.connect(self._refresh_lock)
        self._build()
        self.apply_metrics(Metrics())

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        self.card = QFrame()
        self.card.setProperty('class', 'panel')
        self.card.setAttribute(Qt.WA_StyledBackground, True)
        self.card.setMaximumWidth(460)
        row.addWidget(self.card)
        row.addStretch(1)
        root.addLayout(row)
        root.addStretch(1)

        box = QVBoxLayout(self.card)
        box.setContentsMargins(30, 26, 30, 24)
        box.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(14)
        self.icon = QLabel('PIN')
        self.icon.setAlignment(Qt.AlignCenter)
        self.icon.setFixedSize(46, 46)
        head.addWidget(self.icon)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = QLabel('管理员验证')
        self.title.setProperty('class', 'h1')
        self.subtitle = QLabel('输入口令，或使用人脸验证')
        self.subtitle.setProperty('class', 'cap')
        titles.addWidget(self.title)
        titles.addWidget(self.subtitle)
        head.addLayout(titles, 1)
        box.addLayout(head)

        self.dots = DotsRow()
        box.addWidget(self.dots)

        keypad = QGridLayout()
        keypad.setHorizontalSpacing(10)
        keypad.setVerticalSpacing(10)
        self.keys: List[QPushButton] = []
        layout_map = [('1', 0, 0), ('2', 0, 1), ('3', 0, 2),
                      ('4', 1, 0), ('5', 1, 1), ('6', 1, 2),
                      ('7', 2, 0), ('8', 2, 1), ('9', 2, 2),
                      ('退格', 3, 0), ('0', 3, 1), ('进入', 3, 2)]
        for text, r, c in layout_map:
            btn = QPushButton(text)
            special = text in ('退格', '进入')
            btn.setProperty('class', 'keyAction' if text == '进入' else 'key')
            if special:
                btn.setStyleSheet('font-size:16px;')
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setMinimumHeight(54)
            if text == '进入':
                btn.clicked.connect(self._submit)
            elif text == '退格':
                btn.clicked.connect(self._backspace)
            else:
                btn.clicked.connect(lambda _=False, d=text: self._digit(d))
            keypad.addWidget(btn, r, c)
            self.keys.append(btn)
        box.addLayout(keypad)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        self.face_btn = QPushButton('人脸验证')
        self.face_btn.setProperty('class', 'ghost')
        self.face_btn.setMinimumHeight(42)
        self.face_btn.setVisible(False)
        self.face_btn.clicked.connect(self._request_face)
        self.cancel_btn = QPushButton('取消')
        self.cancel_btn.setProperty('class', 'ghost')
        self.cancel_btn.setMinimumHeight(42)
        self.cancel_btn.clicked.connect(self._cancel)
        actions.addWidget(self.face_btn)
        actions.addStretch(1)
        actions.addWidget(self.cancel_btn)
        box.addLayout(actions)

        self.error = QLabel('')
        self.error.setAlignment(Qt.AlignCenter)
        self.error.setWordWrap(True)
        self.error.setMinimumHeight(18)
        box.addWidget(self.error)
        self.hint = QLabel('')
        self.hint.setProperty('class', 'cap')
        self.hint.setAlignment(Qt.AlignCenter)
        self.hint.setWordWrap(True)
        box.addWidget(self.hint)

    # ------------------------------------------------------------------
    def apply_metrics(self, m: Metrics) -> None:
        compact = m.height < 700
        self.card.setMaximumWidth(int(min(460, max(336, m.width * 0.42))))
        box = self.card.layout()
        if box is not None:
            box.setContentsMargins(*( (22, 16, 22, 14) if compact else (30, 26, 30, 24) ))
            box.setSpacing(8 if compact else 12)
            if box.count() >= 2:
                keys_layout = box.itemAt(2).layout()
                if keys_layout is not None:
                    keys_layout.setVerticalSpacing(8 if compact else 10)
        key_px = max(36, min(58, int(m.height * (0.072 if compact else 0.082))))
        for btn in getattr(self, 'keys', []):
            btn.setMinimumHeight(key_px)
            if btn.text().isdigit():
                btn.setStyleSheet(f'font-size:{max(16, int(key_px * 0.48))}px;')
        self.dots.set_px(max(9, int(m.tiny * (0.95 if compact else 1.1))))
        self.icon.setStyleSheet(
            f'background:{_rgba(THEME_MANAGER.current.accent_soft, 0.9)};'
            f'border-radius:14px; font-size:12px; font-weight:800;'
            f'color:{THEME_MANAGER.current.accent};')
        self.hint.setVisible(m.height >= 560)

    def set_face_available(self, available: bool) -> None:
        self._face_available = bool(available)
        self.face_btn.setVisible(self._face_available and self._stage == 'verify')

    # ------------------------------------------------------------------
    def open_sheet(self, geometry: Optional[QRect] = None) -> None:
        if geometry is not None:
            self.setGeometry(geometry)
        else:
            self.setGeometry(self.parentWidget().rect())
        self._digits.clear()
        self._setup_pin = ''
        self._error = ''
        self._stage = 'verify' if self.auth.has_pin() else 'setup'
        self.set_face_available(self._face_available)
        self.show()
        self.raise_()
        self.setFocus()
        self._refresh()
        self._refresh_lock()
        if self.auth.locked_for() > 0:
            self._lock_timer.start()

    def close_sheet(self) -> None:
        self._lock_timer.stop()
        self.hide()

    def _refresh(self) -> None:
        if self._stage == 'setup':
            self.title.setText('设置管理员口令')
            self.subtitle.setText('首次使用，请设置 4–8 位数字口令')
            self._hint = '设置后，隐藏入口只对知道口令或管理员人脸的人开放'
        elif self._stage == 'confirm':
            self.title.setText('确认管理员口令')
            self.subtitle.setText('再次输入以确认')
            self._hint = '两次输入需完全一致'
        else:
            self.title.setText('管理员验证')
            self.subtitle.setText('输入口令，或使用人脸验证')
            self._hint = '连续 5 次错误将锁定 30 秒'
        self.hint.setText(self._hint)
        self.dots.set_count(len(self._digits))
        self.face_btn.setVisible(self._face_available and self._stage == 'verify')
        self._update_error()
        self._set_enabled(self.auth.locked_for() <= 0)

    def _update_error(self) -> None:
        self.error.setText(self._error)
        self.error.setStyleSheet(f'color:{THEME_MANAGER.current.danger}; font-size:12px;')

    def _set_enabled(self, enabled: bool) -> None:
        for btn in self.keys:
            btn.setEnabled(enabled)

    def _digit(self, digit: str) -> None:
        if self.auth.locked_for() > 0:
            return
        if len(self._digits) >= 8:
            return
        self._digits.append(digit)
        self._error = ''
        self.dots.set_count(len(self._digits))
        self._update_error()

    def _backspace(self) -> None:
        if self._digits:
            self._digits.pop()
            self.dots.set_count(len(self._digits))

    def _submit(self) -> None:
        if self.auth.locked_for() > 0:
            return
        value = ''.join(self._digits)
        if not value:
            self._error = '请输入口令'
            self._update_error()
            return
        if self._stage == 'setup':
            error = self._validate_pin(value)
            if error:
                self._error = error
                self._digits.clear()
                self.dots.set_count(0)
                self._update_error()
                return
            self._setup_pin = value
            self._digits.clear()
            self._stage = 'confirm'
            self._refresh()
            return
        if self._stage == 'confirm':
            if value != self._setup_pin:
                self._error = '两次输入不一致，请重新设置'
                self._digits.clear()
                self._setup_pin = ''
                self._stage = 'setup'
                self._refresh()
                return
            self.auth.set_pin(value)
            self._digits.clear()
            self.close_sheet()
            self.unlocked.emit()
            return
        if self.auth.verify_pin(value):
            self.auth.reset_attempts()
            self._digits.clear()
            self.close_sheet()
            self.unlocked.emit()
        else:
            remaining = self.auth.register_failure()
            self._digits.clear()
            self.dots.set_count(0)
            if remaining <= 0:
                self._error = '错误次数过多，已锁定 30 秒'
                self._lock_timer.start()
            else:
                self._error = f'口令不正确，还可尝试 {remaining} 次'
            self._refresh_lock()

    def _validate_pin(self, pin: str) -> str:
        from .auth import validate_pin
        return validate_pin(pin)

    def _refresh_lock(self) -> None:
        remaining = self.auth.locked_for()
        if remaining > 0:
            self._set_enabled(False)
            self.error.setText(f'已锁定，剩余 {int(remaining) + 1} 秒')
            self._update_error()
        else:
            self._lock_timer.stop()
            self._set_enabled(True)
            if self._error.startswith('已锁定'):
                self._error = ''
            self._update_error()

    def _request_face(self) -> None:
        self._error = '请正对摄像头…'
        self._update_error()
        self.faceRequested.emit()

    def face_result(self, ok: bool, text: str = '') -> None:
        if ok:
            self.auth.reset_attempts()
            self.close_sheet()
            self.unlocked.emit()
        else:
            self._error = text or '人脸验证未通过，请重试或使用口令'
            self._update_error()

    def _cancel(self) -> None:
        self.close_sheet()
        self.cancelled.emit()

    # ------------------------------------------------------------------
    def keyPressEvent(self, event) -> None:
        text = event.text()
        if text.isdigit():
            self._digit(text)
        elif event.key() in (Qt.Key_Backspace, Qt.Key_Delete):
            self._backspace()
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._submit()
        elif event.key() == Qt.Key_Escape:
            self._cancel()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(0, 0, 0, 200))
        p.end()

    def mousePressEvent(self, event) -> None:
        # 点击卡片外区域不关闭，避免误触丢失输入；只能显式取消
        super().mousePressEvent(event)


class ControlPill(QWidget):
    """底部常驻的小按钮：有文字、能看见、但不抢戏。

    ``hold_ms > 0`` 时支持长按触发 ``held``；短按触发 ``tapped``（可用来弹口令）。
    默认半透明描边，鼠标悬停才提亮，避免在门禁机上像“操作台”。
    """

    tapped = Signal()
    held = Signal()

    def __init__(self, text: str, hold_ms: int = 0, parent: Optional[QWidget] = None,
                 min_width: int = 120, height: int = 44) -> None:
        super().__init__(parent)
        self._text = text
        self._hold_ms = max(0, int(hold_ms))
        self._hover = False
        self._pressed = False
        self._progress = 0.0
        self._fired = False
        self._press_at = 0.0
        metrics = QFontMetrics(_font(13, QFont.Weight.DemiBold, 0.4))
        width = max(int(min_width), metrics.horizontalAdvance(text) + 40)
        self.setFixedSize(width, int(height))
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.NoFocus)
        self._timer = QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)

    @property
    def text(self) -> str:
        return self._text

    def _tick(self) -> None:
        if not self._pressed or self._hold_ms <= 0:
            return
        self._progress = min(1.0, (time.time() - self._press_at) * 1000.0 / self._hold_ms)
        self.update()
        if self._progress >= 1.0 and not self._fired:
            self._fired = True
            self._timer.stop()
            self.hold_reset()
            self.held.emit()

    def hold_reset(self) -> None:
        self._pressed = False
        self._progress = 0.0
        self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        self._pressed = True
        self._press_at = time.time()
        self._fired = False
        if self._hold_ms > 0:
            self._progress = 0.0
            self._timer.start()
        self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        was = self._pressed
        fired = self._fired
        self._timer.stop()
        self._pressed = False
        self._fired = False
        self._progress = 0.0
        self.update()
        if not was or fired:
            return
        self.tapped.emit()

    def enterEvent(self, event) -> None:
        self._hover = True
        self.update()

    def leaveEvent(self, event) -> None:
        self._hover = False
        self.update()

    def paintEvent(self, event) -> None:
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        alpha = 0.10 if not self._hover else 0.20
        border = _c(theme.border, 150 if not self._hover else 220)
        p.setPen(QPen(border, 1))
        p.setBrush(_c(theme.surface, int(alpha * 255)))
        p.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)

        text_alpha = 150 if not self._hover else 225
        p.setPen(_c(theme.text_muted, text_alpha))
        p.setFont(_font(14, QFont.Weight.DemiBold, 0.4))
        p.drawText(rect, Qt.AlignCenter, self._text)

        if self._progress > 0:
            track = rect.adjusted(10, 0, -10, 0)
            y = track.bottom() - 4
            p.setPen(Qt.NoPen)
            p.setBrush(_c(theme.border_soft, 160))
            p.drawRoundedRect(QRectF(track.left(), y, track.width(), 2.4), 1.2, 1.2)
            p.setBrush(_c(theme.warning if self._text == '退出' else theme.accent, 220))
            p.drawRoundedRect(QRectF(track.left(), y, track.width() * self._progress, 2.4), 1.2, 1.2)
        p.end()


class PinDialog(QDialog):
    """退出前的口令确认框：只做“验证并关闭”，不接触管理台。"""

    def __init__(self, auth, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._auth = auth
        self.setModal(True)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedSize(400, 268)
        self._build()

    def _build(self) -> None:
        theme = THEME_MANAGER.current
        card = QFrame(self)
        card.setObjectName('PinCard')
        card.setGeometry(0, 0, self.width(), self.height())
        layout = QVBoxLayout(card)
        layout.setContentsMargins(26, 22, 26, 20)
        layout.setSpacing(10)

        title = QLabel('退出终端')
        title.setStyleSheet(f'color:{theme.text};font-size:20px;font-weight:700;')
        layout.addWidget(title)

        hint = QLabel('输入管理员口令确认退出。')
        hint.setWordWrap(True)
        hint.setStyleSheet(f'color:{theme.text_muted};font-size:12px;')
        layout.addWidget(hint)

        self.input = QLineEdit()
        self.input.setEchoMode(QLineEdit.Password)
        self.input.setPlaceholderText('管理员口令')
        self.input.setMaxLength(8)
        self.input.setStyleSheet(
            f'QLineEdit{{background:{theme.surface};border:1px solid {theme.border_soft};'
            f'border-radius:10px;padding:10px 12px;color:{theme.text};font-size:16px;}}'
            f'QLineEdit:focus{{border-color:{theme.accent};}}')
        self.input.returnPressed.connect(self._submit)
        layout.addWidget(self.input)

        self.error = QLabel('')
        self.error.setStyleSheet(f'color:{theme.danger};font-size:12px;')
        self.error.setFixedHeight(18)
        layout.addWidget(self.error)

        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton('取消')
        cancel.setCursor(Qt.PointingHandCursor)
        cancel.setStyleSheet(
            f'QPushButton{{background:transparent;border:1px solid {theme.border_soft};'
            f'border-radius:10px;padding:8px 18px;color:{theme.text_muted};font-size:13px;}}')
        cancel.clicked.connect(self.reject)
        confirm = QPushButton('确认退出')
        confirm.setCursor(Qt.PointingHandCursor)
        confirm.setStyleSheet(
            f'QPushButton{{background:{theme.danger};border:none;border-radius:10px;'
            f'padding:8px 18px;color:#0b0f16;font-size:13px;font-weight:700;}}')
        confirm.clicked.connect(self._submit)
        row.addWidget(cancel)
        row.addWidget(confirm)
        layout.addLayout(row)

        card.setStyleSheet(
            f'QFrame#PinCard{{background:{theme.surface_2};border:1px solid {theme.border};'
            f'border-radius:16px;}}')

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.input.setFocus()

    def _submit(self) -> None:
        pin = self.input.text().strip()
        if not pin:
            self.error.setText('请输入口令')
            return
        if self._auth.verify_pin(pin):
            self._auth.reset_attempts()
            self.accept()
            return
        left = self._auth.register_failure()
        locked = self._auth.locked_for()
        if locked > 0:
            self.error.setText(f'口令错误次数过多，{int(locked)} 秒后再试')
        else:
            self.error.setText(f'口令不正确，还可尝试 {left} 次')
        self.input.selectAll()


