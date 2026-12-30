"""
Tests for settings window metadata and config I/O logic.

Tests verify the metadata registry, value extraction, and save/load behaviour
without touching the GUI. Widget creation is tested via mock Qt objects where needed.
"""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from desktop_app.settings_window import (
    FIELD_METADATA,
    CATEGORIES,
    FieldMeta,
    get_input_devices,
    _build_field_metadata,
    _is_default_value,
    _MCPCatalogueDialog,
)
from desktop_app.mcp_catalogue import CATALOGUE_BY_NAME
from jarvis.config import get_default_config


class TestFieldMetadata:
    """Tests for the config field metadata registry."""

    def test_all_fields_reference_valid_categories(self):
        """Every field's category must appear in CATEGORIES."""
        valid_cats = {key for key, _ in CATEGORIES}
        for fm in FIELD_METADATA:
            assert fm.category in valid_cats, (
                f"Field '{fm.key}' references unknown category '{fm.category}'"
            )

    def test_all_fields_reference_existing_config_keys(self):
        """Every field key must exist in get_default_config()."""
        defaults = get_default_config()
        for fm in FIELD_METADATA:
            if fm.key == "api_key":
                assert fm.field_type == "secret" and fm.key not in defaults
                continue
            assert fm.key in defaults, (
                f"Field '{fm.key}' not found in default config"
            )

    def test_no_duplicate_keys(self):
        """Each config key should appear at most once in the metadata."""
        keys = [fm.key for fm in FIELD_METADATA]
        assert len(keys) == len(set(keys)), (
            f"Duplicate keys: {[k for k in keys if keys.count(k) > 1]}"
        )

    def test_field_types_are_valid(self):
        """All field_type values must be from the allowed set."""
        valid_types = {"bool", "int", "float", "str", "text", "choice", "device", "list", "secret"}
        for fm in FIELD_METADATA:
            assert fm.field_type in valid_types, (
                f"Field '{fm.key}' has invalid type '{fm.field_type}'"
            )

    def test_choice_fields_have_choices(self):
        """Fields with type 'choice' must have a non-empty choices list."""
        for fm in FIELD_METADATA:
            if fm.field_type == "choice":
                assert fm.choices and len(fm.choices) > 0, (
                    f"Choice field '{fm.key}' has no choices defined"
                )

    def test_numeric_fields_have_bounds(self):
        """Numeric fields (int/float) should have min and max defined."""
        for fm in FIELD_METADATA:
            if fm.field_type in ("int", "float") and not fm.nullable:
                assert fm.min_val is not None, (
                    f"Numeric field '{fm.key}' missing min_val"
                )
                assert fm.max_val is not None, (
                    f"Numeric field '{fm.key}' missing max_val"
                )

    def test_labels_are_nonempty(self):
        """Every field must have a non-empty label."""
        for fm in FIELD_METADATA:
            assert fm.label.strip(), f"Field '{fm.key}' has empty label"

    def test_descriptions_are_nonempty(self):
        """Every field must have a non-empty description."""
        for fm in FIELD_METADATA:
            assert fm.description.strip(), f"Field '{fm.key}' has empty description"

    def test_build_returns_consistent_results(self):
        """_build_field_metadata() should return the same structure on repeated calls."""
        a = _build_field_metadata()
        b = _build_field_metadata()
        assert len(a) == len(b)
        for fa, fb in zip(a, b):
            assert fa.key == fb.key
            assert fa.category == fb.category

    def test_low_power_mode_is_exposed_as_general_toggle(self):
        """Low-power mode should be available without hand-editing config.json."""
        field = next((fm for fm in FIELD_METADATA if fm.key == "low_power_mode"), None)
        assert field is not None
        assert field.category == "general" and not field.advanced
        assert field.field_type == "bool"


class TestLLMProviderFields:
    """The settings UI must expose the provider-aware LLM config so a user
    can select an OpenAI-compatible backend without editing config.json by
    hand."""

    def _field(self, key):
        for fm in FIELD_METADATA:
            if fm.key == key:
                return fm
        return None

    def test_advanced_category_present(self):
        """Advanced holds model server connections."""
        cat_keys = [k for k, _ in CATEGORIES]
        assert "advanced" in cat_keys

    def test_provider_fields_present(self):
        """All eight provider-aware config keys are surfaced."""
        expected = {
            "llm_provider", "llm_base_url", "llm_api_key", "llm_chat_model",
            "embedding_provider", "embedding_base_url", "embedding_api_key",
            "embedding_model",
        }
        present = {fm.key for fm in FIELD_METADATA}
        missing = expected - present
        assert not missing, f"Provider fields missing from settings UI: {missing}"

    def test_provider_fields_are_under_advanced_and_assistant(self):
        """The everyday model choice is under Assistant."""
        for key in (
            "llm_provider", "llm_base_url", "llm_api_key", "llm_chat_model",
            "embedding_provider", "embedding_base_url", "embedding_api_key",
            "embedding_model",
        ):
            fm = self._field(key)
            assert fm.category == ("assistant" if key == "llm_chat_model" else "advanced")

    def test_llm_provider_choices_match_config(self):
        """The provider dropdown offers exactly the values the config loader
        accepts ('ollama', 'openai_compatible')."""
        fm = self._field("llm_provider")
        assert fm is not None and fm.field_type == "choice"
        values = {v for v, _ in (fm.choices or [])}
        assert values == {"ollama", "openai_compatible"}

    def test_embedding_provider_offers_inherit_option(self):
        """embedding_provider includes the empty 'same as chat provider'
        option plus the two concrete providers."""
        fm = self._field("embedding_provider")
        assert fm is not None and fm.field_type == "choice"
        values = {v for v, _ in (fm.choices or [])}
        assert "" in values, "must offer an inherit-from-chat-provider option"
        assert {"ollama", "openai_compatible"} <= values

    def test_api_key_fields_are_secret_type(self):
        """API keys use the secret field type: kept in the credential store, never shown."""
        for key in ("llm_api_key", "embedding_api_key", "brave_search_api_key"):
            fm = self._field(key)
            assert fm is not None and fm.field_type == "secret", (
                f"'{key}' should be a secret field"
            )

    def test_model_fields_are_freetext(self):
        """The provider model fields are free text — an OpenAI-compatible
        server's model name is not in the Ollama SUPPORTED_CHAT_MODELS
        catalogue, so a choice dropdown would be wrong."""
        for key in ("llm_chat_model", "embedding_model"):
            fm = self._field(key)
            assert fm is not None and fm.field_type == "str", (
                f"'{key}' should be a free-text str field"
            )

    def test_connection_fields_are_nullable(self):
        """Connection and model fields are nullable so leaving them empty falls
        back to the Ollama settings and keeps config.json minimal. (API keys are
        secret fields kept in the credential store, never in config.json.)"""
        for key in (
            "llm_base_url", "llm_chat_model",
            "embedding_base_url", "embedding_model",
        ):
            fm = self._field(key)
            assert fm is not None and fm.nullable, f"'{key}' should be nullable"


class TestMinimalConfigInvariant:
    """``_is_default_value`` decides whether a field is omitted from
    config.json. An emptied nullable provider field (reads back as None)
    whose default is an empty string must be omitted, not persisted as null."""

    def test_value_equal_to_default_is_omitted(self):
        assert _is_default_value("ollama", "ollama") is True

    def test_changed_value_is_kept(self):
        assert _is_default_value("openai_compatible", "ollama") is False

    def test_emptied_field_with_empty_string_default_is_omitted(self):
        # llm_base_url etc.: default "", user clears it -> _get_value returns None
        assert _is_default_value(None, "") is True

    def test_emptied_field_with_none_default_is_omitted(self):
        assert _is_default_value(None, None) is True

    def test_set_value_over_empty_default_is_kept(self):
        assert _is_default_value("http://localhost:1234/v1", "") is False

    def test_none_over_nonempty_default_is_kept(self):
        # A nullable field whose default is a real value, cleared by the user,
        # is a genuine change and must be written.
        assert _is_default_value(None, "gemma4:e2b") is False


class TestCategories:
    """Tests for category definitions."""

    def test_no_duplicate_category_keys(self):
        """Category keys should be unique."""
        keys = [k for k, _ in CATEGORIES]
        assert len(keys) == len(set(keys))

    def test_every_category_has_fields(self):
        """Every defined category should have at least one field.

        The 'mcps' category uses a custom page, not FIELD_METADATA, so it's excluded.
        """
        cats_with_fields = {fm.category for fm in FIELD_METADATA}
        custom_page_categories = {"mcps"}
        for key, label in CATEGORIES:
            if key in custom_page_categories:
                continue
            assert key in cats_with_fields, (
                f"Category '{key}' ({label}) has no fields"
            )

    def test_connections_category_exists(self):
        """Connections must be present in the sidebar."""
        cat_keys = [k for k, _ in CATEGORIES]
        assert "connections" in cat_keys


class TestInputDevices:
    """Tests for audio device enumeration."""

    def test_always_includes_system_default(self):
        """get_input_devices() always returns at least the system default."""
        # Even if sounddevice fails, we should get the default option
        with patch.dict("sys.modules", {"sounddevice": None}):
            devices = get_input_devices()
        assert len(devices) >= 1
        assert devices[0][0] == ""  # empty string = system default

    def test_with_mock_sounddevice(self):
        """With mock devices, returns them plus system default."""
        mock_sd = MagicMock()
        mock_sd.query_devices.return_value = [
            {"name": "Built-in Mic", "max_input_channels": 2, "default_samplerate": 44100},
            {"name": "USB Speaker", "max_input_channels": 0, "default_samplerate": 48000},
            {"name": "External Mic", "max_input_channels": 1, "default_samplerate": 16000},
        ]
        with patch.dict("sys.modules", {"sounddevice": mock_sd}):
            # Need to reimport to pick up the mock
            import importlib
            import desktop_app.settings_window as sw
            importlib.reload(sw)
            devices = sw.get_input_devices()

        # System default + 2 input devices (USB Speaker has 0 input channels)
        assert len(devices) == 3
        assert devices[0][0] == ""
        assert "Built-in Mic" in devices[1][1]
        assert "External Mic" in devices[2][1]

    def test_handles_sounddevice_import_error(self):
        """Gracefully handles missing sounddevice."""
        devices = get_input_devices()
        # Should always at least have the default
        assert len(devices) >= 1


class TestConfigSaveLogic:
    """Tests for save/load round-trip behaviour."""

    def test_only_non_defaults_are_saved(self):
        """Saving default values should produce an empty config file."""
        defaults = get_default_config()
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
            f.write('{}')
            cfg_path = Path(f.name)

        try:
            from jarvis.config import _save_json, _load_json

            # Simulate: all values match defaults, so nothing should be written
            config = {}
            for fm in FIELD_METADATA:
                val = defaults.get(fm.key)
                default_val = defaults.get(fm.key)
                if val != default_val:
                    config[fm.key] = val

            _save_json(cfg_path, config)
            saved = _load_json(cfg_path)
            assert saved == {}
        finally:
            cfg_path.unlink(missing_ok=True)

    def test_changed_values_are_preserved(self):
        """Non-default values should survive a save/load round-trip."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
            f.write('{}')
            cfg_path = Path(f.name)

        try:
            from jarvis.config import _save_json, _load_json

            config = {
                "ollama_chat_model": "gemma4:e4b",
                "tts_enabled": False,
                "hot_window_seconds": 5.0,
            }
            _save_json(cfg_path, config)
            saved = _load_json(cfg_path)
            assert saved["ollama_chat_model"] == "gemma4:e4b"
            assert saved["tts_enabled"] is False
            assert saved["hot_window_seconds"] == 5.0
        finally:
            cfg_path.unlink(missing_ok=True)

    def test_unknown_keys_preserved_on_save(self):
        """Keys not in FIELD_METADATA (e.g. mcps) should survive save."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
            json.dump({"mcps": {"test": {"url": "http://example.com"}},
                        "_config_version": 1}, f)
            cfg_path = Path(f.name)

        try:
            from jarvis.config import _save_json, _load_json

            existing = _load_json(cfg_path)
            # Simulate settings save: add a changed value, keep existing keys
            existing["tts_enabled"] = False
            _save_json(cfg_path, existing)

            saved = _load_json(cfg_path)
            assert "mcps" in saved
            assert saved["mcps"]["test"]["url"] == "http://example.com"
            assert saved["_config_version"] == 1
            assert saved["tts_enabled"] is False
        finally:
            cfg_path.unlink(missing_ok=True)


class TestDefaultValueTypes:
    """Verify that default values match the declared field types."""

    def test_bool_defaults_are_bool(self):
        defaults = get_default_config()
        for fm in FIELD_METADATA:
            if fm.field_type == "bool":
                val = defaults.get(fm.key)
                # "auto" is a switch whose default depends on the build (dev on, release off).
                assert isinstance(val, bool) or val == "auto", (
                    f"Field '{fm.key}' default {val!r} is not bool"
                )

    def test_int_defaults_are_numeric(self):
        defaults = get_default_config()
        for fm in FIELD_METADATA:
            if fm.field_type == "int" and not fm.nullable:
                val = defaults.get(fm.key)
                assert isinstance(val, (int, float)), (
                    f"Field '{fm.key}' default {val!r} is not numeric"
                )

    def test_float_defaults_are_numeric(self):
        defaults = get_default_config()
        for fm in FIELD_METADATA:
            if fm.field_type == "float":
                val = defaults.get(fm.key)
                assert isinstance(val, (int, float)), (
                    f"Field '{fm.key}' default {val!r} is not numeric"
                )

    def test_choice_defaults_are_in_choices(self):
        """Default values for choice fields must be one of the valid choices."""
        defaults = get_default_config()
        for fm in FIELD_METADATA:
            if fm.field_type == "choice" and fm.choices:
                val = str(defaults.get(fm.key))
                valid_values = [c[0] for c in fm.choices]
                assert val in valid_values, (
                    f"Field '{fm.key}' default '{val}' not in choices {valid_values}"
                )


class TestMCPCatalogueDialogLogic:
    """Tests for the MCP catalogue dialog's Node.js detection (no GUI)."""

    def test_is_node_available_returns_true_when_found(self):
        """_is_node_available returns True when _resolve_command succeeds."""
        with patch("jarvis.tools.external.mcp_client._resolve_command", return_value="/usr/bin/npx"):
            assert _MCPCatalogueDialog._is_node_available() is True

    def test_is_node_available_returns_false_when_missing(self):
        """_is_node_available returns False when _resolve_command raises."""
        with patch("jarvis.tools.external.mcp_client._resolve_command", side_effect=FileNotFoundError("not found")):
            assert _MCPCatalogueDialog._is_node_available() is False


class TestMCPConfigSaveLogic:
    """Tests for MCP config preservation during save."""

    def test_mcps_saved_when_present(self):
        """MCP configs should be written to the config file."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
            json.dump({}, f)
            cfg_path = Path(f.name)

        try:
            from jarvis.config import _save_json, _load_json

            config = {
                "mcps": {
                    "filesystem": {
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-filesystem", "~"],
                    }
                }
            }
            _save_json(cfg_path, config)
            saved = _load_json(cfg_path)
            assert "mcps" in saved
            assert "filesystem" in saved["mcps"]
            assert saved["mcps"]["filesystem"]["command"] == "npx"
        finally:
            cfg_path.unlink(missing_ok=True)

    def test_empty_mcps_not_saved(self):
        """When mcps is empty, it should not be written to config."""
        with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
            json.dump({}, f)
            cfg_path = Path(f.name)

        try:
            from jarvis.config import _save_json, _load_json

            # Simulate: mcps is empty so should not be written
            config = {"tts_enabled": False}
            _save_json(cfg_path, config)
            saved = _load_json(cfg_path)
            assert "mcps" not in saved
        finally:
            cfg_path.unlink(missing_ok=True)


class TestWindowsControlSettings:
    """The Windows Control page exposes the routing and Windows toggles, a
    capability status panel and the confirmation policy summary."""

    def test_toggles_live_on_the_computer_page(self):
        from desktop_app.settings_window import CATEGORIES
        assert "general" in {key for key, _ in CATEGORIES}
        for key in ("fast_commands_enabled", "windows_tools_enabled"):
            field = next((fm for fm in FIELD_METADATA if fm.key == key), None)
            assert field is not None, key
            assert field.category == "computer"
            assert field.field_type == "bool"

    def test_fast_commands_label_avoids_internal_terms(self):
        field = next(fm for fm in FIELD_METADATA if fm.key == "fast_commands_enabled")
        text = f"{field.label} {field.description}".lower()
        assert "fastpath" not in text and "matcher" not in text

    def test_status_reports_each_capability_group(self):
        from desktop_app.settings_window import windows_status_lines
        text = "\n".join(windows_status_lines(True, True, "win32")).lower()
        for word in ("application", "volume", "system information", "folder"):
            assert word in text

    def test_status_reflects_disabled_windows_tools(self):
        from desktop_app.settings_window import windows_capabilities
        on = windows_capabilities(True, "win32")
        off = windows_capabilities(False, "win32")
        assert on and all(c.available for c in on)
        assert not any(c.available for c in off)
        assert [c.label for c in on] == [c.label for c in off]

    def test_status_unavailable_off_windows(self):
        from desktop_app.settings_window import windows_capabilities
        assert not any(c.available for c in windows_capabilities(True, "linux"))

    def test_status_reflects_fast_routing_state(self):
        from desktop_app.settings_window import windows_status_lines
        assert windows_status_lines(True, True, "win32") != windows_status_lines(False, True, "win32")

    def test_safety_summary_covers_all_three_tiers(self):
        from desktop_app.settings_window import SAFETY_SUMMARY_LINES
        text = "\n".join(SAFETY_SUMMARY_LINES).lower()
        assert "routine" in text and "voice" in text and "desktop" in text


class TestWindowsControlPage:
    """Widget-level behaviour of the settings dialog."""

    @pytest.fixture
    def window(self, qapp, tmp_path, monkeypatch):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"fast_commands_enabled": False}))
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        from desktop_app.settings_window import SettingsWindow
        win = SettingsWindow()
        yield win, cfg
        win.close()

    def test_page_reflects_saved_value_and_status(self, window):
        win, _ = window
        assert win._widgets["fast_commands_enabled"].isChecked() is False
        assert "off" in win._windows_status_label.text().lower()

    def test_status_updates_when_toggled(self, window):
        win, _ = window
        win._widgets["fast_commands_enabled"].setChecked(True)
        assert "off" not in win._windows_status_label.text().splitlines()[0].lower()

    def test_save_persists_only_non_default(self, window, monkeypatch):
        win, cfg = window
        monkeypatch.setattr("desktop_app.settings_window.QMessageBox.information", lambda *a, **k: None)
        win._widgets["fast_commands_enabled"].setChecked(True)  # default
        win._widgets["windows_tools_enabled"].setChecked(False)
        saved = json.loads(cfg.read_text())
        assert "fast_commands_enabled" not in saved
        assert saved["windows_tools_enabled"] is False


class TestSettingsWindowLook:
    """The settings window wears the shared HUD theme: plain labels, roles, no stylesheets of its own."""

    @pytest.fixture
    def window(self, qapp, tmp_path, monkeypatch):
        cfg = tmp_path / "config.json"
        cfg.write_text("{}")
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        from desktop_app.settings_window import SettingsWindow
        win = SettingsWindow()
        yield win
        win.close()

    def test_sidebar_lists_every_category_by_its_plain_label(self, window):
        sidebar = window._sidebar
        labels = [sidebar.item(i).text() for i in range(sidebar.count())]
        assert labels == [label for _key, label in CATEGORIES]
        assert sidebar.objectName() == "nav"

    def test_no_widget_carries_its_own_stylesheet(self, window):
        from PyQt6.QtWidgets import QWidget
        styled = [w.objectName() or type(w).__name__ for w in window.findChildren(QWidget) if w.styleSheet()]
        assert styled == []

    def test_secret_status_shows_its_state_in_the_status_colour(self, window, monkeypatch):
        from PyQt6.QtGui import QColor
        from desktop_app.themes import HUD_COLORS
        secret = next(fm for fm in FIELD_METADATA if fm.field_type == "secret")
        container = window._widgets[secret.key]
        window.show()
        from jarvis import credentials
        from PyQt6.QtWidgets import QMessageBox
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        container = window._widgets["llm_api_key"]
        assert credentials.set_secret("llm_api_key", "stored-key")
        container._refresh()
        assert container._status.text() == "Stored"
        assert container._status.palette().windowText().color().name() == QColor(HUD_COLORS["success_light"]).name()
        container._remove.click()
        assert container._status.text() == "Not set"
        assert not container._remove.isEnabled()

    def test_windows_status_lines_are_plain_text(self):
        from desktop_app.settings_window import windows_status_lines
        lines = windows_status_lines(True, True, "win32")
        assert lines[0] == "Quick commands: On"
        assert all(line.strip().replace("  ", " ")[0].isalpha() for line in lines)


class TestCloudModelChoices:
    """The Claude and Codex model menus offer what each runtime last reported, named with versions."""

    def open(self, tmp_path, monkeypatch, config):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps(config))
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        from desktop_app.settings_window import SettingsWindow
        return SettingsWindow()

    @staticmethod
    def entries(win, key):
        combo = win._widgets[key]
        return [(combo.itemData(i), combo.itemText(i)) for i in range(combo.count())]

    def report(self, tmp_path):
        from jarvis.bridge.model_catalog import REPORTED_MODELS_FILE, claude_models, save_reported_models
        models = claude_models([
            {"value": "default", "displayName": "Default (recommended)", "description": "Opus 5.5 · Most capable"},
            {"value": "sonnet", "displayName": "Sonnet", "description": "Sonnet 5.5 · Efficient"},
        ])
        save_reported_models("claude", models, tmp_path / REPORTED_MODELS_FILE)
        return models

    def test_the_reported_models_are_offered_by_their_versioned_names(self, qapp, tmp_path, monkeypatch):
        models = self.report(tmp_path)
        win = self.open(tmp_path, monkeypatch, {"claude_model": "sonnet"})
        assert self.entries(win, "claude_model") == [(m.id, m.name) for m in models]
        assert win._widgets["claude_model"].currentData() == "sonnet"
        win.close()

    def test_before_any_report_the_usual_choices_are_offered(self, qapp, tmp_path, monkeypatch):
        from desktop_app.settings_window import CLAUDE_MODEL_CHOICES
        win = self.open(tmp_path, monkeypatch, {})
        assert self.entries(win, "claude_model") == CLAUDE_MODEL_CHOICES
        win.close()

    def test_a_saved_model_the_report_lacks_is_still_shown_and_kept(self, qapp, tmp_path, monkeypatch):
        self.report(tmp_path)
        win = self.open(tmp_path, monkeypatch, {"claude_model": "claude-fable-5-1[1m]"})
        assert win._widgets["claude_model"].currentData() == "claude-fable-5-1[1m]"
        win.close()

    def test_the_other_modes_menu_is_untouched(self, qapp, tmp_path, monkeypatch):
        from desktop_app.settings_window import CODEX_MODEL_CHOICES
        self.report(tmp_path)
        win = self.open(tmp_path, monkeypatch, {})
        assert self.entries(win, "codex_model") == CODEX_MODEL_CHOICES
        win.close()


@pytest.fixture
def settings_on(qapp, tmp_path, monkeypatch):
    """Open the window on a config file in a temporary folder; returns the window, the file and the warnings."""
    opened, warnings = [], []

    def open_with(values):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"_config_version": 6, **values}))
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))
        monkeypatch.setattr("desktop_app.settings_window.get_input_devices", lambda: [("", "System Default")])
        monkeypatch.setattr("desktop_app.settings_window.QMessageBox.information", lambda *a, **k: None)
        monkeypatch.setattr("desktop_app.settings_window.QMessageBox.warning",
                            lambda parent, title, text, *a, **k: warnings.append(text))
        from desktop_app.settings_window import SettingsWindow
        win = SettingsWindow()
        opened.append(win)
        return win, cfg, warnings

    yield open_with
    for win in opened:
        win.close()


def _choose(combo, value):
    index = combo.findData(value)
    assert index >= 0, value
    combo.setCurrentIndex(index)


def test_saving_the_orb_colour_updates_a_visible_stationary_orb(settings_on):
    from desktop_app.orb_widget import OrbWidget, OrbState

    win, cfg, _ = settings_on({})
    orb = OrbWidget(reduced_motion=True)
    orb.resize(128, 128)
    orb.set_state_override(OrbState.IDLE)
    orb.show()
    try:
        _choose(win._widgets["orb_colour"], "emerald")
        centre = orb.grab().toImage().pixelColor(64, 64)
        assert centre.green() > centre.blue()
        reopened, _, _ = settings_on(json.loads(cfg.read_text()))
        _choose(reopened._widgets["orb_colour"], "blue")
        centre = orb.grab().toImage().pixelColor(64, 64)
        assert centre.blue() > centre.green()
        assert "orb_colour" not in json.loads(cfg.read_text())
    finally:
        orb.close()


def test_speech_detector_choice_round_trips_in_advanced_speech_recognition(settings_on):
    from jarvis.config import load_settings

    win, cfg, _ = settings_on({"settings_show_advanced": True})
    field = next(f for f in FIELD_METADATA if f.key == "speech_detector")
    assert field.advanced and field.section == "Speech recognition"
    combo = win._widgets[field.key]
    assert combo.currentData() == "auto"
    _choose(combo, "silero")
    assert load_settings().speech_detector == "silero"
    reopened, cfg, _ = settings_on(json.loads(cfg.read_text()))
    _choose(reopened._widgets[field.key], "webrtc")
    assert load_settings().speech_detector == "webrtc"
    _choose(reopened._widgets[field.key], "auto")
    assert field.key not in json.loads(cfg.read_text())


class TestOfferedEmptyChoices:
    """An offered empty choice ("Model default", "Automatic") is a value of its own and survives save and load."""

    def test_claude_model_default_effort_is_what_claude_then_runs_with(self, settings_on):
        from jarvis.config import load_settings
        win, cfg, _ = settings_on({"claude_enabled": True})
        _choose(win._widgets["claude_effort"], "")
        assert json.loads(cfg.read_text())["claude_effort"] == ""
        assert load_settings().claude_effort == ""

        reopened, _, _ = settings_on(json.loads(cfg.read_text()))
        assert reopened._widgets["claude_effort"].currentData() == ""

    @pytest.mark.parametrize("key,chosen", [("fast_model", "gemma4:e2b"), ("tool_model", "gpt-oss:20b"),
                                            ("embedding_provider", "ollama")])
    def test_an_empty_choice_that_is_the_default_is_left_out_of_the_file(self, settings_on, key, chosen):
        win, cfg, _ = settings_on({key: chosen})
        _choose(win._widgets[key], "")
        assert key not in json.loads(cfg.read_text())

    def test_every_offered_empty_choice_saves_as_empty_text(self, settings_on):
        """No choice field that offers "" ever writes null, whatever its default."""
        from desktop_app.settings_window import FIELD_METADATA
        win, _, _ = settings_on({})
        offering = [fm for fm in FIELD_METADATA
                    if fm.field_type == "choice" and any(v == "" for v, _ in (fm.choices or []))]
        assert offering
        for fm in offering:
            _choose(win._widgets[fm.key], "")
            assert win._get_value(fm) == "", fm.key


class TestRequiredFields:
    """A blank wake word would wake Jarvis on every utterance, so Save refuses it and writes nothing."""

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_a_blank_wake_word_is_refused_with_a_message(self, settings_on, blank):
        win, cfg, warnings = settings_on({"wake_word": "friday"})
        before = cfg.read_text()
        win._widgets["wake_word"].setText(blank)
        win._widgets["wake_word"].editingFinished.emit()
        assert cfg.read_text() == before
        assert not warnings and "empty" in win._errors["wake_word"].text()
        assert win.result() != win.DialogCode.Accepted

    def test_a_new_wake_word_is_saved(self, settings_on):
        win, cfg, warnings = settings_on({})
        win._widgets["wake_word"].setText("Friday")
        win._widgets["wake_word"].editingFinished.emit()
        assert warnings == [] and json.loads(cfg.read_text())["wake_word"] == "Friday"


class TestMissingMicrophone:
    """An unplugged saved microphone stays visible as unavailable and can be switched to System Default."""

    def test_missing_saved_microphone_shows_unavailable_and_allows_system_default(
        self, qapp, tmp_path, monkeypatch
    ):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"_config_version": 6, "voice_device": "99"}), encoding="utf-8")
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))
        monkeypatch.setattr(
            "desktop_app.settings_window.get_input_devices",
            lambda: [("", "System Default"), ("0", "Built-in Microphone")],
        )
        from PyQt6.QtTest import QTest
        from desktop_app.settings_window import SettingsWindow

        win = SettingsWindow()
        try:
            combo = win._widgets["voice_device"]
            for _ in range(100):
                if combo.currentText() == "99 (unavailable)":
                    break
                QTest.qWait(10)
            assert combo.currentData() == "99"
            assert combo.currentText() == "99 (unavailable)"
            combo.setCurrentIndex(0)
            saved = json.loads(cfg.read_text(encoding="utf-8"))
            assert "voice_device" not in saved
        finally:
            win.close()

    def test_external_update_to_missing_microphone_shows_unavailable(
        self, qapp, tmp_path, monkeypatch
    ):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"_config_version": 6}), encoding="utf-8")
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))
        monkeypatch.setattr(
            "desktop_app.settings_window.get_input_devices",
            lambda: [("", "System Default"), ("0", "Built-in Microphone")],
        )
        from desktop_app.settings_window import SettingsWindow

        win = SettingsWindow()
        try:
            win._set_widget_value(win._field_by_key["voice_device"], "77")
            combo = win._widgets["voice_device"]
            assert combo.currentData() == "77"
            assert combo.currentText() == "77 (unavailable)"
        finally:
            win.close()

    def test_input_devices_load_off_gui_thread_without_blocking_init(
        self, qapp, tmp_path, monkeypatch
    ):
        import threading
        import time
        from PyQt6.QtTest import QTest

        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"_config_version": 6, "voice_device": "0"}), encoding="utf-8")
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))

        main_thread = threading.current_thread().name
        started_worker = threading.Event()
        release = threading.Event()
        called_on = []

        def slow_devices():
            called_on.append(threading.current_thread().name)
            started_worker.set()
            release.wait(10.0)
            return [("", "System Default"), ("0", "Built-in Microphone")]

        monkeypatch.setattr("desktop_app.settings_window.get_input_devices", slow_devices)
        from desktop_app.settings_window import SettingsWindow

        win = SettingsWindow()
        try:
            # __init__ returned even though slow_devices() is still blocked on release.
            assert not release.is_set()
            assert win._widgets["voice_device"].currentData() == "0"
            assert started_worker.wait(2.0)
            assert called_on and called_on[0] != main_thread
            assert win._widgets["voice_device"].currentText() == "0 (checking)"
            release.set()
            deadline = time.monotonic() + 2.0
            while win._widgets["voice_device"].currentText() != "Built-in Microphone" and time.monotonic() < deadline:
                QTest.qWait(20)
            combo = win._widgets["voice_device"]
            assert combo.currentData() == "0"
            assert combo.currentText() == "Built-in Microphone"
        finally:
            release.set()
            win.close()


@pytest.mark.parametrize("saved,label", [
    ("USB Headset Microphone", "USB Headset Microphone"),
    ("usb headset", "USB Headset Microphone"),
    ("system", "System Default"),
    ("Studio Mic", "Studio Mic (unavailable)"),
    ("7", "7 (unavailable)"),
])
def test_a_microphone_saved_by_name_is_matched_like_the_listener_does(saved, label):
    from desktop_app.settings_window import _saved_device_label

    devices = [("", "System Default"), ("0", "USB Headset Microphone")]
    assert _saved_device_label(saved, devices) == label
