"""Local session files, with a simulated desktop and no external services."""
import json
import os
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from jarvis import config
from jarvis.autopilot.control import Act
from jarvis.autopilot.observer import Observer, OpenWindow, Target
from jarvis.autopilot.planner import Planner, Step
from jarvis.platform.windows.visible_controls import Node, flatten
from jarvis.tools.confirmation import get_confirmation_store
from tests.test_autopilot_control import WINDOW, act, click, element, hit, rig, wait  # noqa: F401


@pytest.fixture
def recorded(rig, tmp_path):
    rig.service.stop()
    rig.cfg.db_path = str(tmp_path / "custom.db")
    rig.cfg.autopilot_diagnostics = True
    rig.cfg.autopilot_local_model = "example"
    rig.cfg.autopilot_excluded_apps = ["Vault"]
    rig.folder = tmp_path / "autopilot-logs"
    rig.service.start("control")
    yield rig
    rig.service.stop()


def read(r):
    r.service.stop("test finished")
    wait(lambda: any(r.folder.glob("*.jsonl")))
    path, = r.folder.glob("*.jsonl")
    wait(lambda: '"session_end"' in path.read_text(encoding="utf-8"))
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def find(rows, event):
    return next(row for row in rows if row["event"] == event)


def test_control_file_explains_why_jarvis_asked_and_what_happened(recorded, capsys):
    r = recorded
    r.hands.at = hit(element("button", "Send"))
    r.planner.steps = [act(click("Send")), Step("done", "The message is sent.")]
    assert "Send" in r.service.instruct("send that message")
    store = get_confirmation_store()
    store.handle_voice_response("yes")
    assert store.run_approved(store.claim_approved(), cfg=r.cfg).success
    wait(lambda: r.said)
    rows = read(r)
    assert rows[0]["model"] == "example" and rows[0]["level"] == "control"
    assert rows[0]["brain"] == "local" and rows[0]["input_enabled"] is True
    assert rows[0]["version"] and rows[-1]["reason"] == "test finished"
    assert all(datetime.fromisoformat(row["utc"]).utcoffset().total_seconds() == 0 for row in rows)
    assert all(row["session"] == rows[0]["session"] and row["elapsed_ms"] >= 0 for row in rows)
    assert {row["request"] for row in rows} == {0, 1}
    assert "send that message" in json.dumps(rows)
    assert find(rows, "look")["application"] == "Editor"
    assert find(rows, "look")["duration_ms"] >= 0 and find(rows, "decision")["duration_ms"] >= 0
    assert find(rows, "action")["name"] == "Send"
    safety = next(row for row in rows if row.get("tier") == "CONFIRM_VOICE")
    assert safety["rule"] == "control_effect" and "control effect" in safety["reason"]
    assert "Send" in find(rows, "question")["question"]
    assert find(rows, "answer")["outcome"] == "approved"
    assert find(rows, "outcome")["outcome"] == "done"
    assert find(rows, "request_end")["reason"] and "The message is sent." in json.dumps(rows)
    assert "send that message" not in capsys.readouterr().out
    from jarvis.autopilot import diagnostics
    diagnostics.timeline(r.folder)
    output = capsys.readouterr().out
    assert "control effect" in output and "approved" in output and "Editor" in output and "🧭" in output
    assert output.index("send that message") < output.index("control effect") < output.index("approved")
    assert output.count("send that message") == 1


def test_window_action_records_app_and_operation_and_a_redacted_title_only(recorded):
    r = recorded
    window = OpenWindow("w2", 8, 80, "chrome", "Chrome", "Draft for user@example.org", "normal", "display1")
    r.hands.windows = lambda *_: (window,)
    r.planner.steps = [act(Act("window", text="switch", window=window)), Step("done", "Switched.")]
    r.service.instruct("switch to the draft")
    rows = read(r)
    action = find(rows, "action")
    assert (action["kind"], action["application"], action["operation"]) == ("window", "Chrome", "switch")
    assert "Draft" in action["title"] and "user@example.org" not in json.dumps(rows)
    assert not {"hwnd", "pid", "process", "monitor"} & set(action)


@pytest.mark.parametrize("answer", ["denied", "expired"])
def test_answer_comes_from_confirmation_store(recorded, answer):
    r = recorded
    r.hands.at = hit(element("button", "Send"))
    r.planner.steps = [act(click("Send"))]
    r.service.instruct("send it")
    store = get_confirmation_store()
    if answer == "expired":
        store.get_pending().expires_at = time.time() - 1
    store.handle_voice_response("no")
    r.service.tick()
    r.service.tick()
    rows = read(r)
    assert find(rows, "answer")["outcome"] == answer
    assert find(rows, "request_end")["reason"] == answer


def test_no_typed_value_even_when_repeated_or_in_an_instruction(recorded):
    r = recorded
    r.hands.focus = r.hands.at = hit(element("edit", "Recipient"))
    r.planner.steps = [act(Act("type", text="private phrase")), Step("done", "Typed private phrase.")]
    r.service.instruct("type private phrase for user@example.org token=leak123")
    wait(lambda: r.said)
    rows = read(r)
    assert find(rows, "action")["length"] == len("private phrase")
    assert find(rows, "safety")["type"] == "edit"
    assert all(x not in json.dumps(rows) for x in ["private phrase", "user@example.org", "leak123"])


def test_typing_a_single_letter_does_not_damage_safety_tiers_or_action_kinds(recorded):
    r = recorded
    r.hands.focus = r.hands.at = hit(element("edit", "Field"))
    r.planner.steps = [act(Act("type", text="a")), act(Act("key", text="ctrl+s")), Step("done", "Saved.")]
    r.service.instruct("enter a letter then save")
    wait(lambda: r.said)
    rows = read(r)
    assert find(rows, "safety")["tier"] == "SAFE"
    assert any(row.get("key") == "ctrl+s" for row in rows)


def test_unknown_outcome_ends_the_request_once(recorded):
    from jarvis.platform.windows._bounded import ActionOutcomeUnknown
    r = recorded
    def fail():
        raise ActionOutcomeUnknown("private details")
    r.hands.during = fail
    r.planner.steps = [act()]
    r.service.instruct("save it")
    rows = read(r)
    assert [row["outcome"] for row in rows if row["event"] == "outcome"] == ["unknown"]
    assert find(rows, "request_end")["reason"] == "unknown outcome" and "private details" not in str(rows)


def test_only_url_hosts_and_no_raw_failed_answer_or_exception_values(recorded):
    r = recorded
    answers = iter(['{"kind":"act","do":[{"a":"type","text":""}],"extra":"raw-secret"}',
                    '{"kind":"done","say":"Read example.org/private/path."}'])
    r.service._session.brain.ask = lambda *a, **kw: next(answers)
    r.service.loop._planner = Planner()
    r.service.instruct("visit https://me:pass@example.org:8080/private?q=hidden#fragment")
    def broken(*args, **kwargs):
        raise ValueError("internal-secret")
    r.service._session.brain.ask = broken
    r.service.instruct("check")
    rows = read(r)
    bad = find(rows, "unusable")
    assert bad["shape"] and bad["reason"] and bad["duration_ms"] >= 0
    failure = find(rows, "exception")
    assert "broken" in str(failure["traceback"]) and failure["exception"] == "ValueError"
    assert "example.org" in str(rows)
    assert all(x not in str(rows) for x in ["me:pass", "private", "hidden", "fragment", "raw-secret", "internal-secret"])


def test_cached_title_but_no_password_fields_static_text_or_excluded_window(recorded):
    r = recorded
    class Screen:
        app = "Visible"
        def front(self):
            return {"hwnd": 7, "application": self.app}
        def bounds(self, hwnd):
            return WINDOW
        def controls(self, hwnd, rect):
            return flatten(Node("window", "Draft", WINDOW, children=[
                Node("button", "Unrelated", WINDOW), Node("edit", "pass-field", WINDOW, password=True),
                Node("text", "static-secret", WINDOW),
            ]), WINDOW)
    screen = Screen()
    r.cfg.screen_awareness_enabled = False
    r.screen.look = Observer(r.cfg, screen).look
    r.planner.steps = [Step("say", "Ready.")]
    r.service.instruct("look")
    screen.app = "Vault.exe"
    r.service.instruct("look again")
    rows = read(r)
    assert find(rows, "look")["title"] == "Draft"
    assert any(row.get("failure") == "CannotLook" for row in rows)
    assert not any(word in str(rows) for word in ("Vault", "pass-field", "static-secret", "Unrelated"))


def test_live_revisions_share_a_request(recorded):
    r = recorded
    r.planner.steps = [Step("say", "Waiting"), Step("done", "Finished.")]
    voice = r.service.speech()
    voice.submit("open it", "en")
    assert voice.idle.wait(3)
    voice.addressed = True
    voice.submit("close it", "en", final=True)
    assert voice.idle.wait(3)
    words = [row for row in read(r) if row["event"] == "request"]
    assert [(x["request"], x["text"], x["final"], x["addressed"]) for x in words] == [
        (1, "open it", False, False), (1, "close it", True, True)]


def test_guide_crash_prefix_omits_screenshots_ocr_and_secrets(recorded):
    r = recorded
    r.service.start("guide")
    original = r.screen.look
    r.screen.look = lambda **kw: replace(original(**kw), image="pixel-secret", captured=True,
                                         targets=(Target("t1", "text", "ocr-secret", WINDOW),))
    r.planner.plan = lambda *a, **kw: Step("say", "Look at ocr-secret")
    r.service.instruct("tell me token=credential")
    wait(lambda: any(r.folder.glob("*.jsonl")))
    path, = r.folder.glob("*.jsonl")
    wait(lambda: '"request_end"' in path.read_text(encoding="utf-8"))
    prefix = path.read_text(encoding="utf-8")
    assert all(x not in prefix for x in ("pixel-secret", "ocr-secret", "credential"))
    assert all(json.loads(line)["event"] != "session_end" for line in prefix.splitlines())


def test_maximum_size_includes_the_open_session(rig, tmp_path, monkeypatch):
    from jarvis.autopilot import diagnostics
    rig.service.stop()
    monkeypatch.setattr(diagnostics, "MAX_BYTES", 1500)
    rig.cfg.autopilot_diagnostics, rig.cfg.db_path = True, str(tmp_path / "test.db")
    rig.cfg.autopilot_local_model = "qwen3.5:4b"
    rig.folder = tmp_path / "autopilot-logs"
    rig.folder.mkdir()
    old = rig.folder / "session-20261001T120000-abcdef123456.jsonl"
    old.write_bytes(b" " * 1499)
    rig.service.start("control")
    rig.service.stop()
    wait(lambda: not old.exists())
    assert read(rig)[0]["model"] == "qwen3.5:4b"


def test_rechecks_and_changed_target_are_visible(recorded):
    r = recorded
    r.hands.at = hit(element("button", "Send"))
    r.planner.steps = [act(click("Send")), Step("done", "Stopped.")]
    r.service.instruct("send this")
    r.hands.at = hit(element("button", "Buy now"))
    store = get_confirmation_store()
    store.handle_voice_response("yes")
    store.run_approved(store.claim_approved(), cfg=r.cfg)
    wait(lambda: r.said)
    rows = read(r)
    assert find(rows, "outcome")["outcome"] == "changed"
    assert any(row.get("stage") == "recheck" for row in rows)


def test_build_defaults_and_explicit_switch(monkeypatch):
    from jarvis.autopilot import diagnostics
    assert not diagnostics.enabled("auto")
    monkeypatch.setattr(diagnostics, "_testing", lambda: False)
    monkeypatch.setattr(diagnostics, "get_version", lambda: ("dev-abcdef1", "develop"))
    assert diagnostics.enabled("auto") and not diagnostics.enabled(False)
    monkeypatch.setattr(diagnostics, "get_version", lambda: ("1.2.3", "stable"))
    assert not diagnostics.enabled("auto") and diagnostics.enabled(True)
    assert config.load_settings().autopilot_diagnostics == "auto"


def test_development_stamp_retains_a_short_commit_after_scrubbing(rig, tmp_path, monkeypatch):
    from jarvis.autopilot import diagnostics
    rig.service.stop()
    rig.cfg.db_path = str(tmp_path / "custom.db")
    rig.folder = tmp_path / "autopilot-logs"
    monkeypatch.setattr(diagnostics, "_testing", lambda: False)
    monkeypatch.setattr(diagnostics, "get_version", lambda: ("dev-" + "abcdef12" * 5, "develop"))
    rig.service.start("control")
    assert read(rig)[0]["commit"] == "abcdef12abcd"


def test_writer_queue_overflow_disables_only_this_session(rig, tmp_path, monkeypatch):
    from jarvis.autopilot import diagnostics
    rig.service.stop()
    rig.cfg.db_path = str(tmp_path / "custom.db")
    rig.cfg.autopilot_diagnostics = True
    rig.folder = tmp_path / "autopilot-logs"
    warnings = []
    monkeypatch.setattr(diagnostics, "debug_log", lambda message, *_: warnings.append(message))
    blocked, released = threading.Event(), threading.Event()
    original = diagnostics.prune
    def slow(directory):
        blocked.set()
        released.wait(3)
        return original(directory)
    monkeypatch.setattr(diagnostics, "prune", slow)
    rig.service.start("control")
    try:
        assert blocked.wait(2)
        for _ in range(600):
            rig.service._session.log.send(0, "test")
        rig.planner.steps = [Step("done", "Ready.")]
        assert rig.service.instruct("check") == "Ready."
        rig.service.stop()
        assert len(warnings) == 1
    finally:
        released.set()


def test_prune_oldest_first_and_leave_other_files_alone(tmp_path, monkeypatch):
    from jarvis.autopilot import diagnostics
    monkeypatch.setattr(diagnostics, "MAX_BYTES", 20)
    files = [tmp_path / f"session-20261001T120000-{i:012x}.jsonl" for i in range(4)]
    unrelated = tmp_path / "other.jsonl"
    unrelated.write_bytes(b"unrelated")
    for path, age in zip(files, [16, 3, 2, 1]):
        path.write_bytes(b"x" * 10)
        stamp = time.time() - age * 86400
        os.utime(path, (stamp, stamp))
    diagnostics.prune(tmp_path)
    assert set(tmp_path.iterdir()) == {unrelated, *files[2:]}


def test_stalled_and_full_disk_never_holds_up_control(rig, tmp_path, monkeypatch):
    from jarvis.autopilot import diagnostics
    rig.service.stop()
    rig.cfg.autopilot_diagnostics, rig.cfg.db_path = True, str(tmp_path / "test.db")
    started, release, warnings = threading.Event(), threading.Event(), []
    original = Path.open
    def fail(path, *args, **kwargs):
        if path.suffix == ".jsonl":
            started.set()
            release.wait(4)
            raise OSError("no space: private path")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", fail)
    monkeypatch.setattr(diagnostics, "debug_log", lambda message, *_: warnings.append(message))
    rig.service.start("control")
    try:
        assert started.wait(2)
        rig.planner.steps = [Step("done", "Fine.")]
        assert rig.service.instruct("check") == "Fine."
        rig.service.stop()
        assert not warnings
    finally:
        release.set()
    wait(lambda: warnings)
    assert len(warnings) == 1 and "private path" not in warnings[0]
