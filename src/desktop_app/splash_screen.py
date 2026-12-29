"""A wordless startup orb. Progress is available to assistive technology."""

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication

from desktop_app.orb_window import DEFAULT_SIZE, OrbWindow
from desktop_app.orb_widget import OrbState


class SplashScreen(OrbWindow):
    finished = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput)
        self.setFixedSize(DEFAULT_SIZE, DEFAULT_SIZE)
        self.orb.set_state_override(OrbState.STARTING)
        self.orb.setCursor(Qt.CursorShape.ArrowCursor)
        screen = QApplication.primaryScreen()
        if screen:
            self.move(screen.availableGeometry().center() - self.rect().center())

    def set_status(self, status: str):
        self.setAccessibleDescription(status)
        QApplication.processEvents()

    def close_splash(self):
        self.finished.emit()
        self.close()
