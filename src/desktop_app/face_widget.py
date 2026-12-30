"""
Jarvis face window: hosts the reactive orb visual and owns the daemon state channel.

- ``JarvisState`` / ``JarvisStateManager`` / ``get_jarvis_state``: the file-backed
  state the desktop app writes from the daemon's state and the visuals read.
- ``follow_assistant_state``: forwards in-process assistant state changes to the face
  (bundled mode runs the daemon as a thread). In dev mode the daemon is a subprocess and
  its state arrives over stdout instead (``app._face_state_from_line``).
- ``FaceWindow``: the floating window. The visual itself lives in
  ``desktop_app.orb_widget`` (``OrbWidget``). It keeps transparent room round the
  light for the wake swell and glow, and brings a hidden orb back for a spoken conversation.
"""

from __future__ import annotations
import os
import tempfile
import threading
from enum import Enum
from functools import partial
from typing import Callable, Optional

from PyQt6.QtWidgets import QApplication, QMenu
from PyQt6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, pyqtSignal, QObject

from desktop_app import win32_overlay
from desktop_app.themes import apply_theme
from desktop_app.orb_widget import OrbState, orb_colour, orb_state_for
from desktop_app.orb_window import DEFAULT_SIZE, MIN_SIZE, MAX_SIZE, OrbWindow, fit, restored_geometry, screens
from jarvis.config import ORB_COLOURS, _config_path, _load_json, _save_json, update_config_values
from jarvis.debug import debug_log


class JarvisState(Enum):
    """Overall Jarvis state for face animation."""
    ASLEEP = "asleep"          # Daemon not started yet
    IDLE = "idle"              # Awake and ready, waiting for wake word
    LISTENING = "listening"    # Actively listening (collecting or hot window)
    THINKING = "thinking"      # Processing query
    SPEAKING = "speaking"      # Speaking response
    DICTATING = "dictating"    # Hold-to-dictate recording active
    DICTATION_PROCESSING = "dictation_processing"  # Transcribing & pasting captured dictation


# Global Jarvis state - allows daemon to signal overall state to face widget
# Uses a file-based approach to work across processes (dev mode runs daemon as subprocess)
def _get_jarvis_state_file() -> str:
    """Get the path to the Jarvis state file."""
    return os.path.join(tempfile.gettempdir(), "jarvis_state")


class JarvisStateManager(QObject):
    """Global singleton for Jarvis state management.

    Uses a file-based approach to communicate across processes:
    - In dev mode, daemon runs as subprocess (different process)
    - In bundled mode, daemon runs as QThread (same process)
    - File-based state works in both cases

    Note: Singleton pattern uses module-level instance instead of __new__
    because PyQt6 QObject doesn't support __new__ override properly.
    """
    state_changed = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self._state = JarvisState.ASLEEP  # Start asleep
        self._state_lock = threading.Lock()
        self._state_file = _get_jarvis_state_file()
        # Always start fresh in ASLEEP state on app launch
        # (state file is for cross-process communication during a session,
        # not for persisting state across app restarts)
        self._write_state(JarvisState.ASLEEP)

    @property
    def state(self) -> JarvisState:
        """Read current state (checks file for cross-process communication)."""
        # First check file (for cross-process), then fall back to memory
        try:
            if os.path.exists(self._state_file):
                with open(self._state_file, 'r') as f:
                    content = f.read().strip()
                    return JarvisState(content)
        except (ValueError, OSError):
            # Invalid content or read error - fall back to in-memory state
            pass

        with self._state_lock:
            return self._state

    def _write_state(self, state: JarvisState) -> None:
        """Write state to file for cross-process communication."""
        try:
            with open(self._state_file, 'w') as f:
                f.write(state.value)
        except OSError:
            # File write failed - state won't be shared across processes
            pass

    def set_state(self, state: JarvisState) -> None:
        """Set the Jarvis state (thread-safe, cross-process)."""
        with self._state_lock:
            self._state = state

        # Write to file for cross-process communication
        self._write_state(state)

        # Emit signal for same-process listeners
        try:
            self.state_changed.emit(state.value)
        except RuntimeError:
            # If Qt event loop isn't running, just update the flag
            pass


# Module-level singleton instance
_jarvis_state_instance: Optional[JarvisStateManager] = None
_jarvis_state_lock = threading.Lock()


def get_jarvis_state() -> JarvisStateManager:
    """Get the global Jarvis state singleton."""
    global _jarvis_state_instance
    with _jarvis_state_lock:
        if _jarvis_state_instance is None:
            _jarvis_state_instance = JarvisStateManager()
        return _jarvis_state_instance


def follow_assistant_state() -> Callable[[], None]:
    """Show every assistant state change of a daemon running in this process on the face.

    Returns a function that stops following. Once it returns, no further state reaches the face,
    even from a change that another thread was already announcing."""
    import threading

    from jarvis import assistant_state

    lock = threading.Lock()
    following = [True]

    def forward(state) -> None:
        with lock:
            if following[0]:
                get_jarvis_state().set_state(JarvisState(state.value))

    unsubscribe = assistant_state.subscribe(forward)

    def stop() -> None:
        unsubscribe()
        with lock:
            following[0] = False

    return stop


# Only a spoken request sets these from idle. An instant command goes straight to thinking.
_WAKES = frozenset({JarvisState.LISTENING.value, JarvisState.THINKING.value})
_CONVERSATION = frozenset({OrbState.LISTENING, OrbState.THINKING, OrbState.SPEAKING})


class FaceWindow(OrbWindow):
    """The interactive desktop light. Geometry and visibility are local to this installation.

    The saved size and place are those of the light's box (``orb_rect``); the window round it is larger.
    """

    ROOM = 0.3                    # transparent space round the box for the swell and glow, as a share of its size
    SUMMON_TIMEOUT_MS = 120_000   # a hidden orb brought back never stays up longer on an unchanging state

    open_chat = pyqtSignal()
    visibility_changed = pyqtSignal(bool)
    options_changed = pyqtSignal()

    def __init__(self, parent=None):
        self._path = _config_path().with_name("orb-window.json")
        self._saved = _load_json(self._path)
        self.launch_visible = self._saved.get("visible") is not False
        self._top = self._saved.get("on_top") is not False
        # Create the state channel on the GUI thread even when starting hidden.
        state = get_jarvis_state()
        super().__init__(parent, on_top=self._top, state_manager=state)
        self.setWindowTitle("Jarvis")
        self._pinch_size = DEFAULT_SIZE
        self.orb.swells = True
        self.orb.drag_origin = lambda: self.orb_rect().topLeft()
        self._summoned = False      # shown only for the conversation in progress, never saved
        self._heard = orb_state_for(state.state.value)
        self._summon_timer = QTimer(self)
        self._summon_timer.setSingleShot(True)
        self._summon_timer.timeout.connect(self._dismiss)
        self._restore()
        state.state_changed.connect(self._on_assistant_state)
        self.orb.dragged.connect(self.move_orb)
        self.orb.dropped.connect(self._settle)
        self.grabGesture(Qt.GestureType.PinchGesture)
        self._menu = QMenu("Orb Options", self)
        apply_theme(self._menu)
        self._menu.aboutToShow.connect(self._populate)
        for screen in QApplication.screens():
            self._watch(screen)
        app = QApplication.instance()
        self.orb.installEventFilter(self)
        app.screenAdded.connect(self._watch)
        app.screenRemoved.connect(self._restore)

    def _watch(self, screen):
        screen.availableGeometryChanged.connect(self._restore)
        screen.logicalDotsPerInchChanged.connect(self._restore)

    def orb_rect(self) -> QRect:
        """The light's box on the desktop."""
        return self.orb.box_rect().toRect().translated(self.pos())

    @property
    def orb_size(self) -> int:
        return self.orb_rect().width()

    def move_orb(self, top_left: QPoint) -> None:
        self.move(top_left - self.orb.box_rect().toRect().topLeft())

    def _place(self, box: QRect) -> None:
        """Put the light's box at ``box``, with room round it where the screen has some."""
        pad = round(box.width() * self.ROOM)
        window = box.adjusted(-pad, -pad, pad, pad)
        screen = QApplication.screenAt(box.center()) or QApplication.primaryScreen()
        if screen is not None:
            window = window.intersected(screen.availableGeometry()).united(box)
        self.orb.set_box(box.translated(-window.topLeft()))
        self.setFixedSize(window.size())
        self.move(window.topLeft())

    def _restore(self):
        rect = restored_geometry(self._saved, screens())
        self._place(rect)
        self._zoom = float(rect.width())

    def _settle(self):
        current = self.orb_rect()
        screen = QApplication.screenAt(current.center()) or self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        rect = fit(current, area)
        self._place(rect)
        self._saved.update(
            screen=screen.name(), size=rect.width(),
            x=(rect.x() - area.x()) / max(1, area.width() - rect.width()),
            y=(rect.y() - area.y()) / max(1, area.height() - rect.height()),
        )
        self._save()
        self.options_changed.emit()

    def _save(self):
        self._saved.update(on_top=self._top, visible=self.launch_visible)
        if not _save_json(self._path, self._saved):
            debug_log("could not save orb placement", "desktop")

    def showEvent(self, event):
        self._restore()
        super().showEvent(event)
        self.visibility_changed.emit(True)
        if not self._summoned and not self.launch_visible:
            self.launch_visible = True
            self._save()

    def show(self):
        """A show somebody asked for stays, also after a conversation that had brought the orb up."""
        if self._summoned:
            self._end_summon()
            self.launch_visible = True
            self._save()
        super().show()

    def _on_assistant_state(self, value: str) -> None:
        """Bring a hidden orb back for a spoken conversation, from the wake word until it ends."""
        state = orb_state_for(value)
        previous, self._heard = self._heard, state
        if state is previous:
            return
        if self._summoned:
            if state in _CONVERSATION:
                self._summon_timer.start(self.SUMMON_TIMEOUT_MS)
            else:
                self._dismiss()
        elif (previous is OrbState.IDLE and value in _WAKES
              and not self.launch_visible and not self.isVisible()):
            self._summon()

    def _summon(self) -> None:
        if self._full_screen_app_in_the_way():
            debug_log("hidden orb stays away: a full-screen app covers its screen", "desktop")
            return
        self._summoned = True
        self._summon_timer.start(self.SUMMON_TIMEOUT_MS)
        self.orb.model.rest()       # so that it is seen to wake as it appears
        super().show()
        self.raise_()
        debug_log("hidden orb shown for the conversation", "desktop")

    def _end_summon(self) -> None:
        self._summoned = False
        self._summon_timer.stop()

    def _dismiss(self) -> None:
        if self._summoned:
            self._end_summon()
            super().hide()
            debug_log("hidden orb put away again", "desktop")

    def _full_screen_app_in_the_way(self) -> bool:
        centre = restored_geometry(self._saved, screens()).center()
        screen = QApplication.screenAt(centre) or QApplication.primaryScreen()
        if screen is None:
            return False
        area = screen.geometry()
        return win32_overlay.fullscreen_covers(area.x(), area.y(), area.width(), area.height(),
                                               screen.devicePixelRatio())

    def hideEvent(self, event):
        super().hideEvent(event)
        self.visibility_changed.emit(False)

    def hide(self):
        # Only an explicit Hide changes the preference. Qt closes tools when quitting
        # and temporarily hides them when changing the always-on-top flag.
        self._end_summon()
        self.launch_visible = False
        self._settle()
        super().hide()

    def set_size(self, size: float):
        self._zoom = min(MAX_SIZE, max(MIN_SIZE, size))
        side = round(self._zoom)
        current = self.orb_rect()
        if side == current.width():
            return
        rect = QRect(0, 0, side, side)
        rect.moveTopLeft(current.center() - rect.center())
        self._place(rect)
        self._settle()

    def eventFilter(self, watched, event):
        if watched is self.orb and event.type() == QEvent.Type.Wheel:
            self.wheelEvent(event)
            return True
        return False

    def wheelEvent(self, event):
        delta = event.pixelDelta().y() or event.angleDelta().y() / 5
        self.set_size(self._zoom + delta / 3)
        event.accept()

    def event(self, event):
        if event.type() == QEvent.Type.NativeGesture and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
            self.set_size(self._zoom * (1 + event.value()))
            return True
        if event.type() == QEvent.Type.Gesture:
            pinch = event.gesture(Qt.GestureType.PinchGesture)
            if pinch:
                if pinch.state() == Qt.GestureState.GestureStarted:
                    self._pinch_size = self.orb_size
                self.set_size(self._pinch_size * pinch.totalScaleFactor())
                event.accept(pinch)
                return True
        return super().event(event)

    @property
    def on_top(self):
        return self._top

    def set_on_top(self, checked):
        visible = self.isVisible()
        self._top = checked
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        if visible:
            super().show()          # the same showing as before: a temporary one stays temporary
        self._save()
        self.options_changed.emit()

    def _set_colour(self, name):
        if update_config_values({"orb_colour": name}):
            orb_colour().reload()

    def _populate(self):
        menu = self._menu
        menu.clear()
        menu.addAction("Open Chat", self.open_chat.emit)
        colours = menu.addMenu("Colour")
        for name in ORB_COLOURS:
            action = colours.addAction(name.title(), partial(self._set_colour, name))
            action.setCheckable(True)
            action.setChecked(name == orb_colour().name)
        sizes = menu.addMenu("Size")
        for size in sorted({MIN_SIZE, 96, DEFAULT_SIZE, 160, 192, 240, MAX_SIZE, self.orb_size}):
            action = sizes.addAction(f"{size} px", partial(self.set_size, size))
            action.setCheckable(True)
            action.setChecked(size == self.orb_size)
        top = menu.addAction("Always on Top")
        top.setCheckable(True)
        top.setChecked(self._top)
        top.triggered.connect(self.set_on_top)
        menu.addAction("Hide" if self.isVisible() else "Show", self.hide if self.isVisible() else self.show)

    def options_menu(self):
        self._populate()
        return self._menu

    def contextMenuEvent(self, event):
        self._menu.popup(event.globalPos())

    def set_state_override(self, state: Optional[OrbState]) -> None:
        self.orb.set_state_override(state)

    def daemon_status(self, status: str):
        if status not in ("ready", "recovered"):
            self._dismiss()         # there is no conversation left to show
        if status == "ready":
            self.orb.listener_ready()
        elif status == "recovered":
            self.orb.clear_error()
        else:
            self.set_state_override({"crashed": OrbState.ERROR, "unavailable": OrbState.ERROR,
                                     "starting": OrbState.STARTING, "stopping": OrbState.MUTED,
                                     "stopped": OrbState.MUTED}.get(status))
