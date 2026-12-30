"""Whom a question names, and that a yes reaches only them."""
from dataclasses import replace

import pytest

from jarvis.autopilot import destination
from jarvis.autopilot.control import Act
from jarvis.autopilot.observer import Glance, Target
from jarvis.autopilot.planner import Step
from jarvis.platform.windows.visible_controls import Node, flatten
from jarvis.tools.confirmation import get_confirmation_store
from tests.test_autopilot_control import WINDOW, act, click, element, hit, rig, wait  # noqa: F401
from tests.test_autopilot_safety import approve

SPOT, FIELD, BESIDE, LOWER = (10, 60, 50, 80), (60, 60, 300, 80), (70, 62, 140, 78), (10, 120, 300, 140)


def window(*items):
    root = Node("window", "Mail", (0, 0, 400, 300), children=[
        Node(kind, name, rect, state=state, value=value) for kind, name, rect, state, value in items])
    return Glance(7, WINDOW, items=flatten(root, (0, 0, 400, 300)).items)


@pytest.mark.parametrize("items,effect,spoken", [
    ([("text", "To: Alex Smith", SPOT, "", "")], "send", "to Alex Smith"),
    ([("edit", "To", FIELD, "", "alex@example.test; sam@example.test")], "send", "to alex@example.test; sam@example.test"),
    ([("text", "To", SPOT, "", ""), ("listitem", "Alex Smith", BESIDE, "", ""), ("button", "Close", FIELD, "", "")],
     "send", "to Alex Smith"),
    ([("edit", "Message Alex Smith", LOWER, "", "")], "send", "to Alex Smith"),
    ([("edit", "Type a message to #general", LOWER, "", "")], "send", "to #general"),
    ([("edit", "Type a message", LOWER, "", "")], "send", ""),
    ([("text", "To do: milk", SPOT, "", ""), ("text", "Total: 5 messages", LOWER, "", "")], "send", ""),
    ([("text", "Order total: £29.99", SPOT, "", "")], "buy", "order total £29.99"),
    ([("listitem", "report.pdf", SPOT, "selected", ""), ("listitem", "keep.pdf", LOWER, "", "")], "delete", "report.pdf"),
    ([("listitem", f"{i}.pdf", (10, i * 20, 50, i * 20 + 10), "selected", "") for i in range(5)], "delete",
     "0.pdf, 1.pdf, 2.pdf and 2 more"),
])
def test_the_question_names_what_the_window_says(items, effect, spoken):
    assert destination.read(window(*items), effect).spoken == spoken


@pytest.fixture
def draft(rig):  # noqa: F811
    """A draft whose recipient the test can change behind the same Send button."""
    state = {"items": [("text", "To: Alex", SPOT, "", "")]}
    look = rig.screen.glance
    rig.screen.glance = lambda **k: replace(look(**k), items=window(*state["items"]).items)
    rig.hands.at = hit(element("button", "Send"))
    rig.screen.targets = (click("Send").target,)
    rig.planner.steps = [act(click("Send")), Step("done", "Sent.")]
    return state


def test_an_unchanged_draft_is_sent_after_one_question(rig, draft):  # noqa: F811
    assert "to Alex" in rig.service.instruct("send it")
    draft["items"].append(("text", "Sam: are you there?", LOWER, "", ""))
    assert approve().success and rig.hands.done == [("click", "Send")]


@pytest.mark.parametrize("now", [
    [("text", "To: Jordan", SPOT, "", "")], [("text", "To: Alex, Jordan", SPOT, "", "")], [],
])
def test_a_changed_recipient_is_asked_about_again_and_never_sent(rig, draft, now):  # noqa: F811
    rig.service.instruct("send it")
    rig.planner.steps = [act(click("Send"))]
    draft["items"] = now
    assert not approve().success
    wait(lambda: get_confirmation_store().has_pending_voice())
    assert not rig.hands.done
    assert ("Jordan" in get_confirmation_store().get_pending().request.read_back) if now else True


def test_a_recipient_changed_while_windows_holds_up_the_click_stops_it(rig, draft, monkeypatch):  # noqa: F811
    from jarvis.autopilot import loop

    monkeypatch.setattr(loop, "_RECHECK_SEC", 0)
    rig.service.instruct("send it")
    rig.planner.steps = [act(click("Send"))]
    act_now = rig.hands.act

    def slow(*args, stop=None, **kwargs):
        draft["items"] = [("text", "To: Jordan", SPOT, "", "")]
        (stop or args[-1]).is_set()
        return act_now(*args, stop=stop, **kwargs)
    rig.hands.act = slow
    assert not approve().success and not rig.hands.done


def test_another_chosen_conversation_is_another_recipient(rig, draft):  # noqa: F811
    draft["items"] = [("listitem", "Alex 10:32 hello", SPOT, "selected", ""), ("listitem", "Jordan 9:10 hi", LOWER, "", "")]
    rig.service.instruct("send it")
    draft["items"] = [("listitem", "Alex 10:33 you there?", SPOT, "selected", ""), ("listitem", "Jordan", LOWER, "", "")]
    rig.planner.steps = [Step("done", "Sent.")]
    assert approve().success
    rig.planner.steps = [act(click("Send"))]
    rig.service.instruct("send it")
    draft["items"] = [("listitem", "Alex", SPOT, "", ""), ("listitem", "Jordan", LOWER, "selected", "")]
    assert not approve().success and len(rig.hands.done) == 1


def test_a_recipient_only_the_picture_shows_is_named_and_its_pixels_are_checked(rig, draft):  # noqa: F811
    draft["items"] = [("button", "Send", (10, 10, 60, 30), "", "")]
    rig.screen.targets += (Target("t1", "text", "To: Alex", (200, 100, 300, 120)),)
    assert "to Alex" in rig.service.instruct("send it")
    view = rig.screen.glance

    def repainted(**k):
        found = view(**k)
        if found.thumb is not None:
            found.thumb.paste(255, (60, 20, 90, 50))
        return found
    rig.screen.glance = repainted
    rig.planner.steps = [act(click("Send"))]
    assert not approve().success and not rig.hands.done


def test_an_enter_that_sends_names_the_recipient_too(rig, draft):  # noqa: F811
    field = element("edit", "Message Alex", web=True)
    draft["items"] = [("edit", "Message Alex", LOWER, "", "")]
    rig.hands.at = rig.hands.focus = hit(field)
    rig.planner.steps = [act(Act("key", text="enter")), Step("done", "Sent.")]
    assert "to Alex" in rig.service.instruct("send it")


@pytest.mark.parametrize("name,protected,read", [("To", False, True), ("Diary", False, False), ("To", True, False)])
def test_only_the_value_of_a_recipient_field_is_read(name, protected, read):
    from jarvis.platform.windows import visible_controls as controls
    from jarvis.tools.builtin.windows.ui_control import destination_label
    from tests.test_autopilot_looking import EDIT_TYPE, WINDOW_TYPE, uia_client, uia_element

    asked = []
    field = uia_element(EDIT_TYPE, name, protected)
    field.GetCurrentPropertyValue = lambda prop: asked.append(prop) or "alex@example.test"
    root = uia_element(WINDOW_TYPE, "Mail", False, [field])
    found = controls._read(uia_client(root), 42, (0, 0, 400, 300), lambda label: bool(destination_label(label, True)[0]))
    assert bool(asked) == read
    assert any("alex@example.test" in item for item in found.items) == read
    assert "alex@example.test" not in repr(found)
