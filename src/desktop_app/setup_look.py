"""The frame every setup page shares: the orb, the question, the content and the footer.

See ``setup_wizard.spec.md`` (The shared frame).
"""

from PyQt6.QtCore import QRect, Qt, QTimer
from PyQt6.QtGui import QColor, QPainter, QRegion
from PyQt6.QtWidgets import (
    QBoxLayout, QFrame, QHBoxLayout, QLabel, QLayout, QScrollArea, QSizePolicy, QVBoxLayout, QWidget, QWizard,
    QWizardPage,
)

from desktop_app.themes import HUD_COLORS, setup_accent

# Widget widths of the one orb; its circle is about four fifths of each.
ORB_SIZES = {"large": 232, "listening": 160, "medium": 136, "small": 108, "tiny": 80}
ORB_RING = 34               # room round the listening orb for the level rings
SHORT_WINDOW = 680          # below this height the orb gives the content more room
SIDE_BY_SIDE = 700          # a column at least this wide shows paired controls next to each other


def text_label(text="", role="description", *, centred=False):
    label = QLabel(text)
    label.setObjectName(role)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    if centred:
        label.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
    return label


def rule():
    """A hairline between two rows."""
    line = QFrame()
    line.setObjectName("setupRule")
    return line


class ScrollableWizardPage(QWizardPage):
    """A setup page: room for the orb, Jarvis's question, one helper line, then the content.

    The page scrolls when the window is too small for it; the footer is outside it and stays put.
    """

    orb_size = "small"      # a key of ORB_SIZES
    rings = False           # whether level rings surround the orb here
    column_width = 640
    dot = "setup"           # the progress dot this page belongs to; None shows no dots
    skippable = True

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")
        self._heading = text_label(role="title", centred=True)
        self._helper = text_label(role="subtitle", centred=True)
        self._helper.hide()
        self.orb_slot = QWidget()
        self.column = None
        self.scroll = None

    def question(self, title, helper=""):
        self._heading.setText(title)
        self._helper.setText(helper)
        self._helper.setVisible(bool(helper))
        self.setAccessibleName(title)

    def spoken_question(self) -> str:
        return self._heading.text()

    def orb_activity(self):
        """What the orb shows for this page, or None when it is at rest."""
        return None

    def first_focus(self):
        """The control that has the keyboard on arrival: the main button unless a page has a field."""
        wizard = self.wizard()
        return wizard.button(QWizard.WizardButton.NextButton) if wizard else None

    def skip(self) -> bool:
        """True when the page handled Skip itself and setup stays here."""
        return False

    def set_orb_size(self, side):
        side += 2 * ORB_RING if self.rings else 0
        self.orb_slot.setFixedSize(side, side)

    def setLayout(self, layout):
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)  # never squeeze the content; scroll
        body = QWidget()
        body.setLayout(layout)
        for card in body.findChildren(QFrame, "card"):
            if card.layout() is None:
                continue
            # A card with wrapped text reports a height for its width that can be less than it needs.
            card.layout().setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
            # A card that is not a choice draws no shape, so padding would only indent and lengthen it.
            if card.property("selected") is None:
                card.layout().setContentsMargins(0, 0, 0, 0)

        column = self.column = QWidget()
        column.setMaximumWidth(self.column_width)
        stack = QVBoxLayout(column)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(0)
        self.set_orb_size(ORB_SIZES[self.orb_size])
        stack.addWidget(self.orb_slot, alignment=Qt.AlignmentFlag.AlignHCenter)
        stack.addSpacing(14)
        stack.addWidget(self._heading)
        stack.addSpacing(8)
        stack.addWidget(self._helper)
        stack.addSpacing(22)
        stack.addWidget(body)

        content = QWidget()
        outer = QVBoxLayout(content)
        outer.setContentsMargins(24, 4, 24, 12)
        outer.addStretch(2)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(column, 1000)
        row.addStretch(1)
        outer.addLayout(row)
        outer.addStretch(3)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidget(content)
        frame = QVBoxLayout()
        frame.setContentsMargins(0, 0, 0, 0)
        frame.addWidget(self.scroll)
        super().setLayout(frame)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        columns = getattr(self, "_responsive_columns", None)
        if columns is not None:
            columns.setDirection(
                QBoxLayout.Direction.LeftToRight if min(self.width() - 48, self.column_width) >= SIDE_BY_SIDE
                else QBoxLayout.Direction.TopToBottom
            )


class ProgressDots(QWidget):
    """Where you are among the steps still to come."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current = 0
        self.count = 0
        self.accent = HUD_COLORS["text_primary"]
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def show_steps(self, labels, current):
        self.current, self.count = current, len(labels)
        self.setAccessibleName(f"Step {current + 1} of {len(labels)}: {labels[current]}")
        self.setFixedSize((self.count - 1) * 14 + 20, 12)
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        x = 0
        for index in range(self.count):
            width = 20 if index == self.current else 6
            painter.setBrush(QColor(self.accent if index == self.current else HUD_COLORS["control_border"]))
            painter.drawRoundedRect(QRect(x, 3, width, 6), 3, 3)
            x += width + 8


class _Bar(QWidget):
    """Three parts across the window: left, a centred middle, right."""

    def __init__(self, parent, margins, height):
        super().__init__(parent)
        row = QHBoxLayout(self)
        row.setContentsMargins(*margins)
        self.left, self.right = QWidget(), QWidget()
        self.left_row, self.right_row = QHBoxLayout(self.left), QHBoxLayout(self.right)
        self.middle = QHBoxLayout()
        for side, inner in ((self.left, self.left_row), (self.right, self.right_row)):
            inner.setContentsMargins(0, 0, 0, 0)
            inner.setSpacing(4)
            side.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.right_row.addStretch()
        row.addWidget(self.left, 1)
        row.addLayout(self.middle)
        row.addWidget(self.right, 1)
        self.setFixedHeight(height)


class TopBar(_Bar):
    """Back on the left; the voice switch and Exit on the right."""

    def __init__(self, parent):
        super().__init__(parent, (18, 10, 18, 0), 52)


class Footer(_Bar):
    """Skip on the left, the progress dots in the middle, the main button on the right."""

    def __init__(self, parent):
        super().__init__(parent, (28, 8, 28, 20), 76)


class OrbStage(QWidget):
    """Holds the one orb over the pages, so it lives on and glides as they change.

    It never takes the mouse. Round a listening orb it draws rings that widen with the level.
    """

    def __init__(self, parent, orb, level):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.orb = orb
        orb.setParent(self)
        orb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        orb.unsetCursor()
        self.orb_name = "blue"
        self.rings = False
        self._level = level
        self._shown_level = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._listen)

    def place(self, rect, viewport):
        """Cover ``rect`` (window coordinates), showing only what lies inside ``viewport``."""
        self.setGeometry(rect)
        visible = rect.intersected(viewport)
        if visible == rect:
            self.clearMask()
        elif not visible.isEmpty():
            self.setMask(QRegion(visible.translated(-rect.topLeft())))
        self.setVisible(not visible.isEmpty())
        inset = ORB_RING if self.rings else 0
        self.orb.setGeometry(self.rect().adjusted(inset, inset, -inset, -inset))

    def set_rings(self, rings):
        self.rings = rings
        self._shown_level = 0.0
        if rings:
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if self.rings:
            self._timer.start()

    def _listen(self):
        level = self._level.current() or 0.0
        smoothed = max(level, self._shown_level * 0.82)
        if abs(smoothed - self._shown_level) > 0.005:
            self._shown_level = smoothed
            self.update()

    def paintEvent(self, _event):
        if not self.rings:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        light = setup_accent(self.orb_name, HUD_COLORS)
        circle = self.orb.width() * 0.405
        room = self.width() / 2 - circle
        for share, alpha in ((1.0, 0.10), (0.55, 0.18)):
            colour = QColor(light)
            colour.setAlphaF(min(1.0, alpha + 0.12 * self._shown_level))
            radius = circle + (room - 4) * share * (0.55 + 0.45 * self._shown_level)
            painter.setBrush(colour)
            painter.drawEllipse(self.rect().toRectF().center(), radius, radius)
