"""The real tray menu with a stand-in for the frame and daemon."""
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jarvis.autopilot import protocol, session


class Frame:
    def __init__(self):
        self.number = None

    def session(self):
        return self.number

    def handle(self, event):
        if event["type"] == "open":
            self.number = event["session"]
        elif event["type"] == "close" and event["session"] == self.number:
            self.shutdown()

    def shutdown(self):
        self.number = None


@pytest.fixture
def tray(qapp):
    from desktop_app.app import JarvisSystemTray

    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.tray_icon = tray.face_window = tray._notifications = MagicMock()
    tray.is_listening = tray.is_bundled = tray._daemon_stop_expected = False
    tray.autopilot_overlay = Frame()
    tray.create_menu()
    tray.is_listening = tray._autopilot_allowed = True
    tray._show_listening_state(True)
    yield tray
    tray.menu.close()


def submenu(tray):
    return next(a.menu() for a in tray.menu.actions() if a.text().startswith("Autopilot"))


def check_state(tray, state):
    menu = submenu(tray)
    assert menu.menuAction().text() == f"Autopilot: {state}"
    assert [a.text() for a in menu.actions()] == ["Off", "Guide (shows you how)", "Control (does it for you)"]
    assert all(a.isCheckable() for a in menu.actions())
    assert [a.text().split()[0] for a in menu.actions() if a.isChecked()] == [state]


@pytest.mark.parametrize("bundled", [True, False])
def test_choices_wait_for_confirmation_in_both_daemon_modes(tray, bundled, monkeypatch):
    sent = []
    tray.is_bundled = bundled
    tray.daemon_process = SimpleNamespace(stdin=StringIO())
    monkeypatch.setattr(session, "handle_request", sent.append)

    def requests():
        if bundled:
            return sent
        return [protocol.parse_request(line) for line in tray.daemon_process.stdin.getvalue().splitlines()]

    check_state(tray, "Off")
    off, guide, control = submenu(tray).actions()
    off.trigger()
    assert not requests()
    guide.trigger()
    assert requests() == [{"type": "set_level", "level": "guide"}]
    check_state(tray, "Off")
    tray._on_autopilot_event({"type": "open", "session": 7, "level": "guide"})
    check_state(tray, "Guide")
    guide.trigger()
    control.trigger()
    assert requests() == [{"type": "set_level", "level": "guide"}, {"type": "set_level", "level": "control"}]
    check_state(tray, "Guide")
    tray._on_autopilot_event({"type": "level", "session": 7, "level": "control"})
    check_state(tray, "Control")
    off.trigger()
    assert requests()[-1] == {"type": "stop"}
    check_state(tray, "Control")
    tray._on_autopilot_event({"type": "close", "session": 7})
    check_state(tray, "Off")


def test_refused_start_stays_off_and_shows_the_reason(tray):
    tray.daemon_process = SimpleNamespace(stdin=StringIO())
    reasons = []
    tray._notifications.autopilot_refused = reasons.append
    submenu(tray).actions()[-1].trigger()
    tray._on_autopilot_event({"type": "refused", "reason": "Model unavailable"})
    check_state(tray, "Off")
    assert reasons == ["Model unavailable"]


def test_the_tick_is_visible_on_the_chosen_row(tray):
    menu = submenu(tray)
    menu.show()
    off, guide, control = menu.actions()

    def rows():
        return [menu.grab(menu.actionGeometry(action)).toImage() for action in (off, guide, control)]

    before = rows()
    tray._on_autopilot_event({"type": "open", "session": 7, "level": "guide"})
    after = rows()
    assert before[0] != after[0] and before[1] != after[1]
    assert before[2] == after[2]
    menu.close()


@pytest.mark.parametrize("end", ["close", "eof", "shutdown", "crash"])
def test_external_session_and_daemon_exit_follow_the_frame(tray, end, monkeypatch):
    tray._on_autopilot_event({"type": "open", "session": 9, "level": "control"})
    tray._on_autopilot_event({"type": "level", "session": 8, "level": "guide"})
    tray._on_autopilot_event({"type": "close", "session": 8})
    check_state(tray, "Control")
    if end == "close":
        tray._on_autopilot_event({"type": "close", "session": 9})
    elif end == "eof":
        tray._on_autopilot_event(None)
    elif end == "shutdown":
        tray._close_autopilot_overlay()
    else:
        monkeypatch.setattr("desktop_app.app._forget_daemon", lambda pid: None)
        tray.daemon_process = SimpleNamespace(poll=lambda: 1, pid=123)
        tray.update_icon = tray._set_chat_daemon_status = tray._set_face_asleep = MagicMock()
        tray._show_configured_reply_mode = tray.log_signals = MagicMock()
        tray.check_daemon_status()
        assert not submenu(tray).menuAction().isVisible()
        tray._show_listening_state(True)
    check_state(tray, "Off")


@pytest.mark.parametrize("running, allowed", [(False, False), (True, False), (False, True), (True, True)])
def test_only_available_while_running_and_allowed(tray, running, allowed):
    tray._autopilot_allowed = allowed
    tray._show_listening_state(running)
    assert submenu(tray).menuAction().isVisible() == (running and allowed)
