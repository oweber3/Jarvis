"""Offline checks for the inputs to the two live memory routing cases."""

from importlib import import_module

import pytest

from codex_runner import CASES, Run, tool_snapshot
from jarvis.config import load_settings


@pytest.mark.eval
@pytest.mark.parametrize("mode", ["codex", "claude", "api"])
def test_recall_and_ordinary_requests_share_a_bounded_contract(mode, tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(tmp_path / "config.json"))
    cfg = load_settings()
    text = import_module(f"jarvis.{mode}_bridge.prompts").assistant_instructions()
    assert "memorySearch" in text and "ordinary requests" in text and len(text) <= 2000
    offered = tool_snapshot(cfg, memory=True)
    assert "memorySearch" in offered and "memorySearch" not in tool_snapshot(cfg)
    recall, ordinary = (next(c for c in CASES if c.name == name) for name in ("memory_recall", "memory_ordinary"))
    search = Run(kind="reply", text="Orion", calls=[("memorySearch", {"query": "telescope"})])
    direct = Run(kind="reply", text="An optical instrument.")
    assert recall.check(search) is None and recall.check(direct)
    assert ordinary.check(direct) is None and ordinary.check(search)
