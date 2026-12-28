"""The activity log pause item and requests from the desktop.

Choosing an item only asks for the change: the daemon (bundled thread or subprocess over stdin) or,
with no daemon running, the stored settings and database apply it. See
``jarvis/memory/activity_log.spec.md``.
"""
from __future__ import annotations

import json
import threading
from typing import Tuple

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QMessageBox, QWidget

from desktop_app.themes import line_icon
from jarvis.debug import debug_log

_DELETE_QUESTION = ("Delete all recorded activity history?\n\nThis removes every recorded application and "
                    "window title from this PC. It cannot be undone.")


def request_line(action: str) -> str:
    """The stdin line asking a subprocess daemon to ``pause``, ``resume``, ``delete`` or ``stop_sharing``."""
    from jarvis.daemon import ACTIVITY_IPC_PREFIX
    return ACTIVITY_IPC_PREFIX + json.dumps({"action": action})


def configured_state() -> Tuple[bool, bool]:
    """``(enabled, paused)`` from Settings, for the menu and for when no daemon is running."""
    from jarvis.config import load_settings
    cfg = load_settings()
    return cfg.activity_log_enabled, cfg.activity_log_paused


def confirm_delete(parent: QWidget) -> bool:
    answer = QMessageBox.question(parent, "Delete activity history", _DELETE_QUESTION,
                                  QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                  QMessageBox.StandardButton.No)
    return answer == QMessageBox.StandardButton.Yes


def send_request(app, action: str) -> None:
    """Apply ``pause``, ``resume``, ``delete`` or ``stop_sharing`` through whichever daemon the app has, or
    directly. With no daemon, ``stop_sharing`` has nothing to do: the saved setting is read at start."""
    debug_log(f"desktop requested activity log {action}", "desktop")
    try:
        if getattr(app, "is_listening", False) and getattr(app, "is_bundled", False):
            from jarvis import daemon
            call = {"pause": lambda: daemon.set_activity_paused(True),
                    "resume": lambda: daemon.set_activity_paused(False),
                    "delete": daemon.delete_activity_history,
                    "stop_sharing": daemon.stop_activity_cloud_sharing}[action]
            # Deleting touches the database; keep it off the GUI thread.
            threading.Thread(target=call, daemon=True, name="tray-activity").start()
        elif getattr(app, "is_listening", False) and getattr(app, "daemon_process", None) is not None:
            app.daemon_process.stdin.write(request_line(action) + "\n")
            app.daemon_process.stdin.flush()
        elif action == "stop_sharing":
            return
        elif action == "delete":
            from jarvis.memory import activity_runtime
            activity_runtime.delete_history()
        else:
            from jarvis.config import update_config_values
            update_config_values({"activity_log_paused": action == "pause"})
    except Exception as exc:
        debug_log(f"desktop activity request failed: {type(exc).__name__}", "desktop")


class ActivityMenu(QObject):
    """The checkable pause item for the opt-in activity log."""

    pause_toggled = pyqtSignal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.pause_action = QAction(line_icon("pause"), "Pause Activity Log", self)
        self.pause_action.setCheckable(True)
        self.pause_action.toggled.connect(self._show_pause_mark)
        self.pause_action.triggered.connect(self.pause_toggled.emit)
        self.set_state(enabled=False, paused=False)

    def _show_pause_mark(self, paused: bool) -> None:
        self.pause_action.setIcon(line_icon("check", "accent_primary") if paused else line_icon("pause"))

    def set_state(self, *, enabled: bool, paused: bool) -> None:
        self.pause_action.setChecked(paused)
        self.pause_action.setVisible(enabled)

    def refresh_from_settings(self) -> None:
        try:
            enabled, paused = configured_state()
        except Exception as exc:
            debug_log(f"activity menu state unavailable: {type(exc).__name__}", "desktop")
            return
        self.set_state(enabled=enabled, paused=paused)
