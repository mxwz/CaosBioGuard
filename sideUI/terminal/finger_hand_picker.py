"""指纹录入的手指槽位选择器（PySide6）。

使用一只可点击的手型模型选择「左手/右手 + 具体手指」：
- 顶部按钮切换左手 / 右手（保持当前手指类别，例如右手食指 -> 左手食指）；
- 手型上五指带有指纹纹路，点击任一指尖区域即选中该手指槽位；
- 绿点/绿色高亮表示该人员该手指已录入模板；
- 选中结果通过 ``slotChanged`` 信号通知外层录入面板。
"""

from __future__ import annotations

import math
from typing import Dict, Iterable, Optional, Tuple

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QTransform
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QSizePolicy,
                               QVBoxLayout, QWidget)

from ui_kit import THEME_MANAGER

from biometrics.fingerprint_slots import (
    DEFAULT_FINGER_SLOT, FINGER_SLOT_KEYS, finger_slot_label, normalize_finger_slot,
)

LOGICAL_W = 240.0
LOGICAL_H = 280.0

FINGER_ORDER = ('thumb', 'index', 'middle', 'ring', 'little')
FINGER_NAMES_ZH: Dict[str, str] = {
    'thumb': '拇指', 'index': '食指', 'middle': '中指', 'ring': '无名指', 'little': '小指',
}
# (cx, cy, width, height, angle_degrees) —— 右手掌心朝向观察者，拇指在左侧；左手整体水平镜像
FINGER_GEOM: Dict[str, Tuple[float, float, float, float, float]] = {
    'thumb': (66.0, 198.0, 30.0, 98.0, -35.0),
    'index': (96.0, 128.0, 31.0, 126.0, 0.0),
    'middle': (128.0, 114.0, 32.0, 150.0, 0.0),
    'ring': (160.0, 126.0, 31.0, 130.0, 0.0),
    'little': (189.0, 146.0, 28.0, 100.0, 0.0),
}


def _qcolor(value: str, alpha: int = 255) -> QColor:
    c = QColor(value)
    c.setAlpha(max(0, min(255, int(alpha))))
    return c


def _palm_path() -> QPainterPath:
    p = QPainterPath()
    p.moveTo(78.0, 148.0)
    p.cubicTo(62.0, 162.0, 60.0, 196.0, 68.0, 222.0)
    p.cubicTo(72.0, 240.0, 78.0, 258.0, 88.0, 274.0)
    p.lineTo(184.0, 274.0)
    p.cubicTo(194.0, 258.0, 200.0, 240.0, 204.0, 222.0)
    p.cubicTo(210.0, 196.0, 206.0, 162.0, 192.0, 148.0)
    p.closeSubpath()
    return p


def _finger_path(name: str) -> QPainterPath:
    cx, cy, w, h, angle = FINGER_GEOM[name]
    local = QPainterPath()
    local.addRoundedRect(QRectF(-w / 2.0, -h / 2.0, w, h), w / 2.0, w / 2.0)
    tr = QTransform()
    tr.translate(cx, cy)
    tr.rotate(angle)
    return tr.map(local)


def _hand_silhouette() -> QPainterPath:
    total = QPainterPath()
    for name in FINGER_ORDER:
        total = total.united(_finger_path(name))
    return total.united(_palm_path())


class FingerHandCanvas(QWidget):
    """手型绘制与指尖命中检测。"""

    fingerClicked = Signal(str)
    handRequested = Signal(str)

    def __init__(self, parent=None, slot: str = DEFAULT_FINGER_SLOT):
        super().__init__(parent)
        self._slot = normalize_finger_slot(slot, default=DEFAULT_FINGER_SLOT)
        self._enrolled = set()
        self.setMinimumSize(176, 204)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setFixedSize(184, 212)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName('指纹录入手指手型选择')
        self.setToolTip('点击手型上的指尖选择要录入的手指')

    # ---- 状态 ----
    @property
    def hand(self) -> str:
        return 'left' if self._slot.startswith('left_') else 'right'

    @property
    def slot(self) -> str:
        return self._slot

    def set_slot(self, slot: object) -> None:
        self._slot = normalize_finger_slot(slot, default=DEFAULT_FINGER_SLOT)
        self.update()

    def set_enrolled(self, slots: Iterable[str]) -> None:
        self._enrolled = {str(s) for s in (slots or []) if str(s) in FINGER_SLOT_KEYS}
        self.update()

    # ---- 坐标映射 ----
    def _fit(self) -> Tuple[float, float, float]:
        w = max(1, self.width())
        h = max(1, self.height())
        margin = 8.0
        scale = min((w - 2 * margin) / LOGICAL_W, (h - 2 * margin) / LOGICAL_H)
        ox = (w - LOGICAL_W * scale) / 2.0
        oy = (h - LOGICAL_H * scale) / 2.0
        return scale, ox, oy

    def _widget_to_logical(self, x: float, y: float) -> Tuple[float, float]:
        scale, ox, oy = self._fit()
        lx = (x - ox) / scale
        ly = (y - oy) / scale
        if self.hand == 'left':
            lx = LOGICAL_W - lx
        return lx, ly

    def _logical_to_widget(self, lx: float, ly: float) -> QPoint:
        if self.hand == 'left':
            lx = LOGICAL_W - lx
        scale, ox, oy = self._fit()
        return QPoint(int(round(ox + lx * scale)), int(round(oy + ly * scale)))

    def _finger_at_logical(self, lx: float, ly: float) -> str:
        pad = 5.0
        for name in FINGER_ORDER:
            cx, cy, w, h, angle = FINGER_GEOM[name]
            dx, dy = lx - cx, ly - cy
            rad = math.radians(-angle)
            cos_a, sin_a = math.cos(rad), math.sin(rad)
            rx = dx * cos_a - dy * sin_a
            ry = dx * sin_a + dy * cos_a
            if abs(rx) <= w / 2.0 + pad and abs(ry) <= h / 2.0 + pad:
                return name
        return ''

    def finger_center(self, finger: str) -> QPoint:
        """返回某根手指在控件坐标系中的代表点（指尖按纹路位置），便于测试/脚本点击。"""
        cx, cy, w, h, angle = FINGER_GEOM[finger]
        rad = math.radians(angle)
        lx0, ly0 = 0.0, -h / 2.0 + w * 0.62
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        lx = cx + lx0 * cos_a - ly0 * sin_a
        ly = cy + lx0 * sin_a + ly0 * cos_a
        return self._logical_to_widget(lx, ly)

    # ---- 事件 ----
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            lx, ly = self._widget_to_logical(event.position().x(), event.position().y())
            finger = self._finger_at_logical(lx, ly)
            if finger:
                self.setFocus()
                self.fingerClicked.emit(finger)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        lx, ly = self._widget_to_logical(event.position().x(), event.position().y())
        finger = self._finger_at_logical(lx, ly)
        self.setCursor(Qt.PointingHandCursor if finger else Qt.ArrowCursor)
        if finger:
            self.setToolTip(f'点击选择：{("左手" if self.hand == "left" else "右手")}{FINGER_NAMES_ZH[finger]}')
        else:
            self.setToolTip('点击手型上的指尖选择要录入的手指')
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.setCursor(Qt.ArrowCursor)
        super().leaveEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        # 键盘无障碍：左右方向键切手别，Up/Down 切换手指，Enter/Space 选中
        finger = self._slot.split('_', 1)[1] if '_' in self._slot else 'thumb'
        idx = FINGER_ORDER.index(finger) if finger in FINGER_ORDER else 0
        if event.key() in (Qt.Key_Left, Qt.Key_Right):
            self.handRequested.emit('left' if event.key() == Qt.Key_Left else 'right')
            event.accept()
            return
        if event.key() in (Qt.Key_Up, Qt.Key_Down):
            step = -1 if event.key() == Qt.Key_Up else 1
            idx = max(0, min(len(FINGER_ORDER) - 1, idx + step))
            self.fingerClicked.emit(FINGER_ORDER[idx])
            event.accept()
            return
        super().keyPressEvent(event)

    # ---- 绘制 ----
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        theme = THEME_MANAGER.current
        card_rect = QRectF(self.rect()).adjusted(0.8, 0.8, -0.8, -0.8)
        p.setPen(QPen(_qcolor(theme.border, 220), 1.2))
        p.setBrush(_qcolor(theme.surface_2, 235))
        p.drawRoundedRect(card_rect, 14.0, 14.0)

        scale, ox, oy = self._fit()
        selected_finger = self._slot.split('_', 1)[1] if '_' in self._slot else ''
        silhouette = _hand_silhouette()
        outline_col = _qcolor(theme.text_muted, 200)
        fill_col = _qcolor(theme.text_muted, 52 if theme.dark else 34)

        p.save()
        p.translate(ox, oy)
        p.scale(scale, scale)
        if self.hand == 'left':
            p.translate(LOGICAL_W, 0.0)
            p.scale(-1.0, 1.0)

        # 手掌底纹 + 手型整体轮廓
        p.setPen(Qt.NoPen)
        p.setBrush(fill_col)
        p.drawPath(silhouette)
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(outline_col, 1.8))
        p.drawPath(silhouette)

        # 掌纹装饰
        crease_pen = QPen(_qcolor(theme.text_muted, 110), 1.4)
        crease_pen.setCapStyle(Qt.RoundCap)
        p.setPen(crease_pen)
        crease1 = QPainterPath()
        crease1.moveTo(92.0, 262.0)
        crease1.quadTo(135.0, 271.0, 178.0, 262.0)
        p.drawPath(crease1)
        crease2 = QPainterPath()
        crease2.moveTo(88.0, 212.0)
        crease2.quadTo(135.0, 228.0, 195.0, 208.0)
        p.drawPath(crease2)

        # 手指：选中高亮 + 指纹纹路（裁剪在手指圆角矩形内）
        for name in FINGER_ORDER:
            cx, cy, w, h, angle = FINGER_GEOM[name]
            path = _finger_path(name)
            selected = name == selected_finger
            if selected:
                p.setPen(QPen(_qcolor(theme.accent, 255), 2.4))
                p.setBrush(_qcolor(theme.accent, 235 if theme.dark else 255))
                p.drawPath(path)
            p.save()
            p.translate(cx, cy)
            p.rotate(angle)
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(-w / 2.0 + 1.8, -h / 2.0 + 1.8, w - 3.6, h - 3.6),
                                (w - 3.6) / 2.0, (w - 3.6) / 2.0)
            p.setClipPath(clip)
            p.setBrush(Qt.NoBrush)
            if selected:
                ridge_col = _qcolor(theme.bg if theme.dark else '#ffffff', 190)
            else:
                ridge_col = _qcolor(theme.text_muted, 150)
            p.setPen(QPen(ridge_col, 1.5))
            tip_y = -h / 2.0 + w * 0.60
            for k in (0.16, 0.28, 0.40, 0.52):
                r = w * k
                p.drawEllipse(QPointF(0.0, tip_y + r * 0.32), r, r * 0.78)
            p.restore()
            if selected:
                p.setBrush(Qt.NoBrush)
                p.setPen(QPen(_qcolor(theme.accent, 255), 2.2))
                p.drawPath(path)
        p.restore()

        # 已录入绿点徽标（在未镜像的控件坐标中绘制，对勾方向始终正确）
        try:
            for name in FINGER_ORDER:
                slot = f'{self.hand}_{name}'
                if slot not in self._enrolled:
                    continue
                pt = self.finger_center(name)
                r = max(7.0, 9.0 * scale)
                p.setPen(QPen(_qcolor('#ffffff', 255), 1.6))
                p.setBrush(_qcolor(theme.success, 255))
                p.drawEllipse(QPointF(pt.x() + r * 0.62, pt.y() - r * 0.62), r, r)
                check_pen = QPen(_qcolor('#04120c', 255), max(1.6, r * 0.22))
                check_pen.setCapStyle(Qt.RoundCap)
                check_pen.setJoinStyle(Qt.RoundJoin)
                p.setPen(check_pen)
                c = QPainterPath()
                c.moveTo(pt.x() + r * 0.62 - r * 0.38, pt.y() - r * 0.62 + r * 0.02)
                c.lineTo(pt.x() + r * 0.62 - r * 0.10, pt.y() - r * 0.62 + r * 0.30)
                c.lineTo(pt.x() + r * 0.62 + r * 0.42, pt.y() - r * 0.62 - r * 0.30)
                p.drawPath(c)
        except Exception:
            pass
        p.end()


class FingerHandPicker(QWidget):
    """手指槽位选择器：左右手切换 + 手型点击 + 当前选中/已录入状态展示。"""

    slotChanged = Signal(str)

    def __init__(self, parent=None, slot: str = DEFAULT_FINGER_SLOT):
        super().__init__(parent)
        self._slot = normalize_finger_slot(slot, default=DEFAULT_FINGER_SLOT)
        self._enrolled = set()
        self.setObjectName('FingerHandPicker')

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.title_label = QLabel('点击手型上的指尖选择手指（绿点 = 已录入）')
        self.title_label.setStyleSheet('font-size:12px; color:#9aa6bd;')
        self.title_label.setWordWrap(True)
        top.addWidget(self.title_label, 1)
        self.left_btn = QPushButton('左手')
        self.right_btn = QPushButton('右手')
        for _b in (self.left_btn, self.right_btn):
            _b.setCheckable(True)
            _b.setCursor(Qt.PointingHandCursor)
            _b.setMinimumHeight(32)
            _b.setMinimumWidth(72)
            _b.setFocusPolicy(Qt.TabFocus)
            top.addWidget(_b)
        root.addLayout(top)

        body = QHBoxLayout()
        body.setSpacing(14)
        self.canvas = FingerHandCanvas(self, slot=self._slot)
        body.addWidget(self.canvas, 0)

        side = QVBoxLayout()
        side.setSpacing(6)
        self.current_label = QLabel('')
        self.current_label.setWordWrap(True)
        self.current_label.setStyleSheet(
            f'font-size:15px; font-weight:700; color:{THEME_MANAGER.current.accent};')
        side.addWidget(self.current_label)
        self.enrolled_label = QLabel('')
        self.enrolled_label.setWordWrap(True)
        self.enrolled_label.setStyleSheet(
            f'font-size:12px; color:{THEME_MANAGER.current.text_muted};')
        side.addWidget(self.enrolled_label)
        self.hint_label = QLabel('先切换「左手 / 右手」，再点击手型上对应手指的指尖（带指纹纹路处）即可选中。\n'
                                 '同一个人可录入多根手指，每根手指独立一条模板互不覆盖；核验时任意一根已录入手指通过即可。')
        self.hint_label.setWordWrap(True)
        self.hint_label.setStyleSheet('font-size:12px; color:#9aa6bd;')
        side.addWidget(self.hint_label)
        side.addStretch(1)
        body.addLayout(side, 1)
        root.addLayout(body)

        self.canvas.fingerClicked.connect(self._on_finger_clicked)
        self.canvas.handRequested.connect(self.set_hand)
        self.left_btn.clicked.connect(lambda: self.set_hand('left'))
        self.right_btn.clicked.connect(lambda: self.set_hand('right'))
        self._sync()

    # ---- API ----
    def current_slot(self) -> str:
        return self._slot

    def slot(self) -> str:
        return self._slot

    def set_slot(self, slot: object, emit: bool = False) -> None:
        new_slot = normalize_finger_slot(slot, default=DEFAULT_FINGER_SLOT)
        changed = new_slot != self._slot
        self._slot = new_slot
        self.canvas.set_slot(new_slot)
        self._sync()
        if emit and changed:
            self.slotChanged.emit(new_slot)

    def set_hand(self, hand: str) -> None:
        finger = self._slot.split('_', 1)[1] if '_' in self._slot else 'thumb'
        target = ('left' if str(hand).lower() == 'left' else 'right') + '_' + finger
        self.set_slot(target, emit=True)

    def set_enrolled(self, slots: Iterable[str]) -> None:
        self._enrolled = {str(s) for s in (slots or []) if str(s) in FINGER_SLOT_KEYS}
        self.canvas.set_enrolled(self._enrolled)
        self._sync_enrolled()

    def _on_finger_clicked(self, finger: str) -> None:
        if finger not in FINGER_GEOM:
            return
        hand = 'left' if self._slot.startswith('left_') else 'right'
        self.set_slot(f'{hand}_{finger}', emit=True)

    def _sync(self) -> None:
        theme = THEME_MANAGER.current
        hand = 'left' if self._slot.startswith('left_') else 'right'
        for h, btn in (('left', self.left_btn), ('right', self.right_btn)):
            active = h == hand
            btn.setChecked(active)
            if active:
                btn.setStyleSheet(
                    f'QPushButton {{ background:{theme.accent}; color:#061018; border:none; '
                    f'border-radius:9px; padding:5px 16px; font-weight:700; }}')
            else:
                btn.setStyleSheet(
                    f'QPushButton {{ background:{theme.surface_2}; color:{theme.text}; '
                    f'border:1px solid {theme.border}; border-radius:9px; padding:5px 16px; }}'
                    f'QPushButton:hover {{ border-color:{theme.accent}; }}')
        self.current_label.setText('当前选中：' + finger_slot_label(self._slot))
        self._sync_enrolled()

    def _sync_enrolled(self) -> None:
        if not self._enrolled:
            self.enrolled_label.setText('该人员已录入：无（建议左右手各录入一根备用）')
            return
        labels = [finger_slot_label(s) for s in self._enrolled]
        # 固定按槽位表顺序展示
        order = [s for s in (
            'left_thumb', 'left_index', 'left_middle', 'left_ring', 'left_little',
            'right_thumb', 'right_index', 'right_middle', 'right_ring', 'right_little',
        ) if s in self._enrolled]
        labels = [finger_slot_label(s) for s in order] or labels
        self.enrolled_label.setText('该人员已录入：' + '、'.join(labels))
