"""Shared transparent host and screen placement for the floating voice orb."""
from __future__ import annotations

import sys

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from desktop_app.orb_widget import OrbWidget

DEFAULT_SIZE = 128
MIN_SIZE = 80
MAX_SIZE = 280


def screens() -> dict[str, QRect]:
    """Available areas in logical pixels, primary first."""
    primary = QApplication.primaryScreen()
    if primary is None:
        return {}
    return {screen.name(): screen.availableGeometry() for screen in [primary, *QApplication.screens()]}


def fit(rect: QRect, area: QRect) -> QRect:
    side = min(rect.width(), area.width(), area.height())
    x = min(max(rect.x(), area.x()), area.right() + 1 - side)
    y = min(max(rect.y(), area.y()), area.bottom() + 1 - side)
    return QRect(x, y, side, side)


def restored_geometry(saved: dict, areas: dict[str, QRect]) -> QRect:
    """Restore fractions of the available travel, so an edge stays an edge at any DPI."""
    size = saved.get("size")
    if type(size) is not int or not MIN_SIZE <= size <= MAX_SIZE:
        size = DEFAULT_SIZE
    if not areas:
        return QRect(0, 0, size, size)
    screen = saved.get("screen")
    primary = next(iter(areas.values()))
    area = areas.get(screen, primary) if isinstance(screen, str) else primary
    x, y = saved.get("x"), saved.get("y")
    if all(type(v) in (int, float) and 0 <= v <= 1 for v in (x, y)):
        left = area.x() + round(x * (area.width() - size))
        top = area.y() + round(y * (area.height() - size))
    else:
        left = area.right() + 1 - size - 20
        top = area.y() + (area.height() - size) // 2
    return fit(QRect(left, top, size, size), area)


class OrbWindow(QWidget):
    """A non-activating tool window, visible also when macOS deactivates Jarvis."""

    def __init__(self, parent=None, *, on_top=True, state_manager=None):
        flags = (Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                 Qt.WindowType.WindowDoesNotAcceptFocus | Qt.WindowType.NoDropShadowWindowHint)
        if on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        super().__init__(parent, flags)
        self.setObjectName("voiceOrb")
        for attr in (Qt.WidgetAttribute.WA_TranslucentBackground,
                     Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow,
                     Qt.WidgetAttribute.WA_ShowWithoutActivating):
            self.setAttribute(attr)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.orb = OrbWidget(self, state_manager=state_manager)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.orb)
        self.orb.state_changed.connect(self._describe)
        self._describe(self.orb.accessibleName())

    def _describe(self, state: str):
        self.setToolTip(state)
        self.setAccessibleName(state)

    def showEvent(self, event):
        super().showEvent(event)
        if sys.platform == "win32" and QApplication.platformName() == "windows":
            from desktop_app.win32_overlay import make_never_activate
            make_never_activate(int(self.winId()))
