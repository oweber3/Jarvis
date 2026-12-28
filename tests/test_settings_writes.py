"""Incremental settings edits share the same atomic writer as voice, chat and the tray."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from jarvis import config


@pytest.fixture
def file(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    path.write_text(json.dumps({"future": {"option": 1}}))
    config.read_migrated_config(path)
    return path


def test_simultaneous_edits_keep_each_others_values(file):
    edits = {f"extension_{i}": i for i in range(24)}
    with ThreadPoolExecutor(max_workers=8) as workers:
        assert all(workers.map(lambda key: config.update_config_values({key: edits[key]}), edits))
    assert {"future": {"option": 1}, **edits}.items() <= json.loads(file.read_text()).items()


def test_edit_refuses_to_replace_unreadable_settings(file):
    file.write_text('{"unfinished":')
    assert not config.update_config_values({"wake_word": "test"})
    assert file.read_text() == '{"unfinished":'


def test_edit_rejects_stale_values_without_partial_writes(file):
    assert config.update_config_values({"reply_mode": "codex"})
    assert not config.update_config_values({"reply_mode": "claude", "wake_word": "test"},
                                           expected={"reply_mode": "local"})
    assert config.read_config_file()["reply_mode"] == "codex"
    assert "wake_word" not in config.read_config_file()


@pytest.mark.parametrize("choice,expected", [("light", "light"), ("system", "system"), ("dark", "dark"),
                                              ("invalid", "dark"), ([], "dark")])
def test_appearance_defaults_to_dark_and_round_trips(file, choice, expected):
    assert config.load_settings().appearance == "dark"
    assert config.update_config_values({"appearance": choice})
    assert config.load_settings().appearance == expected
    assert config.update_config_values({"appearance": "dark"})
    assert "appearance" not in config.read_config_file()
