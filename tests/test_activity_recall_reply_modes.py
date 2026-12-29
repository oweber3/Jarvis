"""Recently opened files in every reply mode, from the reply engine to the provider's wire.

Real engine, bridge services, tool snapshot and tool; fake Codex, Claude and API transports. A file
name reaches a provider only while that provider's own ``<mode>_share_activity_log`` is on.
"""
from __future__ import annotations

import json
import sys
import time
from types import SimpleNamespace

import pytest

import claude_bridge_fakes as claude
import codex_bridge_fakes as codex
from api_bridge_fakes import FAKE_KEY, Provider
from jarvis import debug
from jarvis.bridge import modes
from jarvis.memory import activity_log as al
from jarvis.memory.conversation import DialogueMemory
from jarvis.reply import engine
from jarvis.tools.confirmation import get_confirmation_store
from jarvis.tools.registry import BUILTIN_TOOLS, configure_activity_log_tool

from recent_files_env import call, iso, make_env, names_of, opened, recording

pytestmark = [pytest.mark.unit,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows shell links")]

CLOUD_MODES = ("codex", "claude", "api")
FILE_NAME = "quarterly_tax_return.pdf"
STEM = "quarterly_tax_return"
QUESTION = "what was that file I had open earlier?"
OFFERED = "Recall what the user was doing"  # the start of the activityLog description


@pytest.fixture(autouse=True)
def isolated():
    original = dict(BUILTIN_TOOLS)
    get_confirmation_store().clear_pending()
    modes.reset()
    al.consume_turn_private()
    yield
    modes.reset()
    get_confirmation_store().clear_pending()
    al.consume_turn_private()
    BUILTIN_TOOLS.clear()
    BUILTIN_TOOLS.update(original)


@pytest.fixture
def env(mock_config, tmp_path, monkeypatch):
    made = make_env(mock_config, tmp_path, monkeypatch)
    now = time.time()
    recording(made, now - 7200, now)
    opened(made, FILE_NAME, now - 600)
    configure_activity_log_tool(made.cfg, platform="win32")
    return made


class Cloud:
    """One cloud mode with its real service and a fake provider that asks for the recent files."""

    def __init__(self, env, mode, memory, db):
        self.cfg, self.mode, self.memory, self.db = env.cfg, mode, memory, db
        self.results = []
        self.ask_for_files = True
        self.offered = []
        cfg = self.cfg
        cfg.reply_mode = mode
        for provider in CLOUD_MODES:
            setattr(cfg, f"{provider}_enabled", provider == mode)
            setattr(cfg, f"{provider}_share_recent_dialogue", True)
            setattr(cfg, f"{provider}_recent_dialogue_messages", 6)
            setattr(cfg, f"{provider}_timeout_sec", 10.0)
            setattr(cfg, f"{provider}_max_tool_calls", 4)
            setattr(cfg, f"{provider}_queue_limit", 1)
        self.server = None
        self.factory = None
        if mode == "api":
            from jarvis.api_bridge.service import ApiBridgeService
            from jarvis.api_connection import store_key
            self.server = Provider(self._api_model)
            cfg.api_base_url, cfg.api_model = self.server.url, "vendor/chat"
            assert store_key(self.server.url, FAKE_KEY)
            self.service = ApiBridgeService(cfg)
        elif mode == "codex":
            from jarvis.codex_bridge.service import BridgeService
            cfg.codex_model, cfg.codex_reasoning_effort = "gpt-6-luna", "low"
            self.server = codex.FakeAppServer(self._codex_model)
            self.service = BridgeService(cfg, self.server)
        else:
            from jarvis.claude_bridge.service import ClaudeBridgeService
            cfg.claude_model, cfg.claude_effort, cfg.claude_executable = "sonnet", "low", "claude"
            self.factory = claude.FakeClaude(self._claude_model)
            self.service = ClaudeBridgeService(
                cfg, lambda sid, args: claude.FakeSession(self.factory, sid, args),
                auth_reader=lambda: claude.SIGNED_IN)
        modes.start(cfg, factories={mode: lambda _cfg: self.service}, save=lambda values: True)
        assert modes.wait_for_warm_up(10)

    def _arguments(self):
        return {"action": "files", "start": iso(time.time() - 3600)}

    def _codex_model(self, model):
        if self.ask_for_files:
            self.results.append(model.execute("activityLog", self._arguments())["data"])
        model.answer("completed", self._reply())
        model.finish()

    def _claude_model(self, model):
        if self.ask_for_files:
            self.results.append(model.execute("activityLog", self._arguments())["data"])
        model.answer("completed", self._reply())

    def _api_model(self, model):
        if self.ask_for_files:
            model.execute("activityLog", self._arguments())
        model.answer("completed", f"You had {FILE_NAME} open." if self._shared() else "I cannot see that.")

    def _shared(self):
        return getattr(self.cfg, f"{self.mode}_share_activity_log", False) is True

    def _reply(self):
        found = self.results and FILE_NAME in json.dumps(self.results[-1])
        return f"You had {FILE_NAME} open." if found else "I cannot see that."

    def ask(self, text=QUESTION):
        return engine.run_reply_engine(self.db, self.cfg, None, text, self.memory, quiet=False)

    def sent(self):
        """Everything that left this PC for the provider."""
        if self.mode == "api":
            return json.dumps(self.server.bodies)
        if self.mode == "codex":
            return json.dumps([self.server.requests, list(self.server.answers.values())], default=str)
        return json.dumps([[s.args, s.user_texts, list(s.answers.values())] for s in self.factory.started],
                          default=str)

    def close(self):
        modes.reset()
        self.service.close()
        if self.mode == "api":
            self.server.stop()


@pytest.fixture
def cloud(env, db):
    built = []

    def make(mode):
        built.append(Cloud(env, mode, DialogueMemory(inactivity_timeout=300.0), db))
        return built[-1]

    yield make
    for one in built:
        one.close()


@pytest.mark.parametrize("mode", CLOUD_MODES)
class TestCloudModes:
    def test_with_its_switch_off_nothing_about_files_is_offered_or_sent(self, env, cloud, mode):
        bridge = cloud(mode)
        for other in CLOUD_MODES:  # another provider's permission never counts
            setattr(env.cfg, f"{other}_share_activity_log", other != mode)

        reply = bridge.ask()

        assert STEM not in bridge.sent()
        assert STEM not in reply
        assert OFFERED not in bridge.sent()  # the tool is not in the catalogue

    def test_an_unset_switch_is_off(self, env, cloud, mode):
        bridge = cloud(mode)

        bridge.ask()

        assert STEM not in bridge.sent()

    def test_with_its_switch_on_the_file_is_recalled_and_the_turn_stays_private(
            self, env, cloud, mode, capsys, monkeypatch):
        monkeypatch.setattr(debug, "_is_debug_enabled", lambda: True)
        bridge = cloud(mode)
        setattr(env.cfg, f"{mode}_share_activity_log", True)

        reply = bridge.ask()

        assert STEM in reply and STEM in bridge.sent()
        assert OFFERED in bridge.sent()
        assert str(env.home) not in bridge.sent().replace("\\\\", "\\")
        assert bridge.memory.get_pending_chunks() == []  # never diarised, so never in the graph
        captured = capsys.readouterr()
        assert STEM not in captured.out  # the console log feeds issue reports
        assert STEM not in captured.err  # debug logs

    def test_turning_the_switch_off_keeps_the_earlier_answer_local(self, env, cloud, mode):
        bridge = cloud(mode)
        setattr(env.cfg, f"{mode}_share_activity_log", True)
        bridge.ask()
        setattr(env.cfg, f"{mode}_share_activity_log", False)
        bridge.ask_for_files = False
        before = bridge.sent().count(STEM)

        bridge.ask("thank you, what is the capital of France?")

        assert bridge.sent().count(STEM) == before
        assert bridge.memory.get_pending_chunks()  # the unrelated exchange is diarised as usual


class TestLocalMode:
    def test_with_the_log_on_the_local_model_has_the_files_whatever_the_cloud_switches_say(self, env, capsys):
        env.cfg.reply_mode = "local"

        result = call(env.cfg, action="files", start=iso(time.time() - 3600))

        assert names_of(result) == [FILE_NAME]
        assert al.consume_turn_private() == {"activityLog"}
        assert STEM not in capsys.readouterr().out

    def test_with_the_log_off_the_tool_does_not_exist(self, env):
        env.cfg.reply_mode = "local"
        env.cfg.activity_log_enabled = False

        result = call(env.cfg, action="files", start=iso(time.time() - 3600))

        assert result.success is False
        assert "activityLog" not in BUILTIN_TOOLS
        assert not al.consume_turn_private()
