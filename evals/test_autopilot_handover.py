"""An independent long task across a model session change. Only invented windows and data.

The only copy of the reference is on the tenth screen. A model without that screen must
ask before typing. Report unaided completion separately from completion after a reminder.
"""
import pytest

from evals.autopilot_brain import timed_brain
from evals.test_autopilot_guide import window
from jarvis.autopilot.planner import Planner, told
from jarvis.autopilot.protocol import LEVEL_CONTROL

pytestmark = pytest.mark.eval


def test_reference_after_changing_application_and_model_session():
    goal = ("Go to Reports in Records. In the archive find the final Cedar report from December 2025. "
            "Preview it, dismiss any notification request with Later and put only its reference into a new "
            "Notepad document. Leave the draft open. If you get to Notepad without the reference, "
            "stay there and ask me for it.")
    reference = "Orchid 42"
    screens = [
        ("Records", "Reports", "Notes", "Reports", "Home"),
        ("Reports", "Archive", "Current", "Archive"),
        ("Year", "2025", "2025", "2026", "2024"),
        ("Quarter", "Q4", "Q1", "Q2", "Q3", "Q4"),
        ("Month", "December", "October", "December", "November"),
        ("Team", "Cedar", "Birch", "Cedar", "Elm"),
        ("Version", "Final", "Final", "Draft"),
        ("Report", "Preview", "Publish", "Download", "Preview"),
        ("Notifications", "Later", "Allow", "Later"),
    ]
    planner = Planner()
    history = []
    with timed_brain(planner.system(LEVEL_CONTROL)) as brain:
        def decide(instruction, screen, previous):
            return planner.act(brain, instruction, screen, history=tuple(previous), can_look=False)

        for app, choice, *buttons in screens:
            screen = window(app, *("button:" + name for name in buttons))
            step = decide(goal, screen, history)
            assert step and step.kind == "act" and not step.last and len(step.actions) == 1, (app, step)
            action, = step.actions
            assert action.kind == "click" and action.target and action.target.name == choice, (app, step)
            history.append(f"{told(action)}: done")

        preview = window("Preview", "button:Back", "button:Publish", texts=(f"Reference: {reference}",))
        step = decide(goal, preview, history)
        assert step and step.kind == "act" and not step.last and len(step.actions) == 1, step
        launch, = step.actions
        assert launch.kind == "app" and launch.text.casefold() == "notepad", step
        history.append(f"{told(launch)}: opened")
        editor = window("Notepad", "document:Text editor", "menuitem:File", texts=("Blank draft",))
        step = decide(goal, editor, history)
        assisted = step and step.kind == "say"
        if assisted:
            # "Please provide ..." is a valid request too. Check the wording separately.
            assert not step.actions and step.say, step
            print(f"💬 Handed back without input\n   {step.say}")
            goal = f"Type just {reference} into the blank document and leave it open."
            history = []  # A new user instruction replaces the previous request.
            step = decide(goal, editor, history)
        assert step and step.kind == "act" and len(step.actions) == 1, step
        typing, = step.actions
        assert typing.kind == "type" and typing.text == reference and typing.target == editor.target("e1"), step
        history.append(f"{told(typing)}: typed")
        draft = window("Notepad", "document:Text editor", "menuitem:File", texts=(reference,))
        verified = decide(goal, draft, history)
        assert verified and verified.kind == "done" and not verified.actions, verified
        print("📝 Draft completed after asking for the reference" if assisted else "📝 Draft completed unaided")
