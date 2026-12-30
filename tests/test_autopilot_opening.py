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
from tests.test_autopilot_control import WINDOW, act, answer, element, hit, rig as rig, seen, target, wait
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


def test_nothing_but_another_opening_or_window_may_follow_one():
    step = answer({"a": "site", "url": YOUTUBE}, {"a": "click", "t": "e1"}, last=True, say="Done.")
    assert [a.kind for a in step.actions] == ["site"] and not step.last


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
