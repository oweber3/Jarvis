"""Tray behaviour across daemon starts and stops.

The tray follows the saved web chat switch from each daemon start, and a
Stop the user asked for always reads as a stop, even when the 2-second
status poll runs inside stop_daemon's wait loop. Processes, threads and
dialogs are fakes; nothing real is launched.
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QThread, QTimer
from PyQt6.QtWidgets import QApplication


def _bare_tray(app_mod):
    tray = app_mod.JarvisSystemTray.__new__(app_mod.JarvisSystemTray)
    tray.log_viewer = MagicMock()
    tray.face_window = MagicMock()
    tray.log_signals = MagicMock()
    tray.tray_icon = MagicMock()
    tray._notifications = MagicMock()
    tray.toggle_action = MagicMock()
    tray.status_action = MagicMock()
    tray.update_icon = MagicMock()
    tray._set_chat_daemon_status = MagicMock()
    tray._show_configured_reply_mode = MagicMock()
    tray._set_face_asleep = MagicMock()
    tray._daemon_stop_expected = False
    tray.web_chat_window = None
    tray._reply_mode = "local"
    return tray


# ---------------------------------------------------------------------------
# Web chat switch
# ---------------------------------------------------------------------------


@pytest.fixture
def startable_tray(qapp, monkeypatch):
    """A subprocess-mode tray whose daemon start launches a fake process."""
    import desktop_app.app as app_mod

    tray = _bare_tray(app_mod)
    tray.is_bundled = False
    tray.is_listening = False
    tray.daemon_process = None
    tray.daemon_thread = None
    tray.log_reader_threads = []
    tray.app = MagicMock()
    tray.show_web_chat = MagicMock()
    monkeypatch.setattr(app_mod.subprocess, "Popen", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr(app_mod.threading, "Thread", MagicMock())
    return app_mod, tray


def test_a_new_web_chat_port_is_used_after_restart(startable_tray, monkeypatch):
    app_mod, tray = startable_tray
    tray._web_chat_port = 8766
    tray.web_chat_window = existing = MagicMock()
    monkeypatch.setattr(app_mod, "configured_web_chat_port", lambda: 9001)

    tray.start_daemon()
    tray.show_chat()

    tray.show_web_chat.assert_called_once_with(9001)
    assert tray.web_chat_window is existing
    existing.set_server_port.assert_called_with(9001)


# ---------------------------------------------------------------------------
# A user Stop with the status poll firing inside the wait loop
# ---------------------------------------------------------------------------


def _outcome(tray):
    toasts = [c.args[1] for c in tray.tray_icon.showMessage.call_args_list]
    logs = "".join(str(c.args[0]) for c in tray.log_signals.new_log.emit.call_args_list)
    statuses = [c.args[0] for c in tray._set_chat_daemon_status.call_args_list]
    return toasts, logs, statuses


def _assert_reads_as_a_stop(tray):
    toasts, logs, statuses = _outcome(tray)
    assert toasts == []
    tray._notifications.problem.assert_not_called()
    assert "crashed" not in statuses, statuses
    assert "Failed to stop" not in logs, logs
    assert tray.is_listening is False


def test_subprocess_stop_is_not_reported_as_a_crash_when_the_status_poll_fires(qapp, monkeypatch):
    import desktop_app.app as app_mod

    tray = _bare_tray(app_mod)
    tray.is_bundled = False
    tray.is_listening = True
    tray.daemon_thread = None

    exited = {"value": False}
    proc = MagicMock()
    proc.poll.side_effect = lambda: 0 if exited["value"] else None
    tray.daemon_process = proc

    pumps = {"n": 0}

    def process_events():
        pumps["n"] += 1
        if pumps["n"] == 3:
            # The daemon finishes its shutdown, and the status timer is due.
            exited["value"] = True
            tray.check_daemon_status()

    tray.app = MagicMock()
    tray.app.processEvents.side_effect = process_events
    monkeypatch.setattr(app_mod, "DiaryUpdateDialog", MagicMock())
    monkeypatch.setattr(app_mod.time, "sleep", lambda _s: None)

    tray.stop_daemon(show_diary_dialog=True)

    _assert_reads_as_a_stop(tray)
    assert tray.daemon_process is None


def test_bundled_stop_is_not_reported_as_a_crash_when_the_thread_ends_mid_pump(qapp, monkeypatch):
    """Bundled mode: the daemon thread finishes between the loop's check and
    the next event pump, which then delivers both the queued finished slot
    and the status poll."""
    import desktop_app.app as app_mod

    tray = _bare_tray(app_mod)
    tray.is_bundled = True
    tray.is_listening = True
    tray.daemon_process = None

    finished = {"value": False}
    thread = MagicMock()
    thread.isFinished.side_effect = lambda: finished["value"]
    tray.daemon_thread = thread

    pumps = {"n": 0}

    def process_events():
        pumps["n"] += 1
        if pumps["n"] == 3:
            finished["value"] = True
            tray.check_daemon_status()   # the status timer is due
            tray._on_daemon_finished()   # the queued finished signal

    tray.app = MagicMock()
    tray.app.processEvents.side_effect = process_events
    monkeypatch.setattr(app_mod, "DiaryUpdateDialog", MagicMock())
    monkeypatch.setattr("jarvis.daemon.set_diary_update_callbacks", MagicMock())
    monkeypatch.setattr("jarvis.daemon.request_stop", MagicMock())
    monkeypatch.setattr("jarvis.tools.confirmation.set_dialog_callback", MagicMock())
    monkeypatch.setattr(app_mod.time, "sleep", lambda _s: None)

    tray.stop_daemon(show_diary_dialog=True)

    _assert_reads_as_a_stop(tray)
    assert tray.daemon_thread is None


def test_a_second_stop_during_a_stop_is_ignored(qapp, monkeypatch):
    """Stop or Quit clicked while the tray is still waiting for the daemon to
    save its diary does not start a second wait over the same process."""
    import desktop_app.app as app_mod

    tray = _bare_tray(app_mod)
    tray.is_bundled = False
    tray.is_listening = True
    tray.daemon_thread = None

    exited = {"value": False}
    proc = MagicMock()
    proc.poll.side_effect = lambda: 0 if exited["value"] else None
    tray.daemon_process = proc

    pumps = {"n": 0}

    def process_events():
        pumps["n"] += 1
        if pumps["n"] == 2:
            tray.stop_daemon(show_diary_dialog=True)  # the user clicks Stop again
        if pumps["n"] == 4:
            exited["value"] = True

    tray.app = MagicMock()
    tray.app.processEvents.side_effect = process_events
    monkeypatch.setattr(app_mod, "DiaryUpdateDialog", MagicMock())
    monkeypatch.setattr(app_mod.time, "sleep", lambda _s: None)

    tray.stop_daemon(show_diary_dialog=True)

    _assert_reads_as_a_stop(tray)
    _toasts, logs, _statuses = _outcome(tray)
    assert logs.count("Jarvis daemon stopped") == 1


# ---------------------------------------------------------------------------
# A bundled stop without the diary dialog waits without blocking the app
# ---------------------------------------------------------------------------


@pytest.fixture
def slow_stop(qapp, monkeypatch):
    """A bundled tray whose daemon thread takes a while to save its diary after a stop request."""
    import desktop_app.app as app_mod

    release = threading.Event()

    class Daemon(QThread):
        def run(self):
            release.wait(10)

    tray = _bare_tray(app_mod)
    tray.is_bundled = True
    tray.is_listening = True
    tray.daemon_process = None
    tray.app = MagicMock()
    thread = tray.daemon_thread = Daemon()
    thread.release = release
    monkeypatch.setattr("jarvis.daemon.request_stop",
                        lambda: QTimer.singleShot(600, release.set))
    monkeypatch.setattr("jarvis.tools.confirmation.set_dialog_callback", MagicMock())
    thread.start()
    yield app_mod, tray, thread
    release.set()
    thread.wait(5000)


def _during_stop(action):
    """Run ``action`` from the event loop while the stop is waiting."""
    errors, ran = [], []

    def run():
        try:
            ran.append(action())
        except Exception as exc:  # pragma: no cover - reported by the test
            errors.append(exc)

    QTimer.singleShot(100, run)
    return ran, errors


def test_the_app_stays_responsive_while_the_daemon_saves_its_diary(slow_stop):
    _app_mod, tray, thread = slow_stop
    ran, errors = _during_stop(lambda: thread.isFinished())

    assert tray.stop_daemon(show_diary_dialog=False) is True

    assert errors == []
    assert ran == [False], "events were not handled while the daemon was still stopping"
    assert thread.isFinished()
    assert tray.daemon_thread is None
    _assert_reads_as_a_stop(tray)


def test_a_second_stop_and_a_start_during_the_wait_do_nothing(slow_stop, monkeypatch):
    app_mod, tray, thread = slow_stop
    started = MagicMock()
    monkeypatch.setattr(app_mod, "DaemonThread", started)

    def click():
        second = tray.stop_daemon(show_diary_dialog=False)
        tray.start_daemon()
        return second

    ran, errors = _during_stop(click)

    assert tray.stop_daemon(show_diary_dialog=False) is True

    assert errors == [] and ran == [False]
    started.assert_not_called()
    assert tray.is_listening is False


def test_quit_during_the_wait_happens_after_the_daemon_has_ended(slow_stop):
    _app_mod, tray, thread = slow_stop
    ended_when_quit = []
    tray.app.quit.side_effect = lambda: ended_when_quit.append(thread.isFinished())
    ran, errors = _during_stop(tray.quit_app)

    assert tray.stop_daemon(show_diary_dialog=False) is True
    QApplication.processEvents()

    assert errors == []
    assert ran, "quit was never clicked"
    assert ended_when_quit == [True]


def test_quitting_returns_only_once_the_daemon_has_ended(slow_stop):
    _app_mod, tray, thread = slow_stop
    ended_when_quit = []
    tray.app.quit.side_effect = lambda: ended_when_quit.append(thread.isFinished())

    tray.quit_app(skip_diary=True)

    assert ended_when_quit == [True]


def test_the_stop_waits_even_when_no_event_loop_can_run(slow_stop, monkeypatch):
    """While Qt is exiting, a nested loop returns at once; the stop still waits for the daemon."""
    from PyQt6.QtCore import QEventLoop

    _app_mod, tray, thread = slow_stop
    monkeypatch.setattr(QEventLoop, "exec", lambda self, *a: -1)
    monkeypatch.setattr("jarvis.daemon.request_stop",
                        lambda: threading.Timer(0.3, thread.release.set).start())

    assert tray.stop_daemon(show_diary_dialog=False) is True
    assert thread.isFinished()
