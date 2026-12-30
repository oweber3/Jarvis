"""What a session says, through the real speech queue. The fake speaker advances only when the test plays a block."""
import time

import pytest

from jarvis import daemon
from jarvis.assistant_state import AssistantState, current
from jarvis.autopilot.planner import Step
from tests.test_autopilot_control import rig, wait  # noqa: F401
from tests.test_autopilot_live import microphone  # noqa: F401
from tests.test_tts_utterance import Voice, player, streams  # noqa: F401


@pytest.fixture
def speaking(microphone, rig, player, monkeypatch):  # noqa: F811
    microphone.tts = player
    microphone.cfg.hot_window_enabled = True
    microphone.cfg.tts_rate = 200
    microphone.state_manager.echo_tolerance = .01
    monkeypatch.setattr(daemon, "_global_voice_listener", microphone)
    daemon.connect_autopilot_speech(rig.service)
    microphone._sync_capture()
    yield microphone
    microphone.state_manager.stop()


def follow_up(listener):
    time.sleep(.06)
    return listener.state_manager.was_speech_during_hot_window(time.time())


@pytest.mark.parametrize("engaged", [False, True])
def test_stop_silences_what_the_session_says_and_opens_no_follow_up_window(speaking, rig, streams, monkeypatch,  # noqa: F811
                                                                           engaged):
    if engaged:
        monkeypatch.setattr(speaking, "_is_engaged", lambda: True)
    rig.planner.steps = [Step("say", "One. Two. Three.")]
    voice = rig.service.speech()
    voice.submit("explain", "en", final=True)
    wait(lambda: streams and streams[0].active)
    assert voice.idle.wait(2)
    rig.service._deliver_text("And more.")
    streams[0].play_block()
    rig.service.stop("stop button")
    streams[0].play_all()
    wait(lambda: not speaking.tts.is_speaking())
    time.sleep(.05)
    assert len(streams) == 1 and len(streams[0].blocks) == 1
    assert speaking.echo_detector.playback.finish  # the tail of the cut speech is still known as Jarvis
    assert not follow_up(speaking)
    if not engaged:
        assert current() == AssistantState.IDLE


def test_stop_just_after_the_last_word_closes_the_follow_up_window(speaking, rig, streams):  # noqa: F811
    rig.service._deliver_text("Done.")
    wait(lambda: streams and streams[0].active)
    streams[0].play_all()
    wait(lambda: speaking.state_manager.was_speech_during_hot_window(time.time()))
    rig.service.stop("stop button")
    assert not follow_up(speaking)


def test_stop_leaves_a_reminder_playing(speaking, rig, streams):  # noqa: F811
    speaking.speak_announcement("Tea is ready. Go.")
    wait(lambda: streams and streams[0].active)
    streams[0].play_block()
    rig.service.stop("stop button")
    streams[0].play_all()
    wait(lambda: not speaking.tts.is_speaking())
    assert len(streams[0].blocks) >= 2


def test_an_ended_session_says_nothing_late(speaking, rig, streams):  # noqa: F811
    session = rig.service._session
    rig.service.stop("stop button")
    rig.service._deliver_text("Too late.", session)
    rig.service._deliver_text("Autopilot is off.")
    wait(lambda: streams and streams[0].active)
    assert speaking.echo_detector.playback.text == "autopilot is off."
