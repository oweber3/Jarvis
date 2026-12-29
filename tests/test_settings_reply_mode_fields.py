"""Reply-mode, Codex and Claude settings appear in the metadata-driven settings window."""
import pytest

from desktop_app.settings_window import FIELD_METADATA, PROVIDERS, RECIPIENTS
from jarvis.config import get_default_config

MODE_KEYS = {"reply_mode", "codex_enabled", "claude_enabled"}


def field(key):
    return next(f for f in FIELD_METADATA if f.key == key)


@pytest.mark.unit
class TestReplyModeSettingsFields:
    def test_every_bridge_setting_is_exposed(self):
        exposed = {fm.key for fm in FIELD_METADATA}
        keys = {k for k in get_default_config() if k.startswith(("codex_", "claude_", "api_"))} | MODE_KEYS
        assert keys <= exposed, sorted(keys - exposed)

    def test_no_visible_chat_controls_remain(self):
        for fm in FIELD_METADATA:
            assert not fm.key.startswith("codex_desktop_"), fm.key
            text = (fm.label + " " + fm.description).lower()
            if fm.key.startswith("codex_"):
                assert "bind" not in text and "dedicated chat" not in text and "model picker" not in text

    def test_reply_controls_are_in_assistant_and_grants_in_privacy(self):
        assert field("reply_mode").category == "assistant"
        for fm in FIELD_METADATA:
            if fm.key.split("_")[0] in PROVIDERS:
                assert fm.category == ("privacy" if fm.column else "assistant")
        speed = field("codex_service_tier")
        assert {value for value, _ in speed.choices} == {"", "priority"}
        assert "more of your chatgpt allowance" in speed.description.lower()

    def test_all_reply_modes_are_offered(self):
        fm = field("reply_mode")
        assert fm.field_type == "choice"
        assert {value for value, _ in fm.choices} == {"local", "codex", "claude", "api"}

    def test_the_mode_rows_state_the_cloud_disclosure_and_the_local_default(self):
        text = " ".join((field(k).description + " " + " ".join(label for _, label in (field(k).choices or [])))
                        for k in MODE_KEYS).lower()
        assert "openai" in text and "anthropic" in text and "local" in text and "sign" in text
        assert "allow" in field("claude_enabled").label.lower() and field("claude_enabled").field_type == "bool"

    @pytest.mark.parametrize("key", ["codex_reasoning_effort", "claude_effort"])
    def test_the_default_effort_is_one_of_the_offered_choices(self, key):
        assert get_default_config()[key] in {value for value, _ in field(key).choices}

    @pytest.mark.parametrize("key", ["codex_share_long_term_memory", "claude_share_long_term_memory"])
    def test_privacy_rows_say_what_is_shared(self, key):
        description = field(key).description.lower()
        assert "off" in description or "never" in description

    @pytest.mark.parametrize("mode,provider", [("codex", "openai"), ("claude", "anthropic")])
    def test_the_lists_row_says_what_it_lets_the_model_do_and_where_lists_go(self, mode, provider):
        lists = field(f"{mode}_share_lists_reminders")
        description = lists.description.lower()
        for word in ("timers", "reminders", "lists", "notes", provider):
            assert word in description, word
        keys = [fm.key for fm in FIELD_METADATA]
        assert keys.index(lists.key) == keys.index(f"{mode}_share_long_term_memory") + 1


@pytest.fixture
def open_window(qapp, tmp_path, monkeypatch):
    import json
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"_config_version": 6, "claude_enabled": True, "reply_mode": "claude",
                               "activity_log_enabled": True}))
    monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))
    monkeypatch.setattr("desktop_app.settings_window.QMessageBox.information", lambda *a, **k: None)
    from desktop_app.settings_window import SettingsWindow
    win = SettingsWindow()
    yield win, cfg
    win.close()


@pytest.mark.unit
class TestSaveKeepsChangesMadeElsewhere:
    """Edits from elsewhere survive an unrelated change."""

    def test_a_voice_switch_to_local_survives_saving_settings(self, open_window):
        import json
        from jarvis.config import update_config_values
        win, cfg = open_window
        update_config_values({"reply_mode": "local", "activity_log_paused": True})  # "go local", tray pause
        win._widgets["low_power_mode"].click()
        saved = json.loads(cfg.read_text())
        assert saved.get("reply_mode", "local") == "local"
        assert saved.get("activity_log_paused") is True

    def test_a_field_changed_in_the_window_is_still_saved(self, open_window):
        import json
        from PyQt6.QtWidgets import QComboBox
        win, cfg = open_window
        combo = win._widgets["reply_mode"]
        combo = combo if isinstance(combo, QComboBox) else combo.findChild(QComboBox)
        combo.setCurrentIndex(combo.findData("codex"))
        win._widgets["codex_enabled"].click()
        win.use_provider.click()
        assert json.loads(cfg.read_text())["reply_mode"] == "codex"


@pytest.mark.unit
class TestBridgeModelSelectors:
    """Each cloud mode's default model is picked from a list; a hand-set model is still shown and kept."""

    @pytest.mark.parametrize("key", ["codex_model", "claude_model", "autopilot_codex_model",
                                     "autopilot_claude_model"])
    def test_the_model_is_a_dropdown_offering_the_default(self, key):
        fm = field(key)
        assert fm.field_type == "choice"
        assert get_default_config()[key] in {value for value, _ in fm.choices}

    @pytest.mark.parametrize("key", ["codex_model", "claude_model", "autopilot_codex_model",
                                     "autopilot_claude_model"])
    def test_the_dropdown_offers_more_than_one_model(self, key):
        assert len({value for value, _ in field(key).choices}) > 1

    @pytest.mark.parametrize("key, custom", [("codex_model", "gpt-unlisted-1"),
                                             ("claude_model", "claude-unlisted-1")])
    def test_an_unlisted_model_is_shown_and_survives_saving(self, qapp, tmp_path, monkeypatch, key, custom):
        import json
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"_config_version": 6, key: custom}))
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))
        monkeypatch.setattr("desktop_app.settings_window.QMessageBox.information", lambda *a, **k: None)
        from desktop_app.settings_window import SettingsWindow
        win = SettingsWindow()
        try:
            assert win._widgets[key].currentData() == custom
            win._widgets["low_power_mode"].click()
            assert json.loads(cfg.read_text()).get(key) == custom
        finally:
            win.close()


@pytest.mark.unit
def test_api_key_is_masked_bound_to_the_address_replaced_and_removed(open_window, monkeypatch):
    from PyQt6.QtWidgets import QLineEdit
    from desktop_app.settings_window import SettingsWindow
    from jarvis import api_connection
    from jarvis.config import load_settings
    from api_bridge_fakes import FAKE_KEY

    window, path = open_window
    address = "https://example.invalid/v1"
    window._widgets["api_enabled"].setChecked(True)
    window._widgets["api_base_url"].setText(address)
    window._widgets["api_model"].setText("test/model")
    window._widgets["api_display_name"].setText("Test connection")
    key = window._widgets["api_key"]
    assert key._edit.echoMode() == QLineEdit.EchoMode.Password
    key._edit.setText(FAKE_KEY)
    for name in ("api_base_url", "api_model", "api_display_name"):
        window._widgets[name].editingFinished.emit()
    key._store.click()
    assert FAKE_KEY not in path.read_text() and "api_key" not in path.read_text()
    cfg = load_settings()
    assert cfg.api_enabled and cfg.api_model == "test/model" and FAKE_KEY not in repr(cfg)
    assert api_connection.read_key(address) == FAKE_KEY
    second = SettingsWindow()
    key = second._widgets["api_key"]
    assert not key._edit.text() and key._remove.isEnabled()
    key._edit.setText("discarded")
    second._widgets["api_base_url"].setText("https://other.invalid")
    assert not key._edit.text() and key._status.text() != "Stored"
    assert not api_connection.read_key("https://other.invalid")
    key._edit.setText("replacement")
    from PyQt6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    second._widgets["api_base_url"].editingFinished.emit()
    key._store.click()
    assert not api_connection.read_key(address)
    assert api_connection.read_key("https://other.invalid") == "replacement"
    third = SettingsWindow()
    third._widgets["api_key"]._remove.click()
    assert not api_connection.read_key("https://other.invalid")


@pytest.mark.unit
@pytest.mark.parametrize("mode", PROVIDERS)
@pytest.mark.parametrize("source", ["calendar", "email", "document_search", "activity_log", "smarthome"])
def test_private_source_switch_names_the_recipient(mode, source):
    control = field(f"{mode}_share_{source}")
    assert control.column == mode
    assert RECIPIENTS[mode] in control.description


@pytest.mark.unit
def test_api_effort_defaults_to_provider_and_round_trips(open_window):
    from jarvis.config import load_settings
    from desktop_app.settings_window import SettingsWindow
    window, _ = open_window
    choice = window._widgets["api_reasoning_effort"]
    assert choice.currentText() == "Provider default"
    assert [choice.itemText(i) for i in range(choice.count())] == [
        "Provider default", "None", "Minimal", "Low", "Medium", "High"]
    assert load_settings().api_reasoning_effort == ""
    choice.setCurrentIndex(choice.findData("none"))
    assert load_settings().api_reasoning_effort == "none"
    second = SettingsWindow()
    assert second._widgets["api_reasoning_effort"].currentText() == "None"
    second._widgets["api_reasoning_effort"].setCurrentIndex(0)
    assert load_settings().api_reasoning_effort == ""


@pytest.mark.parametrize("mode,provider", [("codex", "OpenAI"), ("claude", "Anthropic"), ("api", "API provider")])
def test_memory_disclosure_names_the_recipient_and_all_three_sources(mode, provider):
    row = field(f"{mode}_share_long_term_memory")
    assert not row.advanced and "diary" in row.label.lower()
    for phrase in ("diary summaries", "remembered facts", "meal log", "off by default", provider.lower()):
        assert phrase in row.description.lower()


def test_shared_cloud_memory_hint_identifies_all_columns(open_window):
    from PyQt6.QtWidgets import QLabel
    window, _ = open_window
    hints = [label.text() for label in window.findChildren(QLabel) if "OpenAI" in label.text()]
    assert any("API" in hint and "Anthropic" in hint for hint in hints)
