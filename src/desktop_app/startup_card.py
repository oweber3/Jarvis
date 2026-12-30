"""The start-up card: a small notice above the taskbar that says how far Jarvis has got.

It never takes the focus, a click dismisses it, and it leaves by itself once Jarvis is ready.
See ``desktop_app.spec.md``, Start-up card.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from PyQt6.QtCore import QRect, QRectF, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import QApplication, QWidget

from desktop_app.themes import HUD_COLORS
from jarvis.debug import debug_log
from jarvis.desktop_events import DesktopEvent

WIDTH, HEIGHT = 348, 84
MARGIN = 16
FRAME_MS = 33
READY_SEC = 1.8      # how long "ready" stays
PROBLEM_SEC = 12.0   # how long a problem stays
FADE_SEC = 0.25
SLOW_SEC = 12.0      # after this long the card says that it is still working

_ICONS = Path(__file__).parent / "desktop_assets"
_PROBLEMS = {
    DesktopEvent.MICROPHONE_UNAVAILABLE: "The microphone is not available",
    DesktopEvent.SPEECH_UNAVAILABLE: "Speech recognition could not start",
    DesktopEvent.LISTENER_EXITED: "Listening stopped",
}


def _wake_word() -> str:
    from jarvis.config import read_config_file
    word = read_config_file().get("wake_word")
    return word.strip().capitalize() if isinstance(word, str) and word.strip() else "Jarvis"


class StartupCard(QWidget):
    """Shows one start of Jarvis. ``on_event`` moves it on; the rest is time passing."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, *, still: Optional[bool] = None):
        super().__init__(None, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(WIDTH, HEIGHT)
        if still is None:
            from desktop_app.win32_overlay import client_area_animations_enabled
            still = not client_area_animations_enabled()
        self._still = still
        self._clock = clock
        self._dismissed = False
        self._on_hearing: Optional[Callable[[], None]] = None
        self._followed: Sequence[DesktopEvent] = ()
        self._icon = QPixmap()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.tick)
        self._begin()
        self._place()

    def _begin(self) -> None:
        self._stage, self._since, self._progress = "starting", self._clock(), 0.04
        self.setWindowOpacity(1.0)
        self._timer.start(500 if self._still else FRAME_MS)
        self._say("Starting Jarvis", "Turning on the microphone", "icon_idle_128.png")

    def restart(self) -> None:
        """Jarvis was stopped for setup and starts again."""
        if self._dismissed:
            return
        self._followed = ()
        self._begin()
        self.show()

    # ---- what it says ----

    @property
    def stage(self) -> str:
        """``starting``, ``hearing``, ``ready`` or ``problem``."""
        return self._stage

    @property
    def title(self) -> str:
        return self._title

    @property
    def detail(self) -> str:
        return self._detail

    @property
    def progress(self) -> float:
        return self._progress

    def _say(self, title: str, detail: str, icon: Optional[str] = None) -> None:
        self._title, self._detail = title, detail
        if icon:
            self._icon = QPixmap(str(_ICONS / icon))
        self.setWindowTitle(title)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        self.update()

    def set_status(self, text: str) -> None:
        """What start-up is busy with, until Jarvis can hear."""
        if self._stage == "starting":
            self._say(self._title, text)

    def follow(self, milestones: Sequence[DesktopEvent]) -> None:
        """Take over a growing list of milestones, until the tray passes events on itself."""
        self._followed = milestones

    def on_event(self, event: DesktopEvent) -> None:
        if event == DesktopEvent.LISTENER_HEARING and self._stage == "starting":
            self._enter("hearing")
            self._say("Go ahead, I'm listening", f"Say “{_wake_word()}”. The first answer takes a moment.",
                      "icon_listening_128.png")
            self._release_hearing()
        elif event == DesktopEvent.LISTENER_READY and self._stage != "ready":
            self._enter("ready")
            self._say("Jarvis is ready", f"Say “{_wake_word()}” to begin", "icon_listening_128.png")
            self._release_hearing()
        elif event in _PROBLEMS:
            self.problem(_PROBLEMS[event])

    def problem(self, title: str) -> None:
        self._enter("problem")
        self._say(title, "Open Help > Logs from the Jarvis tray icon", "icon_idle_128.png")
        self._release_hearing()

    def when_hearing(self, act: Callable[[], None], within_ms: int) -> None:
        """Run ``act`` once Jarvis can hear, or after ``within_ms`` if that takes longer."""
        if self._stage != "starting":
            act()
            return
        self._on_hearing = act
        QTimer.singleShot(within_ms, self._release_hearing)

    def _release_hearing(self) -> None:
        act, self._on_hearing = self._on_hearing, None
        if act is not None:
            QTimer.singleShot(0, act)  # after this stage has been painted

    def _enter(self, stage: str) -> None:
        self._stage, self._since = stage, self._clock()
        debug_log(f"start-up card: {stage}", "startup")

    # ---- time passing ----

    def tick(self) -> None:
        if self._stage == "starting":
            for event in tuple(self._followed):
                self.on_event(event)
        elapsed = self._clock() - self._since
        if self._stage in ("starting", "hearing"):
            low, high = (0.04, 0.45) if self._stage == "starting" else (0.5, 0.95)
            # Nothing reports a percentage, so the bar closes in on the next stage and never claims it.
            self._progress = max(self._progress, low + (high - low) * (elapsed / (elapsed + 2.0)))
            if elapsed >= SLOW_SEC and self._title != "Still getting ready":
                self._say("Still getting ready", "This is taking longer than usual")
        else:
            self._progress = 1.0
            stay = READY_SEC if self._stage == "ready" else PROBLEM_SEC
            if elapsed >= stay:
                fade = 1.0 if self._still else (elapsed - stay) / FADE_SEC
                if fade >= 1.0:
                    self.close()
                    return
                self.setWindowOpacity(1.0 - fade)
        self.update()

    def mousePressEvent(self, _event) -> None:
        self._dismissed = True
        self.close()

    def closeEvent(self, event) -> None:
        self._timer.stop()
        self._release_hearing()
        event.accept()

    def setVisible(self, visible: bool) -> None:
        """A card the person dismissed, or that has finished, stays away."""
        super().setVisible(visible and not self._dismissed and self._timer.isActive())

    # ---- drawing ----

    def _place(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(area.right() + 1 - WIDTH - MARGIN, area.bottom() + 1 - HEIGHT - MARGIN)

    def keep_clear_of(self, other: QRect) -> None:
        """Move to the left of ``other``, such as an orb that lives in the same corner."""
        if self.geometry().intersects(other):
            self.move(max(0, other.left() - WIDTH - MARGIN), self.y())

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        painter.setPen(QPen(QColor(HUD_COLORS["control_border"]), 1))
        painter.setBrush(QColor(HUD_COLORS["bg_card"]))
        painter.drawRoundedRect(QRectF(0.5, 0.5, WIDTH - 1, HEIGHT - 1), 12, 12)
        painter.drawPixmap(QRectF(16, 18, 40, 40), self._icon, QRectF(self._icon.rect()))
        text = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        for words, top, size, weight, colour in (
            (self._title, 16, 15, QFont.Weight.DemiBold, "text_primary"),
            (self._detail, 38, 12, QFont.Weight.Normal, "text_secondary"),
        ):
            font = QFont("Segoe UI")
            font.setPixelSize(size)
            font.setWeight(weight)
            painter.setFont(font)
            painter.setPen(QColor(HUD_COLORS[colour]))
            painter.drawText(QRectF(70, top, WIDTH - 84, 22), text, words)
        if self._stage == "problem":
            return
        bar = QRectF(70, 67, WIDTH - 86, 3)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(HUD_COLORS["bg_hover"]))
        painter.drawRoundedRect(bar, 1.5, 1.5)
        bar.setWidth(bar.width() * self._progress)
        painter.setBrush(QColor(HUD_COLORS["success" if self._stage == "ready" else "text_primary"]))
        painter.drawRoundedRect(bar, 1.5, 1.5)
