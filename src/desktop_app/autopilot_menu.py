"""The tray's Autopilot choices follow the session shown on screen."""
from __future__ import annotations

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup
from PyQt6.QtWidgets import QMenu

from desktop_app.themes import apply_theme, set_menu_icon
from jarvis.autopilot.protocol import LEVEL_CONTROL, LEVEL_GUIDE

OFF = "off"


class AutopilotMenu(QObject):
    """Choosing a level requests it. Only the daemon's events change the title and tick."""

    level_requested = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.menu = QMenu()
        apply_theme(self.menu)
        set_menu_icon(self.menu, "eye")
        group = QActionGroup(self.menu)
        group.setExclusive(True)
        self._actions = {}
        # Qt uses the same space for an action's icon and its tick.
        for level, label in (
            (OFF, "Off"),
            (LEVEL_GUIDE, "Guide (shows you how)"),
            (LEVEL_CONTROL, "Control (does it for you)"),
        ):
            action = QAction(label, self.menu)
            action.setCheckable(True)
            action.triggered.connect(lambda checked, choice=level: self._chosen(choice))
            group.addAction(action)
            self.menu.addAction(action)
            self._actions[level] = action
        self.set_state(OFF)

    def set_state(self, level: str = OFF) -> None:
        self._level = level
        self._actions[level].setChecked(True)
        self.menu.setTitle(f"Autopilot: {level.capitalize()}")

    def _chosen(self, level: str) -> None:
        self._actions[self._level].setChecked(True)
        if level != self._level:
            self.level_requested.emit(level)
