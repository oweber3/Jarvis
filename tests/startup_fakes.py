"""Stand-ins for the start-up card and the tray, for tests that run ``desktop_app.app.main`` for real."""
from types import SimpleNamespace

from PyQt6.QtWidgets import QApplication


class Card:
    def show(self): pass
    def hide(self): pass
    def close(self): pass
    def restart(self): pass
    def isVisible(self): return True
    def setVisible(self, _visible): pass
    def set_status(self, _text): pass
    def when_hearing(self, act, within_ms): act()


class Tray:
    """Runs one turn of the event loop, which is when the checks of a running Jarvis happen."""

    is_bundled = False

    def __init__(self, ollama_runtime_ownership=None, startup_card=None):
        self.is_listening = False
        self._quit_requested = False
        self._ollama_runtime_ownership = ollama_runtime_ownership
        self.logged = []
        self.log_viewer = SimpleNamespace(append_desktop_startup=lambda _lines: None)
        self.log_signals = SimpleNamespace(new_log=SimpleNamespace(emit=self.logged.append))

    def start_daemon(self, early=None):
        self.is_listening = True

    def stop_daemon(self):
        self.is_listening = False
        return True

    def quit_app(self):
        self._quit_requested = True
        self.stop_daemon()

    def _set_face_asleep(self): pass
    def show_launch_windows(self): pass

    def run(self):
        QApplication.processEvents()
        return 0
