"""Opening sites and apps where the user wants them: one decision, or none, and while the user is still talking."""
import json
import threading
from types import SimpleNamespace

import pytest

from jarvis.autopilot import loop as loops, planner as planning
from jarvis.autopilot.control import Act
from jarvis.autopilot.observer import Glance
from jarvis.autopilot.planner import Step
from jarvis.platform.windows import _bounded, displays, websites, workspaces
from jarvis.platform.windows.control_actions import Element
from jarvis.tools.types import ToolExecutionResult
from tests.test_autopilot_control import WINDOW, act, answer, click, element, hit, rig as rig, seen, target, wait
from tests.test_autopilot_direct import quick as quick
from tests.test_autopilot_windows import desktop as desktop

YOUTUBE, DOCS = "youtube.com", "docs.google.com"


@pytest.fixture
def opened(rig, desktop):
    """Every launch with where it was asked to go. ``fail`` replaces its outcome."""
    calls, state = [], SimpleNamespace(fail=None)
    inner = rig.service.loop._run_tool

    def run_tool(name, args, task, ref):
        if name == loops.ACTION_TOOL:
            return inner(name, args, task, ref)
        guard = _bounded.launch_guard.get()
        calls.append((name, args.get("url") or args.get("target"), args.get("monitor"), args.get("state"), guard.zone))
        rig.screen.version += 1
        return state.fail or ToolExecutionResult(True, "{}")
    rig.service.loop._run_tool = run_tool
    return SimpleNamespace(calls=calls, state=state)


def sides(opened):
    return [(next(site for site in (YOUTUBE, DOCS) if site in url), monitor, zone and zone[0])
            for _, url, monitor, _, zone in opened.calls]


BOTH = [(YOUTUBE, "display1", 0), (DOCS, "display1", .5)]


# -- one decision for the whole request --------------------------------------------------------------------------

def test_sites_and_windows_can_follow_one_another_in_one_answer():
    step = answer({"a": "site", "url": YOUTUBE, "place": "left"}, {"a": "app", "name": "Notepad", "place": "right"},
                  last=True, say="Done.")
    assert [(a.kind, a.place) for a in step.actions] == [("site", "left"), ("app", "right")] and step.last


@pytest.mark.parametrize("place", ["middle", 3, ""])
def test_an_unknown_place_is_refused(place):
    assert answer({"a": "site", "url": YOUTUBE, "place": place}) is None


def test_two_sites_side_by_side_take_one_decision(rig, opened):
    rig.planner = rig.service.loop._planner = type(rig.planner)()
    rig.planner.steps = [act(Act("site", text="https://youtube.com", place="left"),
                             Act("site", text="https://docs.google.com", place="right"), last=True, say="Side by side.")]
    rig.service.instruct("youtube left, docs right")
    assert sides(opened) == BOTH and len(rig.planner.asked) == 1


def test_an_opened_site_that_shows_ends_the_request(rig):
    rig.planner.steps = [act(Act("site", text="https://youtube.com"), last=True, say="YouTube is open.")]
    assert rig.service.instruct("open youtube") == "YouTube is open."
    assert len(rig.opened) == 1 and len(rig.planner.asked) == 1


def test_a_verified_window_move_ends_the_request_when_it_was_all(rig, desktop):
    desktop.answers.append({"kind": "act", "last": True, "say": "Moved.",
                            "do": [{"a": "window", "t": "w2", "op": "right"}]})
    assert rig.service.instruct("move the browser right") == "Moved."
    assert len(desktop.prompts) == 1 and len(desktop.actions) == 1


def test_an_open_app_is_moved_rather_than_launched(rig, desktop, opened):
    desktop.answers.append({"kind": "act", "last": True, "say": "Done.",
                            "do": [{"a": "app", "name": "Chrome", "place": "left"},
                                   {"a": "site", "url": DOCS, "place": "right"}]})
    assert rig.service.instruct("chrome left and docs right") == "Done."
    assert [a[:2] for a in desktop.actions] == [("place", 8)] and sides(opened) == BOTH[1:]


def test_a_site_that_opened_but_was_not_placed_is_not_opened_again(rig, opened):
    opened.state.fail = ToolExecutionResult(False, json.dumps({"launch": "accepted", "placement": "failed"}),
                                            "It did not fit.")
    rig.planner = rig.service.loop._planner = type(rig.planner)()
    rig.planner.steps = [act(Act("site", text="https://youtube.com", place="left"), last=True, say="Done."),
                         Step("say", "It is open, but I could not move it.")]
    rig.service.instruct("youtube left")
    wait(lambda: len(rig.planner.asked) == 2)
    assert len(opened.calls) == 1
    assert "opened" in rig.planner.asked[1].history[-1] and "not" in rig.planner.asked[1].history[-1]


# -- without a model, and during speech ---------------------------------------------------------------------------

@pytest.mark.parametrize("words", [
    "Open a YouTube tab on the left and a new Google Docs tab on the right",
    "Open YouTube on the left and open Google Docs on the right.",
    "open youtube.com to the left, and then Google Docs to the right",
])
def test_known_sites_need_no_model(quick, desktop, opened, words):
    assert quick.service.instruct(words)
    assert sides(opened) == BOTH and not desktop.prompts


def test_the_first_site_opens_before_the_sentence_ends(quick, desktop, opened):
    voice = quick.service.speech()
    for words in ("Open a YouTube tab on", "Open a YouTube tab on the left"):
        voice.submit(words, "en")
        assert voice.idle.wait(2) and not opened.calls
    voice.submit("Open a YouTube tab on the left and", "en")
    assert voice.idle.wait(2) and sides(opened) == BOTH[:1] and not quick.said
    voice.submit("Open a YouTube tab on the left and a new Google", "en")
    assert voice.idle.wait(2) and sides(opened) == BOTH[:1]
    voice.submit("Open a YouTube tab on the left and a new Google Docs tab on the right.", "en", final=True)
    assert voice.idle.wait(2) and sides(opened) == BOTH and len(quick.said) == 1
    assert not desktop.prompts


def test_a_repeated_transcription_opens_a_site_once(quick, opened):
    voice = quick.service.speech()
    voice.submit("Open YouTube on the left and", "en")
    assert voice.idle.wait(2)
    voice.submit("Open YouTube on the left and open YouTube on the left and", "en")
    assert voice.idle.wait(2) and len(opened.calls) == 1


@pytest.mark.parametrize("words", ["Open YouTube on the left, no wait, and", "Don't open YouTube on the left and",
                                   "Open Birchwood on the left and", "Open a new tab on the left and"])
def test_a_correction_or_an_unknown_name_opens_nothing_early(quick, opened, words):
    voice = quick.service.speech()
    voice.submit(words, "en")
    assert voice.idle.wait(2) and not opened.calls


def test_a_plain_site_waits_for_the_finished_sentence(quick, desktop, opened):
    voice = quick.service.speech()
    voice.submit("Open YouTube", "en")
    assert voice.idle.wait(2) and not opened.calls
    voice.submit("Open YouTube.", "en", final=True)
    assert voice.idle.wait(2) and len(opened.calls) == 1 and opened.calls[0][2:] == (None, None, None)
    assert not desktop.prompts


def test_an_installed_app_is_told_from_a_page(quick, opened, monkeypatch):
    from jarvis.platform.windows.apps import APP_INDEX, Application
    monkeypatch.setattr(APP_INDEX, "snapshot", lambda: [Application("Spotify", "spotify.lnk", "spotify.exe")])
    quick.service.instruct("Open Spotify on the left")
    quick.service.instruct("Open a Spotify tab on the left")
    assert [c[0] for c in opened.calls] == ["appControl", "openWebsite"]


# -- typing and Enter ---------------------------------------------------------------------------------------------

def field(name="Search", **kw):
    return Element("edit", name, (10, 10, 60, 30), False, True, "", kw.get("web", False), runtime_id=(4, 2))


def typed_then_enter(rig, after):
    rig.screen.targets = (target("Search", "edit"),)
    rig.hands.at = rig.hands.focus = hit(field(), complete=True)
    rig.hands.pattern = "unsupported"
    glance = rig.screen.glance

    def look_again(**kw):
        now = glance(**kw)
        return after(now) if any(d[0] == "keys" for d in rig.hands.done) else now
    rig.screen.glance = look_again
    rig.planner.steps = [act(Act("type", (35, 20), target("Search", "edit"), "trains"), Act("key", text="enter")),
                         Step("done", "Here are the trains.")]


def test_enter_follows_typing_although_suggestions_appeared(rig):
    typed_then_enter(rig, lambda g: Glance(g.hwnd, g.rect, g.controls | {("listitem", "trains to Bath", (0, 40, 90, 60), "")},
                                           ("3 suggestions",)))
    rig.service.instruct("search for trains")
    wait(lambda: rig.said)
    assert rig.hands.done[-1] == ("press", "enter") and len(rig.planner.asked) == 2


def test_a_send_button_that_appears_while_typing_still_asks(rig):
    rig.screen.targets = (target("Message", "edit"),)
    typed_then_enter(rig, lambda g: Glance(g.hwnd, g.rect, g.controls | {("button", "Send", (70, 10, 99, 30), "")}))
    rig.hands.at = rig.hands.focus = hit(field("Message"))
    rig.screen.targets = (target("Message", "edit"),)
    rig.planner.steps[0] = act(Act("type", (35, 20), target("Message", "edit"), "hello"), Act("key", text="enter"))
    reply = rig.service.instruct("write hello")
    assert "Send" in reply and ("press", "enter") not in rig.hands.done


@pytest.mark.parametrize("why", ["focus", "dialog"])
def test_enter_never_reaches_another_field_or_a_dialog(rig, why):
    def after(g):
        if why == "focus":
            rig.hands.focus = hit(Element("edit", "Amount", (10, 90, 60, 99), False, True, "", False, runtime_id=(9,)))
            return g
        return Glance(g.hwnd, g.rect, g.controls, g.texts, dialogs=(("x", (0, 0, 9, 9)),))
    typed_then_enter(rig, after)
    rig.service.instruct("search for trains")
    wait(lambda: rig.said)
    assert ("press", "enter") not in rig.hands.done


# -- a page that never stands still -------------------------------------------------------------------------------

def test_a_moving_picture_does_not_hold_up_the_next_step(rig, monkeypatch):
    """A video plays on: the controls have settled, and that is enough."""
    from PIL import Image
    monkeypatch.setattr(loops, "_SETTLE_SEC", 5.)
    monkeypatch.setattr(loops, "_CALM_SEC", .02)
    frames = iter(range(10 ** 6))

    def glance(**kw):
        shade = 255 * (next(frames) % 2)
        return Glance(7, WINDOW, frozenset({("button", "Save", (10, 10, 60, 30), "")}), (),
                      Image.new("L", (240, 180), shade))
    rig.screen.glance = glance
    rig.planner.steps = [act(), Step("done", "Playing.")]
    finished = threading.Event()
    threading.Thread(target=lambda: (rig.service.instruct("play it"), finished.set()), daemon=True).start()
    wait(lambda: len(rig.planner.asked) == 2)


# -- Windows ------------------------------------------------------------------------------------------------------

def test_a_placed_site_checks_the_request_right_before_launching(monkeypatch):
    launched, stop = [], threading.Event()
    monitor = displays.Monitor("display1", (0, 0, 800, 600), (0, 0, 800, 560), True)
    monkeypatch.setattr(workspaces, "find_browser", lambda name: workspaces.Browser("chrome", "chrome", "chrome.exe"))
    monkeypatch.setattr(workspaces, "open_browser_window", lambda *a, **k: launched.append(a) or {
        "hwnd": 1, "process": "chrome", "monitor": "display1", "rectangle": [0, 0, 400, 560], "state": "restore"})
    stop.set()
    context = _bounded.launch_guard.set(_bounded.LaunchGuard("youtube.com", stop))
    try:
        with pytest.raises(PermissionError):
            websites.open_website("youtube.com", None, (monitor, (0, 0, 400, 560), "restore"))
    finally:
        _bounded.launch_guard.reset(context)
    assert not launched


@pytest.mark.parametrize("name,host", [("YouTube", YOUTUBE), ("google docs", DOCS), ("Example.org", "example.org")])
def test_a_site_is_known_by_its_name_or_address(name, host):
    assert host in websites.known_site(name)


@pytest.mark.parametrize("name", ["birchwood", "", "my notes", "file:x", "you tube videos", "report.pdf x"])
def test_an_unknown_name_is_never_turned_into_an_address(name):
    assert websites.known_site(name) is None


# -- something that is not on the screen yet ----------------------------------------------------------------------

def test_a_request_can_go_on_in_what_it_opens():
    step = answer({"a": "app", "name": "Notepad"}, {"a": "click", "name": "File"}, {"a": "type", "name": "Search",
                  "text": "trains\n"}, last=True, say="Done.")
    assert [(a.kind, a.name or a.text) for a in step.actions] == [
        ("app", "Notepad"), ("click", "File"), ("type", "Search"), ("key", "enter")] and step.last


def test_text_can_go_straight_into_an_app_that_opens():
    step = answer({"a": "app", "name": "Notepad"}, {"a": "type", "text": "hi"}, last=True, say="Done.")
    assert [a.kind for a in step.actions] == ["app", "type"] and step.last


@pytest.mark.parametrize("item", [{"a": "click", "t": "e1"}, {"a": "click", "x": 5, "y": 5}, {"a": "key", "k": "delete"},
                                  {"a": "click", "name": ""}, {"a": "click", "name": 3}])
def test_a_control_of_the_old_screen_never_follows_something_that_opens(item):
    step = answer({"a": "app", "name": "Notepad"}, item, last=True, say="Done.")
    assert [a.kind for a in step.actions] == ["app"] and not step.last


def appears(rig, *targets, after=3):
    """The named controls come up only some looks after the site opened."""
    looks, look = [], rig.screen.look

    def later(**kw):
        if rig.opened:
            looks.append(1)
        if len(looks) > after:
            rig.screen.targets = targets
        return look(**kw)
    rig.screen.look = later


def test_a_button_of_a_page_that_is_still_loading_is_waited_for(rig, monkeypatch):
    monkeypatch.setattr(loops, "_LATE_SEC", 2.)
    monkeypatch.setattr(loops, "_CALM_SEC", .01)
    monkeypatch.setattr(loops, "_ABSENT_SEC", 1.)
    appears(rig, target("Save"))
    rig.screen.targets = (target("Loading", "text"),)
    rig.planner.steps = [act(Act("site", text="https://example.org"), Act("click", name="save")), Step("done", "Saved.")]
    rig.service.instruct("open example and save")
    wait(lambda: rig.said)
    assert rig.hands.done == [("click", "Save")] and len(rig.planner.asked) == 2


@pytest.mark.parametrize("found", [(target("Loading", "text"),), (target("Save"), target("Save", ident="e2"))])
def test_a_name_that_is_missing_or_double_presses_nothing(rig, monkeypatch, found):
    monkeypatch.setattr(loops, "_LATE_SEC", .1)
    monkeypatch.setattr(loops, "_CALM_SEC", .01)
    rig.screen.targets = found
    rig.planner.steps = [act(Act("site", text="https://example.org"), Act("click", name="Save"), last=True, say="Saved."),
                         Step("say", "I cannot find it.")]
    rig.service.instruct("open example and save")
    wait(lambda: rig.said)
    assert not rig.hands.done and "Save" in rig.planner.asked[1].history[-1]


def test_a_switch_is_not_pressed_by_name_before_its_state_is_known(rig, monkeypatch):
    from dataclasses import replace
    monkeypatch.setattr(loops, "_CALM_SEC", .01)
    rig.screen.targets = (replace(target("Word wrap", "menuitem"), state="on"),)
    rig.planner.steps = [act(Act("site", text="https://example.org"), Act("click", name="Word wrap"), last=True, say="On."),
                         Step("done", "It is already on.")]
    rig.service.instruct("open the editor and turn on word wrap")
    wait(lambda: rig.said)
    assert not rig.hands.done and "is on now" in rig.planner.asked[1].history[-1]


def test_a_named_button_that_sends_still_asks(rig, monkeypatch):
    monkeypatch.setattr(loops, "_CALM_SEC", .01)
    rig.screen.targets = (target("Send"),)
    rig.hands.at = hit(element("button", "Send"))
    rig.planner.steps = [act(Act("site", text="https://example.org"), Act("click", name="Send"))]
    rig.service.instruct("open example and send it")
    assert not rig.hands.done and rig.overlay.last("phase")["phase"] == "asking"


# -- the user's own choice about being asked ----------------------------------------------------------------------

@pytest.mark.parametrize("ask,done", [(True, []), (False, [("click", "Send")])])
def test_questions_can_be_switched_off(rig, ask, done):
    rig.cfg.autopilot_ask_first = ask
    rig.screen.targets = (target("Send"),)
    rig.hands.at = hit(element("button", "Send"))
    rig.planner.steps = [act(Act("click", (35, 20), target("Send"))), Step("done", "Sent.")]
    rig.service.instruct("send it")
    wait(lambda: rig.hands.done == done)


def test_a_password_field_is_refused_even_without_questions(rig):
    rig.cfg.autopilot_ask_first = False
    rig.hands.at = rig.hands.focus = hit(element("edit", "Password", password=True))
    rig.screen.targets = (target("Password", "edit"),)
    rig.planner.steps = [act(Act("type", (35, 20), target("Password", "edit"), "x")), Step("say", "Please fill it in.")]
    rig.service.instruct("log in")
    wait(lambda: rig.said or rig.planner.asked)
    assert not rig.hands.done


# -- a page that is still loading ---------------------------------------------------------------------------------

def test_a_blank_page_is_never_taken_for_a_finished_one(rig, monkeypatch):
    """A browser stands perfectly still while its page is empty."""
    for name, value in (("_SETTLE_SEC", 2.), ("_WINDOW_SEC", 2.), ("_CALM_SEC", .01), ("_SPARSE_SEC", .02)):
        monkeypatch.setattr(loops, name, value)
    looks = []

    def glance(**kw):
        looks.append(1)
        page = 0 if len(looks) < 12 else loops._SPARSE
        controls = {("button", "Reload", (0, 0, 9, 9), "")} | {("hyperlink", str(n), (9, 9, 20, 20), "") for n in range(page)}
        return Glance(7, WINDOW, frozenset(controls), (str(len(rig.opened)),), page=page)
    rig.screen.glance = glance
    rig.planner.steps = [act(Act("site", text="https://example.org")), lambda: (seen_at.append(len(looks)), Step("done", "Open."))[1]]
    seen_at = []
    rig.service.instruct("open example and read it")
    wait(lambda: rig.said)
    assert seen_at[0] >= 12


def test_what_a_web_page_holds_is_counted_apart_from_its_browser():
    from jarvis.platform.windows.visible_controls import Node, WEB_ROOT, flatten
    page = Node("document", "News", (0, 20, 90, 90), automation_id=WEB_ROOT)
    root = Node("window", "", (0, 0, 90, 90), children=[Node("button", "Reload", (0, 0, 9, 9)), page])
    assert flatten(root, root.rect).page == 0
    page.children.append(Node("hyperlink", "Weather", (5, 30, 40, 40)))
    assert flatten(root, root.rect).page == 1


# -- the control is still there, only somewhere else --------------------------------------------------------------

def moved(rig, left, *, drop=0, dialogs=(), state=""):
    """Every glance from now on shows Save further right, among ten others of which ``drop`` have gone."""
    others = frozenset(("hyperlink", str(n), (0, 100 + n, 9, 105 + n), "") for n in range(10))
    places = iter([10] + [left] * 10 ** 4)

    def glance(**kw):
        x = next(places)
        shown = others if x == 10 else frozenset(sorted(others)[drop:])
        return Glance(7, WINDOW, shown | {("button", "Save", (x, 10, x + 50, 30), "" if x == 10 else state)},
                      ("saved",) if rig.hands.done else (), dialogs=() if x == 10 else dialogs)
    rig.screen.glance = glance
    rig.hands.hit = lambda x, y: hit(Element("button", "Save", (left, 10, left + 50, 30), False, True, "", False)
                                     if left <= x < left + 50 else element("pane"))


def test_a_button_that_shifted_is_pressed_without_asking_the_model_again(rig):
    moved(rig, 200)
    rig.planner.steps = [act(), Step("done", "Saved.")]
    rig.service.instruct("save")
    wait(lambda: rig.said)
    assert len(rig.hands.done) == 1 and len(rig.planner.asked) == 2
    assert not any("not done" in h for h in rig.planner.asked[1].history)


def test_news_elsewhere_in_the_window_does_not_end_the_plan(rig):
    """A message comes in between two clicks on different controls."""
    other = target("Bold", ident="e2")
    rows = {("button", "Save", (10, 10, 60, 30), ""), ("button", "Bold", (10, 10, 60, 30), "")}
    rig.screen.glance = lambda **kw: Glance(7, WINDOW, frozenset(rows), (f"{len(rig.hands.done)} new messages",))
    rig.hands.at = hit(element("button", "Save"), element("button", "Bold"))
    rig.planner.steps = [act(click(), Act("click", (35, 20), other)), Step("done", "Done.")]
    rig.service.instruct("save and make it bold")
    wait(lambda: rig.said)
    assert len(rig.hands.done) == 2 and len(rig.planner.asked) == 2


@pytest.mark.parametrize("change", [dict(drop=9), dict(dialogs=(("x", (0, 0, 9, 9)),)), dict(state="on")])
def test_a_button_of_the_same_name_somewhere_else_is_not_the_same_button(rig, change):
    moved(rig, 200, **change)
    rig.planner.steps = [act(), Step("say", "It has gone.")]
    rig.service.instruct("save")
    wait(lambda: rig.said)
    assert not rig.hands.done
