"""Exercise the optional setup pages with private, local test data."""

import json
import sys
import threading
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest
from PyQt6.QtCore import QPoint
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QLabel, QLineEdit, QPlainTextEdit, QProgressBar,
    QPushButton, QRadioButton, QScrollArea, QWizard, QWizardPage,
)

from desktop_app import meet_pages, settings_window, setup_wizard, themes
from jarvis import config
from jarvis.output import voice_preview


PAGE_TYPES = (
    meet_pages.AboutYouPage, meet_pages.PersonalityPage, meet_pages.BringMemoriesPage,
    meet_pages.ConnectPage, meet_pages.TryItPage,
)


def control(page, kind, name):
    return next(widget for widget in page.findChildren(kind)
                if widget.accessibleName() == name or getattr(widget, "text", lambda: None)() == name)


def text_shown(page, text):
    return any(label.isVisible() and text in label.text() for label in page.findChildren(QLabel))


def wait_for(predicate):
    for _ in range(150):
        if predicate():
            return
        QTest.qWait(20)
    assert predicate()


@pytest.fixture
def local_data(monkeypatch, tmp_path):
    path = tmp_path / "config.json"
    database = tmp_path / "memories.txt"
    monkeypatch.setattr(config, "default_config_path", lambda: path)
    monkeypatch.setattr(config, "load_settings", lambda: SimpleNamespace(db_path=database))
    memory = ModuleType("jarvis.memory.memory_import")
    memory.EXPORT_PROMPT = "List what you remember about me, one fact per line."
    memory.ImportFailed = type("ImportFailed", (Exception,), {})
    memory.parse_import = lambda text: SimpleNamespace(items=tuple(text.splitlines()), truncated=False)

    def store_facts(db_path, facts):
        db_path = db_path.with_suffix(".txt")
        old = db_path.read_text().splitlines() if db_path.exists() else []
        new = list(dict.fromkeys(fact for fact in facts if fact not in old))
        db_path.write_text("\n".join(old + new))
        return SimpleNamespace(stored=len(new), already_known=len(facts) - len(new))

    memory.store_facts = store_facts
    monkeypatch.setitem(sys.modules, memory.__name__, memory)
    monkeypatch.setattr(settings_window, "get_input_devices",
                        lambda: [("", "System Default"), ("2", "Desk microphone"), ("4", "Headset")])
    unexpected_audio = threading.Event()

    def unexpected(*args, **kwargs):
        unexpected_audio.set()
        raise AssertionError("Audio operations must be faked")

    audio = ModuleType("sounddevice")
    audio.InputStream = unexpected
    audio.OutputStream = unexpected
    monkeypatch.setitem(sys.modules, "sounddevice", audio)
    monkeypatch.setattr(voice_preview, "render_preview", unexpected)
    yield SimpleNamespace(path=path, database=database, memory=memory, audio=audio)
    assert not unexpected_audio.is_set()


@pytest.fixture
def show_page(qapp, local_data):
    windows = []

    def show(page_type, values=None, width=960, height=780, preceding=False):
        if values is not None:
            local_data.path.write_text(json.dumps(values), encoding="utf-8")
        wizard = QWizard()
        windows.append(wizard)
        wizard.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        themes.apply_theme(wizard)
        if preceding:
            wizard.addPage(QWizardPage())
        page = page_type()
        wizard.addPage(page)
        wizard.addPage(QWizardPage())
        wizard.resize(width, height)
        wizard.show()
        if preceding:
            wizard.next()
        QTest.qWait(25)
        return wizard, page

    yield show
    for wizard in windows:
        wizard.close()


@pytest.mark.parametrize("page_type", PAGE_TYPES)
def test_skipping_writes_nothing(show_page, local_data, page_type):
    wizard, page = show_page(page_type)
    wizard.next()
    assert wizard.currentPage() is not page
    assert not local_data.path.exists()
    assert not local_data.database.exists()


def test_about_you_remembers_only_new_answers(show_page, local_data):
    wizard, page = show_page(meet_pages.AboutYouPage)
    name = control(page, QLineEdit, "What should Jarvis call you?")
    facts = control(page, QPlainTextEdit, "Anything Jarvis should know about you?")
    name.setText("Alex")
    facts.setPlainText("Likes cycling.\n\n Drinks tea. ")
    wizard.next()
    wait_for(lambda: wizard.currentPage() is not page)
    assert local_data.database.read_text().splitlines() == [
        "The user's name is Alex.", "Likes cycling.", "Drinks tea.",
    ]
    stamp = local_data.database.stat().st_mtime_ns
    wizard.back()
    assert name.text() == "Alex"
    wizard.next()
    assert wizard.currentPage() is not page
    assert local_data.database.stat().st_mtime_ns == stamp


def test_about_you_waits_and_reports_a_failed_store(show_page, local_data, monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def unavailable(*args):
        entered.set()
        release.wait(3)
        raise local_data.memory.ImportFailed("The memories file is unavailable.")

    monkeypatch.setattr(local_data.memory, "store_facts", unavailable)
    wizard, page = show_page(meet_pages.AboutYouPage, preceding=True)
    control(page, QLineEdit, "What should Jarvis call you?").setText("Alex")
    wizard.next()
    try:
        wait_for(entered.is_set)
        assert wizard.currentPage() is page
        assert not wizard.button(QWizard.WizardButton.NextButton).isEnabled()
        assert not wizard.button(QWizard.WizardButton.BackButton).isEnabled()
        assert not wizard.close()
        assert wizard.isVisible()
    finally:
        release.set()
    wait_for(lambda: text_shown(page, "The memories file is unavailable."))
    assert wizard.currentPage() is page


def test_personality_preselects_and_saves_changes(show_page, local_data):
    wizard, page = show_page(meet_pages.PersonalityPage, {
        "personality": "custom", "personality_custom_text": "Be cheerful.",
        "tts_engine": "kokoro", "tts_kokoro_voice": "af_heart", "unrelated": 42,
    })
    choice = control(page, QComboBox, "Voice")
    assert control(page, QRadioButton, "Custom").isChecked()
    custom = control(page, QPlainTextEdit, "Describe how Jarvis should talk")
    assert custom.isVisible() and custom.toPlainText() == "Be cheerful."
    assert choice.currentData() == ("kokoro", "af_heart")
    custom.setPlainText("Be calm.")
    choice.setCurrentIndex(next(i for i in range(choice.count())
                                if choice.itemData(i) == ("kokoro", "bm_george")))
    wizard.next()
    assert json.loads(local_data.path.read_text()) == {
        "personality": "custom", "personality_custom_text": "Be calm.",
        "tts_engine": "kokoro", "unrelated": 42,
    }


def test_personality_uses_and_preserves_existing_voice_pairings(show_page, local_data):
    saved = {
        "personality": "friendly",
        "personality_voices": {
            "friendly": {"tts_engine": "kokoro", "tts_kokoro_voice": "af_heart", "tts_kokoro_speed": 1.1},
            "plain": {"tts_piper_voice": "en_US-lessac-medium"},
        },
    }
    wizard, page = show_page(meet_pages.PersonalityPage, saved)
    choice = control(page, QComboBox, "Voice")
    assert choice.currentData() == ("kokoro", "af_heart")
    control(page, QRadioButton, "Plain").setChecked(True)
    assert choice.currentData() == ("piper", "en_US-lessac-medium")
    control(page, QRadioButton, "Friendly").setChecked(True)
    assert choice.currentData() == ("kokoro", "af_heart")
    choice.setCurrentIndex(next(i for i in range(choice.count())
                                if choice.itemData(i) == ("kokoro", "bf_emma")))
    wizard.next()
    saved["personality_voices"]["friendly"]["tts_kokoro_voice"] = "bf_emma"
    assert json.loads(local_data.path.read_text()) == saved


def test_skipping_personality_preserves_unrecognised_saved_values(show_page, local_data):
    saved = {"personality": "unknown", "personality_custom_text": {"extra": "data"}}
    wizard, page = show_page(meet_pages.PersonalityPage, saved)
    assert control(page, QRadioButton, "Butler").isChecked()
    wizard.next()
    assert wizard.currentPage() is not page
    assert json.loads(local_data.path.read_text()) == saved


def test_leaving_during_voice_preparation_prevents_playback(show_page, monkeypatch):
    preparing = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    continued = threading.Event()

    def preview(values, text, progress):
        preparing.set()
        try:
            release.wait(3)
            try:
                progress("Preparing the voice")
            except Exception:
                pass  # The download tolerates failed progress reporters.
            continued.set()
            return SimpleNamespace(engine="piper", note=None, samples=np.ones(10), sample_rate=16000)
        finally:
            finished.set()

    monkeypatch.setattr(voice_preview, "render_preview", preview)
    wizard, page = show_page(meet_pages.PersonalityPage)
    control(page, QPushButton, "Play").click()
    try:
        wait_for(preparing.is_set)
        wizard.next()
        assert wizard.currentPage() is not page
    finally:
        release.set()
    wait_for(finished.is_set)
    QTest.qWait(40)
    assert not continued.is_set()
    wizard.back()
    assert control(page, QPushButton, "Play").isEnabled()
    assert not text_shown(page, "Played")


def test_closing_stops_an_owned_preview_stream(show_page, local_data, monkeypatch):
    playing, closed = threading.Event(), threading.Event()
    preview = SimpleNamespace(engine="piper", note=None, samples=np.ones(20, dtype="int16"), sample_rate=16000)
    monkeypatch.setattr(voice_preview, "render_preview", lambda *args: preview)

    class Output:
        active = True

        def __init__(self, **kwargs):
            assert kwargs["samplerate"] == preview.sample_rate

        def start(self):
            playing.set()

        def close(self):
            closed.set()

    local_data.audio.OutputStream = Output
    wizard, page = show_page(meet_pages.PersonalityPage)
    control(page, QPushButton, "Play").click()
    wait_for(playing.is_set)
    wizard.close()
    wait_for(closed.is_set)
    assert not local_data.path.exists()


def review(page, text):
    control(page, QPlainTextEdit, "Paste the reply").setPlainText(text)
    control(page, QPushButton, "Review memories").click()


def test_memories_store_only_the_edited_selection(show_page, local_data):
    local_data.database.write_text("Already known.")
    _, page = show_page(meet_pages.BringMemoriesPage)
    review(page, "Keep this.\nLeave this out.\nAlready known.")
    assert all(control(page, QCheckBox, f"Include memory {i}").isChecked() for i in range(1, 4))
    assert local_data.database.read_text() == "Already known."
    control(page, QPushButton, "Select none").click()
    assert not control(page, QPushButton, "Remember these").isEnabled()
    control(page, QCheckBox, "Include memory 1").setChecked(True)
    control(page, QCheckBox, "Include memory 3").setChecked(True)
    control(page, QPlainTextEdit, "Memory 1").setPlainText("Edited fact.")
    control(page, QPushButton, "Remember these").click()
    wait_for(lambda: text_shown(page, "1 stored, 1 already known"))
    assert local_data.database.read_text().splitlines() == ["Already known.", "Edited fact."]


def test_copy_question_copies_the_visible_prompt(show_page, local_data):
    _, page = show_page(meet_pages.BringMemoriesPage)
    assert text_shown(page, local_data.memory.EXPORT_PROMPT)
    control(page, QPushButton, "Copy question").click()
    assert QApplication.clipboard().text() == local_data.memory.EXPORT_PROMPT


def test_unreviewed_or_unconfirmed_memories_are_never_saved(show_page, local_data):
    wizard, page = show_page(meet_pages.BringMemoriesPage)
    review(page, "Do not save this.")
    control(page, QPlainTextEdit, "Paste the reply").setPlainText("An unreviewed change.")
    assert not control(page, QPushButton, "Remember these").isVisible()
    wizard.next()
    assert not local_data.database.exists()


def test_memories_wait_for_store_and_report_failure(show_page, local_data, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def failed(*args):
        started.set()
        release.wait(3)
        raise local_data.memory.ImportFailed("Jarvis could not open its memories.")

    monkeypatch.setattr(local_data.memory, "store_facts", failed)
    wizard, page = show_page(meet_pages.BringMemoriesPage, preceding=True)
    review(page, "A test fact.")
    control(page, QPushButton, "Remember these").click()
    try:
        wait_for(started.is_set)
        wizard.next()
        assert wizard.currentPage() is page
        assert not wizard.button(QWizard.WizardButton.BackButton).isEnabled()
    finally:
        release.set()
    wait_for(lambda: text_shown(page, "Jarvis could not open its memories."))
    assert not local_data.database.exists()
    assert control(page, QPushButton, "Remember these").isEnabled()


def test_memory_sharing_is_explicit_and_only_for_allowed_modes(show_page, local_data):
    saved = {"claude_enabled": True, "api_enabled": True, "api_share_long_term_memory": True}
    wizard, page = show_page(meet_pages.BringMemoriesPage, saved)
    boxes = {box.text(): box for box in page.findChildren(QCheckBox) if box.isVisible()}
    assert set(boxes) == {"Let Claude use my memories", "Let Custom API use my memories"}
    assert not any(box.isChecked() for box in boxes.values())
    boxes["Let Claude use my memories"].setChecked(True)
    wizard.next()
    assert json.loads(local_data.path.read_text()) == dict(saved, claude_share_long_term_memory=True)


def test_connect_shows_saved_state_and_removes_default(show_page, local_data):
    wizard, page = show_page(meet_pages.ConnectPage, {
        "apple_music_enabled": True, "calendar_enabled": True, "smarthome_enabled": True,
    })
    music = control(page, QCheckBox, "Enable Apple Music")
    assert music.isChecked()
    assert text_shown(page, "Calendar is on")
    assert text_shown(page, "Smart home is on")
    music.setChecked(False)
    wizard.next()
    assert json.loads(local_data.path.read_text()) == {"calendar_enabled": True, "smarthome_enabled": True}


@pytest.mark.parametrize("page_type,kind,name", [
    (meet_pages.PersonalityPage, QRadioButton, "Friendly"),
    (meet_pages.ConnectPage, QCheckBox, "Enable Apple Music"),
    (meet_pages.BringMemoriesPage, QCheckBox, "Let Codex use my memories"),
    (meet_pages.TryItPage, QComboBox, "Microphone"),
])
def test_failed_setting_save_is_visible(show_page, local_data, monkeypatch, page_type, kind, name):
    wizard, page = show_page(page_type, {"codex_enabled": True, "unrelated": 42})
    widget = control(page, kind, name)
    if kind is QComboBox:
        wait_for(lambda: widget.findData("4") >= 0)
        widget.setCurrentIndex(widget.findData("4"))
    else:
        widget.setChecked(True)
    original = local_data.path.read_bytes()
    monkeypatch.setattr(config, "_save_json", lambda *args: False)
    wizard.next()
    assert wizard.currentPage() is page
    assert text_shown(page, "Could not save")
    assert local_data.path.read_bytes() == original


def test_microphone_choice_preselects_without_opening(show_page, local_data):
    wizard, page = show_page(meet_pages.TryItPage, {"voice_device": "4", "unrelated": True})
    choice = control(page, QComboBox, "Microphone")
    wait_for(lambda: choice.currentText() == "Headset")
    choice.setCurrentIndex(choice.findData("2"))
    wizard.next()
    assert json.loads(local_data.path.read_text()) == {"voice_device": "2", "unrelated": True}


def test_leaving_during_microphone_listing_is_safe(show_page, local_data, monkeypatch):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def devices():
        started.set()
        release.wait(3)
        finished.set()
        return [("", "System Default"), ("2", "Desk microphone")]

    monkeypatch.setattr(settings_window, "get_input_devices", devices)
    wizard, page = show_page(meet_pages.TryItPage, {"voice_device": "4"})
    try:
        wait_for(started.is_set)
        assert control(page, QComboBox, "Microphone").currentData() == "4"
        wizard.next()
        assert wizard.currentPage() is not page
    finally:
        release.set()
    wait_for(finished.is_set)
    assert json.loads(local_data.path.read_text()) == {"voice_device": "4"}


def fake_microphone(audio, amplitude):
    opened, closed = threading.Event(), threading.Event()

    class Stream:
        def __init__(self, callback, **kwargs):
            self.callback = callback

        def start(self):
            self.callback(np.full((256, 1), amplitude, dtype=np.float32), 256, None, None)
            opened.set()

        def abort(self):
            pass

        def close(self):
            closed.set()

    audio.InputStream = Stream
    return opened, closed


@pytest.mark.parametrize("amplitude,verdict", [
    (0.2, "Heard you"), (0.006, "Very quiet"), (0.0, "Nothing heard"),
])
def test_microphone_verdict_uses_levels(show_page, local_data, monkeypatch, amplitude, verdict):
    monkeypatch.setattr(meet_pages, "_MIC_TEST_SECONDS", 0.16)
    opened, closed = fake_microphone(local_data.audio, amplitude)
    _, page = show_page(meet_pages.TryItPage)
    assert not opened.is_set()
    control(page, QPushButton, "Test microphone").click()
    if amplitude:
        meter = control(page, QProgressBar, "Microphone level")
        wait_for(lambda: meter.value() > 0)
    wait_for(lambda: text_shown(page, verdict))
    assert closed.is_set()


def test_microphone_reports_permission_denied(show_page, local_data):
    def denied(**kwargs):
        raise PermissionError("Access is denied")

    local_data.audio.InputStream = denied
    _, page = show_page(meet_pages.TryItPage)
    control(page, QPushButton, "Test microphone").click()
    wait_for(lambda: text_shown(page, "No microphone permission"))


def test_slow_microphone_open_cannot_start_recording_after_timeout(show_page, local_data, monkeypatch):
    opening, release, opened, started, closed = (threading.Event() for _ in range(5))

    class SlowDevice:
        def __init__(self, **kwargs):
            opening.set()
            release.wait(10)
            opened.set()

        def start(self):
            started.set()

        def close(self):
            closed.set()

    monkeypatch.setattr(meet_pages, "_MIC_TEST_SECONDS", 0.1)
    local_data.audio.InputStream = SlowDevice
    wizard, page = show_page(meet_pages.TryItPage)
    control(page, QPushButton, "Test microphone").click()
    try:
        wait_for(opening.is_set)
        wait_for(lambda: text_shown(page, "The microphone took too long to respond"))
        assert not opened.is_set()
        wizard.next()
        assert wizard.currentPage() is not page
    finally:
        release.set()
    wait_for(closed.is_set)
    assert not started.is_set()


@pytest.mark.parametrize("leave", [QWizard.next, QWizard.back, QWizard.close])
def test_leaving_stops_microphone_capture(show_page, local_data, leave):
    opened, closed = fake_microphone(local_data.audio, 0.2)
    wizard, page = show_page(meet_pages.TryItPage, preceding=True)
    control(page, QPushButton, "Test microphone").click()
    wait_for(opened.is_set)
    leave(wizard)
    wait_for(closed.is_set)
    assert not local_data.path.exists()


@pytest.mark.parametrize("page_type", PAGE_TYPES)
@pytest.mark.parametrize("width,height", [(700, 600), (700, 800), (960, 780)])
@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_personal_pages_layout(show_page, page_type, width, height, appearance):
    previous = themes.current_appearance()
    themes.set_appearance(appearance)
    try:
        wizard, page = show_page(page_type, {
            "personality": "custom", "codex_enabled": True, "claude_enabled": True, "api_enabled": True,
        }, width, height)
        if page_type is meet_pages.BringMemoriesPage:
            review(page, "First fact.\nSecond fact.\nThird fact.")
        QTest.qWait(35)
        assert wizard.width() <= width and wizard.height() <= height
        scroll = page.findChild(QScrollArea)
        assert scroll.horizontalScrollBar().maximum() == 0
        for widget in page.findChildren((QLineEdit, QPlainTextEdit, QComboBox, QPushButton)):
            if widget.isVisible():
                assert widget.height() >= widget.minimumSizeHint().height()
                assert widget.accessibleName() or (isinstance(widget, QPushButton) and widget.text())
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        bottom = scroll.widget().mapTo(scroll.viewport(), QPoint(0, scroll.widget().height()))
        assert bottom.y() <= scroll.viewport().height()
        next_button = wizard.button(QWizard.WizardButton.NextButton)
        assert next_button.isVisible() and wizard.rect().contains(next_button.geometry())
    finally:
        themes.set_appearance(previous)


@pytest.mark.parametrize("page_name,active", [
    ("WhisperSetupPage", 0), ("WelcomePage", 1), ("ProviderChoicePage", 1),
    ("OpenAICompatiblePage", 1), ("OllamaInstallPage", 1), ("OllamaServerPage", 1),
    ("ModelsPage", 1), ("CloudModesPage", 1), ("DictationPage", 2), ("MCPPage", 2),
    ("SearchProvidersPage", 2), ("LocationPage", 2), ("CompletePage", 3),
])
def test_existing_setup_headers_keep_the_same_text_and_active_stage(qapp, page_name, active):
    page = getattr(setup_wizard, page_name)()
    labels = [label for label in page.findChildren(QLabel) if label.objectName() == "setupStage"]
    assert [label.text() for label in labels] == [
        "01  Voice", "02  Intelligence", "03  Capabilities", "04  Ready",
    ]
    assert [label.property("active") for label in labels] == [i == active for i in range(4)]
