"""Progress is transient speech. The frame must outlive the service it represents."""
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jarvis import daemon
from jarvis.autopilot import protocol, session
from jarvis.autopilot.control import Act
from jarvis.autopilot.planner import Step
from tests.audio_harness.listener_harness import ListenerHarness
from tests.test_autopilot_control import act, rig, wait

pytestmark = pytest.mark.unit


@pytest.fixture
def connected(monkeypatch, rig):
    with ListenerHarness({"autopilot_enabled": True}, with_tts=True) as h:
        monkeypatch.setattr(daemon, "_global_voice_listener", h.listener)
        monkeypatch.setattr(daemon, "_global_dialogue_memory", MagicMock())
        monkeypatch.setattr("jarvis.autopilot.keys.KeyWatcher", MagicMock())
        monkeypatch.setattr(daemon, "_desktop_owns_stdio", lambda: False)
        daemon.start_autopilot(rig.cfg)
        h.tts.ready = True
        h.queued = {}
        h.history = []
        daemon._global_dialogue_memory.add_message.side_effect = lambda _, text, **kw: h.history.append(text)

        def speak(text, **options):
            h.tts.spoken.append(text)
            h.queued[options.get("cancel")] = text

        h.tts.speak = speak
        h.tts.cancel_request = lambda flag: h.queued.pop(flag, None)
        rig.service._clock = rig.service.loop._clock = h.clock.monotonic
        yield h
        daemon.stop_autopilot()
        h.listener.stop()


def slow(rig, h):
    h.clock.advance(2.2)
    rig.service.tick()
    assert "model" in rig.overlay.last("phase")["detail"]


def test_several_slow_steps_have_one_spoken_explanation_and_no_progress_history(rig, connected):
    h = connected

    def decide():
        slow(rig, h)
        return act(Act("wait")) if len(rig.planner.asked) < 3 else Step("say", "All done.")

    rig.planner.steps = [decide] * 3
    rig.service.speech().submit("Wait for the editor", "en", final=True)
    wait(lambda: "All done." in h.tts.spoken)
    assert len(h.tts.spoken) == 2
    assert h.history == ["All done."]
    assert list(h.queued.values()) == ["All done."]


@pytest.mark.parametrize("speaking", ["user", "assistant", "quiet"])
def test_revised_partial_progress_respects_speech_and_is_removed_on_stop(rig, connected, speaking):
    h = connected
    h.listener.is_speech_active = speaking == "user"
    h.tts.speaking = speaking == "assistant"
    voice = rig.service.speech()

    def decide():
        slow(rig, h)
        return Step("say", "Waiting")

    rig.planner.steps = [decide] * 3
    for prefix in ("Show me", "Show me where", "Show me where to save"):
        voice.submit(prefix, "en")
        assert voice.idle.wait(1)
    assert len(h.tts.spoken) == (1 if speaking == "quiet" else 0)
    assert h.history == []
    rig.service.stop()
    assert not h.queued


def test_one_budget_across_autopilot_and_ordinary_wait_with_answer_cancelling_progress(rig, connected):
    h = connected
    flag = threading.Event()
    h.listener._watch_reply(flag)

    def decide():
        slow(rig, h)
        h.clock.advance(6)
        h.listener._report_wait()
        return Step("say", "Ready.")

    rig.planner.steps = [decide]
    reply = rig.service.instruct("Find the editor", cancel=flag)
    h.listener._speak_reply(reply, reply_flag=flag)
    assert len(h.tts.spoken) == 2
    assert list(h.queued.values()) == ["Ready."]


@pytest.mark.parametrize("finish", ["answer", "interrupt"])
def test_progress_is_cancelled_without_waiting_for_the_next_voice_reply(rig, connected, finish):
    def decide():
        slow(rig, connected)
        assert connected.queued
        if finish == "interrupt":
            rig.service.interrupt()
        return Step("say", "Ready.")

    rig.planner.steps = [decide]
    if finish == "interrupt":
        from jarvis.llm.errors import RequestCancelled
        with pytest.raises(RequestCancelled):
            rig.service.instruct("Find the editor", typed=True)
    else:
        assert rig.service.instruct("Find the editor", typed=True) == "Ready."
    assert not connected.queued


@pytest.mark.parametrize("mode", ["bundled", "pipe", "unresponsive"])
def test_stop_daemon_hides_frame_only_after_acknowledgement_or_process_exit(monkeypatch, rig, mode):
    from desktop_app import app
    from tests.test_desktop_daemon_lifecycle import _bare_tray

    tray = _bare_tray(app)
    tray._show_listening_state = MagicMock()
    tray.is_listening = tray._autopilot_allowed = True
    tray.is_bundled = mode == "bundled"
    tray._autopilot_key = "test-key"
    tray.autopilot_overlay = MagicMock()
    tray.daemon_process = None
    tray.daemon_thread = MagicMock() if tray.is_bundled else None
    exited, hidden = threading.Event(), []
    tray.autopilot_overlay.shutdown.side_effect = lambda: hidden.append((rig.service.active, exited.is_set()))
    monkeypatch.setattr(app, "DiaryUpdateDialog", MagicMock())
    monkeypatch.setattr(app, "_forget_daemon", lambda *_: None)
    monkeypatch.setattr(app, "time", SimpleNamespace(time=time.time, sleep=lambda *_: None))
    monkeypatch.setattr(daemon, "request_stop", lambda: None)
    monkeypatch.setattr(daemon, "set_diary_update_callbacks", lambda **kwargs: None)
    started, release = threading.Event(), threading.Event()

    def decision():
        started.set()
        release.wait(2)
        return act(last=True, say="Saved.")

    rig.planner.steps = [decision]
    voice = rig.service.speech()
    voice.submit("Click Save", "en", final=True)
    assert started.wait(1)

    def pump():
        if release.is_set():
            return
        if mode == "unresponsive":
            # Closing stdout is not proof that a process can no longer act.
            tray._on_autopilot_event(None)
            exited.set()
            rig.service.close()
        release.set()
        assert voice.idle.wait(1)
        exited.set()

    tray.app = SimpleNamespace(processEvents=pump)
    if not tray.is_bundled:
        process = tray.daemon_process = MagicMock()
        process.poll.side_effect = lambda: 0 if exited.is_set() else None
        monkeypatch.setattr(daemon, "_send_autopilot_event", lambda event: tray._on_autopilot_event(
            protocol.parse_event(protocol.encode_event(event, "test-key"), "test-key")))
        if mode == "pipe":
            process.stdin.write.side_effect = daemon.handle_autopilot_stdin_line
    try:
        assert tray.stop_daemon()
        assert hidden and not any(active for active, _ in hidden)
        assert hidden[0][1] == (mode == "unresponsive")
        assert not rig.hands.done
        with pytest.raises(session.AutopilotUnavailable):
            rig.service.start("control")
    finally:
        release.set()
