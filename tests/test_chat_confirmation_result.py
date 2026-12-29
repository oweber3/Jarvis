"""A confirmed action started from text chat reports back into the chat.

The dialog answer arrives asynchronously, so the outcome is delivered through
an origin-aware result handler. Chat-origin outcomes reach the chat window via
a Qt signal (GUI thread) and are recorded in the shared dialogue memory; voice
outcomes keep the spoken path.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

import jarvis.tools.confirmation as confirmation
from jarvis import daemon
from jarvis.memory.conversation import DialogueMemory
from jarvis.tools.base import Tool
from jarvis.tools.confirmation import (
    ConfirmationRequest,
    SafetyTier,
    get_confirmation_store,
    set_dialog_callback,
    set_result_handler,
)
from jarvis.tools.registry import BUILTIN_TOOLS, run_tool_with_retries
from jarvis.tools.types import ToolExecutionResult


class Cfg:
    windows_tools_enabled = True
    windows_app_aliases = {}
    voice_debug = False


class UninstallTool(Tool):
    def __init__(self):
        self.runs: list[int] = []

    @property
    def name(self):
        return "uninstallTool"

    @property
    def description(self):
        return "test"

    @property
    def inputSchema(self):
        return {"type": "object", "properties": {"target": {"type": "string"}}}

    def classify_safety(self, args, cfg):
        return ConfirmationRequest(self.name, SafetyTier.CONFIRM_DIALOG, "uninstall",
                                   str((args or {}).get("target", "App")), dict(args or {}))

    def run(self, args, context):
        self.runs.append(threading.get_ident())
        return ToolExecutionResult(success=True, reply_text="Uninstalled App.")


class FakeDialogs:
    def __init__(self):
        self.resolves = []
        self.handles = []

    def __call__(self, request, resolve):
        handle = SimpleNamespace(closed=threading.Event(), close=lambda: None)
        handle.close = handle.closed.set
        self.resolves.append(resolve)
        self.handles.append(handle)
        return handle


@pytest.fixture
def tool():
    t = UninstallTool()
    BUILTIN_TOOLS["uninstallTool"] = t
    yield t
    BUILTIN_TOOLS.pop("uninstallTool", None)


@pytest.fixture
def memory(monkeypatch):
    dm = DialogueMemory()
    monkeypatch.setattr(daemon, "_global_dialogue_memory", dm)
    return dm


@pytest.fixture
def dialogs():
    fake = FakeDialogs()
    set_dialog_callback(fake)
    yield fake
    set_dialog_callback(None)


@pytest.fixture(autouse=True)
def clean_state():
    store = get_confirmation_store()
    store.clear_pending()
    for origin in (confirmation.ORIGIN_VOICE, confirmation.ORIGIN_CHAT):
        set_result_handler(None, origin=origin)
    yield
    store.clear_pending()
    for origin in (confirmation.ORIGIN_VOICE, confirmation.ORIGIN_CHAT):
        set_result_handler(None, origin=origin)


@pytest.fixture
def chat(memory, tmp_path):
    """The real web chat mirror follows the same memory as the confirmation worker."""
    from fake_webchat_backend import FakeWebChatBackend
    from jarvis.webchat.hub import ChatHub
    from jarvis.memory.chat_store import ChatStore
    backend = FakeWebChatBackend()
    backend.memory = memory
    store = ChatStore(str(tmp_path / "db.sqlite"))
    hub = ChatHub(backend, store)
    hub.sync()
    daemon.install_chat_result_delivery()
    yield hub
    hub.stop()
    store.close()


def _chat_request():
    # Text chat runs the engine with quiet=True.
    return run_tool_with_retries(
        db=None, cfg=Cfg(), tool_name="uninstallTool", tool_args={"target": "App"},
        system_prompt="", original_prompt="", redacted_text="", quiet=True,
    )


def _pump(qapp, until, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not until():
        qapp.processEvents()
        time.sleep(0.01)
    return until()


def _assistant_texts(hub):
    hub.sync()
    return [m.content for m in hub.store.messages(hub.store.get_active_chat_id()) if m.role == "assistant"]


def test_chat_posts_an_unknown_confirmation_result_as_an_assistant_message(
    qapp, chat, dialogs, tool, memory, monkeypatch,
):
    from jarvis.tools.builtin.windows._common import unknown_outcome

    result = unknown_outcome()
    monkeypatch.setattr(tool, "run", lambda args, context: result)
    _chat_request()
    dialogs.resolves[0](True)
    assert _pump(qapp, lambda: result.reply_text in _assistant_texts(chat))
    assert {"role": "assistant", "content": result.reply_text}.items() <= memory.all_messages()[-1].items()


def test_chat_dialog_confirm_posts_the_result_in_chat(qapp, chat, dialogs, tool, memory):
    assert _chat_request().success is False

    dialogs.resolves[0](True)

    assert _pump(qapp, lambda: "Uninstalled App." in _assistant_texts(chat))
    # The shared conversation remembers the outcome too.
    assert {"role": "assistant", "content": "Uninstalled App."}.items() <= memory.all_messages()[-1].items()


def test_chat_dialog_cancel_posts_nothing(qapp, chat, dialogs, tool):
    _chat_request()
    dialogs.resolves[0](False)

    _pump(qapp, lambda: False, timeout=0.3)
    assert tool.runs == []
    assert _assistant_texts(chat) == []


def test_expired_request_posts_nothing(qapp, chat, dialogs, tool, monkeypatch):
    monkeypatch.setattr(confirmation, "DIALOG_TIMEOUT_SEC", 0.05)
    _chat_request()
    assert dialogs.handles[0].closed.wait(2)

    dialogs.resolves[0](True)  # late click
    _pump(qapp, lambda: False, timeout=0.3)
    assert tool.runs == []
    assert _assistant_texts(chat) == []


def test_result_is_posted_exactly_once(qapp, chat, dialogs, tool):
    _chat_request()
    dialogs.resolves[0](True)
    dialogs.resolves[0](True)

    assert _pump(qapp, lambda: _assistant_texts(chat))
    _pump(qapp, lambda: False, timeout=0.3)
    assert _assistant_texts(chat) == ["Uninstalled App."]
    assert len(tool.runs) == 1


def test_voice_origin_still_uses_the_voice_path(qapp, chat, dialogs, tool):
    spoken, done = [], threading.Event()
    set_result_handler(lambda reply, ok, *_: (spoken.append((reply, ok)), done.set()),
                       origin=confirmation.ORIGIN_VOICE)
    run_tool_with_retries(
        db=None, cfg=Cfg(), tool_name="uninstallTool", tool_args={"target": "App"},
        system_prompt="", original_prompt="", redacted_text="", quiet=False,
    )

    dialogs.resolves[0](True)

    assert done.wait(5)
    assert spoken == [("Uninstalled App.", True)]
    _pump(qapp, lambda: False, timeout=0.3)
    assert _assistant_texts(chat) == []


def test_no_chat_window_still_records_the_result(dialogs, tool, memory):
    daemon.install_chat_result_delivery()
    _chat_request()
    dialogs.resolves[0](True)

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not memory.all_messages():
        time.sleep(0.01)
    assert memory.all_messages()[-1]["content"] == "Uninstalled App."


class PrivateUninstallTool(UninstallTool):
    """An approved action whose output quotes a private source (as a briefing routine with a calendar step)."""

    @property
    def name(self):
        return "privateUninstallTool"

    def classify_safety(self, args, cfg):
        return ConfirmationRequest(self.name, SafetyTier.CONFIRM_DIALOG, "uninstall", "App", dict(args or {}))

    def run(self, args, context):
        from jarvis.memory.activity_log import mark_turn_private
        mark_turn_private("calendar")
        return ToolExecutionResult(success=True, reply_text="Dentist at 9 with Dr Example.")


@pytest.fixture
def private_tool():
    t = PrivateUninstallTool()
    BUILTIN_TOOLS[t.name] = t
    yield t
    BUILTIN_TOOLS.pop(t.name, None)


def _run_private(quiet):
    return run_tool_with_retries(
        db=None, cfg=Cfg(), tool_name="privateUninstallTool", tool_args={},
        system_prompt="", original_prompt="", redacted_text="", quiet=quiet,
    )


def test_an_approved_chat_action_that_quotes_private_data_is_stored_as_a_private_turn(dialogs, private_tool, memory):
    daemon.install_chat_result_delivery()
    _run_private(quiet=True)
    dialogs.resolves[0](True)

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not memory.all_messages():
        time.sleep(0.01)
    stored = memory.all_messages()[-1]
    assert stored["content"] == "Dentist at 9 with Dr Example."
    assert stored.get("diary") is False and stored.get("private_sources") == ["calendar"]


def test_an_approved_voice_action_that_quotes_private_data_stays_off_the_console(dialogs, private_tool, capsys):
    from jarvis.listening.listener import VoiceListener
    done = threading.Event()
    listener = VoiceListener.__new__(VoiceListener)
    listener._speak_reply = lambda text: done.set()
    set_result_handler(listener._deliver_confirmed_result, origin=confirmation.ORIGIN_VOICE)
    _run_private(quiet=False)
    dialogs.resolves[0](True)

    assert done.wait(5)
    assert "Dentist" not in capsys.readouterr().out


def test_a_private_mark_from_an_approved_action_never_reaches_the_next_one(dialogs, private_tool, tool, memory):
    daemon.install_chat_result_delivery()
    _run_private(quiet=True)
    dialogs.resolves[0](True)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not memory.all_messages():
        time.sleep(0.01)
    _chat_request()
    dialogs.resolves[1](True)
    while time.monotonic() < deadline + 3 and len(memory.all_messages()) < 2:
        time.sleep(0.01)
    assert memory.all_messages()[-1]["content"] == "Uninstalled App."
    assert "diary" not in memory.all_messages()[-1]
