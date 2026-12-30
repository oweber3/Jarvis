"""Partial words never act, and nothing heard later repeats an action already issued."""
import threading

import pytest

from jarvis.autopilot.control import Act
from jarvis.autopilot.loop import ActionOutcomeUnknown, OUTCOME_UNKNOWN_REPLY
from jarvis.autopilot.planner import Step
from jarvis.llm.errors import RequestCancelled
from tests.test_autopilot_control import act, element, hit, rig

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("route", ["pattern", "mouse", "key", "scroll", "type", "partial", "launch", "unknown",
                                   "pattern-error", "mouse-error", "launch-error"])
def test_revision_during_dispatch_cannot_repeat_an_action(rig, route):
    entered, release = threading.Event(), threading.Event()
    voice = rig.service.speech()
    text, step = "Click Save", act(last=True, say="Saved.")
    hands = rig.hands
    target, name = hands, "act"
    if route.startswith("mouse") or route in ("scroll", "type", "partial"):
        hands.pattern, name = "unsupported", "click"
    if route == "key":
        text, step, name = "Press left", act(Act("key", text="left"), last=True, say="Pressed."), "press"
    if route in ("type", "partial"):
        hands.focus = hands.at = hit(element("edit", "Name"))
        text, step, name = "Type Ada", act(Act("type", text="Ada"), last=True, say="Typed."), "type_text"
    if route == "scroll":
        text, step, name = "Scroll down", act(Act("scroll", (35, 20), notches=-3), last=True, say="Scrolled."), "scroll"
    if route.startswith("launch"):
        target, name = rig.service._session.loop, "_run_tool"
        text, step = "Open Notepad", act(Act("app", text="Notepad"))
    original = getattr(target, name)

    def delayed(*args, **kwargs):
        result = original(*args, **kwargs)
        if not entered.is_set() and (hands.done or rig.opened):
            entered.set()
            release.wait(2)
            if route == "unknown":
                raise ActionOutcomeUnknown()
            if route == "partial":
                raise RequestCancelled()
            if route.endswith("-error"):
                raise OSError("no acknowledgement")
        return result

    setattr(target, name, delayed)
    rig.planner.steps = [step, step, Step("done", "Done.")]
    voice.submit(text, "en")
    assert voice.idle.wait(2)
    assert not hands.done and not rig.opened
    voice.submit("Please " + text, "en", final=True)
    try:
        assert entered.wait(1)
        voice.submit("Now " + text, "en")
        voice.submit("Now " + text, "en", final=True)
    finally:
        release.set()
    assert voice.idle.wait(2)
    assert len(hands.done) + len(rig.opened) == 1
    if route in ("unknown", "partial") or route.endswith("-error"):
        assert rig.said == [OUTCOME_UNKNOWN_REPLY]
