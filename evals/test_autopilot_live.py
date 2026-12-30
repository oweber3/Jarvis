"""Decisions from synthetic live speech and a synthetic screen. See evals/autopilot_brain.py."""
import pytest

from evals.autopilot_brain import timed_brain
from evals.test_autopilot_guide import SETTINGS
from jarvis.autopilot.planner import Planner
from jarvis.autopilot.session import _Task


@pytest.mark.eval
def test_wait_for_missing_words_and_decide_for_the_whole_instruction():
    planner = Planner()
    with timed_brain(planner.system("control")) as brain:
        def decide(words):
            task = _Task(words, "en", partial=True, control=True)
            return planner.act(brain, task.request(), SETTINGS)

        incomplete = decide("Open the")
        complete = decide("Open Notepad")
        correction = decide("Open Notepad, no, wait")
        # The decision stands in for the finished sentence, so it cannot stop at the first instruction.
        both = decide("Open Bluetooth and then open Notepad")
        assert incomplete and incomplete.kind == "say"
        assert complete and complete.kind == "act" and complete.actions[0].kind == "app"
        assert complete.actions[0].text.casefold() == "notepad"
        assert correction and correction.kind == "say"
        assert both and both.kind == "act" and (len(both.actions) == 2 or not both.last)


@pytest.mark.eval
def test_point_only_when_the_user_has_named_the_setting():
    planner = Planner()
    with timed_brain(planner.system("guide")) as brain:
        def decide(words):
            task = _Task(words, "en", partial=True)
            return planner.plan(brain, task.request(), SETTINGS)

        incomplete = decide("Show me the setting for")
        complete = decide("Show me where Windows Update is and")
        assert incomplete and not incomplete.marks
        assert complete and [mark.target.name for mark in complete.marks] == ["Windows Update"]
