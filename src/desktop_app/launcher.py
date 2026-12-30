"""What happens before the desktop app's windows are imported: the voice engine starts and a card says so.

See ``desktop_app.spec.md``, Startup Flow. Only light imports belong here.
"""
from __future__ import annotations

import os
import sys
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

# Hugging Face reports byte progress in this mode. The daemon inherits it.
os.environ.setdefault("TQDM_POSITION", "-1")

if TYPE_CHECKING:
    from desktop_app.daemon_process import DaemonProcess
    from desktop_app.startup_card import StartupCard


@dataclass
class EarlyStart:
    """What the launcher has already done. The single-instance lock is always held."""

    daemon: Optional[DaemonProcess] = None
    card: Optional[StartupCard] = None

    def take_daemon(self) -> Optional[DaemonProcess]:
        daemon, self.daemon = self.daemon, None
        return daemon

    def let_go(self) -> None:
        """Stop a daemon the tray did not take over."""
        unused = self.take_daemon()
        if unused is not None:
            from desktop_app.daemon_process import abandon
            abandon(unused)


def _start_daemon() -> Optional[DaemonProcess]:
    """Start the voice engine at once, unless this launch opens first-time setup before it."""
    from jarvis.config import _config_path, read_config_file
    from jarvis.debug import debug_log
    if not _config_path().exists() or read_config_file().get("first_setup_pending") is True:
        return None
    try:
        from desktop_app.daemon_process import start_daemon_process, stop_orphan
        stop_orphan()
        return start_daemon_process()
    except Exception as exc:
        # The tray starts it again and reports what is wrong.
        debug_log(f"early daemon start failed ({type(exc).__name__})", "desktop")
        return None


def _show_card(daemon: Optional[DaemonProcess]) -> StartupCard:
    try:
        # The embedded browser can only be imported before the application exists.
        from PyQt6 import QtWebEngineWidgets  # noqa: F401
    except ImportError:
        pass
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    from desktop_app.themes import apply_application_theme
    apply_application_theme(app)
    from desktop_app.startup_card import StartupCard
    card = StartupCard()
    if daemon is not None:
        card.follow(daemon.process.stdout.milestones)
    card.show()
    app.processEvents()
    return card


def _import_windows() -> None:
    """Import the app on another thread, so the card keeps moving meanwhile."""
    from PyQt6.QtCore import QEventLoop, QTimer

    def load():
        try:
            import desktop_app.app, desktop_app.autopilot_overlay, desktop_app.setup_wizard  # noqa: E401, F401
            import desktop_app.updater  # noqa: F401
        except BaseException:
            pass  # the import that follows fails again, where the error is seen

    thread = threading.Thread(target=load, name="import-windows", daemon=True)
    loop, timer = QEventLoop(), QTimer()
    timer.timeout.connect(lambda: None if thread.is_alive() else loop.quit())
    thread.start()
    timer.start(5)
    loop.exec()
    thread.join()


def main() -> int:
    special = {"--check-bundle", "--smoke-test"} & set(sys.argv[1:])
    if special or getattr(sys, "frozen", False):
        from desktop_app.app import main as run
        return run()

    from desktop_app.instance_lock import acquire_single_instance_lock
    if not acquire_single_instance_lock():
        from desktop_app.app import main as run
        return run()  # asks what to do about the other instance

    early = EarlyStart()
    try:
        early.daemon = _start_daemon()
        early.card = _show_card(early.daemon)
        _import_windows()
        from desktop_app.app import main as run
        return run(early)
    finally:
        early.let_go()
