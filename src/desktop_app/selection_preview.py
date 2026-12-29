"""Plain-text preview for one already prepared selection edit."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QPlainTextEdit,
                             QPushButton, QVBoxLayout)

from .themes import apply_theme, divider, window_heading


def _screen(hwnd):
    app = QApplication.instance()
    if hwnd and app.platformName() == "windows":
        try:
            import win32api
            device = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd, 2))["Device"]
            for screen in app.screens():
                if screen.name().split("\\")[-1].casefold() == device.split("\\")[-1].casefold():
                    return screen
        except Exception:
            pass  # the monitor or window may have gone away
    return app.primaryScreen()


class SelectionPreview(QDialog):
    COPY, RETRY = 2, 3

    def __init__(self, original: str, result: str, reason: str, hwnd: int):
        super().__init__()
        self.setWindowTitle("Review edit")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        apply_theme(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(10)
        heading, _, subtitle = window_heading(
            "Review edit",
            reason or "Accept replaces the selection with plain text. Copy leaves your document unchanged.",
        )
        subtitle.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(heading)
        layout.addWidget(divider())
        for label, text in (("Original", original), ("Suggested edit", result)):
            title = QLabel(label)
            title.setObjectName("key")
            layout.addWidget(title)
            field = QPlainTextEdit()
            field.setReadOnly(True)
            field.setPlainText(text)
            field.setAccessibleName(label)
            field.setTabChangesFocus(True)
            layout.addWidget(field, 1)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        layout.addLayout(actions)
        for label, code in (("&Cancel", 0), ("&Try again", self.RETRY), ("C&opy", self.COPY), ("&Accept", 1)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _, choice=code: self.done(choice))
            actions.addWidget(button)
            if code == 0:
                actions.addStretch(1)
                button.setFocus()
            elif code == 1:
                button.setObjectName("primary")
                button.setEnabled(not reason)
                button.setToolTip(reason or "Accept (Ctrl+Enter)")
                QShortcut(QKeySequence("Ctrl+Return"), self, activated=button.click)
        screen = _screen(hwnd)
        self.setScreen(screen)
        area = screen.availableGeometry()
        self.resize(min(640, area.width() - 32), min(510, area.height() - 32))
        self.move(area.center() - self.rect().center())
