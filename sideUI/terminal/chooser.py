"""首次启动的布局选择页。

只在设备第一次成功进入时出现一次，选择结果写回 ``[Terminal] layout`` 和
``layout_chosen=1``；之后无论断电重启、换分辨率还是服务端离线，都不会再弹。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import (QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
                               QPushButton, QScrollArea, QSizePolicy, QVBoxLayout,
                               QWidget)

from ui_kit import THEME_MANAGER

from .tokens import LAYOUT_LABELS, LAYOUTS

LAYOUT_HINTS = {
    'stage': '全屏画面 + 底部横幅，适合 15.6–21.5 寸横屏',
    'portrait': '上画面下结果，适合 7–10.1 寸竖屏',
    'compact': '画面更大、横幅更矮，适合 7–10.1 寸横屏',
    'minimal': '只留画面和一行结果，适合 4–5 寸小屏',
}


def _c(value: str, alpha: int = 255) -> QColor:
    color = QColor(value)
    color.setAlpha(alpha)
    return color


class LayoutPreview(QWidget):
    """用几何块画出该布局的构图，不加载截图。"""

    def __init__(self, layout: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.layout = layout
        self.setMinimumHeight(108)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    def paintEvent(self, event) -> None:  # noqa: N802
        theme = THEME_MANAGER.current
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(self.rect()).adjusted(4, 4, -4, -4)
        p.setPen(Qt.NoPen)
        p.setBrush(_c(theme.bg))
        p.drawRoundedRect(rect, 10, 10)

        inner = rect.adjusted(8, 8, -8, -8)
        cam = QRectF(inner)
        panel = QRectF()
        if self.layout == 'portrait':
            cam.setHeight(inner.height() * 0.58)
            panel = QRectF(inner.left(), cam.bottom(), inner.width(),
                           inner.height() - cam.height())
        elif self.layout == 'stage':
            cam.setHeight(inner.height() * 0.78)
            panel = QRectF(inner.left(), cam.bottom(), inner.width(),
                           inner.height() - cam.height())
        elif self.layout == 'compact':
            cam.setHeight(inner.height() * 0.82)
            panel = QRectF(inner.left(), cam.bottom(), inner.width(),
                           inner.height() - cam.height())
        else:
            cam.setHeight(inner.height() * 0.88)
            panel = QRectF(inner.left(), cam.bottom(), inner.width(),
                           inner.height() - cam.height())

        gradient = QLinearGradient(cam.topLeft(), cam.bottomRight())
        gradient.setColorAt(0, _c(theme.surface))
        gradient.setColorAt(1, _c(theme.bg_alt))
        p.setBrush(gradient)
        p.drawRoundedRect(cam, 8, 8)

        # 取景框
        pen = QPen(_c(theme.success, 210), 1.4)
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        fw, fh = cam.width() * 0.13, cam.height() * 0.16
        for x, y, dx, dy in (
            (cam.left() + 12, cam.top() + 12, 1, 1),
            (cam.right() - 12, cam.top() + 12, -1, 1),
            (cam.left() + 12, cam.bottom() - 12, 1, -1),
            (cam.right() - 12, cam.bottom() - 12, -1, -1),
        ):
            p.drawLine(int(x), int(y), int(x + fw * dx), int(y))
            p.drawLine(int(x), int(y), int(x), int(y + fh * dy))

        # 人像剪影
        cx = cam.center().x()
        head_r = min(cam.width(), cam.height()) * 0.10
        p.setPen(Qt.NoPen)
        p.setBrush(_c(theme.text_muted, 80))
        p.drawEllipse(QRectF(cx - head_r, cam.top() + cam.height() * 0.22,
                             head_r * 2, head_r * 2))
        body = QRectF(cx - head_r * 2.0, cam.top() + cam.height() * 0.44,
                      head_r * 4.0, cam.height() * 0.34)
        p.drawRoundedRect(body, head_r, head_r)

        if panel.height() > 0:
            p.setBrush(_c(theme.surface_2))
            p.drawRoundedRect(panel, 6, 6)
            p.setPen(QPen(_c(theme.border_soft), 1))
            p.drawLine(int(panel.left()), int(panel.top()),
                       int(panel.right()), int(panel.top()))
            p.setPen(Qt.NoPen)
            if self.layout == 'portrait':
                col = panel.width() / 3
                for i in range(3):
                    x = panel.left() + col * i + col * 0.18
                    p.setBrush(_c(theme.text_faint, 90))
                    p.drawRoundedRect(QRectF(x, panel.top() + panel.height() * 0.30,
                                             col * 0.5, max(3.0, panel.height() * 0.08)),
                                      2, 2)
                    p.setBrush(_c(theme.text, 170))
                    p.drawRoundedRect(QRectF(x, panel.top() + panel.height() * 0.48,
                                             col * 0.62, max(4.0, panel.height() * 0.13)),
                                      2, 2)
            else:
                p.setBrush(_c(theme.success, 190))
                dot = min(panel.height() * 0.32, 14.0)
                p.drawEllipse(QRectF(panel.left() + 12,
                                     panel.center().y() - dot / 2, dot, dot))
                p.setBrush(_c(theme.text, 180))
                p.drawRoundedRect(QRectF(panel.left() + 12 + dot * 1.8,
                                         panel.center().y() - max(3.0, dot * 0.22),
                                         panel.width() * 0.42, max(4.0, dot * 0.44)),
                                  2, 2)
                p.setBrush(_c(theme.text_muted, 100))
                p.drawRoundedRect(QRectF(panel.right() - panel.width() * 0.22,
                                         panel.center().y() - 2,
                                         panel.width() * 0.14, 4), 2, 2)


class LayoutCard(QFrame):
    clicked = Signal(str)

    def __init__(self, layout: str, recommended: bool,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.layout_key = layout
        self.setObjectName('LayoutCard')
        self.setProperty('class', 'layout-card')
        self.setProperty('selected', 'false')
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumHeight(150)

        box = QVBoxLayout(self)
        box.setContentsMargins(12, 12, 12, 12)
        box.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(8)
        name = QLabel(LAYOUT_LABELS.get(layout, layout).split('·')[0].strip())
        name.setObjectName('CardTitle')
        head.addWidget(name, 1)
        if recommended:
            badge = QLabel('推荐')
            badge.setObjectName('RecommendBadge')
            head.addWidget(badge, 0, Qt.AlignRight)
        box.addLayout(head)

        self.preview = LayoutPreview(layout)
        box.addWidget(self.preview, 1)
        hint = QLabel(LAYOUT_HINTS.get(layout, ''))
        hint.setObjectName('CardHint')
        hint.setWordWrap(True)
        box.addWidget(hint)

    def set_selected(self, selected: bool) -> None:
        self.setProperty('selected', 'true' if selected else 'false')
        self.style().unpolish(self)
        self.style().polish(self)
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.layout_key)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit(self.layout_key)
            event.accept()
            return
        super().keyPressEvent(event)


class LayoutChooser(QDialog):
    """首次启动的一次性布局确认页；超时自动使用推荐项。"""

    def __init__(self, recommended: str, timeout: int = 10,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.recommended = recommended if recommended in LAYOUTS else 'stage'
        self.selected_layout = self.recommended
        self._remaining = max(3, int(timeout))
        self._finished = False
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setWindowFlag(Qt.Dialog, True)
        self.setModal(True)
        self.setObjectName('LayoutChooser')
        self._build()
        self._apply_style()

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._update_hint()
        self._timer.start()

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 24, 28, 20)
        outer.setSpacing(12)

        title = QLabel('首次启动 · 选择屏幕布局')
        title.setObjectName('ChooserTitle')
        outer.addWidget(title)

        self.subtitle = QLabel()
        self.subtitle.setObjectName('ChooserSubtitle')
        self.subtitle.setWordWrap(True)
        outer.addWidget(self.subtitle)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        self._content = QWidget()
        self._grid = QGridLayout(self._content)
        self._grid.setContentsMargins(0, 4, 0, 4)
        self._grid.setHorizontalSpacing(12)
        self._grid.setVerticalSpacing(12)
        scroll.setWidget(self._content)
        outer.addWidget(scroll, 1)

        self._cards = {}
        for key in LAYOUTS:
            card = LayoutCard(key, key == self.recommended)
            card.clicked.connect(self._choose)
            self._cards[key] = card

        footer = QHBoxLayout()
        footer.setSpacing(10)
        self.hint = QLabel()
        self.hint.setObjectName('ChooserHint')
        self.hint.setWordWrap(True)
        footer.addWidget(self.hint, 1)
        use_recommended = QPushButton('使用推荐')
        use_recommended.setProperty('class', 'ghost')
        use_recommended.clicked.connect(lambda: self._finish(self.recommended))
        self.confirm = QPushButton('使用此布局')
        self.confirm.setProperty('class', 'primary')
        self.confirm.clicked.connect(lambda: self._finish(self.selected_layout))
        footer.addWidget(use_recommended)
        footer.addWidget(self.confirm)
        outer.addLayout(footer)

        self._choose(self.recommended)
        self._reflow()

    def _apply_style(self) -> None:
        theme = THEME_MANAGER.current
        self.setStyleSheet(f"""
            QDialog#LayoutChooser {{ background: {theme.bg}; }}
            QLabel#ChooserTitle {{ color: {theme.text}; font-size: 26px; font-weight: 700; }}
            QLabel#ChooserSubtitle {{ color: {theme.text_muted}; font-size: 14px; }}
            QLabel#ChooserHint {{ color: {theme.text_muted}; font-size: 13px; }}
            QFrame[class="layout-card"] {{
                background: {theme.surface}; border: 1px solid {theme.border_soft};
                border-radius: 14px;
            }}
            QFrame[class="layout-card"][selected="true"] {{
                background: {theme.surface_2}; border: 2px solid {theme.success};
            }}
            QLabel#CardTitle {{ color: {theme.text}; font-size: 16px; font-weight: 600; }}
            QLabel#CardHint {{ color: {theme.text_muted}; font-size: 12px; }}
            QLabel#RecommendBadge {{
                color: {theme.bg}; background: {theme.success}; border-radius: 7px;
                padding: 2px 8px; font-size: 11px; font-weight: 700;
            }}
            QScrollArea {{ background: transparent; }}
            QScrollBar:vertical {{ width: 6px; background: transparent; }}
            QScrollBar::handle:vertical {{ background: {theme.border_soft}; border-radius: 3px; }}
        """)

    def _reflow(self) -> None:
        for card in self._cards.values():
            self._grid.removeWidget(card)
        portrait = self.height() > self.width() or self.width() < 760
        columns = 1 if portrait else 2
        for index, key in enumerate(LAYOUTS):
            self._grid.addWidget(self._cards[key], index // columns, index % columns)
        for column in range(2):
            self._grid.setColumnStretch(column, 1 if column < columns else 0)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._reflow()

    def _choose(self, layout: str) -> None:
        self.selected_layout = layout
        for key, card in self._cards.items():
            card.set_selected(key == layout)
        self.confirm.setText(f'使用「{LAYOUT_LABELS.get(layout, layout).split("·")[0].strip()}」启动')
        self._update_hint()

    def _tick(self) -> None:
        if self._finished:
            return
        self._remaining -= 1
        self._update_hint()
        if self._remaining <= 0:
            self._finish(self.selected_layout)

    def _update_hint(self) -> None:
        self.hint.setText(f'{self._remaining} 秒后自动使用推荐；重启不再询问。')
        self.subtitle.setText(
            f'已根据当前屏幕自动推荐「{LAYOUT_LABELS.get(self.recommended, self.recommended)}」。'
            '选择一次后会写入配置，之后断电重启也直接进入识别界面。')

    def _finish(self, layout: str) -> None:
        if self._finished:
            return
        self._finished = True
        self.selected_layout = layout if layout in LAYOUTS else self.recommended
        self._timer.stop()
        self.accept()

    def reject(self) -> None:  # noqa: D401
        # Esc / 关闭窗口也视为确认推荐项，避免第一次启动被卡住
        self._finish(self.selected_layout)

    def closeEvent(self, event) -> None:  # noqa: N802
        self._finish(self.selected_layout)
        super().closeEvent(event)
