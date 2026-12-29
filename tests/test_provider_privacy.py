"""The recipient of each request determines the private sources it can see."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis import config
from jarvis.bridge.adapter import build_dialogue_context
from jarvis.bridge.service_base import tool_snapshot
from jarvis.bridge.settings import bridge_settings
from jarvis.tools.registry import BUILTIN_TOOLS

MODES = ("codex", "claude", "api")
SOURCES = {"calendar": "calendar", "email": "email", "document_search": "documentSearch",
           "activity_log": "activityLog", "smarthome": "homeControl"}


@pytest.fixture
def path(tmp_path, monkeypatch):
    file = tmp_path / "config.json"
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(file))
    return file


def test_published_example_exposes_current_settings_and_grants_no_private_access(path):
    example = Path(__file__).resolve().parents[1] / "examples" / "config.json"
    data = json.loads(example.read_text(encoding="utf-8"))
    assert data.keys() == config.export_example_config().keys()
    path.write_text(json.dumps(data), encoding="utf-8")
    cfg = config.load_settings()
    for mode in MODES:
        for source in SOURCES:
            key = f"{mode}_share_{source}"
            assert data[key] is False and getattr(cfg, key) is False


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("allowed", MODES)
def test_upgrade_preserves_only_access_already_allowed(path, source, allowed):
    old = f"{source}_share_with_cloud"
    path.write_text(json.dumps({"_config_version": 6, old: True, f"{allowed}_enabled": True,
                                "future": 10}))
    loaded = config.load_settings()
    assert old not in config.read_config_file()
    assert config.read_config_file()["future"] == 10
    for mode in MODES:
        assert getattr(loaded, f"{mode}_share_{source}") is (mode == allowed)
    assert config.update_config_values({f"{m}_enabled": True for m in MODES})
    again = config.load_settings()
    for mode in MODES:
        assert getattr(again, f"{mode}_share_{source}") is (mode == allowed)


@pytest.mark.parametrize("stored", [False, 1, "true", None])
def test_legacy_values_fail_closed(path, stored):
    path.write_text(json.dumps({"_config_version": 6, "calendar_share_with_cloud": stored,
                                "api_enabled": True, "codex_enabled": 1}))
    cfg = config.load_settings()
    assert not any(getattr(cfg, f"{mode}_share_calendar") for mode in MODES)


@pytest.mark.parametrize("source,tool", SOURCES.items())
@pytest.mark.parametrize("recipient", MODES)
def test_current_recipient_gates_snapshot_and_history_without_restart(path, source, tool, recipient, monkeypatch):
    monkeypatch.setitem(BUILTIN_TOOLS, tool, SimpleNamespace(description="test", inputSchema={}))
    path.write_text(json.dumps({f"{source}_enabled": True, **{f"{mode}_enabled": True for mode in MODES}}))
    startup = config.load_settings()
    memory = SimpleNamespace(has_recent_messages=lambda: True, get_recent_messages=lambda **kw: [
        {"role": "assistant", "private": True, "private_sources": [tool], "content": "private"}])
    key = f"{recipient}_share_{source}"
    for value in (True, False, "true", 1):
        assert config.update_config_values({key: value})
        for mode in (*MODES, recipient, "future"):
            permitted = value is True and recipient == mode
            assert (tool in tool_snapshot(startup, mode)) is permitted
            assert bool(build_dialogue_context(memory, bridge_settings(startup, mode))) is permitted
    assert tool in BUILTIN_TOOLS


def test_changing_api_destination_does_not_grant_the_old_endpoint_new_permissions(path):
    path.write_text(json.dumps({"api_enabled": True, "calendar_enabled": True, "api_base_url": "https://a.test"}))
    cfg = config.load_settings()
    assert config.update_config_values({"api_share_calendar": True, "api_base_url": "https://b.test"})
    assert "calendar" not in bridge_settings(cfg, "api").shared_private_sources


@pytest.mark.parametrize("source,tool", SOURCES.items())
@pytest.mark.parametrize("mode", MODES)
def test_revoke_during_execution_withholds_result_and_replay(path, source, tool, mode):
    from jarvis.bridge.broker import Broker, BrokerLimits
    from jarvis.bridge.execution import ToolCallRunner

    key = f"{mode}_share_{source}"
    path.write_text(json.dumps({f"{source}_enabled": True, f"{mode}_enabled": True, key: True}))
    cfg = config.load_settings()
    broker = Broker(limits=BrokerLimits(deadline_sec=30, queue_limit=1, max_tool_calls=2),
                    validate_args=lambda schema, args: None)
    req = broker.submit_request("test", [], "chat", "en", {tool: {}})
    assert broker.assign_thread(req.id, "t") and broker.assign_turn(req.id, "u")

    def revoke(*args, **kwargs):
        assert config.update_config_values({key: False})
        return SimpleNamespace(model_text="sensitive", success=True, images=["private"], outcome_unknown=False)

    runner = ToolCallRunner(broker, None, revoke, cfg, mode)
    for call_id in ("initial", "retry"):
        result, _, images = runner.execute(req.id, call_id, {"request_id": req.id, "tool_name": tool},
                                           "t", "u", None, "en", True, "test")
        assert result["status"] == "refused" and "sensitive" not in str(result) and not images


@pytest.mark.parametrize("mode", MODES)
def test_a_disabled_recipient_has_no_outstanding_grants(path, mode):
    path.write_text(json.dumps({f"{mode}_enabled": True, f"{mode}_share_calendar": True,
                                f"{mode}_share_long_term_memory": True, "calendar_enabled": True}))
    cfg = config.load_settings()
    assert "calendar" in bridge_settings(cfg, mode).shared_private_sources
    assert config.update_config_values({f"{mode}_enabled": False})
    settings = bridge_settings(cfg, mode)
    assert not settings.shared_private_sources
    assert not settings.share_recent_dialogue and not settings.share_lists_reminders


def test_first_write_cannot_give_a_new_recipient_the_legacy_grant(path):
    path.write_text(json.dumps({"_config_version": 6, "email_share_with_cloud": True, "codex_enabled": True}))
    assert config.update_config_values({"claude_enabled": True})
    cfg = config.load_settings()
    assert cfg.codex_share_email and not cfg.claude_share_email
