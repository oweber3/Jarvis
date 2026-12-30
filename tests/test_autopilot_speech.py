"""What a session says, through the real speech queue. The fake speaker advances only when the test plays a block."""
import threading
import time

import pytest

from jarvis import daemon
from jarvis.assistant_state import AssistantState, current
from jarvis.autopilot.planner import Step
from jarvis.tools.confirmation import ConfirmationRequest, SafetyTier, get_confirmation_store
from tests.test_autopilot_control import act, click, element, hit, rig, wait  # noqa: F401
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


# -- questions and their answers: the same question from Control and from an ordinary tool ----------------------------

QUESTION = "I need your confirmation to delete note groceries. Say yes or no."


class Asked:
    """A question on its way through the fake speaker, and whether what it asks about was done."""

    def __init__(self, listener, streams, done, live):
        self.listener, self.streams, self.done, self.live = listener, streams, done, live
        self.pending = get_confirmation_store().get_pending()

    @property
    def open(self):
        return get_confirmation_store().has_pending_voice()

    def play(self):
        self.streams[0].play_all()
        wait(lambda: self.pending.spoken_at)

    def say(self, words, onset, *, seconds=.4, during=False, language="en", **extra):
        self.listener._last_detected_language = language
        self.listener._process_transcript(
            words, utterance_start_time=onset - .24, voice_onset_time=onset, utterance_end_time=onset + seconds,
            captured_during_tts=during, live=self.live(), captured_tts_start_time=self.listener.echo_detector._tts_start_time,
            **extra)
        time.sleep(.08)


@pytest.fixture(params=["control", "ordinary"])
def asked(request, speaking, rig, streams, monkeypatch):  # noqa: F811
    monkeypatch.setattr(speaking.echo_detector, "echo_tolerance", .3)
    monkeypatch.setattr("jarvis.fastpath.dispatcher.match_command", lambda *a, **k: None)
    get_confirmation_store().clear_pending()
    if request.param == "control":
        rig.hands.at = hit(element("button", "Send"))
        rig.screen.targets = (click("Send").target,)
        rig.planner.steps = [act(click("Send")), Step("done", "Sent.")]
        voice = rig.service.speech()
        voice.submit("Send it", "en", final=True)
        assert voice.idle.wait(2)
        found = Asked(speaking, streams, lambda: bool(rig.hands.done), rig.service.speech)
    else:
        rig.service.stop("stop button")
        speaking._sync_capture()
        done, flag = [], threading.Event()
        get_confirmation_store().set_pending(
            ConfirmationRequest("noteControl", SafetyTier.CONFIRM_VOICE, "delete note", "groceries", {}),
            {"origin": "voice", "cancel_event": flag})
        monkeypatch.setattr(get_confirmation_store(), "schedule", lambda action, **_: done.append(action))
        speaking._speak_reply(QUESTION, reply_flag=flag)
        found = Asked(speaking, streams, lambda: bool(done), lambda: None)
    wait(lambda: streams and streams[0].active)
    yield found
    get_confirmation_store().clear_pending()


@pytest.mark.parametrize("delay", [.02, .14, 1, 6, 25])
@pytest.mark.parametrize("words", ["yes", "Yes, please."])
def test_a_yes_after_the_question_always_counts(asked, delay, words):
    asked.play()
    asked.say(words, asked.pending.spoken_at + delay, during=delay < .3)
    wait(asked.done)


@pytest.mark.parametrize("delay", [-.1, .02, .14, 1, 6])
def test_a_no_always_cancels(asked, delay):
    asked.play()
    asked.say("no", asked.pending.spoken_at + delay, during=delay < .3)
    assert not asked.open and not asked.done()


def test_a_yes_tagged_with_another_language_counts(asked):
    asked.play()
    asked.say("yes", asked.pending.spoken_at + 1, language="cy")
    wait(asked.done)


def test_an_answer_in_one_breath_with_the_end_of_the_question_counts(asked):
    asked.play()
    asked.say("say yes or no. yes", asked.pending.spoken_at - 1, seconds=1.8, during=True)
    wait(asked.done)


def test_a_refusal_in_other_words_stops_the_question(asked):
    asked.streams[0].play_block()
    asked.say("cancel", time.time(), during=True)
    assert not asked.open and not asked.done()


@pytest.mark.parametrize("words", ["say yes or no", "yes or no"])
def test_the_question_does_not_answer_itself(asked, words):
    asked.streams[0].play_block()
    asked.say(words, time.time() - .3, during=True)
    assert asked.open and not asked.done()
    asked.play()
    asked.say(words, asked.pending.spoken_at - .6, seconds=.7, during=True)
    assert asked.open and not asked.done()


@pytest.mark.parametrize("words", ["yes", "no"])
def test_an_answer_over_the_question_is_asked_for_again_once(asked, words):
    asked.streams[0].play_block()
    said = []
    asked.listener.tts.speak = lambda text, **_: said.append(text)
    for _ in range(2):
        asked.say(words, time.time(), during=True)
    assert asked.open and not asked.done()
    assert len(said) == 1 and not {"yes", "no"} & set(said[0].lower().replace(".", "").split())


def test_a_speaker_lost_while_asking_never_authorises(asked):
    asked.streams[0].play_block()
    asked.streams[0].active = False
    wait(lambda: not asked.listener.tts.is_speaking())
    time.sleep(.05)
    asked.say("yes", time.time() + 1)
    assert not asked.open and not asked.done()


def test_a_voice_that_is_not_recognised_cannot_say_yes(asked):
    asked.listener._speaker_verifier = object()
    asked.listener.cfg.hot_window_enabled = False
    asked.play()
    asked.say("yes", asked.pending.spoken_at + 6, speaker_rejected=True)
    assert asked.open and not asked.done()
    asked.say("yes", asked.pending.spoken_at + 6)
    assert asked.open and not asked.done()
    asked.say("yes", asked.pending.spoken_at + 9, speaker_accepted=True)
    wait(asked.done)


def test_a_question_that_waited_behind_a_request_can_be_answered(speaking, rig, streams, monkeypatch):  # noqa: F811
    monkeypatch.setattr(speaking, "_is_engaged", lambda: True)
    rig.hands.at = hit(element("button", "Send"))
    rig.screen.targets = (click("Send").target,)
    rig.planner.steps = [act(click("Send")), Step("done", "Sent.")]
    rig.service.speech().submit("Send it", "en", final=True)
    wait(lambda: streams and streams[0].active)
    found = Asked(speaking, streams, lambda: bool(rig.hands.done), rig.service.speech)
    found.play()
    found.say("yes", found.pending.spoken_at + 1)
    wait(found.done)
