"""Direct decisions still travel through the session, central policy and Windows checks."""
from dataclasses import replace
import sys
import threading

import pytest

from jarvis.autopilot.planner import Step
from jarvis.tools.confirmation import get_confirmation_store
from tests.test_autopilot_control import element, hit, rig as rig, target, wait
from tests.test_autopilot_session import SAVE, rig as guide
from tests.test_autopilot_live import deliver, feed, microphone as microphone, reading
from tests.test_autopilot_windows import desktop as desktop, moving as moving


@pytest.fixture
def quick(rig):
    rig.cfg.fast_commands_enabled = True
    rig.cfg.fast_commands_locales = ["en"]
    return rig


def test_exact_guide_mark_needs_no_provider(guide):
    guide.cfg.fast_commands_enabled = True
    guide.service.start()
    guide.service.instruct("Where is Save?")
    assert guide.overlay.marks == ["Save"]
    assert guide.overlay.last("marks")["marks"][0]["rect"] == list(SAVE.rect)
    assert not guide.planner.asked


def test_named_click_waits_for_the_finished_instruction_and_is_never_replayed(quick):
    voice = quick.service.speech()
    voice.submit("Click Save", "en")
    assert voice.idle.wait(2) and not quick.hands.done
    voice.submit("Click Save.", "en", final=True)
    assert voice.idle.wait(2)
    assert quick.hands.done == [("click", "Save")] and not quick.planner.asked
    assert quick.said and quick.overlay.last("cursor")["x"] == 35


def test_click_without_visible_result_reports_only_dispatch(quick, monkeypatch):
    # The app offers no completion signal. An explicit click should not spend the generic
    # screen-change timeout waiting for one, and must never retry the click.
    monkeypatch.setattr("jarvis.autopilot.loop._FIRST_CHANGE_SEC", 3.)
    quick.screen.follows = False
    voice = quick.service.speech()
    voice.submit("Click Save", "en", final=True)
    assert voice.idle.wait(1)
    words, = quick.said
    assert quick.hands.done == [("click", "Save")]
    assert "click" in words.lower() and "change" in words.lower()
    assert not quick.planner.asked


def test_exact_click_cannot_bypass_an_approval_on_the_parent(quick):
    quick.hands.at = hit(element("button", "Save"), element("button", "Delete account"))
    reply = quick.service.instruct("Click Save")
    assert "Delete account" in reply and get_confirmation_store().has_pending_voice()
    assert not quick.hands.done and not quick.planner.asked


def test_an_approved_exact_click_is_the_whole_request(quick):
    quick.screen.targets = (target("Send"),)
    quick.hands.at = hit(element("button", "Send"))
    assert "Send" in quick.service.instruct("Click Send")
    store = get_confirmation_store()
    store.handle_voice_response("yes")
    result = store.run_approved(store.claim_approved(), cfg=quick.cfg)
    assert result.success and quick.hands.done == [("click", "Send")]
    assert quick.overlay.last("phase")["phase"] == "listening"
    assert not quick.planner.asked


@pytest.mark.parametrize("state,expected", [("off", [("click", "Word wrap")]), ("on", [])])
def test_switch_is_only_clicked_if_needed(quick, state, expected):
    quick.screen.targets = (replace(target("Word wrap", "checkbox"), state=state),)
    quick.hands.at = hit(replace(element("checkbox", "Word wrap"), state=state))
    if state == "on":
        glance = quick.screen.glance
        quick.screen.glance = lambda **kw: replace(glance(**kw), controls=frozenset({
            ("checkbox", "Word wrap", (10, 10, 60, 30), "on")}))
    assert quick.service.instruct("Turn on Word wrap")
    assert quick.hands.done == expected and not quick.planner.asked


@pytest.mark.parametrize("request_text", [
    "Click Save and send", "Do not click Save", "Click Sav", "Click Save unless it costs money",
    "Click Save, no, wait", "Click Save or Open", "Click Save?", "Click Save twice",
])
def test_uncertain_instructions_still_need_the_model(quick, request_text):
    quick.planner.steps = [Step("say", "Which one?")]
    assert quick.service.instruct(request_text) == "Which one?"
    assert not quick.hands.done


@pytest.mark.parametrize("why", ["duplicate", "ocr", "disabled", "other language", "interpretation", "off"])
def test_only_one_exact_enabled_control_in_the_users_own_words(quick, why):
    button = target("Save")
    if why == "duplicate":
        quick.screen.targets += (replace(button, id="e3", rect=(80, 10, 160, 30)),)
    elif why == "ocr":
        quick.screen.targets = (replace(button, id="t1", kind="text"),)
    elif why == "disabled":
        quick.screen.targets = (replace(button, state="disabled"),)
    elif why == "off":
        quick.cfg.fast_commands_enabled = False
    quick.planner.steps = [Step("say", "Model answered.")]
    reply = quick.service.instruct("Click Save", "fr" if why == "other language" else "en",
                                   own_words=why != "interpretation")
    assert reply == "Model answered." and not quick.hands.done


def test_switch_by_app_without_waiting_for_a_provider(quick, desktop):
    assert quick.service.instruct("Switch to Chrome")
    assert desktop.actions == [("switch", 8)] and not desktop.prompts


def test_first_window_moves_while_speaking_and_the_second_follows_once(quick, desktop):
    voice = quick.service.speech()
    voice.submit("Move Chrome to the left", "en")
    assert voice.idle.wait(2) and not desktop.actions
    voice.submit("Move Chrome to the left, and also", "en")
    assert voice.idle.wait(2)
    first = ("place", 8, "display1", (0, 0, 400, 560))
    assert desktop.actions == [first] and not quick.said
    voice.submit("Move Chrome to the left and also move Editor to the right", "en")
    assert voice.idle.wait(2) and desktop.actions == [first]
    voice.submit("Move Chrome to the left and also move Editor to the right.", "en", final=True)
    assert voice.idle.wait(2) and len(quick.said) == 1
    assert desktop.actions == [first, ("place", 7, "display1", (400, 0, 800, 560))]
    assert not desktop.prompts


def test_looping_live_transcription_cannot_move_a_window_twice(quick, desktop):
    voice = quick.service.speech()
    voice.submit("Move Chrome to the left and", "en")
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    voice.submit("Move Chrome to the left and also move Chrome to the left and also move", "en")
    assert voice.idle.wait(2) and len(desktop.actions) == 1 and not desktop.prompts
    voice.submit("Move Chrome to the left and also move Editor to the right", "en", final=True)
    assert voice.idle.wait(2) and [a[1] for a in desktop.actions] == [8, 7] and not desktop.prompts


@pytest.mark.parametrize("case", ["duplicate", "title", "dialog", "excluded", "cut", "disabled"])
def test_uncertain_or_cut_off_speech_never_moves_a_window(quick, desktop, case, monkeypatch):
    name = "Mistral" if case == "title" else "Chrome"
    if case == "duplicate":
        desktop.windows.append(replace(desktop.windows[1], hwnd=10, pid=100))
    elif case == "excluded":
        quick.cfg.autopilot_excluded_apps = ["chrome"]
    elif case == "dialog":
        from jarvis.platform.windows import ui_automation
        monkeypatch.setattr(ui_automation, "resolve_hwnd", lambda h: 7)
    elif case == "disabled":
        quick.cfg.fast_commands_enabled = False
    voice = quick.service.speech()
    voice.cut = case == "cut"
    voice.submit(f"Move {name} to the left and also", "en")
    assert voice.idle.wait(2) and not desktop.actions


def test_a_correction_keeps_completed_work_and_cannot_replay_it(quick, desktop):
    voice = quick.service.speech()
    voice.submit("Move Chrome to the left and", "en")
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    desktop.answers.extend([{"a": "window", "op": "left", "t": "w2"},
                            {"kind": "say", "say": "I stopped."}])
    voice.submit("Move Chrome to the left and actually stop there", "en", final=True)
    wait(lambda: quick.said)
    assert len(desktop.actions) == 1
    assert "verified by Windows" in desktop.prompts[0]


def test_only_a_local_placement_can_start_early(quick, desktop):
    desktop.answers.append({"a": "window", "op": "right", "t": "w2"})
    voice = quick.service.speech()
    voice.submit("Please fix this layout and", "en")
    assert voice.idle.wait(2) and not desktop.actions


def test_early_unknown_outcome_stops_the_whole_utterance(quick, moving):
    from jarvis.tools.types import OUTCOME_UNKNOWN_REPLY
    moving.at["restore"] = moving.d.rig.hands.on_user
    voice = quick.service.speech()
    voice.submit("Move Chrome to the left and", "en")
    assert voice.idle.wait(2) and moving.steps == ["restore"]
    voice.submit("Move Chrome to the left and move Editor to the right", "en", final=True)
    assert voice.idle.wait(2) and quick.said == [OUTCOME_UNKNOWN_REPLY]
    assert moving.steps == ["restore"] and not moving.d.prompts


def test_live_audio_moves_the_first_window_before_the_end_of_speech(quick, desktop, microphone):
    reading(microphone, "Move Chrome to the left. And also")
    feed(microphone, 52)
    wait(lambda: desktop.actions)
    assert microphone.is_speech_active and len(desktop.actions) == 1
    microphone._finalize_utterance()
    deliver(microphone, "Move Chrome to the left. And also move Editor to the right.")
    wait(lambda: quick.said)
    assert [a[1] for a in desktop.actions] == [8, 7] and not desktop.prompts


def test_unstable_correction_vetoes_an_otherwise_agreed_move(quick, desktop, microphone):
    from concurrent.futures import Future
    from types import SimpleNamespace
    texts = iter(["Move Chrome left and also", "Move Chrome left and actually don't"])

    def decode(*args):
        future = Future()
        future.set_result((next(texts, "Move Chrome left and actually don't"), "en"))
        return future

    microphone._live_decoder = SimpleNamespace(start=decode, unavailable=False)
    feed(microphone, 52)
    assert quick.service._session.hearing.idle.wait(2) and not desktop.actions


@pytest.mark.parametrize("revision", ["Move Chrome left and actually stop", "Move Chrome"])
def test_retraction_during_a_slow_window_lookup_prevents_dispatch(quick, desktop, revision):
    entered, release = threading.Event(), threading.Event()
    original = quick.hands.windows

    def slow(*args):
        entered.set()
        assert release.wait(2)
        return original(*args)

    quick.hands.windows = slow
    voice = quick.service.speech()
    voice.submit("Move Chrome left and", "en")
    assert entered.wait(2)
    voice.submit(revision, "en")
    release.set()
    assert voice.idle.wait(2) and not desktop.actions


def test_window_plan_respects_the_step_limit(quick, desktop):
    quick.cfg.autopilot_max_steps = 1
    assert "steps" in quick.service.instruct("Move Chrome left and move Editor right")
    assert not desktop.actions and not desktop.prompts


def test_a_sparse_but_exact_native_switch_needs_no_pixels(quick):
    from jarvis.platform.windows.visible_controls import Control, VisibleControls
    from tests.test_autopilot_looking import Screen, observer

    checkbox = Control("checkbox", "Word wrap", (10, 10, 60, 30), state="off")
    screen = Screen(VisibleControls((checkbox,)))
    screen.locked = lambda: False
    quick.service.loop._observer = quick.service._observer = observer(screen)
    quick.hands.at = hit(replace(element("checkbox", "Word wrap"), state="off"), hwnd=1)
    quick.hands.during = lambda: setattr(screen, "found", VisibleControls((replace(checkbox, state="on"),)))
    assert quick.service.instruct("Turn on Word wrap") == "It's on."
    assert quick.hands.done == [("click", "Word wrap")] and not screen.captured


def test_a_window_that_lost_the_foreground_during_the_look_cannot_receive_a_direct_click(quick):
    from jarvis.platform.windows.visible_controls import Control, VisibleControls
    from tests.test_autopilot_looking import Screen, observer

    screen = Screen()
    screen.locked = lambda: False
    screen.places[7] = (0, 0, 400, 300)
    screen.front = lambda: {"hwnd": 7, "application": "Editor"}

    def read(hwnd, rect):
        screen.front = lambda: {"hwnd": 1, "application": "Browser"}
        return VisibleControls((Control("button", "Save", (10, 10, 60, 30)),))

    screen.controls = read
    quick.service.loop._observer = quick.service._observer = observer(screen)
    quick.planner.steps = [Step("say", "Which window?")]
    quick.service.instruct("Click Save")
    assert not quick.hands.done


def test_an_exact_match_miss_cannot_supply_stale_state_after_model_latency(quick):
    from jarvis.autopilot.control import Act
    from jarvis.platform.windows.visible_controls import Control, VisibleControls
    from tests.test_autopilot_looking import Screen, observer

    controls = (Control("button", "Save", (10, 10, 60, 30)),) * 6
    screen = Screen(VisibleControls(controls))
    screen.front = lambda: {"hwnd": 7, "application": "Editor"}
    screen.locked = lambda: False
    screen.places[7] = (0, 0, 400, 300)
    quick.service.loop._observer = quick.service._observer = observer(screen)

    def delayed():
        screen.front = lambda: {"hwnd": 1, "application": "Browser"}
        return Step("act", actions=(Act("click", (35, 20), target("Save")),))

    quick.planner.steps = [delayed, Step("say", "Which window?")]
    quick.service.instruct("Click Save")
    wait(lambda: quick.said)
    assert not quick.hands.done and quick.said == ["Which window?"]


@pytest.mark.parametrize("unknown", [True, False])
def test_final_words_arriving_during_windows_acknowledgement_cannot_repeat_a_move(
        quick, desktop, monkeypatch, unknown):
    from jarvis.platform.windows import windows_mgmt
    from jarvis.tools.types import OUTCOME_UNKNOWN_REPLY

    voice = quick.service.speech()
    original = windows_mgmt.place_window

    def placed(*args, **kwargs):
        result = original(*args, **kwargs)
        voice.submit("Move Chrome left", "en", final=True)
        if unknown:
            raise OSError("The app did not acknowledge its position.")
        return result

    monkeypatch.setattr(windows_mgmt, "place_window", placed)
    voice.submit("Move Chrome left and", "en")
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    assert quick.said == [OUTCOME_UNKNOWN_REPLY if unknown else "Done."] and not desktop.prompts


def test_a_verified_background_move_does_not_wait_for_the_front_window_to_change(rig, desktop):
    desktop.answers.append({"a": "window", "op": "left", "t": "w2"})
    rig.screen.glance = lambda **kw: pytest.fail("A background move needs no screenshot of the foreground")
    rig.service.instruct("Arrange the browser on the left")
    wait(lambda: rig.said)
    assert rig.said == ["Finished."] and len(desktop.actions) == 1


def test_a_partial_cannot_use_another_requests_confirmation(quick, desktop):
    quick.hands.at = hit(element("button", "Save"), element("button", "Delete account"))
    assert "Delete account" in quick.service.instruct("Click Save")
    voice = quick.service.speech()
    voice.submit("Move Chrome left and", "en")
    assert voice.idle.wait(2) and not desktop.actions and get_confirmation_store().has_pending_voice()


def test_finished_speech_keeps_all_samples_without_padding_the_shared_decoder(microphone):
    from types import SimpleNamespace
    import numpy as np

    class Decoder:
        supported_languages = ("en",)
        feature_extractor = SimpleNamespace(n_samples=480000)

        def transcribe(self, audio, *, chunk_length=None, **options):
            if chunk_length:
                self.feature_extractor.n_samples = chunk_length * 16000
            assert self.feature_extractor.n_samples >= len(audio)
            return [SimpleNamespace(text=str(self.feature_extractor.n_samples))], SimpleNamespace(language="en")

    microphone.model = Decoder()
    microphone._whisper_backend = "faster-whisper"
    microphone._whisper_device = "cpu"
    microphone._filter_noisy_segments = lambda segments, **kw: (segments, ())
    clip = np.zeros(6 * 16000 + 1, dtype=np.float32)
    heard, _, _ = microphone._transcribe_audio(clip, private=True, live=True)
    assert len(clip) < int(heard) < 480000
    assert microphone._transcribe_audio(clip)[0] == "480000"


@pytest.fixture
def chrome(quick, desktop, monkeypatch):
    from jarvis.platform.windows import ui_automation
    from jarvis.autopilot import windows
    monkeypatch.setattr(ui_automation, "_foreground_hwnd", lambda: 8)
    quick.cfg.autopilot_input_enabled = True
    selected = replace(element("tabitem", "Demo"), class_name="Tab", runtime_id=(2,))
    quick.hands.focus = hit(selected, hwnd=8, pid=80, process="chrome")
    order = [(1,), (2,), (3,)]
    monkeypatch.setattr(windows, "tab_order", lambda cfg, w: (tuple(order), (2,)), raising=False)

    def press(chord, stop=None):
        assert not stop.is_set()
        quick.hands.done.append(("press", chord))
        i = order.index((2,))
        j = i + (-1 if chord.endswith("pageup") else 1)
        order[i], order[j] = order[j], order[i]

    quick.hands.press = press
    return order


def test_one_focused_native_chrome_tab_can_move_before_the_next_clause(quick, chrome, desktop):
    voice = quick.service.speech()
    voice.submit("Move this tab to the left and also", "en")
    assert voice.idle.wait(2) and chrome == [(2,), (1,), (3,)] and not quick.said
    voice.submit("Move this tab to the left and also move Editor to the right.", "en", final=True)
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    assert quick.hands.done == [("press", "ctrl+shift+pageup")] and not desktop.prompts


@pytest.mark.parametrize("case", ["input off", "web", "wrong selected", "no neighbour", "excluded", "another window"])
def test_no_early_keys_without_a_unique_verified_native_tab(quick, chrome, desktop, case):
    if case == "input off":
        quick.cfg.autopilot_input_enabled = False
    elif case == "web":
        quick.hands.focus = replace(quick.hands.focus, chain=(replace(quick.hands.focus.chain[0], in_document=True),))
    elif case == "wrong selected":
        quick.hands.focus = replace(quick.hands.focus, chain=(replace(quick.hands.focus.chain[0], runtime_id=(1,)),))
    elif case == "no neighbour":
        chrome.pop()
    elif case == "excluded":
        quick.cfg.autopilot_excluded_apps = ["Chrome"]
    else:
        quick.hands.focus = replace(quick.hands.focus, hwnd=7)
    voice = quick.service.speech()
    voice.submit("Move the active tab right and", "en")
    assert voice.idle.wait(2) and not quick.hands.done and not desktop.actions


def test_an_unverified_tab_move_cannot_be_repeated_or_followed(quick, chrome, desktop):
    from jarvis.tools.types import OUTCOME_UNKNOWN_REPLY
    quick.hands.press = lambda chord, stop: quick.hands.done.append(chord)
    voice = quick.service.speech()
    voice.submit("Move this tab right and", "en")
    assert voice.idle.wait(2)
    voice.submit("Move this tab right and move Editor left", "en", final=True)
    assert voice.idle.wait(2) and quick.said == [OUTCOME_UNKNOWN_REPLY]
    assert quick.hands.done == ["ctrl+shift+pagedown"] and not desktop.actions and not desktop.prompts


def test_a_planner_cannot_replay_the_tab_move_as_a_keyboard_shortcut(quick, chrome, desktop):
    voice = quick.service.speech()
    voice.submit("Move this tab right and", "en")
    assert voice.idle.wait(2) and chrome == [(1,), (3,), (2,)]
    desktop.answers.append({"a": "key", "k": "ctrl+shift+pgdn"})
    voice.submit("Move this tab right and find another tab for me", "en", final=True)
    wait(lambda: quick.said)
    assert quick.hands.done == [("press", "ctrl+shift+pagedown")]
    assert "find another tab" in desktop.prompts[0] and "Move this tab right" not in desktop.prompts[0]


def test_the_plan_for_unchanged_remaining_words_is_ready_at_speech_end(quick, desktop):
    voice = quick.service.speech()
    voice.submit("Move Chrome left and", "en")
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    desktop.answers.append({"kind": "act", "do": [{"a": "click", "t": "e1"}], "last": True, "say": "Saved."})
    request = "Move Chrome left and use the button that saves the document"
    voice.submit(request, "en")
    assert voice.idle.wait(2) and not quick.hands.done
    voice.submit(request, "en", final=True)
    assert voice.idle.wait(2) and quick.hands.done == [("click", "Save")]
    assert quick.said == ["Saved."] and len(desktop.prompts) == 1


def test_retracting_an_agreed_move_while_an_older_decision_runs(quick, desktop):
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(2)
        return {"kind": "say", "say": "Waiting."}

    desktop.answers.append(slow)
    voice = quick.service.speech()
    voice.submit("Move", "en")
    assert started.wait(2)
    voice.submit("Move Chrome left and", "en")
    voice.heard("Move Editor right", "en")
    release.set()
    assert voice.idle.wait(2) and not desktop.actions


def test_a_changed_native_strip_before_the_key_is_pressed_aborts(quick, chrome, desktop):
    def press(chord, stop):
        chrome.append((4,))
        if not stop.is_set():
            quick.hands.done.append(chord)

    quick.hands.press = press
    voice = quick.service.speech()
    voice.submit("Move this tab right and", "en")
    assert voice.idle.wait(2) and not quick.hands.done
    voice.submit("Move this tab right and move Editor to the right", "en", final=True)
    assert voice.idle.wait(2) and not desktop.actions and not desktop.prompts


@pytest.mark.parametrize("ids,selected,valid", [
    ([(1,), (2,), (3,)], [False, True, False], True),
    ([(1,), (2,), (3,)], [True, True, False], False),
    ([(1,), (2,), (2,)], [False, True, False], False),
    ([(1,), (), (3,)], [False, True, False], False),
])
def test_reading_tab_order_requires_complete_ids_and_one_selection(
        quick, desktop, monkeypatch, ids, selected, valid):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jarvis.autopilot import windows
    from jarvis.platform.windows import browser_tabs, ui_automation as ui

    monkeypatch.setattr(ui, "_foreground_hwnd", lambda: 8)
    window = windows.foreground_chrome(quick.hands.windows(quick.cfg, 0, ""))
    nodes = [SimpleNamespace(GetRuntimeId=lambda i=i: i, CurrentIsSelected=s) for i, s in zip(ids, selected)]
    strip = SimpleNamespace(_elements=lambda h: nodes, client=SimpleNamespace(pattern=lambda e, p: e))
    monkeypatch.setattr(browser_tabs, "_open_strip", lambda: nullcontext(strip))
    order = windows.tab_order(quick.cfg, window)
    assert order == ((tuple(ids), (2,)) if valid else None)


def test_an_explicit_window_name_and_follow_up_work_together(quick, desktop):
    voice = quick.service.speech()
    voice.submit("Move the Editor window to the left and then", "en")
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    voice.submit("Move the Editor window to the left and then click Save", "en", final=True)
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    assert quick.hands.done == [("click", "Save")] and not desktop.prompts


def test_a_follow_up_click_after_a_background_move_can_mean_either_window(quick, desktop):
    voice = quick.service.speech()
    voice.submit("Move Chrome left and", "en")
    assert voice.idle.wait(2) and len(desktop.actions) == 1
    desktop.answers.append({"kind": "say", "say": "In Chrome or the editor?"})
    voice.submit("Move Chrome left and click Save", "en", final=True)
    assert voice.idle.wait(2) and not quick.hands.done
    assert quick.said == ["In Chrome or the editor?"] and "verified by Windows" in desktop.prompts[0]


def test_cut_after_lookup_still_stops_the_windows_call(quick, desktop, monkeypatch):
    from jarvis.platform.windows import windows_mgmt
    voice = quick.service.speech()
    original = windows_mgmt.place_window

    def cut(*args, **kwargs):
        voice.cut = True
        return original(*args, **kwargs)

    monkeypatch.setattr(windows_mgmt, "place_window", cut)
    voice.submit("Move Chrome left and", "en")
    assert voice.idle.wait(2) and not desktop.actions


def test_early_placement_cannot_open_an_approval(quick, desktop, monkeypatch):
    from jarvis.autopilot.control import CONFIRM, Judgement
    monkeypatch.setattr(quick.service.loop._executor, "judge", lambda *args: Judgement(CONFIRM, "arrange"))
    voice = quick.service.speech()
    voice.submit("Move Chrome left and", "en")
    assert voice.idle.wait(2) and not desktop.actions and not get_confirmation_store().has_pending()


@pytest.mark.parametrize("why", ["speaker", "echo"])
def test_live_placement_waits_for_acoustic_checks(quick, desktop, microphone, why):
    if why == "speaker":
        microphone._speaker_verifier = object()
    else:
        microphone.echo_detector._tts_start_time = 1.
    reading(microphone, "Move Chrome left and")
    feed(microphone, 52)
    assert quick.service._session.hearing.idle.wait(2) and not desktop.actions


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Native placement needs Windows")
def test_real_window_geometry_before_and_after_the_final_reading(quick, tmp_path, monkeypatch):
    """Two non-activating Win32 forms. Only the app aliases, listing and off-screen work area are invented."""
    from jarvis.autopilot.control import Hands
    from jarvis.platform.windows import displays, ui_automation as ui, windows_mgmt as wm
    from tests.test_ui_automation_native import fixture_window

    (tmp_path / "other").mkdir()
    with fixture_window(tmp_path) as first, fixture_window(tmp_path / "other") as second:
        names = {first.hwnd: "Alpha", second.hwnd: "Beta"}
        facts = ui.window_facts
        rows = [wm.Window(h, name, facts(h)["process"], ui._window_pid_of(h)) for h, name in names.items()]
        device = wm._window_monitor(first.hwnd)
        work_area = (-31800, -31800, -30400, -31000)
        monitor = displays.Monitor(device, work_area, work_area, True)
        monkeypatch.setattr(displays, "list_monitors", lambda: [monitor])
        monkeypatch.setattr(ui, "window_facts", lambda hwnd: dict(facts(hwnd), application=names[hwnd]))
        monkeypatch.setattr(wm, "list_windows", lambda *, accept: [w for w in rows if accept(w.hwnd, w.pid, w.process)])
        quick.hands.windows = Hands().windows
        quick.cfg.autopilot_input_enabled = False
        start = wm._visible_rect(second.hwnd)
        voice = quick.service.speech()
        voice.submit("Move Alpha left and also", "en")
        assert voice.idle.wait(4) and wm._close_to(wm._visible_rect(first.hwnd), (-31800, -31800, -31100, -31000))
        assert wm._visible_rect(second.hwnd) == start and not quick.said
        voice.submit("Move Alpha left and also move Beta right", "en", final=True)
        assert voice.idle.wait(4) and wm._close_to(wm._visible_rect(second.hwnd), (-31100, -31800, -30400, -31000))
        assert not quick.hands.done and not quick.planner.asked and quick.said == ["Done."]


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "win32", reason="Native controls need Windows")
def test_windows_apply_runs_once_while_send_waits_for_approval(quick, tmp_path):
    from jarvis.autopilot.control import Hands
    from jarvis.autopilot.observer import Observer, WindowsScreen
    from tests.test_ui_automation_native import fixture_window

    with fixture_window(tmp_path) as form:
        class FormScreen(WindowsScreen):
            def front(self):
                return {"hwnd": form.hwnd, "application": "Editor"}

        quick.cfg.autopilot_input_enabled = quick.cfg.screen_awareness_enabled = False
        quick.service.loop._observer = quick.service._observer = Observer(quick.cfg, FormScreen())
        quick.hands.listed = Hands().listed
        quick.hands.act = Hands().act
        initial = form.events()
        assert "click" in quick.service.instruct("Click Apply").lower()
        assert form.wait_for("click:Apply")
        assert "Send" in quick.service.instruct("Click Send")
        assert form.events() == initial + ["click:Apply"] and get_confirmation_store().has_pending_voice()
        assert not quick.planner.asked
