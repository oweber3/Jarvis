"""Control: what the model may ask for, how safe each action is, and how the loop acts, asks, pauses and ends."""
import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from jarvis.autopilot import loop as loops, planner as planning, session as sessions
from jarvis.autopilot.control import Act, CannotAct, Changed, Executor
from jarvis.autopilot.observer import Glance, Observation, Observer, Target
from jarvis.autopilot.planner import Step
from jarvis.llm.errors import RequestCancelled
from jarvis.platform.windows._bounded import ActionOutcomeUnknown
from jarvis.platform.windows.control_actions import Element, Hit
from jarvis.platform.windows.visible_controls import Control, VisibleControls
from jarvis.tools.confirmation import get_confirmation_store
from jarvis.tools.types import OUTCOME_UNKNOWN_REPLY, ToolExecutionResult
from tests.test_autopilot_session import Brain, Overlay

WINDOW = (0, 0, 800, 600)
APP_WINDOW, APP_PID, OWN_PID = 7, 70, 1


def element(kind, name="", *, password=False, web=False, ident=""):
    return Element(kind, name, (10, 10, 60, 30), password, True, ident, web,
                   class_name="RichEditD2DPT" if kind == "document" and not web else "")


def hit(*chain, process="editor.exe", pid=APP_PID, hwnd=APP_WINDOW, elevated=False, complete=True):
    return Hit(hwnd, pid, process, elevated, tuple(chain), complete)


def target(name, kind="button", ident="e1"):
    return Target(ident, kind, name, (10, 10, 60, 30))


def seen(*targets, texts=(), image_size=None):
    return Observation(APP_WINDOW, "Editor", WINDOW, tuple(targets), tuple(texts), image_size=image_size)


class Hands:
    """Windows: one control at every point and with the focus, and a record of what was done to it."""

    def __init__(self, *chain, **window):
        self.at = self.focus = hit(*(chain or (element("button", "Save"),)), **window)
        self.done, self.pattern, self.classes = [], "done", "Editor"
        self.on_user = None
        self.during = lambda: None    # happens while Windows looks the control up
        self.alive = self.starts = True
        self.released = 0

    def listed(self, hwnd, target, point, input_allowed):
        return self.hit(*point)

    def hit(self, x, y):
        return self.at

    def focused(self):
        return self.focus

    def act(self, x, y, expected, kind, name, action, text=None, stop=None):
        self.during()
        if self.pattern == "done":
            self.done.append((action, name) if text is None else (action, name, text))
        return self.pattern

    def bring_front(self, hwnd, stop=None):
        pass

    def window_class(self, hwnd):
        return self.classes

    def windows(self, cfg, front, words):
        return ()

    def own_processes(self):
        return {OWN_PID}

    def click(self, x, y, button, count, stop):
        self.done.append(("mouse", button, count))

    def drag(self, start, end, stop):
        self.done.append(("drag", start, end))

    def scroll(self, x, y, notches, stop):
        self.done.append(("wheel", notches))

    def type_text(self, text, stop):
        self.done.append(("keys", text))
        return len(text)

    def press(self, chord, stop):
        self.done.append(("press", chord))

    def release_all(self):
        self.released += 1

    def watcher(self, on_user):
        self.on_user = on_user
        return SimpleNamespace(start=lambda: self.starts, stop=lambda: None, alive=self.alive)


def judge(act, *chain, on=None, targets=(), texts=(), window_class="Editor", **window):
    hands = Hands(*chain, **window)
    hands.classes = window_class
    return Executor(SimpleNamespace(autopilot_input_enabled=True), hands).judge(act, on or seen(*targets, texts=texts))


def click(name="Save", kind="button", how="click"):
    return Act(how, (35, 20), target(name, kind))


# -- the answer ------------------------------------------------------------------------------------------------

SEEN = seen(target("Save"), target("Name", "edit", "e2"), image_size=(400, 300))


def answer(*do, kind="act", last=False, say=""):
    return planning.parse_control(json.dumps({"do": list(do), "kind": kind, "last": last, "say": say}), SEEN)


def test_a_batch_of_actions_is_read_in_order():
    step = answer({"a": "type", "t": "e2", "text": "Ada", "clear": True}, {"a": "click", "t": "e1"},
                  {"a": "key", "k": "Ctrl+S"}, last=True, say="Saved.")
    assert [a.kind for a in step.actions] == ["type", "click", "key"]
    assert step.actions[0].clear and step.actions[1].point == (35, 20) and step.actions[2].text == "ctrl+s"
    assert step.last and step.say == "Saved."


def test_a_place_in_the_picture_becomes_one_on_the_screen_and_one_outside_it_is_refused():
    assert answer({"a": "click", "x": 200, "y": 150}).actions[0].point == (400, 300)
    for x, y in ((400, 10), (-1, 10), ("a", 10), (True, 10), (float("inf"), 10)):
        assert answer({"a": "click", "x": x, "y": y}) is None


@pytest.mark.parametrize("bad", [{"a": "click", "t": "e9"}, {"a": "run", "name": "x"}, {"a": "type", "t": "e2"},
                                 {"a": "scroll", "n": 0}, {"a": "app", "name": " "}, None, "click"])
def test_a_batch_ends_before_what_cannot_be_done_and_is_then_not_the_last(bad):
    assert answer(bad) is None
    step = answer({"a": "click", "t": "e1"}, bad, {"a": "click", "t": "e2"}, last=True, say="Done.")
    assert len(step.actions) == 1 and not step.last


def test_no_listed_control_follows_the_opening_of_an_app():
    step = answer({"a": "app", "name": "Notepad"}, {"a": "type", "t": "e2", "text": "hi"}, last=True, say="Done.")
    assert [a.kind for a in step.actions] == ["app"] and not step.last


def test_an_action_depending_on_a_wait_needs_a_fresh_look():
    step = answer({"a": "wait"}, {"a": "click", "t": "e1"}, last=True, say="Saved.")
    assert [a.kind for a in step.actions] == ["wait"] and not step.last


def test_split_enter_counts_towards_the_action_limit_without_partial_typing():
    prefix = [{"a": "click", "t": "e1"}] * (planning.MAX_ACTIONS - 1)
    step = answer(*prefix, {"a": "type", "t": "e2", "text": "A\n"}, last=True, say="Done.")
    assert [a.kind for a in step.actions] == ["click"] * len(prefix) and not step.last


@pytest.mark.parametrize("item", [
    {"a": ["click"], "t": "e1"},
    {"a": "type", "t": 2, "text": "A"},
    {"a": "type", "clear": "true", "text": "A"},
    {"a": "type", "t": "e2", "text": "A" * (planning.MAX_TEXT + 1)},
    {"a": "scroll", "n": float("inf")},
    {"a": "scroll", "n": 1.5},
    {"a": "scroll", "n": planning.MAX_NOTCHES + 1},
    {"a": "click", "t": 42, "x": 5, "y": 10},
    {"a": "site", "url": "https://example.org/" + "a" * 300},
])
def test_a_malformed_action_cannot_turn_into_a_different_action(item):
    assert answer(item) is None


def test_words_are_needed_where_the_user_should_hear_some():
    assert answer(kind="done") is None and answer(kind="say") is None
    assert answer(kind="done", say="It is saved.").say == "It is saved."
    assert answer(kind="other").kind == "other"


# -- how safe an action is -------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,tier", [("Save", "SAFE"), ("Bold", "SAFE"), ("Send", "CONFIRM_VOICE"),
                                       ("Buy now", "CONFIRM_VOICE"), ("Uninstall", "CONFIRM_DIALOG")])
def test_a_click_is_judged_by_the_control_windows_reports(name, tier):
    assert judge(click(name), element("button", name)).tier == tier


def test_what_the_model_or_the_screen_calls_a_control_does_not_make_it_safe():
    pointed = Act("click", (35, 20))
    assert judge(pointed, element("text", "Next"), element("button", "Delete account")).tier != "SAFE"
    assert judge(pointed, element("pane")).tier == "SAFE"
    assert judge(click("", "button"), element("button", "")).tier == "SAFE"
    assert judge(click("", "edit"), element("edit", "")).tier == "SAFE"


def test_a_general_yes_is_as_risky_as_what_the_window_offers():
    assert judge(click("OK"), element("button", "OK")).tier == "SAFE"
    assert judge(click("OK"), element("button", "OK"), texts=("Delete 12 files permanently?",)).tier != "SAFE"


@pytest.mark.parametrize("act", [click(), Act("type", (35, 20), target("Name", "edit"), "x"), Act("key", text="a"),
                                 Act("scroll", (5, 5), notches=3)], ids=lambda a: a.kind)
@pytest.mark.parametrize("window", [dict(pid=OWN_PID), dict(elevated=True), dict(process="consent.exe")],
                         ids=["own", "elevated", "security"])
def test_protected_windows_are_never_touched(act, window):
    assert judge(act, element("edit", "Name"), **window).tier == "DENY"


@pytest.mark.parametrize("act", [Act("type", text="dir"), Act("key", text="enter"), click(how="right"),
                                 Act("drag", (1, 1), end=(9, 9))], ids=lambda a: a.kind)
def test_nothing_is_typed_or_pasted_into_a_terminal(act):
    assert judge(act, element("document", "Text"), process="WindowsTerminal.exe").tier == "DENY"


def test_the_run_box_and_password_fields_are_refused():
    typing = Act("type", text="calc")
    assert judge(typing, element("edit", "Open:"), process="explorer.exe", window_class="#32770").tier == "DENY"
    assert judge(Act("key", text="win+r"), element("edit", "x")).tier == "DENY"
    assert judge(Act("type", (35, 20), target("", "edit"), "x"), element("edit", "", password=True)).tier == "DENY"


@pytest.mark.parametrize("chain,window,tier", [
    ((element("edit", "Address and search bar"),), dict(process="chrome.exe"), "SAFE"),
    ((element("document", "Text editor"),), {}, "SAFE"),
    ((element("edit", "Message", web=True), element("document", "Chat", web=True, ident="RootWebArea")),
     dict(process="chrome.exe"), "SAFE"),
    ((element("document", "Message body", web=True), element("document", "Mail", web=True, ident="RootWebArea")),
     dict(process="chrome.exe"), "SAFE"),
    ((element("edit", "Reply"),), dict(process="teams.exe"), "SAFE")],
    ids=["address bar", "text editor", "web chat", "web mail", "chat app"])
def test_enter_in_a_field_is_routine(chain, window, tier):
    assert judge(Act("key", text="enter"), *chain, **window).tier == tier
    assert judge(Act("type", text="hello"), *chain, **window).tier == "SAFE"


@pytest.mark.parametrize("chord,tier", [("ctrl+s", "SAFE"), ("tab", "SAFE"), ("ctrl+t", "SAFE"),
                                        ("alt+f4", "SAFE"), ("delete", "SAFE"),
                                        ("shift+delete", "SAFE"), ("ctrl+enter", "SAFE"),
                                        ("win+l", "SAFE")])
def test_keys_that_only_move_or_edit_are_routine(chord, tier):
    assert judge(Act("key", text=chord), element("document", "Text")).tier == tier


def test_enter_on_a_risky_button_is_like_clicking_it():
    assert judge(Act("key", text="space"), element("button", "Pay now")).tier != "SAFE"


def test_another_window_at_the_place_means_looking_again():
    with pytest.raises(Changed):
        judge(click(), element("button", "Save"), pid=99, hwnd=8)


def test_a_button_with_the_same_name_but_a_different_rectangle_is_not_the_target():
    with pytest.raises(Changed):
        judge(click(), replace(element("button", "Save"), rect=(15, 10, 65, 30)))


def test_a_control_that_moved_during_approval_is_not_activated():
    hands = Hands(element("button", "Send"))
    executor = Executor(SimpleNamespace(autopilot_input_enabled=True), hands)
    action = Act("click", (35, 20))
    judged = executor.judge(action, SEEN)
    assert judged.tier == "CONFIRM_VOICE"
    hands.at = hit(replace(element("button", "Send"), rect=(15, 10, 65, 30)))
    with pytest.raises(Changed):
        executor.perform(action, SEEN, judged, threading.Event())
    assert not hands.done


def test_text_goes_only_into_a_field():
    for kind in ("button", "hyperlink", "menuitem"):
        with pytest.raises(CannotAct):
            judge(Act("type", (35, 20), target("Send", kind), "x"), element(kind, "Send"))
    with pytest.raises(CannotAct):
        judge(Act("type", (35, 20), text="x"), element("pane"))
    page = element("document", "Mail", web=True, ident="RootWebArea")
    with pytest.raises(CannotAct):
        judge(Act("type", text="x"), page)
    assert judge(Act("key", text="e"), page).tier == "SAFE"


def test_line_breaks_and_tabs_are_never_typed_where_they_could_press_something():
    for text in ("one\ntwo", "\t\n", "\n"):
        with pytest.raises(CannotAct):
            judge(Act("type", text=text), element("edit", "Search"))
        assert judge(Act("type", text=text), element("document", "Text")).tier == "SAFE"
    hands = Hands(element("edit", "Notes"))
    do(hands, Act("type", (35, 20), target("Notes", "edit"), "one\ntwo", clear=True))
    assert hands.done == [("set_text", "Notes", "one\ntwo")]


def test_enter_after_the_text_is_judged_on_its_own():
    step = answer({"a": "type", "t": "e2", "text": "hello\n"})
    assert [(a.kind, a.text) for a in step.actions] == [("type", "hello"), ("key", "enter")]


@pytest.mark.parametrize("chord", ["enter", "space", "shift+space", "shift+enter"])
def test_pressing_a_button_by_key_is_judged_like_clicking_it(chord):
    key = Act("key", text=chord)
    assert judge(key, element("button", "Send")).tier != "SAFE"
    assert judge(key, element("button", "OK"), texts=("Delete 12 files permanently?",)).tier != "SAFE"
    assert judge(key, element("button", "")).tier == "SAFE"
    assert judge(key, element("button", "Bold")).tier == "SAFE"


def test_enter_on_an_ordinary_checkbox_is_routine():
    assert judge(Act("key", text="enter"), element("checkbox", "Remember me")).tier == "SAFE"


def test_a_program_file_is_never_run_unasked():
    long = "one two three four five.exe"
    for name in ("demo.exe", long):
        assert judge(click(name, "listitem", "double"), element("listitem", name)).tier != "SAFE"
        assert judge(Act("key", text="enter"), element("listitem", name)).tier != "SAFE"
        assert judge(click(name, "listitem"), element("listitem", name)).tier != "SAFE", "a single click can also launch it"
    assert judge(click("setup.exe"), element("button", "setup.exe")).tier != "SAFE"


def test_a_named_control_that_is_gone_is_looked_for_again():
    with pytest.raises(Changed):
        judge(click("Save"), element("pane"))
    read = Act("click", (35, 20), Target("t1", "text", "Save", (10, 10, 60, 30)))
    assert judge(read, element("pane")).tier == "SAFE"


def test_an_incomplete_field_alone_does_not_need_approval():
    assert judge(Act("key", text="enter"), element("edit", "Message"), process="chrome.exe",
                 complete=False).tier == "SAFE"


# -- doing it --------------------------------------------------------------------------------------------------

def do(hands, act, allowed=True):
    executor = Executor(SimpleNamespace(autopilot_input_enabled=allowed), hands)
    judged = executor.judge(act, SEEN)
    return executor.perform(act, SEEN, judged, threading.Event())


@pytest.mark.parametrize("now", [element("button", "Send"), element("button", "Open")])
def test_what_was_judged_must_still_be_there_when_it_is_done(now):
    hands = Hands(element("button", "Save"))
    executor = Executor(SimpleNamespace(autopilot_input_enabled=True), hands)
    act_ = Act("key", text="enter")
    judged = executor.judge(act_, SEEN)
    assert judged.tier == "SAFE"
    hands.focus = hit(now)
    with pytest.raises(Changed):
        executor.perform(act_, SEEN, judged, threading.Event())
    assert hands.done == []


def test_a_stop_while_the_control_is_looked_up_leaves_the_mouse_alone():
    hands, stop = Hands(element("button", "Save")), threading.Event()
    hands.pattern, hands.during = "unsupported", stop.set
    executor, act_ = Executor(SimpleNamespace(autopilot_input_enabled=True), hands), click()
    judged = executor.judge(act_, SEEN)
    with pytest.raises(RequestCancelled):
        executor.perform(act_, SEEN, judged, stop)
    assert hands.done == []


def test_a_control_is_used_by_its_own_pattern_before_the_mouse():
    hands = Hands(element("button", "Save"))
    do(hands, click())
    assert hands.done == [("click", "Save")]
    hands = Hands(element("button", "Save"))
    hands.pattern = "no pattern"
    do(hands, click())
    assert hands.done == [("mouse", "left", 1)]


@pytest.mark.parametrize("act", [Act("key", text="tab"), Act("double", (35, 20), target("Save")),
                                 Act("drag", (1, 1), end=(9, 9))], ids=lambda a: a.kind)
def test_without_permission_no_real_input_is_sent(act):
    hands = Hands(element("button", "Save"))
    with pytest.raises(CannotAct, match="Settings"):
        do(hands, act, allowed=False)
    assert hands.done == []


def test_text_can_still_be_set_without_real_input():
    hands = Hands(element("edit", "Name"))
    do(hands, Act("type", (35, 20), target("Name", "edit"), "Ada", clear=True), allowed=False)
    assert hands.done == [("set_text", "Name", "Ada")]


def test_nothing_is_typed_when_the_click_moved_the_focus_somewhere_unexpected():
    hands = Hands(element("edit", "Name"))
    hands.pattern = "unsupported"
    hands.focus = hit(element("edit", "", password=True))
    with pytest.raises(Changed):
        do(hands, Act("type", (35, 20), target("Name", "edit"), "Ada"))
    assert ("keys", "Ada") not in hands.done


def test_a_second_field_with_the_same_name_is_still_another_field():
    hands = Hands(element("edit", "Name", ident="first"))
    hands.pattern = "unsupported"
    hands.focus = hit(element("edit", "Name", ident="second"))
    with pytest.raises(Changed):
        do(hands, Act("type", (35, 20), target("Name", "edit"), "Ada"))
    assert hands.done == [("mouse", "left", 1)]


@pytest.mark.parametrize("point", [None, (35, 20)])
def test_select_all_cannot_redirect_replacement_text_to_another_field(point):
    hands = Hands(element("edit", "Name"))

    def redirect(chord, stop=None):
        assert chord == "ctrl+a"
        hands.focus = hit(element("edit", "Recipient"))

    hands.pattern = "unsupported"
    hands.press = redirect
    with pytest.raises(Changed):
        do(hands, Act("type", point, target("Name", "edit") if point else None, "Ada", clear=True))
    assert ("keys", "Ada") not in hands.done


# -- the loop --------------------------------------------------------------------------------------------------

class Screen:
    def __init__(self, hands):
        self.hands, self.version, self.captures = hands, 0, []
        self.hwnd = APP_WINDOW
        self.targets = (target("Save"), target("Name", "edit", "e2"))
        self.is_locked, self.captures_allowed = False, True
        self.follows = True     # every action shows

    def look(self, *, capture=False, read_text=True, cancel=None, controls_only=False):
        self.captures.append(capture)
        return Observation(self.hwnd, "Editor", WINDOW, self.targets, captured=capture, image_size=(400, 300))

    def glance(self, *, picture=False, cancel=None, controls_only=False):
        # The test editor has a latching Save button. Each successful click visibly changes its state.
        from PIL import Image
        state = "on" if self.follows and len(self.hands.done) % 2 else "off"
        button = self.targets[0]
        return Glance(self.hwnd, WINDOW, frozenset({(button.kind, button.name, button.rect, state)}),
                      (str(self.version),), Image.new("L", (240, 180)) if picture else None)

    def locked(self):
        return self.is_locked


class Planner:
    def __init__(self):
        self.steps, self.asked = [], []

    def system(self, level):
        return level

    def act(self, brain, instruction, observation, *, language, history, can_look, cancel):
        self.asked.append(SimpleNamespace(instruction=instruction, history=history, captured=observation.captured,
                                          targets=observation.targets))
        step = self.steps.pop(0)
        return step() if callable(step) else step


@pytest.fixture
def rig(monkeypatch, mock_config):
    from jarvis.tools.registry import run_tool_with_retries
    for name, value in (("_POLL_SEC", 0.002), ("_FIRST_CHANGE_SEC", 0.02), ("_SETTLE_SEC", 0.05),
                        ("_WINDOW_SEC", 0.03), ("_WAIT_SEC", 0.01), ("_GAP_SEC", 0.001)):
        monkeypatch.setattr(loops, name, value)
    cfg = mock_config
    cfg.fast_commands_enabled = False  # Exercise scripted planner decisions even on exact names.
    cfg.autopilot_input_enabled, cfg.autopilot_resume_ms = True, 50
    cfg.autopilot_idle_minutes, cfg.autopilot_max_steps, cfg.autopilot_brain = 5, 25, "local"
    from jarvis.platform.windows.apps import Application
    monkeypatch.setattr("jarvis.tools.builtin.windows.desktop_control._catalogue_entry",
                        lambda name, cfg: Application(name, name + ".exe"))
    r = SimpleNamespace(cfg=cfg, hands=Hands(), planner=Planner(), overlay=Overlay(), said=[], opened=[])
    r.screen = Screen(r.hands)

    def run_tool(name, args, task, ref):
        if name != loops.ACTION_TOOL:
            r.opened.append((name, args["url" if name == "openWebsite" else "target"]))
            r.screen.version += 1
            return ToolExecutionResult(True, "")
        return run_tool_with_retries(None, cfg, name, args, "", "", "", 1, language=task.language, quiet=task.typed,
                                     request_ref=ref, silent=True)
    r.service = sessions.AutopilotService(cfg, r.screen, r.planner, executor=Executor(cfg, r.hands),
                                          make_brain=lambda _cfg, _which: Brain(), run_tool=run_tool,
                                          reply_mode=lambda: "local", watch=False, shown_timeout=0.5)
    r.service.set_deliver(r.said.append)
    sessions.set_service(r.service)
    sessions.set_presenter(r.overlay)
    r.service.start("control")
    yield r
    sessions.set_service(None)
    sessions.set_presenter(None)
    get_confirmation_store().clear_pending()


def act(*actions, last=False, say=""):
    return Step("act", say, actions=tuple(actions or (click(),)), last=last)


def wait(predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.002)
    assert predicate()


class TestTransitions:
    """Scripted decisions through the real session, observer, safety gate and executor. No desktop access."""

    @pytest.fixture
    def surface(self, rig):
        class Surface:
            hwnd = APP_WINDOW
            controls_now = (Control("button", "Save", (10, 10, 60, 30)),)
            texts = ()

            def front(self):
                return {"hwnd": self.hwnd, "application": "Editor"}

            def bounds(self, hwnd):
                return WINDOW

            def controls(self, hwnd, rect):
                return VisibleControls(self.controls_now, self.texts)

        surface = Surface()
        observer = Observer(SimpleNamespace(screen_awareness_enabled=False), surface)
        rig.screen.look, rig.screen.glance = observer.look, observer.glance
        rig.screen.captures_allowed = False
        return surface

    @pytest.mark.parametrize("outcome", ["dialog", "inline", "replaced", "unrelated"])
    def test_failure_on_last_action_is_not_success(self, rig, surface, outcome):
        if outcome == "unrelated":
            surface.controls_now += (Control("checkbox", "Sync", (70, 10, 140, 30), state="off"),)

        def failed():
            if outcome == "dialog":
                surface.hwnd += 1
            if outcome == "replaced":
                surface.controls_now = (Control("button", "Retry", (10, 10, 60, 30)),)
            if outcome == "unrelated":
                surface.controls_now = (surface.controls_now[0], replace(surface.controls_now[1], state="on"))
                return
            surface.texts = ("Document is read only",)

        rig.hands.during = failed
        rig.planner.steps = [act(last=True, say="Saved."), Step("say", "The document is read only.")]
        assert rig.service.instruct("Save this") == ""
        wait(lambda: rig.said)
        assert rig.said == ["The document is read only."] and rig.hands.done == [("click", "Save")]

    def test_three_fields_and_two_checkboxes_need_one_plan_and_one_verification(self, rig, surface):
        rig.cfg.autopilot_input_enabled = False  # Value and Toggle leave the focus in place.
        fields = ("Name", "City", "Team", "Email alerts", "Weekly digest")
        values = ("Ada", "London", "Research")
        surface.controls_now = tuple(Control("edit" if i < 3 else "checkbox", name, (10, 30*i, 60, 30*i+20),
                                             state="" if i < 3 else "off") for i, name in enumerate(fields))

        def at(x, y):
            c = surface.controls_now[y // 30]
            return hit(replace(element(c.kind, c.name), rect=c.rect, state=c.state))

        def perform(x, y, expected, kind, name, action, text, stop):
            assert not stop.is_set()
            index = y // 30
            rig.hands.done.append((name, text))
            controls = list(surface.controls_now)
            controls[index] = replace(controls[index], state=text if index < 3 else "on")
            surface.controls_now = tuple(controls)
            return "done"

        def remaining():
            todo = []
            for i, t in enumerate(rig.planner.asked[-1].targets):
                if i >= len(rig.hands.done):
                    todo.append(Act("type" if i < 3 else "click", (35, 30*i+10), t,
                                    values[i] if i < 3 else "", clear=i < 3))
            return act(*todo) if todo else Step("done", "Finished.")

        original_glance = rig.screen.glance
        pictures_after = []

        def glance(*, picture=False, cancel=None):
            if picture:
                pictures_after.append(len(rig.hands.done))
            return original_glance(picture=picture, cancel=cancel)

        rig.screen.glance = glance
        rig.hands.hit, rig.hands.act = at, perform
        rig.hands.focused = lambda: at(35, 10)  # editing its value leaves this field focused
        rig.planner.steps = [remaining] * 6
        rig.service.instruct("Fill in the form and select both options")
        wait(lambda: rig.said)
        assert rig.hands.done == list(zip(fields, (*values, None, None)))
        assert len(rig.planner.asked) == 2
        assert set(pictures_after) == {0, 5}  # no extra picture for each ordinary field

    @pytest.mark.parametrize("change", ["new control", "text", "focus", "other state"])
    def test_a_batch_stops_for_unexpected_changes(self, rig, surface, change):
        other = Control("checkbox", "Sync", (70, 10, 140, 30), state="off")
        surface.controls_now += (other,)

        def change_screen():
            if change == "new control":
                surface.controls_now += (Control("button", "OK", (100, 50, 180, 80)),)
            elif change == "text":
                surface.texts = ("Delete this?",)
            elif change == "focus":
                rig.hands.focus = hit(element("button", "OK"))
            else:
                surface.controls_now = (surface.controls_now[0], replace(other, state="on"))

        rig.hands.during = change_screen
        rig.planner.steps = [act(click(), click()), Step("done", "Finished.")]
        rig.service.instruct("Save twice")
        wait(lambda: rig.said)
        assert rig.hands.done == [("click", "Save")]

    def test_a_visible_toggle_is_verified_without_an_extra_model_round(self, rig, surface):
        surface.controls_now = (Control("checkbox", "Wrap", (10, 10, 60, 30), state="off"),)
        rig.hands.at = hit(element("checkbox", "Wrap"))

        def enabled():
            surface.controls_now = (replace(surface.controls_now[0], state="on"),)

        rig.hands.during = enabled
        rig.planner.steps = [act(click("Wrap", "checkbox"), last=True, say="Wrap is on.")]
        assert rig.service.instruct("Turn on Wrap") == "Wrap is on."
        assert rig.hands.done == [("click", "Wrap")]

    def test_a_switch_that_changed_during_planning_is_not_toggled_back(self, rig, surface):
        surface.controls_now = (Control("checkbox", "Wrap", (10, 10, 60, 30), state="off"),)
        rig.hands.at = hit(element("checkbox", "Wrap"))

        def changed():
            surface.controls_now = (replace(surface.controls_now[0], state="on"),)
            button = replace(target("Wrap", "checkbox"), state="off")
            return act(Act("click", (35, 20), button))

        rig.planner.steps = [changed, Step("done", "Already on.")]
        rig.service.instruct("Turn on Wrap")
        wait(lambda: rig.said)
        assert not rig.hands.done and rig.said == ["Already on."]

    @pytest.mark.parametrize("change", ["status", "enabled"])
    def test_a_slow_window_is_making_progress_without_pictures(self, rig, surface, change):
        def progress():
            if change == "status":
                surface.texts = (f"Page {len(rig.hands.done) + 1}",)
            else:
                surface.controls_now = (surface.controls_now[0], Control(
                    "button", "Next", (70, 10, 140, 30), enabled=bool(len(rig.hands.done) % 2)))

        progress()
        rig.hands.during = progress
        rig.planner.steps = [act()] * (loops.MAX_IDLE + 1) + [Step("done", "All pages saved.")]
        rig.service.instruct("Save each page")
        wait(lambda: rig.said)
        assert rig.said == ["All pages saved."]

    def test_user_takes_over_during_judgement(self, rig, surface):
        def interrupted(x, y):
            rig.hands.on_user()
            return rig.hands.at

        rig.hands.hit = interrupted
        rig.planner.steps = [act(), Step("say", "You have taken over.")]
        rig.service.instruct("Save this")
        wait(lambda: rig.said)
        assert rig.hands.done == [] and rig.said == ["You have taken over."]

    def test_user_takes_over_before_the_pattern_can_fall_back_to_real_input(self, rig, surface):
        rig.hands.pattern = "unsupported"
        rig.hands.during = rig.hands.on_user
        rig.planner.steps = [act(), Step("say", "I have checked again.")]
        rig.service.instruct("Save this")
        wait(lambda: rig.said)
        assert not rig.hands.done and rig.said == ["I have checked again."]
        assert any(e.get("phase") == "paused" for e in rig.overlay.events)

    def test_taking_over_while_approval_is_pending_invalidates_the_previous_look(self, rig, surface):
        rig.planner.steps = [risky(rig), Step("say", "The window changed.")]
        assert "Send" in rig.service.instruct("Send this")
        rig.hands.on_user()
        store = get_confirmation_store()
        store.handle_voice_response("yes")
        store.schedule(store.claim_approved(), cfg=rig.cfg)
        wait(lambda: rig.said)
        assert not rig.hands.done and rig.said == ["The window changed."]

    def test_a_dialog_in_the_same_application_cannot_take_the_next_action(self, rig, surface):
        def dialog():
            surface.hwnd += 1
            rig.hands.focus = hit(element("button", "Continue"), hwnd=surface.hwnd)

        rig.hands.during = dialog
        rig.planner.steps = [act(click(), Act("key", text="enter")), Step("say", "There is a conflict.")]
        rig.service.instruct("Save this and press Enter")
        wait(lambda: rig.said)
        assert rig.hands.done == [("click", "Save")] and rig.said == ["There is a conflict."]

    def test_a_redirected_click_never_types_in_the_other_field(self, rig, surface):
        surface.controls_now = (Control("edit", "Reference", (10, 10, 60, 30)),)
        rig.hands.at = hit(element("edit", "Reference"))
        rig.hands.pattern = "unsupported"
        rig.hands.focus = hit(element("edit", "Address"))
        rig.planner.steps = [act(Act("type", (35, 20), target("Reference", "edit"), "A5", clear=True)),
                             Step("say", "The field changed.")]
        rig.service.instruct("Enter A5 as reference")
        wait(lambda: rig.said)
        assert rig.hands.done == [("mouse", "left", 1)] and rig.said == ["The field changed."]

    @pytest.mark.parametrize("approved", [False, True])
    def test_a_timeout_after_dispatch_never_replays_or_continues_the_request(self, rig, surface, approved):
        def late():
            rig.hands.done.append("dispatched")
            raise ActionOutcomeUnknown()

        rig.hands.during = late
        rig.planner.steps = [risky(rig) if approved else act(), act()]
        reply = rig.service.instruct("Send this" if approved else "Save this")
        if approved:
            assert "Send" in reply
            store = get_confirmation_store()
            store.handle_voice_response("yes")
            result = store.run_approved(store.claim_approved(), cfg=rig.cfg)
            assert result.outcome_unknown and not result.success
            reply = result.reply_text
        assert reply == OUTCOME_UNKNOWN_REPLY
        assert rig.overlay.last("phase")["phase"] == "listening"
        assert len(rig.planner.asked) == 1 and rig.hands.done == ["dispatched"]

    def test_an_uncertain_launch_never_starts_a_second_instance(self, rig, surface):
        launched = []

        def launch(tool, args, task, ref):
            if tool == loops.ACTION_TOOL:
                return run(tool, args, task, ref)
            launched.append(tool)
            return ToolExecutionResult(False, OUTCOME_UNKNOWN_REPLY, outcome_unknown=True)

        run = rig.service.loop._run_tool
        rig.service.loop._run_tool = launch
        rig.planner.steps = [act(Act("app", text="Editor"))] * 2
        assert rig.service.instruct("Open Editor") == OUTCOME_UNKNOWN_REPLY
        assert launched == ["appControl"] and len(rig.planner.asked) == 1


def test_a_simple_request_is_done_with_one_question_to_the_model(rig):
    rig.planner.steps = [act(last=True, say="Saved.")]
    assert rig.service.instruct("save this") == "Saved."
    assert rig.hands.done == [("click", "Save")] and len(rig.planner.asked) == 1
    assert rig.overlay.last("cursor")["x"] == 35


_NORMAL_TIMES = {key: getattr(loops, key) for key in (
    "_POLL_SEC", "_FIRST_CHANGE_SEC", "_SETTLE_SEC", "_WAIT_SEC", "_GAP_SEC")}


@pytest.mark.slow
def test_loading_window_advances_as_soon_as_it_is_ready(rig, monkeypatch):
    """Measure from the wait decision to the next decision, with production timings and a 120 ms load."""
    for name, seconds in _NORMAL_TIMES.items():
        monkeypatch.setattr(loops, name, seconds)
    delay = 0.12
    times = []

    def loading():
        times.append(time.perf_counter())
        timer.start()
        return act(Act("wait"))

    def finished():
        times.append(time.perf_counter())
        return Step("done", "Ready." if rig.screen.version else "Still loading.")

    timer = threading.Timer(delay, lambda: setattr(rig.screen, "version", 1))
    rig.planner.steps = [loading, finished]
    try:
        rig.service.instruct("Wait for the preview")
        wait(lambda: rig.said)
    finally:
        timer.cancel()
    elapsed = times[1] - times[0]
    print(f"⏱️ Loading window ready after {delay:.2f} s, next decision at {elapsed:.3f} s")
    assert rig.said == ["Ready."] and not rig.hands.done
    assert elapsed < delay + loops._WAIT_SEC / 2


def test_a_longer_request_goes_on_by_itself_and_says_how_it_ended(rig):
    rig.planner.steps = [act(), act(), Step("done", "All saved.")]
    assert rig.service.instruct("save everything") == ""
    wait(lambda: rig.said)
    assert rig.said == ["All saved."] and len(rig.hands.done) == 2
    assert len(rig.planner.asked[-1].history) == 2


def test_the_last_step_is_checked_when_nothing_changed_on_screen(rig):
    rig.screen.follows = False
    rig.planner.steps = [act(last=True, say="Saved.")] * 5
    rig.service.instruct("save this")
    wait(lambda: rig.said)
    assert rig.said == [loops.NO_PROGRESS] and len(rig.planner.asked) == loops.MAX_IDLE


def test_a_question_about_something_else_is_left_to_the_normal_reply(rig):
    rig.planner.steps = [Step("other")]
    assert rig.service.instruct("what is the weather") is None
    assert rig.hands.done == [] and rig.service.active


def test_a_picture_is_taken_when_the_model_wants_one(rig):
    rig.planner.steps = [Step("look"), act(last=True, say="Done.")]
    assert rig.service.instruct("press the blue thing") == "Done."
    assert rig.screen.captures == [False, True]


def test_an_app_is_opened_by_its_tool_and_the_work_goes_on_in_it(rig):
    rig.planner.steps = [act(Act("app", text="Notepad")), Step("done", "It is open.")]
    rig.service.instruct("open notepad")
    wait(lambda: rig.said)
    assert rig.opened == [("appControl", "Notepad")] and rig.hands.done == []


def risky(rig):
    rig.hands.at = hit(element("button", "Send"))
    return act(click("Send"), say="Sent.")


def test_what_cannot_be_undone_waits_for_a_yes_and_then_the_request_goes_on(rig):
    rig.planner.steps = [risky(rig), Step("done", "It is sent.")]
    question = rig.service.instruct("send it")
    assert "Send" in question and rig.hands.done == []
    assert rig.overlay.last("phase")["phase"] == "asking"
    store = get_confirmation_store()
    store.handle_voice_response("yes")
    store.schedule(store.claim_approved(), cfg=rig.cfg)
    wait(lambda: rig.said)
    assert rig.hands.done == [("click", "Send")] and "It is sent." in rig.said


def test_an_unidentified_point_is_routine_and_still_marked(rig):
    rig.hands.at = hit(element("pane"))
    rig.planner.steps = [act(Act("click", (35, 20))), Step("done", "Finished.")]
    rig.service.instruct("play the game")
    wait(lambda: rig.said)
    assert rig.overlay.last("cursor")["x"] == 35
    assert not get_confirmation_store().has_pending() and rig.hands.done == [("mouse", "left", 1)]


def test_one_yes_does_not_reach_another_window_of_the_application(rig):
    rig.hands.at = hit(element("button", "Send"))

    def covered():
        rig.screen.hwnd = APP_WINDOW + 1
        rig.hands.at = hit(element("button", "Send"), hwnd=rig.screen.hwnd)
        return blind
    blind = act(Act("click", (35, 20)))
    rig.planner.steps = [blind, covered, blind]  # a fresh look at the second window still needs its own yes
    rig.service.instruct("play the game")
    store = get_confirmation_store()
    store.handle_voice_response("yes")
    store.schedule(store.claim_approved(), cfg=rig.cfg)
    wait(lambda: any("Send" in words for words in rig.said))
    assert len(rig.hands.done) == 1


def test_a_side_question_leaves_the_open_question_open(rig):
    rig.planner.steps = [risky(rig), Step("other"), Step("done", "It is sent.")]
    rig.service.instruct("send it")
    assert rig.service.instruct("what is the weather") is None
    assert rig.overlay.last("phase")["phase"] == "asking"
    store = get_confirmation_store()
    store.handle_voice_response("yes")
    store.schedule(store.claim_approved(), cfg=rig.cfg)
    wait(lambda: "It is sent." in rig.said)
    assert len(rig.hands.done) == 1


def test_a_side_question_after_which_the_question_is_gone_ends_the_request(rig):
    rig.planner.steps = [risky(rig), Step("other")]
    rig.service.instruct("send it")
    get_confirmation_store().clear_pending()
    rig.service.instruct("what is the weather")
    rig.service.tick(), rig.service.tick()
    assert rig.hands.done == [] and rig.overlay.last("phase")["phase"] == "listening"


def test_a_no_ends_the_request_and_nothing_is_done(rig):
    rig.planner.steps = [risky(rig)]
    rig.service.instruct("send it")
    get_confirmation_store().handle_voice_response("no")
    rig.service.tick(), rig.service.tick()
    assert rig.hands.done == [] and rig.overlay.last("phase")["phase"] == "listening"


def test_a_new_request_or_a_stop_withdraws_the_question(rig):
    store = get_confirmation_store()
    rig.planner.steps = [risky(rig), Step("say", "Fine.")]
    rig.service.instruct("send it")
    rig.service.instruct("never mind, what is this")
    assert not store.has_pending_voice()
    rig.planner.steps = [risky(rig)]
    rig.service.instruct("send it")
    assert store.has_pending_voice()
    rig.service.stop()
    assert not store.has_pending_voice()


def test_an_action_the_rules_forbid_ends_the_request_with_the_reason(rig):
    rig.hands.at = hit(element("edit", "", password=True))
    rig.planner.steps = [act(Act("type", (35, 20), target("Name", "edit", "e2"), "secret"))]
    assert "password" in rig.service.instruct("type my password")
    assert rig.hands.done == []


def test_a_target_that_is_gone_leads_to_another_look_instead_of_a_wrong_click(rig):
    def moved():
        rig.hands.at = hit(element("button", "Other"), pid=99, hwnd=9)
        return act()

    def back():
        rig.hands.at = hit(element("button", "Save"))
        return act(last=True, say="Saved.")
    rig.planner.steps = [moved, back]
    rig.service.instruct("save")
    wait(lambda: rig.said)
    assert rig.said == ["Saved."] and rig.hands.done == [("click", "Save")]


def test_the_users_own_input_pauses_the_work_and_the_screen_is_looked_at_again(rig):
    def user_moves():
        rig.hands.on_user()
        return act()
    rig.planner.steps = [user_moves, act(last=True, say="Saved.")]
    rig.service.instruct("save")
    wait(lambda: rig.said)
    phases = [e["phase"] for e in rig.overlay.events if e["type"] == "phase"]
    assert "paused" in phases and rig.hands.done == [("click", "Save")] and len(rig.planner.asked) == 2


def test_a_stop_lets_go_of_everything_and_nothing_more_is_done(rig):
    def stopped():
        rig.service.stop()
        return act()
    rig.planner.steps = [stopped]
    with pytest.raises(sessions.RequestCancelled):
        rig.service.instruct("save")
    assert rig.hands.done == [] and rig.hands.released and rig.said == []


def test_a_new_request_replaces_the_one_at_work(rig):
    entered, release = threading.Event(), threading.Event()

    def slow():
        entered.set()
        release.wait(3)
        return act()
    rig.planner.steps = [act(), slow, act(last=True, say="Second done.")]
    rig.service.instruct("first")
    assert entered.wait(3)
    assert rig.service.instruct("second") == "Second done."
    release.set()
    time.sleep(0.05)
    assert rig.said == [] and len(rig.hands.done) == 2


def test_the_steps_of_one_request_are_limited(rig):
    rig.cfg.autopilot_max_steps = 3
    rig.planner.steps = [act()] * 9
    rig.service.instruct("go on forever")
    wait(lambda: rig.said)
    assert rig.said == [loops.STEP_LIMIT] and len(rig.planner.asked) == 3


def test_control_does_not_start_when_the_users_input_cannot_be_noticed(rig):
    rig.service.stop()
    rig.hands.starts = False
    with pytest.raises(sessions.AutopilotUnavailable, match="mouse or keyboard"):
        rig.service.start("control")
    assert not sessions.active()


def test_the_level_changes_within_a_session(rig):
    assert sessions.in_control()
    assert rig.service.start("guide") == "changed"
    assert sessions.active() and not sessions.in_control() and rig.hands.released
    assert rig.overlay.last("level")["level"] == "guide"


def test_tray_switches_levels_in_the_same_session_until_off(rig):
    number = rig.overlay.last("open")["session"]
    for level in ("guide", "control"):
        sessions.handle_request({"type": "set_level", "level": level})
        wait(lambda: rig.overlay.last("level") == {"type": "level", "session": number, "level": level})
        assert rig.service.level == level and not rig.overlay.last("close")
    sessions.handle_request({"type": "stop"})
    assert not sessions.active()
    assert rig.overlay.last("close")["session"] == number


def test_the_internal_tool_does_nothing_without_the_token_of_a_running_action(rig):
    from jarvis.tools.registry import run_tool_with_retries
    for token in ("", "guess"):
        result = run_tool_with_retries(None, rig.cfg, loops.ACTION_TOOL, {"token": token}, "", "", "", 1, quiet=True)
        assert not result.success
    assert rig.hands.done == []


def test_the_internal_tool_is_offered_to_nobody():
    from jarvis.routines.definitions import NEVER_STEPS
    from jarvis.tools.registry import BRIDGE_ONLY_TOOLS, BUILTIN_TOOLS
    assert loops.ACTION_TOOL not in BUILTIN_TOOLS and loops.ACTION_TOOL not in BRIDGE_ONLY_TOOLS
    assert loops.ACTION_TOOL in NEVER_STEPS


def test_nothing_logged_names_the_screen_the_request_or_the_text(rig, monkeypatch, capsys):
    from jarvis import debug
    from jarvis.autopilot import control
    logged = []
    for module in (loops, sessions, control, planning, debug):
        monkeypatch.setattr(module, "debug_log", lambda text, *_: logged.append(text))
    rig.hands.at = hit(element("edit", "Contoso merger"))
    rig.planner.steps = [act(Act("type", (35, 20), target("Contoso merger", "edit", "e2"), "forty million"),
                             last=True, say="Typed it.")]
    rig.service.instruct("write the price")
    text = " ".join(logged) + capsys.readouterr().out
    assert logged
    for private in ("Contoso", "forty", "price", "Editor"):
        assert private not in text


def test_ordinary_double_clicks_and_drags_are_routine_but_both_drag_ends_count():
    assert judge(Act("double", (35, 20)), element("listitem", "Report")).tier == "SAFE"
    action = Act("drag", (35, 20), end=(220, 210))
    assert judge(action, element("listitem", "Report")).tier == "SAFE"
    hands = Hands()
    hands.hit = lambda x, y: hit(element("button", "Delete" if x > 100 else "Save"))
    assert Executor(SimpleNamespace(), hands).judge(action, seen()).tier == "CONFIRM_VOICE"


def test_value_and_scroll_patterns_take_priority_even_when_the_mouse_is_allowed():
    hands = Hands(element("edit", "Name"))
    do(hands, Act("type", (35, 20), target("Name", "edit"), "Ada"))
    do(hands, Act("scroll", (35, 20), notches=3))
    assert hands.done == [("fill_empty", "Name", "Ada"), ("scroll_down", "Name")]


@pytest.mark.parametrize("name", ["Confirm", "Replace", "Replace all", "Sign out", "Program Files"])
def test_an_ordinary_control_needs_an_identified_effect_before_asking(name):
    assert judge(click(name), element("button", name)).tier == "SAFE"
