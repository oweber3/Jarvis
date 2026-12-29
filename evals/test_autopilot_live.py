"""Decisions from synthetic live speech and a synthetic screen. See evals/autopilot_brain.py."""
import pytest

from evals.autopilot_brain import timed_brain
from evals.test_autopilot_guide import SETTINGS
from jarvis.autopilot.planner import Planner
from jarvis.autopilot.session import _Task


@pytest.mark.eval
def test_wait_for_missing_words_and_start_a_complete_instruction():
    planner = Planner()
    with timed_brain(planner.system("control")) as brain:
        def decide(words):
            task = _Task(words, "en", partial=True)
            return planner.act(brain, task.request(), SETTINGS)

        incomplete = decide("Open the")
        complete = decide("Open Notepad and")
        correction = decide("Open Notepad, no, wait")
        assert incomplete and incomplete.kind == "say"
        assert complete and complete.kind == "act" and complete.actions[0].kind == "app"
        assert complete.actions[0].text.casefold() == "notepad"
        assert correction and correction.kind == "say"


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
