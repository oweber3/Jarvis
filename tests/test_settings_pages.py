"""Public behaviour of the searchable, autosaving Settings window."""
from collections import Counter
import json
import sys

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox, QPushButton

from desktop_app import settings_window as sw
from jarvis import config

# The inventory is deliberately independent of the catalogue being checked.
INVENTORY = """
activity_log_enabled activity_log_excluded_processes activity_log_idle_after_sec activity_log_paused
activity_log_private_title_markers activity_log_retention_days activity_log_share_with_cloud
agentic_max_turns api_base_url api_display_name api_enabled api_key api_max_tool_calls api_model
api_queue_limit api_reasoning_effort api_recent_dialogue_messages api_share_desktop_referents
api_share_foreground_window api_share_lists_reminders api_share_long_term_memory api_share_recent_dialogue
api_timeout_sec apple_music_country apple_music_enabled barge_in_enabled brave_search_api_key
calendar_cache_minutes calendar_enabled calendar_share_with_cloud claude_effort claude_enabled
claude_executable claude_max_tool_calls claude_model claude_queue_limit claude_recent_dialogue_messages
claude_share_desktop_referents claude_share_foreground_window claude_share_lists_reminders
claude_share_long_term_memory claude_share_recent_dialogue claude_timeout_sec codex_enabled
codex_executable codex_max_tool_calls codex_model codex_queue_limit codex_reasoning_effort
codex_recent_dialogue_messages codex_service_tier codex_share_desktop_referents
codex_share_foreground_window codex_share_lists_reminders codex_share_long_term_memory
codex_share_recent_dialogue codex_timeout_sec dialogue_memory_timeout dictation_custom_dictionary
dictation_enabled dictation_filler_removal dictation_hotkey dictation_thinking_enabled
document_search_enabled document_search_folders document_search_max_file_mb document_search_rescan_minutes
document_search_share_with_cloud early_cloud_requests echo_tolerance email_enabled email_share_with_cloud
embedding_api_key embedding_base_url embedding_model embedding_provider endpoint_silence_ms
fast_commands_enabled fast_model file_delete_enabled gesture_snap_camera gesture_snap_comfort_box
gesture_snap_debounce_ms gesture_snap_enabled gesture_snap_finger_down gesture_snap_finger_up
gesture_snap_hand gesture_snap_pointer_ring gesture_snap_scroll_speed gesture_snap_smoothing
gesture_snap_speed_response gesture_snap_talk gesture_snap_two_hands hot_window_enabled hot_window_seconds
intent_judge_thinking_enabled intent_judge_timeout_sec llm_api_key llm_base_url llm_chat_model
llm_chat_timeout_sec llm_embedding_timeout_sec llm_keep_alive llm_num_ctx llm_provider
llm_routing_timeout_sec llm_thinking_enabled llm_tools_timeout_sec location_auto_detect
location_cache_minutes location_cgnat_resolve_public_ip location_enabled location_ip_address low_power_mode
max_utterance_ms memory_enrichment_max_results memory_enrichment_source ollama_base_url ollama_chat_model
ollama_embed_model personality personality_custom_text planner_enabled remote_access_allow_confirm
remote_access_enabled remote_access_host remote_access_port remote_access_quick_actions
remote_access_tls_cert remote_access_tls_host remote_access_tls_key reply_mode roku_host sample_rate
screen_awareness_enabled smarthome_enabled smarthome_ha_url smarthome_ha_verify_tls
smarthome_mqtt_discovery_prefix smarthome_mqtt_host smarthome_mqtt_port smarthome_mqtt_tls
smarthome_mqtt_username smarthome_share_with_cloud speaker_verification speech_detector
tool_carryover_max_turns tool_carryover_per_entry_chars tool_model tool_selection_strategy
transcript_buffer_duration_sec tts_chatterbox_audio_prompt tts_chatterbox_cfg_weight tts_chatterbox_device
tts_chatterbox_exaggeration tts_enabled tts_engine tts_kokoro_device tts_kokoro_speed tts_kokoro_voice
tts_max_utterance_ms tts_pc_speakers_enabled tts_piper_length_scale tts_piper_model_path
tts_piper_noise_scale tts_piper_noise_w tts_piper_sentence_silence tts_piper_speaker tts_piper_voice
tts_rate update_check_on_startup vad_aggressiveness vad_enabled voice_collect_seconds voice_device
voice_link_enabled voice_link_host voice_link_location voice_link_port voice_link_voice
voice_max_collect_seconds voice_min_energy voice_wake_wait_seconds wake_fuzzy_ratio wake_overlay_enabled
wake_sound_enabled wake_sound_threshold wake_word open_logs_on_startup ready_sound_enabled orb_colour speak_replies_early web_chat_enabled web_chat_port web_search_enabled
whisper_backend whisper_compute_type whisper_device whisper_hint_words whisper_hints_enabled
whisper_language whisper_min_confidence whisper_model whisper_no_speech_threshold
wikipedia_fallback_enabled windows_fancyzones_enabled windows_tools_enabled
""".split()
RETIRED = {"wake_overlay_enabled", "web_chat_enabled", "calendar_share_with_cloud", "email_share_with_cloud",
           "document_search_share_with_cloud", "activity_log_share_with_cloud", "smarthome_share_with_cloud"}


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
    monkeypatch.setattr(sw, "default_config_path", lambda: path)
    monkeypatch.setattr(sw, "get_input_devices", lambda: [("", "Default")])
    path.write_text(json.dumps({"future": {"x": True}}))
    dialog = sw.SettingsWindow()
    dialog.show()
    qapp.processEvents()
    yield dialog
    dialog.close()
    # The orb colour is held for the whole application, so put the default back for later tests.
    from desktop_app.orb_widget import orb_colour
    path.unlink(missing_ok=True)
    orb_colour().reload()


def test_all_settings_have_one_home_and_the_seven_pages_are_reachable(window):
    assert window.visible_pages() == ["General", "Assistant", "Voice", "Privacy", "Connections",
                                      "Computer control", "Advanced"]
    count = Counter(f.key for f in sw.FIELD_METADATA)
    assert all(count[key] == 1 for key in set(INVENTORY) - RETIRED)
    assert max(count.values()) == 1
    for key in ["appearance", "wake_word", "reply_mode", "api_key", "codex_share_email"]:
        assert window._widgets[key].accessibleName()
    assert not any(b.text() == "Save" and b.isVisible() for b in window.findChildren(QPushButton))


@pytest.mark.skipif(sys.platform != "win32", reason="Ready Sound uses Windows winsound playback")
def test_ready_sound_is_on_by_default_and_saves_without_a_restart(window):
    window.set_daemon_state("listening")
    option = window._widgets["ready_sound_enabled"]
    assert option.isVisible() and option.isChecked()
    assert "Ready Sound" in option.accessibleName()
    option.click()
    assert config.read_config_file()["ready_sound_enabled"] is False
    assert "No restart" in window.save_status.text()


@pytest.mark.parametrize("platform,shown", [("win32", True), ("darwin", False), ("linux", False)])
def test_ready_sound_is_offered_only_on_windows(platform, shown):
    keys = {fm.key for fm in sw.fields_for_platform(sw.FIELD_METADATA, platform)}
    assert ("ready_sound_enabled" in keys) is shown


def test_search_opens_collapsed_field_and_focuses_it(window, qapp):
    window.search.setText("chat port")
    QTest.keyClick(window.search, Qt.Key.Key_Return)
    QTest.qWait(40)
    field = window._widgets["web_chat_port"]
    assert field.isVisible() and field.hasFocus()
    assert "web_chat_port" not in config.read_config_file()


def test_invalid_text_stays_unsaved_and_other_edits_preserve_external_values(window):
    assert config.update_config_values({"reply_mode": "claude", "claude_enabled": True})
    wake = window._widgets["wake_word"]
    wake.setText("  ")
    wake.editingFinished.emit()
    assert window._errors["wake_word"].text()
    assert "wake_word" not in config.read_config_file()
    wake.setText("Pear")
    assert "wake_word" not in config.read_config_file()
    wake.editingFinished.emit()
    saved = config.read_config_file()
    assert saved["wake_word"] == "Pear" and saved["reply_mode"] == "claude" and saved["future"]["x"]
    assert not window._errors["wake_word"].text()


def test_setup_and_use_are_separate_and_a_permission_cannot_be_inferred(window):
    who = window._widgets["reply_mode"]
    who.setCurrentIndex(who.findData("claude"))
    assert not window.use_provider.isEnabled()
    assert not config.read_config_file().get("claude_enabled")
    window._widgets["claude_enabled"].click()
    assert config.read_config_file()["claude_enabled"]
    assert not config.read_config_file().get("reply_mode")
    window.use_provider.click()
    assert config.read_config_file()["reply_mode"] == "claude"
    window._widgets["claude_enabled"].click()
    assert not config.read_config_file().get("reply_mode")


def test_sharing_confirmation_and_revocation(window, monkeypatch):
    key = "api_share_email"
    check = window._widgets[key]
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
    check.click()
    assert not check.isChecked() and key not in config.read_config_file()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    check.click()
    assert config.read_config_file()[key]
    check.click()
    assert key not in config.read_config_file()


def test_changes_to_one_field_in_two_windows_do_not_clobber_each_other(window):
    field = window._widgets["wake_word"]
    field.setText("Mine")
    assert config.update_config_values({"wake_word": "Other"})
    field.editingFinished.emit()
    assert config.read_config_file()["wake_word"] == "Other"
    assert window._errors["wake_word"].text()


def test_hidden_platform_fields_are_kept_and_the_store_is_named_correctly(monkeypatch):
    fields = sw.fields_for_platform(sw.FIELD_METADATA, "darwin")
    assert not any(f.key.startswith(("activity_log_", "apple_music_", "gesture_snap_", "windows_")) for f in fields)
    assert "Keychain" in next(f.description for f in fields if f.key == "api_key")
    assert not any("this PC" in f.description for f in fields)


@pytest.mark.parametrize("mode", ["api", "claude", "codex"])
def test_initial_grants_are_off_and_the_privacy_table_names_the_destinations(window, mode):
    from PyQt6.QtWidgets import QLabel
    window._widgets[f"{mode}_enabled"].click()
    window._sidebar.setCurrentRow(3)
    heading = " ".join(label.text() for label in window.findChildren(QLabel) if label.isVisible())
    assert "OpenAI" in heading and "Anthropic" in heading and "API provider" in heading
    for source in ("activity_log", "calendar", "email", "document_search", "smarthome", "selected_text"):
        box = window._widgets.get(f"{mode}_share_{source}")
        if box is not None:
            assert box.isVisible() and not box.isChecked() and sw.PROVIDERS[mode] in box.accessibleName()


def test_notice_tracks_restart_only_edits_and_disappears_on_revert(window):
    win = sw.SettingsWindow(running=True)
    try:
        win._widgets["appearance"].setCurrentIndex(win._widgets["appearance"].findData("light"))
        assert win.notice.isHidden()
        win._widgets["low_power_mode"].click()
        assert not win.notice.isHidden()
        win._widgets["low_power_mode"].click()
        assert win.notice.isHidden()
    finally:
        win.close()


def test_an_unavailable_saved_mode_does_not_activate_on_allow(window):
    config.update_config_values({"reply_mode": "codex", "codex_enabled": False})
    other = sw.SettingsWindow()
    try:
        who = other._widgets["reply_mode"]
        who.setCurrentIndex(who.findData("codex"))
        other._widgets["codex_enabled"].click()
        assert config.read_config_file().get("reply_mode", "local") == "local"
        assert other.use_provider.isEnabled()
    finally:
        other.close()


def test_subprocess_reload_contains_no_values(qapp):
    from desktop_app.app import JarvisSystemTray
    from types import SimpleNamespace
    import io
    tray = JarvisSystemTray.__new__(JarvisSystemTray)
    tray.is_listening = True
    tray.is_bundled = False
    tray.daemon_process = SimpleNamespace(stdin=io.StringIO())
    tray._apply_settings_now({"personality_custom_text": "Secret", "api_base_url": "https://private.invalid"})
    line = tray.daemon_process.stdin.getvalue()
    assert "Secret" not in line and "private.invalid" not in line
    assert json.loads(line.split(":", 1)[1]) == {"reload": ["api_base_url", "personality_custom_text"]}


def test_general_and_orb_menu_share_size_colour_and_pin_without_restart(window, qapp):
    from desktop_app.face_widget import FaceWindow
    from types import SimpleNamespace
    face = FaceWindow()
    owner = SimpleNamespace(face_window=face)
    dialog = sw.SettingsWindow(daemon_owner=owner, running=True)
    dialog.show()
    try:
        size = dialog._widgets["orb_size"]
        pin = dialog._widgets["orb_on_top"]
        colour = dialog._widgets["orb_colour"]
        assert all(widget.isVisible() for widget in (size, pin, colour))
        size.setValue(180)
        pin.click()
        colour.setCurrentIndex(colour.findData("emerald"))
        assert face.orb_size == 180
        assert not face.windowFlags() & Qt.WindowType.WindowStaysOnTopHint
        menu = face.options_menu()
        item = lambda menu, name: next(a for a in menu.actions() if a.text() == name)
        assert item(item(menu, "Colour").menu(), "Emerald").isChecked()
        item(item(menu, "Size").menu(), "96 px").trigger()
        item(menu, "Always on Top").trigger()
        item(item(menu, "Colour").menu(), "Grey").trigger()
        qapp.processEvents()
        assert size.value() == 96 and pin.isChecked()
        assert colour.currentData() == "grey"
        assert not dialog.notice.isVisible()
        assert not {"orb_size", "orb_on_top"} & config.read_config_file().keys()
        face.set_size(140)
        assert size.value() == 140
    finally:
        dialog.close()
        face.close()


def test_declining_a_change_of_recipient_leaves_sharing_at_the_original_api(window, monkeypatch):
    previous = "https://one.invalid"
    config.update_config_values({"api_base_url": previous, "api_enabled": True, "api_share_calendar": True})
    window._sync_external()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
    address = window._widgets["api_base_url"]
    address.setText("https://two.invalid")
    address.editingFinished.emit()
    assert config.read_config_file()["api_base_url"] == previous
    assert address.text() == previous


def test_startup_updates_name_the_recipient_before_expanding_help(window):
    from PyQt6.QtWidgets import QLabel
    assert any("GitHub" in label.text() for label in window.findChildren(QLabel) if label.isVisible())


def test_minimum_size_keeps_room_for_privacy_explanations(window, qapp):
    from PyQt6.QtWidgets import QLabel
    window.resize(window.minimumSize())
    window._sidebar.setCurrentRow(3)
    qapp.processEvents()
    title = next(l for l in window.findChildren(QLabel) if l.text() == "Recent conversation" and l.isVisible())
    assert title.width() >= window._pages.currentWidget().viewport().width() * 0.38


def test_large_text_can_reach_a_control_at_the_bottom_of_each_page(window, qapp):
    from PyQt6.QtWidgets import QScrollArea
    font = window.font()
    font.setPointSize(16)
    window.setFont(font)
    window.resize(window.minimumSize())
    for row in range(window._pages.count()):
        window._sidebar.setCurrentRow(row)
        qapp.processEvents()
        scroll = window._pages.currentWidget()
        assert isinstance(scroll, QScrollArea)
        bar = scroll.verticalScrollBar()
        bar.setValue(bar.maximum())
        qapp.processEvents()
        assert scroll.widget().geometry().bottom() <= scroll.viewport().height() + 1


@pytest.mark.parametrize(("platform", "expected"), [
    ("win32", "Windows Credential Manager"), ("darwin", "Keychain"), ("linux", "the system credential store")])
def test_setup_and_accounts_use_the_same_store_name_as_settings(platform, expected):
    from jarvis.credentials import store_name
    assert store_name(platform) == expected


def test_unreadable_settings_report_failure_and_keep_file(window):
    damaged = b'{"other": 1,}'
    window._config_path.write_bytes(damaged)
    wake = window._widgets["wake_word"]
    wake.setText("Pear")
    wake.editingFinished.emit()
    assert "Could not save" in window._errors["wake_word"].text()
    assert wake.text() != "Pear"
    assert window._config_path.read_bytes() == damaged
