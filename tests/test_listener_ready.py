"""Desktop feedback at the real listener boundary, without a daemon or audio device."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6.QtGui import QAction

from desktop_app import app
from desktop_app.face_widget import FaceWindow, JarvisState, get_jarvis_state
from desktop_app.orb_light import LOOKS, OrbState
from jarvis.config import update_config_values
from jarvis.desktop_events import DesktopEvent, PREFIX


@pytest.fixture(params=[False, True], ids=["subprocess", "bundled"])
def desktop(qapp, monkeypatch, request):
    sounds, chat, settings = [], [], []
    monkeypatch.setattr(app, "play_ready_sound", lambda: sounds.append("ready"))
    monkeypatch.setattr("desktop_app.orb_widget.prefers_reduced_motion", lambda: False)
    tray = app.JarvisSystemTray.__new__(app.JarvisSystemTray)
    tray.is_bundled = request.param
    tray.face_window = FaceWindow()
    tray.status_action, tray.toggle_action = QAction(), QAction()
    tray._notifications = MagicMock()
    tray.web_chat_window = SimpleNamespace(set_daemon_status=chat.append)
    tray._settings_window = SimpleNamespace(set_daemon_state=settings.append)

    def start():
        tray._daemon_stop_expected = False
        tray._set_chat_daemon_status("starting")
        source = object()
        if tray.is_bundled:
            tray.daemon_thread = source
        else:
            tray.daemon_process = source
        tray.is_listening = True
        tray._set_chat_daemon_status("running")
        return lambda event=DesktopEvent.LISTENER_READY: tray._on_daemon_output(PREFIX + event, source)

    yield SimpleNamespace(tray=tray, start=start, sounds=sounds, chat=chat, settings=settings,
                          face=tray.face_window, orb=tray.face_window.orb)
    tray.face_window.close()


def test_only_the_current_listener_blooms_and_chimes_once_each_start(desktop):
    d = desktop
    stale = None
    for run in range(2):
        send = d.start()
        d.face.show()
        if stale is not None:
            stale()
            stale(DesktopEvent.LISTENER_EXITED)
            get_jarvis_state().set_state(JarvisState.IDLE)
        send(DesktopEvent.WHISPER_READY)
        for _ in range(60):
            d.orb.tick(1 / 30)
        assert d.chat[-1] == "running" and d.settings[-1] == "starting"
        assert d.orb.orb_state == OrbState.STARTING and d.orb.model.frame().pulse > .8
        assert len(d.sounds) == run
        send()
        assert d.orb.orb_state == OrbState.IDLE
        assert d.settings[-1] == "listening" and d.chat[-1] == "running"
        assert d.orb.frame_interval_ms() == d.orb.ACTIVE_INTERVAL_MS
        frames = []
        for i in range(36):
            if i == 15:
                send()
            d.orb.tick(1 / 30)
            frames.append(d.orb.model.frame())
        idle = LOOKS[OrbState.IDLE]
        for field in ("brightness", "glow"):
            values = [getattr(frame, field) for frame in frames]
            assert max(values) > getattr(LOOKS[OrbState.STARTING], field) + .25
            assert values[23] > getattr(idle, field)
            assert values[-1] == pytest.approx(getattr(idle, field))
            assert sum(a < b >= c for a, b, c in zip(values, values[1:], values[2:])) == 1
        assert d.orb.frame_interval_ms() == d.orb.RESTING_INTERVAL_MS
        assert d.sounds == ["ready"] * (run + 1)
        get_jarvis_state().set_state(JarvisState.LISTENING)
        assert d.orb.orb_state == OrbState.LISTENING
        stale = send
        d.tray._set_chat_daemon_status("stopped")


@pytest.mark.parametrize("failure", [DesktopEvent.MICROPHONE_UNAVAILABLE, DesktopEvent.SPEECH_UNAVAILABLE,
                                     DesktopEvent.LISTENER_EXITED, "crashed", "stopping", "stopped"])
def test_failure_or_stop_ends_startup_without_a_ready_signal(desktop, failure):
    d = desktop
    d.face.show()
    send = d.start()
    if isinstance(failure, DesktopEvent):
        send(failure)
        assert d.settings[-1] == "unavailable" and d.chat[-1] == "running"
    else:
        d.tray._daemon_stop_expected = failure == "stopping"
        d.tray.is_listening = d.tray._daemon_stop_expected
        d.tray._set_chat_daemon_status(failure)
    expected = OrbState.MUTED if failure in ("stopped", "stopping") else OrbState.ERROR
    assert d.orb.orb_state == expected
    if not isinstance(failure, DesktopEvent):
        send()
        assert d.orb.orb_state == expected
    assert not d.sounds


def test_a_returning_microphone_clears_the_error_without_a_ready_signal(desktop):
    d = desktop
    d.face.show()
    send = d.start()
    get_jarvis_state().set_state(JarvisState.IDLE)
    send()
    for _ in range(60):
        d.orb.tick(1 / 30)
    send(DesktopEvent.MICROPHONE_UNAVAILABLE)
    assert d.orb.orb_state == OrbState.ERROR
    send()
    assert d.orb.orb_state == OrbState.IDLE and not d.orb.model.blooming
    assert d.settings[-1] == "listening" and d.sounds == ["ready"]


@pytest.mark.parametrize("hide_at", ["launch", "starting", "bloom"])
def test_hidden_face_stays_hidden_and_does_not_replay_the_bloom(desktop, hide_at):
    d = desktop
    send = d.start()
    if hide_at != "launch":
        d.face.show()
        for _ in range(60):
            d.orb.tick(1 / 30)
    if hide_at == "starting":
        d.face.hide()
    send()
    if hide_at == "bloom":
        d.orb.tick(.2)
        d.face.hide()
    assert d.sounds == ["ready"]
    assert not d.face.isVisible() and not d.orb.is_animating()
    d.face.show()
    d.orb.tick(.2)
    assert d.orb.model.frame().brightness == LOOKS[OrbState.IDLE].brightness


def test_ready_does_not_replace_a_live_voice_state(desktop):
    desktop.face.show()
    send = desktop.start()
    get_jarvis_state().set_state(JarvisState.SPEAKING)
    send()
    assert desktop.orb.orb_state == OrbState.SPEAKING
    assert desktop.sounds == ["ready"]


def test_sound_switch_is_read_at_readiness_and_does_not_disable_the_bloom(desktop):
    d = desktop
    d.face.show()
    send = d.start()
    assert update_config_values({"ready_sound_enabled": False})
    send()
    d.orb.tick(.2)
    assert not d.sounds and d.orb.model.frame().brightness > LOOKS[OrbState.STARTING].brightness
    send(DesktopEvent.LISTENER_EXITED)
    assert d.orb.orb_state == OrbState.ERROR


def test_reduced_motion_goes_straight_to_idle(desktop, monkeypatch):
    monkeypatch.setattr("desktop_app.orb_widget.prefers_reduced_motion", lambda: True)
    desktop.face.show()
    desktop.start()()
    assert not desktop.orb.is_animating() and desktop.orb.orb_state == OrbState.IDLE
    assert desktop.orb.model.frame().glow == LOOKS[OrbState.IDLE].glow
    assert desktop.sounds == ["ready"]
