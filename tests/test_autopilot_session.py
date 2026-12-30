"""An Autopilot session: who may start it, every way it ends, and how guiding follows the screen."""
import threading
from types import SimpleNamespace

import pytest

from jarvis.autopilot import session as sessions
from jarvis.autopilot.brains import BrainError
from jarvis.autopilot.observer import CannotLook, Glance, Observation, Target
from jarvis.autopilot.planner import Mark, Step
from jarvis.llm.errors import RequestCancelled

SAVE = Target("e1", "button", "Save", (10, 10, 60, 30))
OPEN = Target("e2", "button", "Open", (70, 10, 120, 30))
WINDOW = (0, 0, 800, 600)


def glance(*targets, rect=WINDOW, hwnd=7):
    return Glance(hwnd, rect, frozenset((t.kind, t.name, t.rect, t.state) for t in targets))


def show(target=SAVE, say="Press this.", more=False):
    return Step("show", say, (Mark(target, "circle", target.name),), more)


class Screen:
    """The observer: what is on screen is whatever the test puts there."""

    def __init__(self):
        self.now = glance(SAVE, OPEN)
        self.is_locked = False
        self.captures_allowed = True
        self.captures = []
        self.refuse = None

    def look(self, *, capture=False, read_text=True, cancel=None):
        if self.refuse:
            raise CannotLook(self.refuse)
        self.captures.append(capture)
        return Observation(self.now.hwnd, "Editor", self.now.rect, (SAVE, OPEN), captured=capture)

    def glance(self, *, picture=False, cancel=None):
        return self.now

    def locked(self):
        return self.is_locked


class Planner:
    def __init__(self):
        self.steps = []
        self.asked = []

    def system(self, level):
        return level

    def plan(self, brain, instruction, observation, *, language, history, changed, cancel):
        self.asked.append(SimpleNamespace(instruction=instruction, history=history, changed=changed, cancel=cancel,
                                          language=language))
        step = self.steps.pop(0)
        return step() if callable(step) else step


class Brain:
    """A model that is always ready; ``name`` says who sees the screen."""

    sees_images = True

    def __init__(self, name="", fails=None):
        self.name, self.fails, self.prepared, self.closed = name, fails, [], False

    def check(self):
        if self.fails:
            raise BrainError(self.fails)

    def prepare(self, system):
        self.prepared.append(system)

    def close(self):
        self.closed = True


class Overlay:
    def __init__(self, answer="shown"):
        self.events, self.answer = [], answer

    def __call__(self, event):
        self.events.append(event)
        if event["type"] == "open" and self.answer:
            sessions.handle_request({"type": self.answer, "session": event["session"]})

    def last(self, kind):
        return next((e for e in reversed(self.events) if e["type"] == kind), None)

    @property
    def marks(self):
        found = self.last("marks")
        return [m["label"] for m in found["marks"]] if found else []


@pytest.fixture
def rig():
    r = SimpleNamespace(screen=Screen(), planner=Planner(), overlay=Overlay(), said=[], time=100.0, mode="local",
                        cfg=SimpleNamespace(autopilot_idle_minutes=5, autopilot_max_steps=25, fast_commands_enabled=False))
    r.brains, r.new_brain = [], lambda which: Brain("" if which == "local" else which)

    def make_brain(_cfg, which):
        r.brains.append((which, r.new_brain(which)))
        return r.brains[-1][1]
    r.service = sessions.AutopilotService(r.cfg, r.screen, r.planner, make_brain=make_brain, reply_mode=lambda: r.mode,
                                          clock=lambda: r.time, watch=False, shown_timeout=0.05)
    r.service.set_deliver(r.said.append)
    sessions.set_service(r.service)
    sessions.set_presenter(r.overlay)
    yield r
    sessions.set_service(None)
    sessions.set_presenter(None)


def settle(rig, now):
    """The screen changes to ``now`` and stays that way."""
    rig.screen.now = now
    rig.time += 5
    rig.service.tick()
    rig.time += 1
    rig.service.tick()


# -- starting --------------------------------------------------------------------------------------------------

def test_a_session_is_on_once_the_overlay_shows_it(rig):
    assert rig.service.start() == "started"
    assert sessions.active()
    assert rig.service.start() == "already"
    assert [e["type"] for e in rig.overlay.events].count("open") == 1


@pytest.mark.parametrize("answer", ["failed", None])
def test_without_a_visible_overlay_there_is_no_session(rig, answer):
    rig.overlay.answer = answer
    with pytest.raises(sessions.AutopilotUnavailable):
        rig.service.start()
    assert not sessions.active()
    assert rig.overlay.events[-1]["type"] == "close"


def test_no_desktop_app_means_no_session(rig):
    sessions.set_presenter(None)
    with pytest.raises(sessions.AutopilotUnavailable):
        rig.service.start()
    assert not sessions.active()


@pytest.mark.parametrize("mode,setting,used", [
    ("codex", "follow", "codex"), ("claude", "follow", "claude"), ("local", "follow", "local"),
    ("codex", "local", "local"), ("local", "claude", "claude")])
def test_the_model_is_that_of_the_reply_mode_or_the_one_chosen(rig, mode, setting, used, capsys):
    rig.mode, rig.cfg.autopilot_brain = mode, setting
    rig.service.start()
    assert [which for which, _brain in rig.brains] == [used]
    assert rig.overlay.last("open")["brain"] == rig.brains[0][1].name
    assert ("Your screen goes to" in capsys.readouterr().out) is (used != "local")


def test_a_model_that_may_not_be_used_means_no_session_and_no_overlay(rig):
    def refuse(_which):
        raise BrainError("it would send what is on your screen to Codex")
    rig.new_brain = refuse
    with pytest.raises(sessions.AutopilotUnavailable, match="send what is on your screen"):
        rig.service.start()
    assert rig.overlay.events == []


def test_a_model_that_is_not_ready_says_why_and_leaves_nothing_on(rig):
    rig.new_brain = lambda which: Brain("Claude", fails="Claude is not signed in")
    with pytest.raises(sessions.AutopilotUnavailable, match="not signed in"):
        rig.service.start()
    assert not sessions.active() and rig.overlay.events[-1]["type"] == "close" and rig.brains[0][1].closed


def test_a_model_is_warm_before_the_first_request_and_closed_with_the_session(rig):
    rig.service.start()
    brain = rig.brains[0][1]
    assert brain.prepared == ["guide"] and not brain.closed
    rig.service.stop()
    assert brain.closed


def test_a_change_of_reply_mode_ends_even_a_pinned_session(rig):
    rig.cfg.autopilot_brain = "claude"
    rig.service.start()
    rig.service.on_reply_mode("codex")
    assert not rig.service.active


@pytest.mark.parametrize("key", ["autopilot_codex_model", "api_model", "api_reasoning_effort"])
def test_saving_another_model_ends_the_session(rig, key):
    rig.service.start()
    same = SimpleNamespace(**vars(rig.cfg))
    rig.service.adopt(same)
    assert rig.service.active
    rig.service.adopt(SimpleNamespace(**{**vars(rig.cfg), key: "another"}))
    assert not rig.service.active


def test_a_stop_while_the_overlay_is_still_appearing_wins_over_its_answer(rig):
    def stop_then_answer(event):
        rig.overlay.events.append(event)
        if event["type"] == "open":
            sessions.handle_request({"type": "shown", "session": event["session"]})
            sessions.handle_request({"type": "stop"})
    sessions.set_presenter(stop_then_answer)
    with pytest.raises(sessions.AutopilotUnavailable):
        rig.service.start()
    assert not sessions.active()


# -- ending ----------------------------------------------------------------------------------------------------

def _lock(rig):
    rig.screen.is_locked = True
    rig.service.tick()


def _idle(rig):
    rig.time += 60 * rig.cfg.autopilot_idle_minutes
    rig.service.tick()


@pytest.mark.parametrize("end", [
    lambda rig: sessions.stop("stop phrase"),
    lambda rig: sessions.handle_request({"type": "stop"}),
    lambda rig: rig.service.toggle(),
    lambda rig: sessions.handle_request({"type": "failed", "session": rig.overlay.last("open")["session"]}),
    lambda rig: rig.service.on_reply_mode("claude", ["local", "claude"]),
    lambda rig: sessions.set_service(None),
    lambda rig: sessions.set_presenter(None),
    _lock, _idle,
], ids=["phrase", "button", "toggle", "overlay lost", "reply mode", "shutdown", "app gone", "locked", "idle"])
def test_every_way_of_ending_closes_the_overlay(rig, end):
    rig.service.start()
    end(rig)
    assert not rig.service.active
    assert rig.overlay.events[-1]["type"] == "close"


def test_a_request_keeps_the_session_from_going_idle(rig):
    rig.service.start()
    rig.time += 200
    rig.planner.steps = [Step("say", "It is a text editor.")]
    rig.service.instruct("what is this")
    rig.time += 200
    rig.service.tick()
    assert rig.service.active


def test_nothing_is_shown_or_said_for_a_step_worked_out_after_the_stop(rig):
    rig.service.start()

    def stopped_meanwhile():
        rig.service.stop()
        return show()
    rig.planner.steps = [stopped_meanwhile]
    with pytest.raises(RequestCancelled):
        rig.service.instruct("how do I save")
    assert rig.overlay.last("marks") is None
    assert rig.planner.asked[0].cancel.is_set()


# -- guiding ---------------------------------------------------------------------------------------------------

def test_a_request_marks_its_target_and_returns_what_to_say(rig):
    rig.service.start()
    rig.planner.steps = [show()]
    assert rig.service.instruct("how do I save", "de-DE") == "Press this."
    assert rig.overlay.last("marks")["marks"] == [
        {"shape": "circle", "rect": list(SAVE.rect), "label": "Save"}]
    assert rig.planner.asked[0].language == "de"


def test_without_a_session_a_request_is_left_to_the_normal_reply(rig):
    assert rig.service.instruct("how do I save") is None
    assert rig.planner.asked == []


def test_a_request_about_something_else_leaves_the_step_on_screen_and_goes_on_from_it(rig):
    rig.service.start()
    rig.planner.steps = [show(more=True), Step("other"), show(OPEN, "Now this.")]
    rig.service.instruct("save this file")
    assert rig.service.instruct("what is the weather") is None
    assert rig.overlay.marks == ["Save"]
    settle(rig, glance(OPEN))
    assert rig.said == ["Now this."]
    assert rig.planner.asked[-1].instruction == "save this file"


def test_the_model_may_ask_for_a_picture_once(rig):
    rig.service.start()
    rig.planner.steps = [Step("look"), show()]
    assert rig.service.instruct("how do I save") == "Press this."
    assert rig.screen.captures == [False, True]


def test_a_window_that_cannot_be_looked_at_is_explained(rig):
    rig.service.start()
    rig.screen.refuse = "That application is on your list."
    assert rig.service.instruct("how do I save") == rig.screen.refuse
    assert rig.planner.asked == [] and rig.service.active


def test_a_model_that_fails_is_reported_and_the_session_stays(rig):
    def fail():
        raise OSError("connection refused")
    rig.service.start()
    rig.planner.steps = [fail]
    assert rig.service.instruct("how do I save") == sessions.NO_MODEL
    assert rig.service.active and rig.overlay.last("phase")["phase"] == "listening"


def test_no_mark_when_the_window_moved_while_the_step_was_worked_out(rig):
    def moved():
        rig.screen.now = glance(SAVE, OPEN, rect=(50, 50, 850, 650))
        return show()
    rig.service.start()
    rig.planner.steps = [moved]
    assert rig.service.instruct("how do I save") == "Press this."
    assert rig.overlay.marks == []


@pytest.mark.parametrize("after", [
    glance(SAVE, OPEN, rect=(50, 50, 850, 650)), glance(SAVE, hwnd=8), glance(OPEN), None,
], ids=["moved", "another window", "control gone", "no window"])
def test_marks_go_when_they_no_longer_fit(rig, after):
    rig.service.start()
    rig.planner.steps = [show()]
    rig.service.instruct("how do I save")
    rig.screen.now = after
    rig.service.tick()
    assert rig.overlay.marks == []
    assert rig.service.active


# -- following the screen --------------------------------------------------------------------------------------

def test_the_next_step_follows_once_the_screen_has_changed_and_settled(rig):
    rig.service.start()
    rig.planner.steps = [show(more=True), show(OPEN, "Now this.")]
    rig.service.instruct("save this file")
    rig.time += 5
    rig.service.tick()
    assert len(rig.planner.asked) == 1, "nothing changed yet"
    rig.screen.now = glance(OPEN)
    rig.service.tick()
    assert len(rig.planner.asked) == 1, "still settling"
    rig.service.tick()
    assert rig.said == ["Now this."] and rig.overlay.marks == ["Open"]
    assert rig.planner.asked[-1].changed and rig.planner.asked[-1].history == ("Press this.",)


def test_a_finished_answer_does_not_follow_the_screen(rig):
    rig.service.start()
    rig.planner.steps = [show(more=False)]
    rig.service.instruct("where is save")
    settle(rig, glance(OPEN))
    assert len(rig.planner.asked) == 1 and rig.said == []


def test_wait_says_nothing_and_keeps_the_marks(rig):
    rig.service.start()
    rig.planner.steps = [show(more=True), Step("wait")]
    rig.service.instruct("save this file")
    extra = Target("e3", "text", "Hint", (5, 5, 9, 9))
    settle(rig, glance(SAVE, OPEN, extra))
    assert rig.said == [] and rig.overlay.marks == ["Save"]


@pytest.mark.parametrize("bad", [None, Step("other")])
def test_losing_track_is_said_once(rig, bad):
    rig.service.start()
    rig.planner.steps = [show(more=True), bad]
    rig.service.instruct("save this file")
    settle(rig, glance(OPEN))
    settle(rig, glance(SAVE))
    assert rig.said == [sessions.LOST_TRACK]


def test_the_steps_of_one_request_are_limited(rig):
    rig.cfg.autopilot_max_steps = 2
    rig.service.start()
    rig.planner.steps = [show(more=True), show(OPEN, "Two.", more=True)]
    rig.service.instruct("save this file")
    settle(rig, glance(OPEN))
    settle(rig, glance(SAVE, OPEN))
    settle(rig, glance(SAVE))
    assert rig.said == ["Two.", sessions.STEP_LIMIT] and len(rig.planner.asked) == 2


def test_a_new_request_drops_the_step_being_worked_out(rig):
    rig.service.start()
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        assert release.wait(3)
        return show(OPEN, "Stale.")
    rig.planner.steps = [show(more=True), slow, show(OPEN, "Fresh.")]
    rig.service.instruct("save this file")
    rig.screen.now = glance(SAVE, OPEN, Target("e3", "text", "Hint", (5, 5, 9, 9)))
    rig.time += 5
    rig.service.tick()

    def advance():
        try:
            rig.service.tick()
        except RequestCancelled:
            pass
    worker = threading.Thread(target=advance)
    worker.start()
    assert entered.wait(3)
    assert rig.service.instruct("open a file") == "Fresh."
    release.set()
    worker.join(3)
    assert rig.said == [] and rig.overlay.marks == ["Open"]


def test_nothing_the_session_logs_names_the_screen_or_the_request(rig, monkeypatch, capsys):
    logged = []
    monkeypatch.setattr(sessions, "debug_log", lambda text, *_: logged.append(text))
    rig.service.start()
    rig.planner.steps = [show(more=True), show(OPEN, "Now this.")]
    rig.service.instruct("save this file")
    settle(rig, glance(OPEN))
    rig.service.stop()
    text = " ".join(logged) + capsys.readouterr().out
    for private in ("save this file", "Save", "Editor", "Now this."):
        assert private not in text


# -- races and loss ------------------------------------------------------------------------------------------

def _answering(rig, *answers):
    def present(event):
        rig.overlay.events.append(event)
        if event["type"] == "open":
            for answer in answers:
                answer(event["session"]) if callable(answer) else sessions.handle_request(
                    {"type": answer, "session": event["session"]})
    sessions.set_presenter(present)


def test_an_overlay_lost_right_after_it_appeared_means_no_session(rig):
    _answering(rig, "shown", "failed")
    with pytest.raises(sessions.AutopilotUnavailable):
        rig.service.start()
    assert not sessions.active() and rig.overlay.events[-1]["type"] == "close"


def test_a_switch_of_the_reply_mode_while_the_overlay_appears_means_no_session(rig):
    _answering(rig, lambda _n: setattr(rig, "mode", "codex"), "shown")
    with pytest.raises(sessions.AutopilotUnavailable):
        rig.service.start()
    assert not sessions.active() and rig.overlay.events[-1]["type"] == "close"


def test_an_overlay_that_can_no_longer_be_told_ends_the_session(rig):
    rig.service.start()

    def broken(_event):
        raise OSError("pipe closed")
    sessions._presenter = broken
    rig.planner.steps = [show()]
    with pytest.raises(RequestCancelled):
        rig.service.instruct("how do I save")
    assert not sessions.active()


def _wait(predicate):
    import time
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert predicate()


def test_tray_starts_guide_and_a_refused_switch_leaves_it_on(rig):
    sessions.handle_request({"type": "set_level", "level": "guide"})
    _wait(lambda: rig.service.level == "guide")
    sessions.handle_request({"type": "set_level", "level": "control"})
    _wait(lambda: rig.overlay.last("refused"))
    assert "control" in rig.overlay.last("refused")["reason"]
    assert rig.service.level == "guide" and not rig.overlay.last("close")


def test_a_second_toggle_while_the_overlay_appears_cancels_the_start(rig):
    rig.overlay.answer = None
    rig.service._shown_timeout = 3
    rig.service.toggle()
    _wait(lambda: rig.overlay.last("open"))
    rig.service.toggle()
    _wait(lambda: rig.service._opening is None)
    assert not sessions.active() and rig.said == []
    assert [e["type"] for e in rig.overlay.events] == ["open", "close"]


def test_nothing_starts_once_jarvis_is_closing(rig):
    rig.service.close()
    with pytest.raises(sessions.AutopilotUnavailable):
        rig.service.start()
    assert rig.overlay.events == []


def test_a_slow_overlay_holds_up_neither_the_state_nor_the_end(rig):
    rig.service.start()
    entered, release = threading.Event(), threading.Event()

    def slow(event):
        rig.overlay.events.append(event)
        if event["type"] == "marks":
            entered.set()
            release.wait(3)
    sessions._presenter = slow
    rig.planner.steps = [show()]
    outcome = []

    def ask():
        try:
            outcome.append(rig.service.instruct("how do I save"))
        except RequestCancelled:
            outcome.append("cancelled")
    asking = threading.Thread(target=ask)
    asking.start()
    assert entered.wait(3)
    ending = threading.Thread(target=rig.service.stop)
    ending.start()
    _wait(lambda: not sessions.active())
    release.set()
    asking.join(3), ending.join(3)
    assert outcome == ["cancelled"]
    assert rig.overlay.events[-1]["type"] == "close"


def test_a_failure_after_the_stop_says_nothing(rig):
    def stopped_then_failed():
        rig.service.stop()
        raise OSError("gone")
    rig.service.start()
    rig.planner.steps = [stopped_then_failed]
    with pytest.raises(RequestCancelled):
        rig.service.instruct("how do I save")


def test_locking_windows_while_the_next_step_is_worked_out_says_nothing(rig):
    def locked():
        rig.screen.is_locked = True
        return show(OPEN, "Now this.")
    rig.service.start()
    rig.planner.steps = [show(more=True), locked]
    rig.service.instruct("save this file")
    with pytest.raises(RequestCancelled):
        settle(rig, glance(OPEN))
    assert rig.said == [] and not sessions.active() and rig.overlay.marks != ["Open"]


def test_an_unnamed_target_that_moved_is_not_marked(rig):
    field = Target("e1", "edit", "", (10, 50, 60, 70))
    rig.service.start()
    rig.planner.steps = [Step("show", "Type here.", (Mark(field, "box", "Here"),))]
    assert rig.service.instruct("where do I type") == "Type here."
    assert rig.overlay.marks == []
