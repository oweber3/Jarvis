"""Who may start Autopilot, where its tool is offered, and how requests, speech and the desktop pipe reach a session."""
import json
import time
from unittest.mock import MagicMock

import pytest

from jarvis.autopilot import protocol, session as sessions
from tests.test_autopilot_session import Overlay, rig, show  # noqa: F401 - the fixture and its helpers
from tests.judge_helpers import settle_judge
from tests.test_hot_window_input import _accepted_query, _create_listener, _install_intent_judge, _make_judgment

TOOL = "autopilotControl"


@pytest.fixture(autouse=True)
def _registry():
    from jarvis.tools.registry import BUILTIN_TOOLS
    yield
    BUILTIN_TOOLS.pop(TOOL, None)


@pytest.fixture
def tool():
    from jarvis.tools.builtin.autopilot_control import AutopilotControlTool
    from jarvis.tools.registry import BUILTIN_TOOLS
    BUILTIN_TOOLS[TOOL] = AutopilotControlTool()


def run(cfg, action):
    from jarvis.tools.registry import run_tool_with_retries
    return run_tool_with_retries(db=None, cfg=cfg, tool_name=TOOL, tool_args={"action": action}, system_prompt="",
                                 original_prompt="", redacted_text="", max_retries=1, quiet=True)


def test_a_model_cannot_start_a_session(rig, tool, mock_config):
    result = run(mock_config, "start")
    assert not result.success and "start autopilot" in result.reply_text
    assert not sessions.active()


def test_the_users_own_phrase_starts_and_stops_a_session(rig, tool, mock_config):
    from jarvis.fastpath.dispatcher import dispatch, match_command
    for text, on in (("start autopilot", True), ("turn off autopilot", False)):
        dispatch(match_command(text, mock_config, "en"), None, mock_config, text, "en", quiet=True)
        assert sessions.active() is on, text


@pytest.fixture
def controllable(rig):
    """The service may act: its input watcher and Windows are stood in for."""
    from tests.test_autopilot_control import Hands
    from jarvis.autopilot.control import Executor
    rig.service._executor, rig.service._run_tool = Executor(rig.cfg, Hands()), lambda *_: None
    return rig


@pytest.mark.parametrize("text,level", [("take control", "control"), ("start autopilot control", "control"),
                                        ("start autopilot", "guide"), ("start autopilot guide", "guide")])
def test_the_phrase_says_which_level(controllable, tool, mock_config, text, level):
    from jarvis.fastpath.dispatcher import dispatch, match_command
    dispatch(match_command(text, mock_config, "en"), None, mock_config, text, "en", quiet=True)
    assert controllable.service.level == level


@pytest.mark.parametrize("level", ["control", "guide", None])
def test_giving_control_back_lowers_control_and_starts_nothing(controllable, tool, mock_config, level):
    from jarvis.fastpath.dispatcher import dispatch, match_command
    if level:
        controllable.service.start(level)
    dispatch(match_command("give me back control", mock_config, "en"), None, mock_config, "", "en", quiet=True)
    assert controllable.service.level == ("guide" if level else None)


@pytest.mark.parametrize("text", ["take control of the meeting", "control my lights", "take over"])
def test_similar_words_do_not_start_control(text):
    from jarvis.fastpath.matcher import match
    found = match(text, "en", targets=(), available_tools={TOOL})
    assert found is None or found.tool != TOOL


def test_starting_says_who_sees_the_screen(controllable, tool, mock_config):
    from jarvis.tools.request_scope import user_commanding
    controllable.mode = "codex"
    with user_commanding(TOOL):
        assert "codex sees your screen" in run(mock_config, "start").reply_text.lower()


def test_a_routine_the_user_starts_by_phrase_cannot_start_a_session(rig, tool, mock_config):
    from jarvis.tools.request_scope import user_commanding
    with user_commanding("routineControl"):
        assert not run(mock_config, "start").success
    assert not sessions.active()


def test_a_phone_can_stop_but_not_start(rig, tool, mock_config):
    from jarvis.tools.request_scope import request_scope, user_commanding
    with request_scope("phone"), user_commanding(TOOL):
        assert not run(mock_config, "start").success
        assert not sessions.active()
        rig.service.start()
        assert run(mock_config, "stop").success
    assert not sessions.active()


def test_a_model_can_stop_and_ask(rig, tool, mock_config):
    rig.service.start()
    assert "on" in run(mock_config, "status").reply_text
    assert run(mock_config, "stop").success and not sessions.active()


@pytest.mark.parametrize("platform,enabled,offered", [("win32", True, True), ("win32", False, False),
                                                      ("linux", True, False)])
def test_the_tool_exists_only_when_allowed_on_windows(mock_config, platform, enabled, offered):
    from jarvis.tools.registry import BUILTIN_TOOLS, configure_autopilot_tool
    mock_config.autopilot_enabled = enabled
    configure_autopilot_tool(mock_config, platform=platform)
    assert (TOOL in BUILTIN_TOOLS) is offered
    assert (sessions.get_service() is not None) is offered
    sessions.set_service(None)


def test_a_cloud_model_is_never_offered_it():
    from jarvis.bridge.tools import ALWAYS_EXCLUDED_TOOLS
    assert TOOL in ALWAYS_EXCLUDED_TOOLS


@pytest.mark.parametrize("text", ["what is autopilot", "start autopilot in the car", "autopilot",
                                  "how do I turn on autopilot"])
def test_other_sentences_with_the_name_take_the_normal_route(text):
    from jarvis.fastpath.matcher import match
    assert match(text, "en", targets=(), available_tools={TOOL}) is None


def test_settings_are_off_by_default_and_kept_within_bounds(tmp_path, monkeypatch):
    from jarvis.config import get_default_config, load_settings
    assert get_default_config()["autopilot_enabled"] is False
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"autopilot_enabled": "yes", "autopilot_idle_minutes": -4,
                                "autopilot_excluded_apps": "KeePassXC"}), encoding="utf-8")
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    cfg = load_settings()
    assert cfg.autopilot_enabled is False and cfg.autopilot_idle_minutes >= 1
    assert isinstance(cfg.autopilot_excluded_apps, list)


def test_what_control_may_do_is_off_unless_it_is_exactly_on(tmp_path, monkeypatch):
    from jarvis.config import get_default_config, load_settings
    defaults = get_default_config()
    assert defaults["autopilot_share_with_cloud"] is False and defaults["autopilot_input_enabled"] is False
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"autopilot_share_with_cloud": "true", "autopilot_input_enabled": 1,
                                "autopilot_brain": "someone", "autopilot_codex_effort": "warp",
                                "autopilot_codex_model": "", "autopilot_resume_ms": 1}), encoding="utf-8")
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    cfg = load_settings()
    assert cfg.autopilot_share_with_cloud is False and cfg.autopilot_input_enabled is False
    for key in ("autopilot_brain", "autopilot_codex_effort", "autopilot_codex_model"):
        assert getattr(cfg, key) == defaults[key]
    assert cfg.autopilot_resume_ms >= 300


# -- requests during a session ---------------------------------------------------------------------------------

def test_a_typed_request_during_a_session_is_answered_by_showing(rig, mock_config, monkeypatch):
    rig.service.start()
    rig.planner.steps = [show()]
    from jarvis.reply import engine
    assert engine.run_reply_engine(None, mock_config, None, "how do I save this", MagicMock(), quiet=True,
                                   origin="chat") == "Press this."
    assert rig.overlay.marks == ["Save"]


def test_a_request_from_a_phone_is_not_about_the_pcs_screen(rig, mock_config, monkeypatch):
    from jarvis.reply import engine
    rig.service.start()

    class NormalRoute(Exception):
        pass

    def normal():
        raise NormalRoute
    monkeypatch.setattr("jarvis.bridge.modes.active_mode", normal)
    with pytest.raises(NormalRoute):
        engine.run_reply_engine(None, mock_config, None, "how do I save this", MagicMock(), quiet=True, origin="phone")
    assert rig.planner.asked == []


# -- speech during a session -----------------------------------------------------------------------------------

def hear(listener, text, **speaker):
    now = time.time()
    listener._transcript_buffer.add(text, now - 0.6, now - 0.1, 0.01, False)
    listener._process_transcript(text, 0.01, now - 0.6, now - 0.1, captured_during_tts=False,
                                 captured_tts_start_time=listener.echo_detector._tts_start_time, **speaker)
    settle_judge(listener)


@pytest.fixture
def listener(monkeypatch):
    from jarvis.fastpath import dispatcher
    monkeypatch.setattr(dispatcher, "match_command", lambda *a, **k: None)
    made, _tts = _create_listener()
    yield made
    made.stop()


def test_speech_needs_no_wake_word_during_a_session(rig, listener):
    _install_intent_judge(listener, _make_judgment(query="where is the export button"))
    hear(listener, "where is the export button")
    assert _accepted_query(listener) == ""
    rig.service.start()
    hear(listener, "where is the export button")
    assert _accepted_query(listener) == "where is the export button"


def test_control_needs_the_name_unless_the_voice_is_the_owners(controllable, listener):
    _install_intent_judge(listener, _make_judgment(query="close this window"))
    controllable.service.start("control")
    hear(listener, "close this window")
    assert _accepted_query(listener) == ""
    hear(listener, "close this window", speaker_accepted=True)
    assert _accepted_query(listener) == "close this window"


def test_a_request_by_name_in_control_does_not_wait_for_the_judge(controllable, listener):
    judge = _install_intent_judge(listener, _make_judgment(query="something else"))
    controllable.service.start("control")
    listener._wake_timestamp = time.time()
    hear(listener, "jarvis close this window")
    assert _accepted_query(listener) == "close this window"


def test_a_bare_stop_ends_control_without_the_name(controllable, listener):
    controllable.service.start("control")
    hear(listener, "stop")
    assert not sessions.active()


def test_speech_the_judge_says_is_for_someone_else_is_left_alone(rig, listener):
    _install_intent_judge(listener, _make_judgment(directed=False))
    rig.service.start()
    hear(listener, "dinner is ready in ten minutes")
    assert _accepted_query(listener) == "" and not listener.state_manager.is_collecting()


@pytest.mark.parametrize("words", ["stop", "stop.", "jarvis stop"])
def test_a_bare_stop_ends_the_session(rig, listener, words):
    rig.service.start()
    hear(listener, words)
    assert not sessions.active()
    assert not listener.state_manager.is_collecting()


def test_stop_with_more_words_does_not_end_the_session(rig, listener):
    _install_intent_judge(listener, _make_judgment(query="where do I stop the recording"))
    rig.service.start()
    hear(listener, "where do I stop the recording")
    assert sessions.active()


def test_an_overheard_yes_does_not_approve_a_pending_action(rig, listener, monkeypatch):
    from jarvis.tools import confirmation
    store = MagicMock()
    store.has_pending_voice.return_value = True
    monkeypatch.setattr(confirmation, "get_confirmation_store", lambda: store)
    _install_intent_judge(listener, _make_judgment(directed=False))
    rig.service.start()
    hear(listener, "yes")
    store.handle_voice_response.assert_not_called()


def test_an_overheard_yes_is_not_an_approval_in_the_reply_engine_either(rig, listener, monkeypatch):
    """Without a judge the words are taken as a request, which must still not answer the question."""
    from jarvis.reply import engine
    from jarvis.tools import confirmation
    store = MagicMock()
    store.has_pending_voice.return_value = True
    monkeypatch.setattr(confirmation, "get_confirmation_store", lambda: store)
    listener._intent_judge = None
    rig.service.start()
    rig.planner.steps = [show(say="Yes to what?")] * 2
    done = []
    real = engine.run_reply_engine
    monkeypatch.setattr(engine, "run_reply_engine", lambda *a, **k: done.append(real(*a, **k)))
    listener.state_manager.voice_collect_seconds = 0.01
    hear(listener, "yes")
    time.sleep(0.05)
    listener._check_query_timeout()
    deadline = time.monotonic() + 3
    while not done and time.monotonic() < deadline:
        time.sleep(0.01)
    assert done == ["Yes to what?"]
    store.handle_voice_response.assert_not_called()
    store.clear_pending.assert_not_called()


@pytest.mark.parametrize("heard,read_as,own", [
    ("jarvis how do i start autopilot", "start autopilot", False),
    ("jarvis start autopilot", "start autopilot", True),
    ("jarvis, start autopilot!", "Start autopilot.", True)])
def test_only_the_words_heard_count_as_the_users_command(rig, listener, monkeypatch, heard, read_as, own):
    from jarvis.reply import engine
    calls = []
    monkeypatch.setattr(engine, "run_reply_engine", lambda *a, **k: calls.append(k))
    _install_intent_judge(listener, _make_judgment(query=read_as))
    listener.state_manager.voice_collect_seconds = 0.01
    hear(listener, heard)
    time.sleep(0.05)
    listener._check_query_timeout()
    deadline = time.monotonic() + 3
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls[0]["own_words"] is own


def test_a_models_reading_of_the_words_cannot_start_a_session(rig, tool, mock_config):
    from jarvis.reply import engine
    engine.run_reply_engine(None, mock_config, None, "start autopilot", MagicMock(), quiet=True, own_words=False)
    assert not sessions.active()
    engine.run_reply_engine(None, mock_config, None, "start autopilot", MagicMock(), quiet=True)
    assert sessions.active()


def test_a_judge_that_blames_echo_for_a_rejection_is_still_heeded(rig, listener):
    _install_intent_judge(listener, _make_judgment(directed=False, reasoning="echo of the assistant"))
    rig.service.start()
    now = time.time()
    listener.echo_detector._last_tts_finish_time = now - 0.6 - listener.state_manager.hot_window_seconds - 1
    hear(listener, "dinner is ready in ten minutes")
    assert not listener.state_manager.is_collecting()


def test_a_stop_that_answers_a_confirmation_ends_the_session_too(rig, listener, monkeypatch):
    from jarvis.tools import confirmation
    store = MagicMock()
    store.has_pending_voice.return_value = True
    store.handle_voice_response.return_value = confirmation.VoiceResponseStatus.NEGATIVE
    monkeypatch.setattr(confirmation, "get_confirmation_store", lambda: store)
    rig.service.start()
    hear(listener, "jarvis stop")
    store.handle_voice_response.assert_called_once()
    assert not sessions.active()


# -- what a step says ------------------------------------------------------------------------------------------

def _memory():
    from jarvis.memory.conversation import DialogueMemory
    return DialogueMemory(inactivity_timeout=300, max_interactions=20)


def test_a_spoken_step_stays_out_of_the_log_the_diary_and_the_cloud(rig, mock_config, capsys):
    from jarvis.reply import engine
    memory = _memory()
    rig.service.start()
    rig.planner.steps = [show(say="Open the Contoso merger tab.")]
    assert engine.run_reply_engine(None, mock_config, None, "where is it", memory, origin="voice")
    assert "Contoso" not in capsys.readouterr().out
    assert "Contoso" not in str(memory.get_pending_chunks())
    assert memory.private_context_sources() == {sessions.PRIVATE_SOURCE}
    from jarvis.bridge.tools import CLOUD_GATED_TOOLS
    assert sessions.PRIVATE_SOURCE not in CLOUD_GATED_TOOLS, "nothing could ever share it"


def test_a_step_that_follows_on_its_own_is_as_private(rig, monkeypatch, capsys, mock_config):
    from jarvis import daemon
    from jarvis.autopilot import keys
    memory = _memory()
    monkeypatch.setattr(daemon, "_global_dialogue_memory", memory)
    monkeypatch.setattr(daemon, "_global_voice_listener", None)
    monkeypatch.setattr(daemon, "_global_tts_engine", None)
    monkeypatch.setattr(daemon, "_stdin_ipc_enabled", lambda: False)
    monkeypatch.setattr(keys.KeyWatcher, "start", lambda self: False)
    daemon.start_autopilot(mock_config)
    rig.service._deliver_text("Open the Contoso merger tab.")
    assert "Contoso" not in capsys.readouterr().out
    assert "Contoso" not in str(memory.get_pending_chunks())
    assert memory.private_context_sources() == {sessions.PRIVATE_SOURCE}
    daemon.stop_autopilot()


# -- the desktop pipe ------------------------------------------------------------------------------------------

def test_events_go_to_the_desktop_app_and_its_answers_come_back(rig, monkeypatch, capsys):
    from jarvis import daemon
    monkeypatch.setattr(daemon, "_desktop_owns_stdio", lambda: True)

    def present(event):
        daemon._send_autopilot_event(event)
        if event["type"] == "open":
            assert daemon.handle_ipc_stdin_line(protocol.encode_request({"type": "shown", "session": event["session"]}))
    sessions.set_presenter(present)
    rig.service.start()
    assert sessions.active()
    sent = [protocol.parse_event(line) for line in capsys.readouterr().out.splitlines()
            if line.startswith(protocol.EVENT_PREFIX)]
    assert [e["type"] for e in sent] == ["open", "phase"]
    assert daemon.handle_ipc_stdin_line(protocol.encode_request({"type": "stop"}))
    assert not sessions.active()


def test_text_the_daemon_prints_cannot_pass_for_an_event(monkeypatch):
    from types import SimpleNamespace
    from desktop_app import app
    close = {"type": "close", "session": 1}
    lines = [f"Jarvis said {protocol.encode_event(close)}\n", protocol.encode_event(close, "guess") + "\n",
             "noise" + protocol.encode_event({**close, "session": 2}, "k3y") + "\n"]
    seen = []
    process = SimpleNamespace(stdout=SimpleNamespace(readline=lambda: lines.pop(0) if lines else ""))
    tray = SimpleNamespace(
        daemon_process=process, is_listening=False, _autopilot_key="k3y", _confirm_relay=None,
        _autopilot_signals=SimpleNamespace(event=SimpleNamespace(emit=seen.append)),
        _on_reply_mode_ipc_line=lambda line: None, log_signals=SimpleNamespace(new_log=MagicMock()))
    app.JarvisSystemTray._read_daemon_logs(tray, process, None)
    assert seen == [{**close, "session": 2}, None]


def test_the_key_is_not_left_for_child_processes(monkeypatch):
    import os
    from jarvis import daemon
    monkeypatch.setattr(daemon, "_autopilot_key", "")
    monkeypatch.setenv(protocol.KEY_VARIABLE, "k3y")
    daemon.take_autopilot_key()
    assert daemon._autopilot_key == "k3y" and protocol.KEY_VARIABLE not in os.environ


def test_marks_never_reach_the_log_window():
    from desktop_app.app import _should_emit_as_log
    line = protocol.encode_event({"type": "marks", "session": 1, "marks": [
        {"shape": "box", "rect": [0, 0, 5, 5], "label": "Private"}]})
    assert not _should_emit_as_log(line) and not _should_emit_as_log("other output" + line)


def test_the_real_overlay_and_a_session_work_together(rig):
    """The session starts on the overlay's own answer, its marks reach the screen, and Stop ends both."""
    import threading
    from PyQt6.QtCore import QObject, pyqtSignal
    from PyQt6.QtWidgets import QApplication
    from desktop_app.autopilot_overlay import AutopilotOverlay
    app = QApplication.instance() or QApplication([])

    class Bridge(QObject):
        event = pyqtSignal(object)
    overlay, bridge = AutopilotOverlay(), Bridge()
    bridge.event.connect(overlay.handle)
    overlay.request.connect(sessions.handle_request)
    sessions.set_presenter(bridge.event.emit)
    rig.service._shown_timeout = 5
    worker = threading.Thread(target=rig.service.start)

    def pump(until):
        deadline = time.monotonic() + 5
        while not until() and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        assert until()
    try:
        worker.start()
        pump(sessions.active)
        rig.planner.steps = [show()]
        rig.service.instruct("how do I save")
        pump(lambda: len(overlay._mark_windows) == 1)
        overlay._pill.stop_button.click()
        pump(lambda: not sessions.active())
        assert overlay.session() is None
    finally:
        worker.join(5)
        overlay.shutdown()


def test_work_that_goes_on_answers_a_spoken_request_with_silence(rig, mock_config, monkeypatch):
    from jarvis.reply import engine
    rig.service.start()
    monkeypatch.setattr(rig.service, "instruct", lambda *a, **k: "")
    assert engine.run_reply_engine(None, mock_config, None, "tidy this up", MagicMock(), quiet=True) == ""


def test_settings_saved_while_jarvis_runs_reach_a_session(rig, mock_config):
    from types import SimpleNamespace
    rig.service.start()
    before = rig.service.cfg
    updated = SimpleNamespace(**{**vars(before), "autopilot_share_with_cloud": True})
    rig.service.adopt(updated)
    assert rig.service.cfg is updated and not sessions.active()
    from jarvis.config import LIVE_ASSISTANT_KEYS
    assert {"autopilot_share_with_cloud", "autopilot_input_enabled", "autopilot_codex_model"} <= set(LIVE_ASSISTANT_KEYS)
