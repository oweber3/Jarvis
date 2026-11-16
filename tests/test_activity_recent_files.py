"""The activityLog ``files`` action: files and folders opened in a range, from Windows' Recent items.

Real shell links are created in a scratch Recent folder (``%APPDATA%\\Microsoft\\Windows\\Recent``) with
their last-write time set to when the item was "opened", so the whole path runs: the folder scan, the
shortcut resolution and the shaping the model receives.
"""
from __future__ import annotations

import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from jarvis.memory import activity_log as al
from jarvis.tools.registry import BUILTIN_TOOLS, configure_activity_log_tool

from recent_files_env import call, files_of, iso, make_env, opened, recording

pytestmark = [pytest.mark.unit,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows shell links")]

NOW = time.time()
HOUR = 3600.0


@pytest.fixture(autouse=True)
def restore_registry():
    original = dict(BUILTIN_TOOLS)
    al.consume_turn_private()
    yield
    BUILTIN_TOOLS.clear()
    BUILTIN_TOOLS.update(original)
    al.consume_turn_private()


@pytest.fixture
def env(mock_config, tmp_path, monkeypatch):
    """A home folder, a Recent folder and a log that was recording for the last ten days."""
    made = make_env(mock_config, tmp_path, monkeypatch)
    recording(made, NOW - 10 * 24 * HOUR, NOW + HOUR)
    return made


class TestFiles:
    def test_lists_items_opened_in_the_range_newest_first(self, env):
        afternoon = NOW - 24 * HOUR
        opened(env, "budget_model.m", afternoon + 600)
        opened(env, "Budget report.docx", afternoon + 2 * HOUR)
        opened(env, "holiday.jpg", afternoon - 6 * HOUR)  # yesterday morning: outside the range

        data = files_of(call(env.cfg, action="files", start=iso(afternoon), end=iso(afternoon + 4 * HOUR)))

        assert [f["name"] for f in data["files"]] == ["Budget report.docx", "budget_model.m"]
        first = data["files"][0]
        assert first["kind"] == "file"
        assert al.parse_time(first["last_opened"]) == pytest.approx(afternoon + 2 * HOUR, abs=1)
        assert al.parse_time(data["range"]["start"]) == pytest.approx(afternoon, abs=1)

    def test_paths_inside_home_start_with_a_tilde_so_the_user_name_is_not_sent(self, env):
        target = opened(env, "notes.txt", NOW - 600)
        elsewhere = opened(env, "data.csv", NOW - 300, folder=env.tmp / "elsewhere")

        data = files_of(call(env.cfg, action="files", start=iso(NOW - HOUR)))

        by_name = {f["name"]: f["path"] for f in data["files"]}
        assert by_name["notes.txt"] == os.path.join("~", "Documents", "notes.txt")
        assert str(env.home) not in json.dumps(data)
        assert by_name["data.csv"] == str(elsewhere)
        # A tilde path opens with the same expansion openPath and localFiles use.
        assert os.path.expanduser(by_name["notes.txt"]) == str(target)

    def test_folders_and_deleted_targets_are_told_apart(self, env):
        opened(env, "Projects", NOW - 900, is_dir=True)
        gone = opened(env, "draft.txt", NOW - 600)
        gone.unlink()

        data = files_of(call(env.cfg, action="files", start=iso(NOW - HOUR)))

        kinds = {f["name"]: f["kind"] for f in data["files"]}
        assert kinds == {"Projects": "folder", "draft.txt": "missing"}

    def test_names_are_redacted(self, env):
        opened(env, "letter to carol@example.com.docx", NOW - 600)
        data = call(env.cfg, action="files", start=iso(NOW - HOUR)).reply_text
        assert "carol@example.com" not in data

    def test_limit_bounds_the_list_and_says_so(self, env):
        for i in range(5):
            opened(env, f"file{i}.txt", NOW - 600 - i * 60)

        data = files_of(call(env.cfg, action="files", start=iso(NOW - HOUR), limit=2))

        assert [f["name"] for f in data["files"]] == ["file0.txt", "file1.txt"]
        assert data["truncated"] is True and data["total_files"] == 5

    def test_nothing_older_than_the_retention_period_is_read(self, env):
        env.cfg.activity_log_retention_days = 1
        opened(env, "old.txt", NOW - 3 * 24 * HOUR)

        data = files_of(call(env.cfg, action="files", start=iso(NOW - 7 * 24 * HOUR)))

        assert data["files"] == []

    def test_an_empty_or_missing_recent_folder_is_an_honest_empty_answer(self, env):
        env.recent.rmdir()
        data = files_of(call(env.cfg, action="files", start=iso(NOW - HOUR)))
        assert data["files"] == [] and data["truncated"] is False

    def test_the_turn_is_private_and_logs_carry_no_names_or_paths(self, env, monkeypatch):
        opened(env, "secret_plan.docx", NOW - 600)
        logged = []
        import jarvis.tools.builtin.activity_log as module
        monkeypatch.setattr(module, "debug_log", lambda message, *a, **k: logged.append(message))

        call(env.cfg, action="files", start=iso(NOW - HOUR))

        assert al.consume_turn_private() == {"activityLog"}
        text = " ".join(logged)
        assert logged and "secret_plan" not in text and str(env.home) not in text

    def test_bad_range_fails_and_reads_nothing(self, env):
        result = call(env.cfg, action="files", start=iso(NOW), end=iso(NOW - HOUR))
        assert result.success is False and not al.consume_turn_private()


class TestOffered:
    def test_files_is_an_action_of_the_tool(self, env):
        configure_activity_log_tool(env.cfg, platform="win32")
        tool = BUILTIN_TOOLS["activityLog"]
        assert "files" in tool.inputSchema["properties"]["action"]["enum"]

    def test_cloud_modes_get_files_only_with_the_tool_itself(self, env):
        from jarvis.codex_bridge.service import codex_tool_snapshot
        configure_activity_log_tool(env.cfg, platform="win32")
        shared = SimpleNamespace(codex_share_activity_log=True, activity_log_enabled=True, mcps={},
                                 codex_share_long_term_memory=False, db_path=env.cfg.db_path)
        snapshot = codex_tool_snapshot(shared)
        assert "files" in snapshot["activityLog"]["inputSchema"]["properties"]["action"]["enum"]
        shared.codex_share_activity_log = False
        assert "activityLog" not in codex_tool_snapshot(shared)
