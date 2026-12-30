"""Translucent, context-independent voice orb and the level source it follows."""
from __future__ import annotations

import math
import subprocess
import sys
import threading
import time as _time
from typing import Optional

from PyQt6.QtCore import QObject, QPoint, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QConicalGradient, QPainter, QPen, QRadialGradient
from PyQt6.QtWidgets import QApplication, QWidget

from desktop_app.orb_light import (
    MAX_SCALE, OrbModel, OrbState, PALETTES, _clamp01, palette_for,
)
from desktop_app.orb_renderer import Renderer
from jarvis import voice_levels
from jarvis.config import configured_orb_colour
from jarvis.debug import debug_log


_JARVIS_TO_ORB = {
    "asleep": OrbState.OFFLINE,
    "idle": OrbState.IDLE,
    "listening": OrbState.LISTENING,
    "thinking": OrbState.THINKING,
    "speaking": OrbState.SPEAKING,
    "dictating": OrbState.DICTATING,
    "dictation_processing": OrbState.THINKING,
}


def orb_state_for(jarvis_state_value: str) -> OrbState:
    """Map a ``JarvisState`` value to an orb state (unknown values read as offline)."""
    return _JARVIS_TO_ORB.get(jarvis_state_value, OrbState.OFFLINE)


class AudioLevelSource:
    """Thread-safe holder of the most recent audio level (0..1).

    Producers call ``push`` from any thread (mic frames, TTS playback
    callback); the orb calls ``current``. Levels older than ``max_age_s``
    count as absent so a stalled producer never freezes the orb.
    """

    def __init__(self, max_age_s: float = 0.3):
        self._max_age_s = max_age_s
        self._lock = threading.Lock()
        self._level = 0.0
        self._stamp: Optional[float] = None

    def push(self, level: float, now: Optional[float] = None) -> None:
        stamp = _time.monotonic() if now is None else now
        with self._lock:
            self._level = min(1.0, max(0.0, float(level)))
            self._stamp = stamp

    def current(self, now: Optional[float] = None) -> Optional[float]:
        now = _time.monotonic() if now is None else now
        with self._lock:
            if self._stamp is None or now - self._stamp > self._max_age_s:
                return None
            return self._level


class SharedVoiceLevel:
    """The live level the daemon shares, from any process: Jarvis's voice while it plays, otherwise the microphone."""

    def current(self) -> Optional[float]:
        return voice_levels.current()


def shared_voice_level() -> SharedVoiceLevel:
    """The level source the orb reads by default."""
    return SharedVoiceLevel()


def _with_alpha(colour, alpha: float) -> QColor:
    c = QColor(colour)
    c.setAlphaF(_clamp01(alpha))
    return c


class OrbColour(QObject):
    """One choice for all desktop lights. No file access in a paint event."""

    changed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.name = configured_orb_colour()

    def reload(self):
        name = configured_orb_colour()
        if self.name != name:
            self.name = name
            debug_log("orb colour changed", "desktop")
            self.changed.emit()


def orb_colour() -> OrbColour:
    """Keep the signal and its connections within the QApplication lifetime."""
    app = QApplication.instance()
    if app is None:
        return OrbColour()
    if not hasattr(app, "_orb_colour"):
        app._orb_colour = OrbColour()
    return app._orb_colour


def state_colours(state: OrbState, colour: str | None = None) -> tuple[str, str]:
    """Two tones from the same variant for the pointer ring."""
    tones = PALETTES[palette_for(state, colour or orb_colour().name)]
    base, light, shade = (QColor.fromRgbF(*rgb).name() for rgb in tones)
    if state == OrbState.THINKING:
        return shade, light
    if state == OrbState.SPEAKING:
        return light, base
    return base, light


# The floating orb's own light, as shares of the resting box's side.
_LIGHT_RADIUS = 0.455      # the circle and the glow that shows: what must stay inside the widget
_CIRCLE_RADIUS = 0.41      # where the wake ring leaves the light
_RING_REACH = 0.74         # as far as the ring travels when there is room
_ARC_RADIUS = 0.465        # the thinking arc, just clear of the circle
_ARC_WIDTH = 0.036
_ARC_SPAN_DEG = 250
_ARC_TURN_S = 1.3


def prefers_reduced_motion() -> bool:
    """Read the platform's animation preference when opening a window."""
    try:
        if sys.platform == "win32":
            import ctypes
            enabled = ctypes.c_int()
            if ctypes.WinDLL("user32").SystemParametersInfoW(0x1042, 0, ctypes.byref(enabled), 0):
                return not enabled.value  # SPI_GETCLIENTAREAANIMATION
        elif sys.platform == "darwin":
            result = subprocess.run(
                ["/usr/bin/defaults", "read", "com.apple.universalaccess", "reduceMotion"],
                capture_output=True, timeout=0.3,
            )
            return result.stdout.strip() == b"1"
    except (OSError, subprocess.TimeoutExpired):
        debug_log("orb animation preference unavailable", "desktop")
    return False


class OrbWidget(QWidget):
    """Paint a small straight-alpha image into Qt's transparent backing store."""

    clicked = pyqtSignal()
    dragged = pyqtSignal(QPoint)
    dropped = pyqtSignal()
    state_changed = pyqtSignal(str)
    ACTIVE_INTERVAL_MS = 33
    POP_INTERVAL_MS = 16      # the wake swell and ring are quick, so they get twice the frames
    RESTING_INTERVAL_MS = 125
    STATE_POLL_S = 0.1

    def __init__(self, parent=None, audio_source=None, state_manager=None, *, reduced_motion=None):
        super().__init__(parent)
        self.setObjectName("voiceOrb")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.model = OrbModel()
        self.renderer = Renderer()
        self.orb_state = OrbState.OFFLINE
        self._override = None
        self._awaiting_idle = False
        self._audio = audio_source if audio_source is not None else shared_voice_level()
        self._state_manager = state_manager
        self._following = False
        self._since_poll = self.STATE_POLL_S
        self._reduced = reduced_motion
        self._still = bool(reduced_motion)
        self._press = None
        self._dragging = False
        # A host that leaves room round the light turns this on: it then grows while listening, sends out
        # one ring on a wake and shows an arc while thinking.
        self.swells = False
        self._box: Optional[QRect] = None
        self._ring_drawn = False
        self.drag_origin = lambda: self.window().pos()
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._on_timer)
        orb_colour().changed.connect(self.update)
        self._name_state()

    def _name_state(self):
        label = f"Jarvis, {self.orb_state.value}"
        self.setAccessibleName(label)
        self.setToolTip(label)
        self.state_changed.emit(label)

    def set_state_override(self, state: OrbState | None) -> None:
        self._awaiting_idle = False
        self._override = state
        self._state_event()

    def clear_error(self) -> None:
        if self._override == OrbState.ERROR:
            self.set_state_override(None)

    def listener_ready(self) -> None:
        self._override = None
        self._awaiting_idle = True
        self.model.listener_ready(still=self._still or not self.isVisible())
        self._state_event()

    def set_box(self, box: Optional[QRect]) -> None:
        """Where in the widget the resting light sits; ``None`` centres it and fills the widget."""
        self._box = box
        self.update()

    def box_rect(self) -> QRectF:
        if self._box is not None:
            return QRectF(self._box)
        side = min(self.width(), self.height())
        return QRectF((self.width() - side) / 2, (self.height() - side) / 2, side, side)

    def _room(self) -> float:
        """How far light can reach from its centre in every direction before the widget ends."""
        centre = self.box_rect().center()
        return min(centre.x(), centre.y(), self.width() - centre.x(), self.height() - centre.y())

    def _light_scale(self) -> float:
        side = self.box_rect().width()
        if not self.swells or side < 1:
            return 1.0
        return min(self.model.scale, max(1.0, self._room() / (_LIGHT_RADIUS * side)))

    def is_animating(self) -> bool:
        return self._timer.isActive()

    def frame_interval_ms(self) -> int:
        return self._timer.interval()

    def _state_event(self) -> None:
        self._since_poll = self.STATE_POLL_S
        if self.isVisible():
            self.tick(0)

    def _read_state(self):
        if self._override is not None:
            return self._override
        try:
            if self._state_manager is None:
                from desktop_app.face_widget import get_jarvis_state
                self._state_manager = get_jarvis_state()
            if not self._following and hasattr(self._state_manager, "state_changed"):
                self._state_manager.state_changed.connect(self._state_event)
                self._following = True
            state = self._state_manager.state.value
            # LISTENER_READY can reach the GUI just before the first idle state.
            if self._awaiting_idle and state == "asleep":
                return OrbState.IDLE
            self._awaiting_idle = False
            return orb_state_for(state)
        except (OSError, ValueError, AttributeError):
            return OrbState.OFFLINE

    def tick(self, dt: float) -> None:
        self._since_poll += dt
        if self._since_poll >= self.STATE_POLL_S:
            self._since_poll = 0.0
            previous = self.orb_state
            self.orb_state = self._read_state()
            if previous != self.orb_state:
                debug_log(f"orb state: {self.orb_state.value}", "desktop")
                self._name_state()
        state = self.orb_state
        follows_voice = state in (OrbState.LISTENING, OrbState.DICTATING, OrbState.SPEAKING)
        level = self._audio.current() if follows_voice and not self._still else None
        self.model.step(dt, state, level, still=self._still)
        if self._still or state in (OrbState.OFFLINE, OrbState.MUTED):
            self._timer.stop()
        elif self.isVisible():
            model = self.model
            if self.swells and model.popping:
                interval = self.POP_INTERVAL_MS
            elif state == OrbState.IDLE and not model.blooming and not (self.swells and model.settling):
                interval = self.RESTING_INTERVAL_MS
            else:
                interval = self.ACTIVE_INTERVAL_MS
            if not self._timer.isActive() or interval != self._timer.interval():
                self._last_tick = _time.monotonic()
                self._timer.start(interval)
        self._repaint()

    def _repaint(self) -> None:
        """Only the light's surroundings, unless a ring is on screen or has just left it."""
        ring = self.swells and self.model.ring is not None
        if ring or self._ring_drawn:
            self.update()
        else:
            box = self.box_rect()
            margin = box.width() * 0.1
            self.update(box.adjusted(-margin, -margin, margin, margin).toAlignedRect())
        self._ring_drawn = ring

    def showEvent(self, event):
        super().showEvent(event)
        self._still = prefers_reduced_motion() if self._reduced is None else self._reduced
        self._state_event()

    def hideEvent(self, event):
        self._timer.stop()
        if self.model.blooming:
            self.model.step(0, OrbState.IDLE, None, still=True)
        self.model.end_pop()        # a wake is never replayed to someone who did not see it happen
        self._press = None
        self.renderer.close()
        super().hideEvent(event)

    def _on_timer(self):
        now = _time.monotonic()
        dt = now - self._last_tick
        self._last_tick = now
        self.tick(dt)

    def _hit(self, event):
        box = self.box_rect()
        delta = event.position() - box.center()
        radius = 0.465 * box.width() * self._light_scale()
        return delta.x()**2 + delta.y()**2 <= radius**2

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._hit(event):
            self._press = event.globalPosition().toPoint()
            self._origin = self.drag_origin()
            self._dragging = False
            event.accept()
        else:
            super().mousePressEvent(event)

    def _move(self, event):
        delta = event.globalPosition().toPoint() - self._press
        if self._dragging or delta.manhattanLength() >= QApplication.startDragDistance():
            self._dragging = True
            self.dragged.emit(self._origin + delta)

    def mouseMoveEvent(self, event):
        if self._press is not None:
            self._move(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press is not None:
            self._move(event)
            self._press = None
            if self._dragging:
                self.dropped.emit()
            elif self._hit(event):
                self.clicked.emit()

    def paintEvent(self, event):
        box = self.box_rect()
        side = box.width()
        if side < 1:
            return
        scale = self._light_scale()
        # A grown light is rendered at one larger size and scaled down, not reallocated every frame.
        detail = 1.0 if scale == 1.0 else MAX_SCALE
        size = max(1, round(side * detail * self.devicePixelRatioF()))
        colour = palette_for(self.orb_state, orb_colour().name)
        image = self.renderer.draw(self.model.frame(), size, colour)
        target = QRectF(0, 0, side * scale, side * scale)
        target.moveCenter(box.center())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(target, image)
        if self.swells:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            tone = QColor.fromRgbF(*PALETTES[colour][0])
            self._paint_arc(painter, side, scale, tone)
            self._paint_ring(painter, side, scale, tone)
        painter.end()

    def _paint_arc(self, painter: QPainter, side: float, scale: float, tone: QColor) -> None:
        """A turning, fading arc: thinking is plain even in a still picture."""
        strength = self.model.arc
        if strength <= 0.0:
            return
        width = max(2.0, side * _ARC_WIDTH)
        radius = min(side * _ARC_RADIUS * scale, self._room() - width / 2)
        centre = self.box_rect().center()
        head = 90 - 360 * (self.model.time / _ARC_TURN_S % 1)      # clockwise from the top
        lead = 360 * width / (2 * math.pi * radius)                # the round cap ahead of the head
        fade = QConicalGradient(centre, head - lead)
        for at, alpha in ((0.0, 1.0), (lead / 360, 1.0), ((lead + _ARC_SPAN_DEG) / 360, 0.0), (1.0, 0.0)):
            fade.setColorAt(at, _with_alpha(tone, alpha * strength))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(fade, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        rect = QRectF(centre.x() - radius, centre.y() - radius, 2 * radius, 2 * radius)
        painter.drawArc(rect, round(head * 16), _ARC_SPAN_DEG * 16)

    def _paint_ring(self, painter: QPainter, side: float, scale: float, tone: QColor) -> None:
        """The wake's one ring of light, leaving the orb and fading. It never reaches the widget's edge."""
        progress = self.model.ring
        if progress is None:
            return
        half = side * (0.065 - 0.025 * progress)
        start = side * _CIRCLE_RADIUS * scale
        end = min(side * _RING_REACH, self._room() - half - 1)
        if end - start < side * 0.02:
            return
        radius = start + (end - start) * (1 - (1 - progress) ** 2.2)
        alpha = (1 - progress) ** 0.9
        outer = radius + half
        light = QRadialGradient(self.box_rect().center(), outer)
        for at, share in ((0.0, 0.0), ((radius - half) / outer, 0.0), ((radius - half / 4) / outer, 1.0),
                          ((radius + half / 4) / outer, 1.0), (1.0, 0.0)):
            light.setColorAt(at, _with_alpha(tone, alpha * share))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(light)
        painter.drawEllipse(self.box_rect().center(), outer, outer)
