"""
Regression tests for ``_save_json``'s atomic-write guarantee.

The config file can hold ``llm_api_key`` and every other user setting, so
``_save_json`` must never leave it truncated or partially written if the
process dies mid-save. It writes to a temp file in the same directory and
``os.replace()``s it over the target, so the target always ends up holding
either the old contents or the new contents, never a partial write.
"""

import json
import os

import pytest

from jarvis.config import _save_json


@pytest.mark.parametrize("busy", [1, 100])
def test_windows_reader_blocks_settings_replace_only_temporarily(tmp_path, monkeypatch, busy):
    path = tmp_path / "config.json"
    path.write_text("{}")
    real_replace = os.replace
    attempts = []

    def reader_busy(src, dst):
        attempts.append(src)
        assert path.read_text() == "{}"
        if len(attempts) <= busy:
            error = PermissionError("access denied")
            error.winerror = 5
            raise error
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", reader_busy)
    saved = _save_json(path, {"autopilot_enabled": True})
    assert saved == (busy == 1)
    assert 1 < len(attempts) <= 4
    assert json.loads(path.read_text()) == ({"autopilot_enabled": True} if saved else {})
    assert list(tmp_path.iterdir()) == [path]


def test_save_json_writes_new_contents_via_replace(tmp_path, monkeypatch):
    """The temp file holds the old contents at the moment of the atomic swap."""
    cfg_path = tmp_path / "config.json"
    original = {"llm_api_key": "original-secret"}
    cfg_path.write_text(json.dumps(original))

    replace_calls = []
    real_replace = os.replace

    def spy_replace(src, dst):
        # Destination must still hold the original bytes right up until the swap.
        assert cfg_path.read_text() == json.dumps(original)
        replace_calls.append((src, dst))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)

    ok = _save_json(cfg_path, {"llm_api_key": "new-secret"})

    assert ok is True
    assert replace_calls
    assert json.loads(cfg_path.read_text()) == {"llm_api_key": "new-secret"}


def test_save_json_leaves_original_intact_on_failure_between_write_and_rename(
    tmp_path, monkeypatch
):
    """A crash between the temp-file write and the rename must not corrupt the config."""
    cfg_path = tmp_path / "config.json"
    original = {"llm_api_key": "original-secret", "some_setting": True}
    cfg_path.write_text(json.dumps(original))

    def failing_replace(src, dst):
        raise OSError("simulated crash between write and rename")

    monkeypatch.setattr(os, "replace", failing_replace)

    ok = _save_json(cfg_path, {"llm_api_key": "corrupted-write"})

    assert ok is False
    assert json.loads(cfg_path.read_text()) == original


def test_save_json_leaves_no_leftover_temp_file_on_failure(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"llm_api_key": "original-secret"}))

    def failing_replace(src, dst):
        raise OSError("simulated crash between write and rename")

    monkeypatch.setattr(os, "replace", failing_replace)

    _save_json(cfg_path, {"llm_api_key": "corrupted-write"})

    leftover = [p for p in tmp_path.iterdir() if p != cfg_path]
    assert leftover == []


def test_save_json_no_leftover_temp_files_on_success(tmp_path):
    cfg_path = tmp_path / "config.json"

    ok = _save_json(cfg_path, {"a": 1})

    assert ok is True
    leftover = [p for p in tmp_path.iterdir() if p != cfg_path]
    assert leftover == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only permission check")
def test_save_json_sets_permissions_to_0600_on_posix(tmp_path):
    cfg_path = tmp_path / "config.json"

    _save_json(cfg_path, {"llm_api_key": "secret"})

    assert (cfg_path.stat().st_mode & 0o777) == 0o600


def test_save_json_creates_missing_parent_directory(tmp_path):
    """A brand-new install has no config directory yet; the first save must create it."""
    cfg_path = tmp_path / "newuser" / ".config" / "jarvis" / "config.json"

    ok = _save_json(cfg_path, {"llm_api_key": "first-save"})

    assert ok is True
    assert json.loads(cfg_path.read_text()) == {"llm_api_key": "first-save"}
    leftover = [p for p in cfg_path.parent.iterdir() if p != cfg_path]
    assert leftover == []


@pytest.mark.parametrize("contents", [b'{"other": 1,}', b'[]', b'\xff', b''])
def test_unreadable_config_is_never_replaced(tmp_path, contents):
    from jarvis.config import update_config_values

    path = tmp_path / "config.json"
    path.write_bytes(contents)
    assert not update_config_values({"wake_word": "Pear"}, path)
    assert not _save_json(path, {"wake_word": "Pear"})
    assert path.read_bytes() == contents


def test_bom_config_keeps_existing_keys(tmp_path):
    from jarvis.config import _load_json, update_config_values

    path = tmp_path / "config.json"
    data = {"other": {"list": ["café"]}, "tts_enabled": False}
    path.write_text(json.dumps(data), encoding="utf-8-sig")
    assert _load_json(path) == data
    assert update_config_values({"wake_word": "Pear"}, path)
    assert json.loads(path.read_bytes()) == {**data, "wake_word": "Pear"}


def test_wizard_reports_unreadable_config_and_keeps_credentials(qapp, tmp_path, monkeypatch):
    from desktop_app import setup_wizard
    from jarvis import credentials

    path = tmp_path / "config.json"
    damaged = b'{"other": 1,}'
    path.write_bytes(damaged)
    monkeypatch.setattr("jarvis.config.default_config_path", lambda: path)
    warnings = []
    monkeypatch.setattr(setup_wizard.QMessageBox, "warning", lambda _, title, text: warnings.append(text))
    credentials.set_secret("llm_api_key", "saved")
    page = setup_wizard.ProviderChoicePage()
    assert not page.validatePage()
    assert warnings and "config.json" in warnings[0]
    assert path.read_bytes() == damaged
    assert credentials.has_secret("llm_api_key")
