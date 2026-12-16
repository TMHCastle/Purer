# -*- coding: utf-8 -*-
"""标签栏左侧的缓存状态图标：一眼看出当前标签页的缓存状态。

图标只用一种状态色 + 对应的图形，不再带文字 / 独立圆点：
    🔴 加载中      抽帧 / 恢复缓存还没完成（旋转圆环）
    🔵 未缓存      图墙已就绪，但还没保存进持久缓存（保存箭头，点一下保存）
    🟢 已缓存      持久缓存里已有这一份（对勾）
    ⚪ 无          没有打开的标签页 / 抽帧失败（灰色空心圆）

图标在标签栏里上下居中；悬停时 tooltip 给出完整说明。
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .style import ACCENT, DANGER, DIM, OK

# state -> 图标颜色
COLORS = {
    "none":    DIM,
    "loading": DANGER,
    "ready":   ACCENT,
    "saved":   OK,
}
WIDTH, HEIGHT = 28, 28


class CacheBadge(QWidget):
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("cacheBadge")
        self.setFixedSize(WIDTH, HEIGHT)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(Qt.ArrowCursor)
        self._state = "none"
        self._angle = 0
        self._spin = QTimer(self)
        self._spin.setInterval(90)
        self._spin.timeout.connect(self._tick)
        self.setToolTip("当前标签页的缓存状态")

    # ------------------------------------------------------------------ 状态
    def state_name(self) -> str:
        return self._state

    def icon_color(self) -> str:
        return COLORS[self._state]

    def set_state(self, state: str, tip: str = ""):
        if state not in COLORS:
            state = "none"
        changed = state != self._state
        self._state = state
        if state == "loading":
            if not self._spin.isActive():
                self._spin.start()
        else:
            self._spin.stop()
        self.setCursor(Qt.PointingHandCursor if state == "ready"
                       else Qt.ArrowCursor)
        self.setToolTip(tip or self._default_tip(state))
        if changed:
            self.update()

    def _default_tip(self, state: str) -> str:
        if state == "loading":
            return ("缓存状态：加载中\n正在抽帧 / 加载缓存…\n"
                    "完成后如果还没保存，图标会变成蓝色")
        if state == "ready":
            return ("缓存状态：未缓存\n图墙已加载，但还没保存缓存\n"
                    "点这里保存（下次打开直接加载）")
        if state == "saved":
            return ("缓存状态：已缓存\n这一份图墙已经保存到缓存\n"
                    "下次打开同一个视频会直接加载")
        return "缓存状态：无\n当前没有可保存的缓存"

    def _tick(self):
        self._angle = (self._angle + 30) % 360
        self.update()

    # ------------------------------------------------------------------ 摆放
    def recenter_in_bar(self):
        """把图标在标签栏高度里上下居中（QTabWidget 默认把它贴在下沿）。"""
        parent = self.parentWidget()
        bar = (parent.tabBar()
               if parent is not None and hasattr(parent, "tabBar") else None)
        if bar is None:
            return
        target_y = bar.y() + max(0, (bar.height() - self.height()) // 2)
        if self.y() != target_y:
            self.move(self.x(), target_y)

    def moveEvent(self, event):                # noqa: N802
        super().moveEvent(event)
        self.recenter_in_bar()

    def resizeEvent(self, event):              # noqa: N802
        super().resizeEvent(event)
        self.recenter_in_bar()

    def showEvent(self, event):                # noqa: N802
        super().showEvent(event)
        self.recenter_in_bar()

    # ------------------------------------------------------------------ 绘制
    def sizeHint(self):                        # noqa: N802
        return QSize(WIDTH, HEIGHT)

    def paintEvent(self, _event):              # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        color = QColor(COLORS[self._state])
        if self._state == "ready" and self.underMouse():
            p.setPen(QPen(QColor(color.red(), color.green(), color.blue(), 180), 1))
            p.setBrush(QColor(color.red(), color.green(), color.blue(), 38))
            p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1,
                                     self.height() - 1), 7, 7)
        scale = min(self.width(), self.height()) / 28.0
        p.translate(self.width() / 2.0, self.height() / 2.0)
        p.scale(scale, scale)
        self._draw_icon(p, color)
        p.end()

    def _draw_icon(self, p: QPainter, color: QColor):
        if self._state == "loading":
            # 旋转的缺口圆环
            pen = QPen(QColor(color.red(), color.green(), color.blue(), 70), 1.8)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(0, 0), 6.0, 6.0)
            pen.setColor(color)
            p.setPen(pen)
            p.drawArc(QRectF(-6.0, -6.0, 12.0, 12.0),
                      int(self._angle * 16), int(250 * 16))
        elif self._state == "ready":
            # 保存：向下箭头 + 托盘
            pen = QPen(color, 1.8)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawLine(QPointF(0, -7.0), QPointF(0, 1.4))
            p.drawPolyline([QPointF(-4.2, -2.8), QPointF(0, 1.6),
                            QPointF(4.2, -2.8)])
            p.drawPolyline([QPointF(-6.2, 5.0), QPointF(-6.2, 6.4),
                            QPointF(6.2, 6.4), QPointF(6.2, 5.0)])
        elif self._state == "saved":
            pen = QPen(color, 2.1)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            p.drawPolyline([QPointF(-6.4, 0.4), QPointF(-1.6, 5.2),
                            QPointF(6.8, -5.2)])
        else:
            # 无：灰色空心圆
            pen = QPen(color, 1.6)
            pen.setCapStyle(Qt.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(0, 0), 4.6, 4.6)

    # ------------------------------------------------------------------ 交互
    def mouseReleaseEvent(self, event):        # noqa: N802
        if (event.button() == Qt.LeftButton
                and self.rect().contains(event.position().toPoint())
                and self._state == "ready"):
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def enterEvent(self, event):               # noqa: N802
        if self._state == "ready":
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):               # noqa: N802
        if self._state == "ready":
            self.update()
        super().leaveEvent(event)
