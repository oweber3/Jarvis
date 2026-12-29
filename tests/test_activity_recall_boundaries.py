"""Recently opened files obey the activity log's own boundaries.

Windows keeps its Recent items whatever Jarvis does, so the ``files`` action may only report an item
opened while the log was recording: not before it was switched on, not while paused, not with an
excluded application or private window in front, and not after the history was deleted.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from jarvis.memory import activity_log as al
from jarvis.tools.registry import BUILTIN_TOOLS

from recent_files_env import call, files_of, iso, make_env, names_of, opened, recording

pytestmark = [pytest.mark.unit,
              pytest.mark.skipif(sys.platform != "win32", reason="Windows shell links")]

NOW = time.time()
BASE = NOW - 3 * 3600.0
EXPLORER = al.Observation("explorer", "File Explorer", "Documents")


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
    return make_env(mock_config, tmp_path, monkeypatch)


@pytest.fixture
def recorder(env):
    store = al.ActivityStore(env.cfg.db_path)
    yield al.ActivityRecorder(store, excluded_processes=env.cfg.activity_log_excluded_processes,
                              private_markers=env.cfg.activity_log_private_title_markers, idle_after_sec=300)
    store.close()


def watch(recorder, foreground, start, end, idle=lambda now: 0.0):
    """Observations every five seconds, as the watcher delivers them."""
    now = start
    while now <= end:
        recorder.observe(foreground, idle(now), now)
        now += 5


def listed(env):
    return sorted(names_of(call(env.cfg, action="files", start=iso(BASE - 3600))))


class TestOnlyWhileRecording:
    def test_items_opened_before_the_log_recorded_anything_are_not_listed(self, env, recorder):
        opened(env, "before_opting_in.docx", BASE - 600)
        watch(recorder, EXPLORER, BASE, BASE + 100)
        opened(env, "after.docx", BASE + 50)

        assert listed(env) == ["after.docx"]

    def test_items_opened_while_jarvis_was_not_running_are_not_listed(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        recorder.close(BASE + 100)
        watch(recorder, EXPLORER, BASE + 1000, BASE + 1100)
        opened(env, "while_closed.docx", BASE + 500)
        opened(env, "while_open.docx", BASE + 1050)

        assert listed(env) == ["while_open.docx"]

    def test_items_opened_while_paused_are_not_listed_after_resuming(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        recorder.pause(BASE + 100)
        recorder.resume()
        watch(recorder, EXPLORER, BASE + 200, BASE + 300)
        opened(env, "before_pause.docx", BASE + 50)
        opened(env, "while_paused.docx", BASE + 150)
        opened(env, "after_resume.docx", BASE + 250)

        assert listed(env) == ["after_resume.docx", "before_pause.docx"]

    def test_an_item_opened_just_before_walking_away_is_still_listed(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        watch(recorder, EXPLORER, BASE + 105, BASE + 700, idle=lambda now: now - (BASE + 100))
        opened(env, "last_thing.docx", BASE + 99)

        assert listed(env) == ["last_thing.docx"]

    def test_a_brief_switch_between_windows_does_not_hide_anything(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        recorder.observe(al.Observation("splash", "Splash", "Loading"), 0, BASE + 101)
        watch(recorder, al.Observation("WINWORD", "Word", "Plan - Word"), BASE + 102, BASE + 200)
        opened(env, "plan.docx", BASE + 100)

        assert listed(env) == ["plan.docx"]

    def test_the_answer_says_when_recording_began(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        data = files_of(call(env.cfg, action="files", start=iso(BASE - 3600)))
        assert al.parse_time(data["recording_since"]) == pytest.approx(BASE, abs=1)


class TestExclusions:
    @pytest.mark.parametrize("excluded", [
        al.Observation("KeePassXC", "KeePassXC", "Passwords"),
        al.Observation("chrome", "Google Chrome", "Downloads - Incognito"),
        al.Observation("msedge", "Microsoft Edge", "Neue Registerkarte - InPrivate"),
    ])
    def test_items_opened_with_an_excluded_window_in_front_are_not_listed(self, env, recorder, excluded):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        watch(recorder, excluded, BASE + 105, BASE + 200)
        watch(recorder, EXPLORER, BASE + 205, BASE + 300)
        opened(env, "hidden.pdf", BASE + 150)
        opened(env, "normal.pdf", BASE + 250)

        assert listed(env) == ["normal.pdf"]
        assert files_of(call(env.cfg, action="files", start=iso(BASE)))["total_files"] == 1

    def test_an_item_that_brings_an_excluded_application_to_the_front_is_not_listed(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 101)  # double-clicked in Explorer
        watch(recorder, al.Observation("KeePass", "KeePass", "Open database"), BASE + 103, BASE + 200)
        opened(env, "vault_export.csv", BASE + 100)

        assert listed(env) == []

    def test_a_save_dialog_of_a_private_window_leaves_nothing(self, env, recorder):
        private = al.Observation("chrome", "Google Chrome", "Some page - Incognito")
        watch(recorder, private, BASE, BASE + 50)
        watch(recorder, al.Observation("chrome", "Google Chrome", "Save As"), BASE + 51, BASE + 61)
        watch(recorder, private, BASE + 62, BASE + 100)
        opened(env, "private_download.zip", BASE + 61)

        assert listed(env) == []

    def test_walking_away_from_an_excluded_window_does_not_fill_in_its_time(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        watch(recorder, al.Observation("Bitwarden", "Bitwarden", "Vault"), BASE + 101, BASE + 700,
              idle=lambda now: now - (BASE + 101))
        opened(env, "attachment.txt", BASE + 110)

        store = al.ActivityStore(env.cfg.db_path)
        covering = [s for s in store.sessions(BASE, BASE + 700) if s.start < BASE + 110 < s.end]
        store.close()
        assert covering == []
        assert listed(env) == []

    def test_a_file_type_that_an_excluded_application_opens_is_not_listed(self, env, monkeypatch):
        from jarvis.platform.windows import recent_items
        recording(env, BASE, NOW)
        opened(env, "family.kdbx", NOW - 600)
        opened(env, "family.txt", NOW - 500)
        monkeypatch.setattr(recent_items, "default_handler",
                            lambda path: "KeePassXC" if path.endswith(".kdbx") else "notepad")

        data = files_of(call(env.cfg, action="files", start=iso(NOW - 3600)))

        assert [f["name"] for f in data["files"]] == ["family.txt"]
        assert data["total_files"] == 1 and data["truncated"] is False

    def test_a_name_or_folder_carrying_a_private_marker_is_not_listed(self, env):
        recording(env, BASE, NOW)
        opened(env, "Incognito screenshots", NOW - 900, is_dir=True)
        opened(env, "page.png", NOW - 800, folder=env.home / "Incognito screenshots")
        opened(env, "report.docx", NOW - 700)

        assert listed(env) == ["report.docx"]

    def test_the_configured_lists_are_the_ones_applied(self, env, recorder):
        env.cfg.activity_log_private_title_markers = ["salary"]
        recording(env, BASE, NOW)
        opened(env, "salary.xlsx", NOW - 600)
        opened(env, "Incognito notes.txt", NOW - 500)

        assert listed(env) == ["Incognito notes.txt"]


class TestDeletion:
    def test_delete_all_covers_files_without_touching_windows_own_list(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        opened(env, "old.docx", BASE + 50)
        links = sorted(p.name for p in env.recent.iterdir())

        recorder.delete_history()

        assert listed(env) == []
        assert sorted(p.name for p in env.recent.iterdir()) == links
        watch(recorder, EXPLORER, BASE + 200, BASE + 300)
        opened(env, "new.docx", BASE + 250)
        assert listed(env) == ["new.docx"]

    def test_going_idle_after_deleting_does_not_bring_the_deleted_time_back(self, env, recorder):
        watch(recorder, EXPLORER, BASE, BASE + 100)
        opened(env, "old.docx", BASE + 50)
        recorder.delete_history()
        watch(recorder, EXPLORER, BASE + 500, BASE + 600, idle=lambda now: 600.0)

        assert listed(env) == []

    def test_delete_without_a_running_recorder_covers_files_too(self, env):
        from jarvis.memory import activity_runtime
        recording(env, BASE, NOW)
        opened(env, "old.docx", NOW - 600)

        activity_runtime.delete_history(env.cfg)

        assert listed(env) == []


class TestNothingElseHappens:
    def test_reading_copies_nothing_into_the_database(self, env):
        recording(env, BASE, NOW)
        opened(env, "kept_out_of_the_database.docx", NOW - 600)

        assert listed(env) == ["kept_out_of_the_database.docx"]

        stored = b"".join(p.read_bytes() for p in env.tmp.glob("jarvis.db*"))
        assert b"kept_out_of_the_database" not in stored

    def test_a_network_target_is_listed_without_being_contacted(self, monkeypatch):
        from jarvis.platform.windows import recent_items

        def contacted(path):
            raise AssertionError("touched the network")

        monkeypatch.setattr(recent_items.os.path, "isdir", contacted)
        monkeypatch.setattr(recent_items.os.path, "isfile", contacted)

        assert recent_items.target_kind(r"\\fileserver\share\minutes.docx") == "network"

    def test_without_a_profile_folder_nothing_relative_is_read(self, env, monkeypatch):
        recording(env, BASE, NOW)
        monkeypatch.delenv("APPDATA")
        monkeypatch.chdir(env.tmp / "appdata")
        opened(env, "planted.docx", NOW - 600)

        assert listed(env) == []

    def test_a_failure_to_read_is_reported_without_names_or_a_traceback(self, env, monkeypatch, capsys):
        from jarvis.platform.windows import ui_automation
        recording(env, BASE, NOW)
        opened(env, "secret_plan.docx", NOW - 600)
        crashed = []
        monkeypatch.setattr(threading, "excepthook", lambda args: crashed.append(args))

        def broken():
            raise OSError(r"cannot open C:\Users\someone\secret_plan.docx")

        monkeypatch.setattr(ui_automation, "com_apartment", broken)

        result = call(env.cfg, action="files", start=iso(NOW - 3600))

        assert result.success is False and result.error_message
        assert crashed == []
        captured = capsys.readouterr()
        assert "secret_plan" not in captured.out + captured.err + result.error_message
