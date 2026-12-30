"""Topic pages, optional rows and provider-specific controls."""
import ast
import json
from collections import Counter
from pathlib import Path

import pytest


@pytest.fixture
def window_with(qapp, tmp_path, monkeypatch):
    opened = []

    def open_with(values):
        cfg = tmp_path / "config.json"
        cfg.write_text(json.dumps({"_config_version": 6, **values}))
        monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))
        monkeypatch.setattr("desktop_app.settings_window.QMessageBox.information", lambda *a, **k: None)
        from desktop_app.settings_window import SettingsWindow
        win = SettingsWindow()
        opened.append(win)
        return win, cfg

    yield open_with
    for win in opened:
        win.close()


def _choose(combo, value):
    index = combo.findData(value)
    assert index >= 0, value
    combo.setCurrentIndex(index)


@pytest.mark.unit
def test_more_options_expands_only_that_topic(window_with):
    win, _ = window_with({})
    assert "Advanced" in win.visible_pages()
    assert not win.is_field_shown("sample_rate")
    assert win.is_field_shown("speech_detector")
    assert not win.is_field_shown("web_chat_port")
    win._more["web_chat_port"].click()
    assert win.is_field_shown("web_chat_port")
    win._more["web_chat_port"].click()
    assert not win.is_field_shown("web_chat_port")


@pytest.mark.unit
def test_dictation_thinking_shows_only_with_filler_removal(window_with):
    win, _cfg = window_with({"dictation_enabled": True, "dictation_filler_removal": False})
    assert not win.is_field_shown("dictation_thinking_enabled")
    win._widgets["dictation_filler_removal"].setChecked(True)
    assert win.is_field_shown("dictation_thinking_enabled")
    win._widgets["dictation_enabled"].setChecked(False)
    assert not win.is_field_shown("dictation_filler_removal")
    assert not win.is_field_shown("dictation_thinking_enabled")


@pytest.mark.unit
def test_provider_choice_shows_that_providers_fields(window_with):
    win, _cfg = window_with({"llm_provider": "ollama"})
    assert win.is_field_shown("ollama_chat_model")
    assert not win.is_field_shown("llm_chat_model")
    assert not win.is_field_shown("llm_base_url")

    _choose(win._widgets["llm_provider"], "openai_compatible")
    assert win.is_field_shown("llm_chat_model")
    assert win.is_field_shown("llm_base_url")
    assert win.is_field_shown("embedding_model")
    assert not win.is_field_shown("ollama_chat_model")


@pytest.mark.unit
def test_ollama_chat_with_remote_embeddings_shows_both_connections(window_with):
    win, _cfg = window_with({"llm_provider": "ollama", "embedding_provider": "openai_compatible"})
    for button in set(win._more.values()):
        button.setChecked(True)
    assert win.is_field_shown("ollama_chat_model")
    assert win.is_field_shown("ollama_base_url")
    assert win.is_field_shown("embedding_model")
    assert win.is_field_shown("embedding_base_url")


@pytest.mark.unit
def test_voice_engine_choice_shows_that_engines_options(window_with):
    win, _cfg = window_with({"tts_engine": "piper"})
    assert win.is_field_shown("tts_piper_length_scale")
    assert not win.is_field_shown("tts_chatterbox_audio_prompt")
    _choose(win._widgets["tts_engine"], "chatterbox")
    assert win.is_field_shown("tts_chatterbox_audio_prompt")
    assert not win.is_field_shown("tts_piper_length_scale")


@pytest.mark.unit
@pytest.mark.parametrize("values", [
    {"llm_provider": "ollama", "tts_engine": "piper"},
    {"llm_provider": "openai_compatible", "embedding_provider": "ollama", "tts_engine": "chatterbox"},
    {"llm_provider": "ollama", "tts_engine": "kokoro"},
])
def test_no_page_shows_two_rows_with_the_same_label(window_with, values):
    win, _cfg = window_with(values)
    for button in set(win._more.values()):
        button.setChecked(True)
    shown = [(fm.category, fm.column, fm.label) for fm in win._fields if win.is_field_shown(fm.key)]
    repeated = [row for row, count in Counter(shown).items() if count > 1]
    assert not repeated


@pytest.mark.unit
def test_hidden_rows_keep_their_saved_values(window_with):
    win, cfg = window_with({"llm_provider": "ollama", "llm_chat_model": "remote-model"})
    assert not win.is_field_shown("llm_chat_model")
    win._widgets["low_power_mode"].setChecked(True)
    saved = json.loads(cfg.read_text())
    assert saved["llm_chat_model"] == "remote-model"
    assert saved["low_power_mode"] is True


@pytest.mark.unit
def test_only_the_selected_provider_is_shown_beside_its_controls(window_with):
    win, cfg = window_with({})
    for mode in ("codex", "claude", "api"):
        _choose(win._widgets["reply_mode"], mode)
        for provider in ("codex", "claude", "api"):
            assert win.is_field_shown(provider + "_enabled") == (provider == mode)
            assert win.is_field_shown(provider + "_share_calendar")
    _choose(win._widgets["reply_mode"], "codex")
    _choose(win._widgets["codex_service_tier"], "priority")
    assert json.loads(cfg.read_text())["codex_service_tier"] == "priority"


@pytest.mark.unit
def test_every_field_belongs_to_a_named_section():
    from desktop_app.settings_window import FIELD_METADATA

    assert all(fm.section.strip() for fm in FIELD_METADATA)


@pytest.mark.unit
def test_planner_and_tool_selection_are_offered_as_advanced_settings():
    from desktop_app.settings_window import FIELD_METADATA

    fields = {fm.key: fm for fm in FIELD_METADATA}
    assert fields["planner_enabled"].advanced and fields["planner_enabled"].field_type == "bool"
    strategy = fields["tool_selection_strategy"]
    assert strategy.advanced
    assert {value for value, _ in strategy.choices} == {"all", "keyword", "embedding", "llm"}


@pytest.mark.unit
def test_config_loader_fallbacks_agree_with_the_defaults():
    """A value missing from config.json falls back to the defaults list; a different literal in the loader
    would be a second, silently diverging default."""
    import jarvis.config as config

    defaults = config.get_default_config()
    tree = ast.parse(Path(config.__file__).read_text(encoding="utf-8"))
    loader = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "load_settings")
    disagreeing = []
    for node in ast.walk(loader):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "merged"
                and len(node.args) == 2 and isinstance(node.args[0], ast.Constant)):
            key = node.args[0].value
            try:
                fallback = ast.literal_eval(node.args[1])
            except ValueError:
                continue
            if key in defaults and fallback != defaults[key]:
                disagreeing.append(key)
    assert not disagreeing


@pytest.mark.unit
def test_numbers_show_as_many_decimals_as_their_step(window_with, monkeypatch):
    from types import SimpleNamespace

    # The thousandth-step gesture control is available on Windows.
    monkeypatch.setattr("desktop_app.settings_window.sys", SimpleNamespace(platform="win32"))
    win, _cfg = window_with({"llm_chat_timeout_sec": 45.0, "gesture_snap_speed_response": 0.005})
    assert win._widgets["llm_chat_timeout_sec"].text() == "45 s"
    assert win._widgets["voice_wake_wait_seconds"].text() == "4.5 s"
    assert win._widgets["gesture_snap_speed_response"].text() == "0.005"


def _make_settings_with_orb(qapp, tmp_path, monkeypatch, appearance="light"):
    from types import SimpleNamespace
    from desktop_app import face_widget, themes
    from desktop_app.settings_window import SettingsWindow

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"_config_version": 6, "appearance": appearance}), encoding="utf-8")
    monkeypatch.setattr("desktop_app.settings_window.default_config_path", lambda: cfg)
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(cfg))
    monkeypatch.setattr(face_widget, "_get_jarvis_state_file", lambda: str(tmp_path / "jarvis_state"))
    monkeypatch.setattr(face_widget, "_jarvis_state_instance", None)
    themes.apply_application_theme(qapp)
    themes.set_appearance(appearance)
    face = face_widget.FaceWindow()
    win = SettingsWindow(daemon_owner=SimpleNamespace(face_window=face), running=True)
    return win, face


def _assert_list_rows_laid_out(list_widget):
    assert list_widget.count() > 0
    fm_height = list_widget.fontMetrics().height()
    prev_bottom = -1
    for i in range(list_widget.count()):
        item = list_widget.item(i)
        rect = list_widget.visualItemRect(item)
        hint_h = list_widget.sizeHintForRow(i)
        assert rect.height() > fm_height, (item.text(), rect.height(), fm_height)
        assert rect.height() >= hint_h, (item.text(), rect.height(), hint_h)
        assert rect.y() > prev_bottom, (item.text(), rect.y(), prev_bottom)
        prev_bottom = rect.bottom()


@pytest.mark.unit
@pytest.mark.parametrize("initial_theme,next_theme", [("light", "dark"), ("dark", "light")])
def test_sidebar_rows_fit_text_without_overlap_even_after_early_query_and_live_switch(
    qapp, tmp_path, monkeypatch, initial_theme, next_theme
):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    from desktop_app import themes

    orig_qss = qapp.styleSheet()
    orig_themed = getattr(qapp, "_jarvis_themed", False)
    win = face = win2 = None
    try:
        win, face = _make_settings_with_orb(qapp, tmp_path, monkeypatch, initial_theme)
        sb = win._sidebar
        # Query layout before show (matches accessibility/UI Automation probing before polish).
        _ = sb.visualItemRect(sb.item(0))
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        win.show()
        QTest.qWait(40)
        _assert_list_rows_laid_out(sb)

        # Live theme switch keeps non-overlapping row pitch.
        themes.set_appearance(next_theme)
        QTest.qWait(40)
        _assert_list_rows_laid_out(sb)

        # Larger font on the sidebar re-lays out to fit the new font height.
        bigger = sb.font()
        bigger.setPointSizeF(max(14.0, bigger.pointSizeF() + 5.0))
        sb.setFont(bigger)
        QTest.qWait(40)
        _assert_list_rows_laid_out(sb)

        # Reopening Settings produces properly spaced rows.
        win.close()
        win2, face2 = _make_settings_with_orb(qapp, tmp_path, monkeypatch, next_theme)
        try:
            _ = win2._sidebar.visualItemRect(win2._sidebar.item(0))
            win2.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            win2.show()
            QTest.qWait(40)
            _assert_list_rows_laid_out(win2._sidebar)
        finally:
            win2.close()
            face2.close()
    finally:
        if win is not None:
            win.close()
        if face is not None:
            face.close()
        themes.set_appearance("dark")
        qapp.setStyleSheet(orig_qss)
        qapp._jarvis_themed = orig_themed


@pytest.mark.unit
@pytest.mark.parametrize("query", ["voice", "share"])
def test_search_results_wrap_inside_viewport_without_clipping(qapp, tmp_path, monkeypatch, query):
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QStyle, QStyleOptionViewItem
    from PyQt6.QtTest import QTest
    from desktop_app import themes

    orig_qss = qapp.styleSheet()
    orig_themed = getattr(qapp, "_jarvis_themed", False)
    win = face = None
    try:
        win, face = _make_settings_with_orb(qapp, tmp_path, monkeypatch, "light")
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        win.show()
        QTest.qWait(40)
        win.search.setText(query)
        QTest.qWait(40)
        res = win.results
        _assert_list_rows_laid_out(res)
        vp_w = res.viewport().width()
        for i in range(min(res.count(), 15)):
            item = res.item(i)
            rect = res.visualItemRect(item)
            opt = QStyleOptionViewItem()
            opt.initFrom(res)
            opt.rect = rect
            opt.text = item.text()
            text_rect = res.style().subElementRect(QStyle.SubElement.SE_ItemViewItemText, opt, res)
            avail = max(1, min(vp_w, rect.width()) - (rect.width() - text_rect.width()))
            needed = res.fontMetrics().boundingRect(
                0, 0, avail, 10000, Qt.TextFlag.TextWordWrap, item.text()
            ).height()
            row_pad = rect.height() - text_rect.height()
            assert rect.height() >= needed + max(0, row_pad - 2), (
                item.text(), rect.height(), needed, row_pad, avail
            )
    finally:
        if win is not None:
            win.close()
        if face is not None:
            face.close()
        themes.set_appearance("dark")
        qapp.setStyleSheet(orig_qss)
        qapp._jarvis_themed = orig_themed


@pytest.mark.unit
@pytest.mark.parametrize("theme_name", ["light", "dark"])
def test_orb_size_spinbox_buttons_sit_inside_rounded_frame(qapp, tmp_path, monkeypatch, theme_name):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor
    from PyQt6.QtWidgets import QStyle, QStyleOptionSpinBox
    from PyQt6.QtTest import QTest
    from desktop_app import themes

    orig_qss = qapp.styleSheet()
    orig_themed = getattr(qapp, "_jarvis_themed", False)
    win = face = None
    try:
        win, face = _make_settings_with_orb(qapp, tmp_path, monkeypatch, theme_name)
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        win.resize(940, 690)
        win.show()
        QTest.qWait(40)
        spin = win._widgets["orb_size"]
        opt = QStyleOptionSpinBox()
        spin.initStyleOption(opt)
        st = spin.style()
        up = st.subControlRect(QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxUp, spin)
        dn = st.subControlRect(QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxDown, spin)
        ed = st.subControlRect(QStyle.ComplexControl.CC_SpinBox, opt, QStyle.SubControl.SC_SpinBoxEditField, spin)
        assert ed.right() < up.left()
        assert up.left() == dn.left()
        assert up.width() == dn.width()
        # QSS subControlRect returns the margin box; verify the painted corners and frame directly.
        img = spin.grab().toImage()
        btn_fill = QColor(themes.PALETTES[theme_name]["bg_tertiary"])
        border_colour = QColor(themes.PALETTES[theme_name]["border"])
        assert img.pixelColor(spin.width() - 1, 0) != btn_fill
        assert img.pixelColor(spin.width() - 2, 1) != btn_fill
        assert img.pixelColor(spin.width() - 2, spin.height() - 2) != btn_fill
        assert img.pixelColor(spin.width() - 1, spin.height() // 2) == border_colour
        assert img.pixelColor(spin.width() // 2, 0) == border_colour
        assert img.pixelColor(spin.width() // 2, spin.height() - 1) == border_colour
    finally:
        if win is not None:
            win.close()
        if face is not None:
            face.close()
        themes.set_appearance("dark")
        qapp.setStyleSheet(orig_qss)
        qapp._jarvis_themed = orig_themed


@pytest.mark.unit
@pytest.mark.parametrize("expanded", [False, True])
def test_more_options_has_gap_above_divider(qapp, tmp_path, monkeypatch, expanded):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtTest import QTest
    from desktop_app import themes

    orig_qss = qapp.styleSheet()
    orig_themed = getattr(qapp, "_jarvis_themed", False)
    win = face = None
    try:
        win, face = _make_settings_with_orb(qapp, tmp_path, monkeypatch, "light")
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        win.resize(940, 690)
        win.show()
        QTest.qWait(40)
        more = win._more["web_chat_port"]
        if expanded:
            more.setChecked(True)
            QTest.qWait(40)
        page = win._pages.currentWidget().widget()
        more_bottom = more.mapTo(page, QPoint(0, more.height())).y()
        next_row = win._rows["web_chat_port"] if expanded else win._rows["wake_overlay_enabled"]
        next_top = next_row.mapTo(page, QPoint(0, 0)).y()
        assert next_top - more_bottom >= 6, (expanded, more_bottom, next_top)
    finally:
        if win is not None:
            win.close()
        if face is not None:
            face.close()
        themes.set_appearance("dark")
        qapp.setStyleSheet(orig_qss)
        qapp._jarvis_themed = orig_themed


def _button_text_left(button):
    from PyQt6.QtWidgets import QStyle, QStyleOptionButton
    opt = QStyleOptionButton()
    button.initStyleOption(opt)
    opt.rect = button.rect()
    return button.style().subElementRect(QStyle.SubElement.SE_PushButtonContents, opt, button).left()


@pytest.mark.unit
def test_disclosure_buttons_align_with_setting_text(qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtWidgets import QPushButton
    from PyQt6.QtTest import QTest
    from desktop_app import themes

    orig_qss = qapp.styleSheet()
    orig_themed = getattr(qapp, "_jarvis_themed", False)
    win = face = None
    try:
        win, face = _make_settings_with_orb(qapp, tmp_path, monkeypatch, "light")
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        win.resize(940, 690)
        win.show()
        QTest.qWait(40)
        page = win._pages.currentWidget().widget()
        title = win._rows["open_logs_on_startup"].findChild(object, "settingName")
        learn = next(b for b in win._rows["open_logs_on_startup"].findChildren(QPushButton)
                     if b.objectName() == "disclosure")
        more = win._more["web_chat_port"]
        title_x = title.mapTo(page, QPoint(0, 0)).x() + title.contentsRect().left()
        learn_x = learn.mapTo(page, QPoint(0, 0)).x() + _button_text_left(learn)
        more_x = more.mapTo(page, QPoint(0, 0)).x() + _button_text_left(more)
        assert abs(learn_x - title_x) <= 1, (learn_x, title_x)
        assert abs(more_x - title_x) <= 1, (more_x, title_x)
    finally:
        if win is not None:
            win.close()
        if face is not None:
            face.close()
        themes.set_appearance("dark")
        qapp.setStyleSheet(orig_qss)
        qapp._jarvis_themed = orig_themed


@pytest.mark.unit
def test_footer_is_separated_from_scroll_area_and_aligned_with_page_text(qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import QPoint, Qt
    from PyQt6.QtWidgets import QFrame
    from PyQt6.QtTest import QTest
    from desktop_app import themes

    orig_qss = qapp.styleSheet()
    orig_themed = getattr(qapp, "_jarvis_themed", False)
    win = face = None
    try:
        win, face = _make_settings_with_orb(qapp, tmp_path, monkeypatch, "light")
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        win.resize(940, 690)
        win.show()
        QTest.qWait(40)
        pages_bottom = win._pages.mapTo(win, QPoint(0, win._pages.height())).y()
        status_top = win.save_status.mapTo(win, QPoint(0, 0)).y()
        separators = [
            f for f in win.findChildren(QFrame, "divider")
            if f.isVisible()
            and pages_bottom - 2 <= f.mapTo(win, QPoint(0, 0)).y() <= status_top
            and f.width() >= win._pages.width() - 4
        ]
        assert separators, (pages_bottom, status_top)

        title = win._rows["appearance"].findChild(object, "settingName")
        title_x = title.mapTo(win, QPoint(0, 0)).x()
        status_x = win.save_status.mapTo(win, QPoint(0, 0)).x()
        assert status_x == title_x, (status_x, title_x)
    finally:
        if win is not None:
            win.close()
        if face is not None:
            face.close()
        themes.set_appearance("dark")
        qapp.setStyleSheet(orig_qss)
        qapp._jarvis_themed = orig_themed


@pytest.mark.unit
def test_unfocused_list_widget_does_not_show_focus_border(qapp, tmp_path, monkeypatch):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor
    from PyQt6.QtTest import QTest
    from desktop_app import themes

    orig_qss = qapp.styleSheet()
    orig_themed = getattr(qapp, "_jarvis_themed", False)
    win = face = None
    try:
        win, face = _make_settings_with_orb(qapp, tmp_path, monkeypatch, "light")
        win.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        win.show()
        win._sidebar.setCurrentRow(4)
        QTest.qWait(40)
        assert not win._mcp_list.hasFocus()
        img = win._mcp_list.grab().toImage()
        assert img.pixelColor(20, 0) != QColor(themes.PALETTES["light"]["focus"])
    finally:
        if win is not None:
            win.close()
        if face is not None:
            face.close()
        themes.set_appearance("dark")
        qapp.setStyleSheet(orig_qss)
        qapp._jarvis_themed = orig_themed
