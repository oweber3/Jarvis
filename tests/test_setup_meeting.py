"""Meeting Jarvis: what the setup window says, shows and saves as you move through it.

The real wizard is driven with a silent stand-in for the voice. See ``desktop_app/setup_wizard.spec.md``.
"""

import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QLabel, QWizard

from desktop_app import orb_widget, setup_look, setup_voice, setup_wizard, themes
from desktop_app.orb_light import OrbState
from jarvis import config
from jarvis.memory import memory_import
from test_setup_journey import (  # noqa: F401 - imported fixtures
    CUSTOM, EVERYTHING, RECOMMENDED, choose, name_of, open_wizard, press_next, reach, satisfy, wait_for,
    walk, world, write,
)


class FakeVoice:
    """A local voice that records what it is asked to say, and plays until told to stop."""

    def __init__(self):
        self.available = True
        self.fetch_succeeds = True
        self.fetch_gate = threading.Event()
        self.fetch_gate.set()
        self.fetches = []
        self.values = []
        self.started = []  # lines whose playback began
        self.stopped = []  # lines cut short
        self.playing = set()

    def ready(self, values):
        return self.available

    def fetch(self, values, check_cancelled):
        self.fetches.append(dict(values))
        self.fetch_gate.wait(5)
        check_cancelled()
        if not self.fetch_succeeds:
            raise OSError("no network")
        self.available = True

    def render(self, values, text, check_cancelled):
        self.values.append(dict(values))
        return text, 8000

    def play(self, samples, rate, check_cancelled, on_level):
        line = samples if isinstance(samples, str) else "sample"
        self.started.append(line)
        self.playing.add(line)
        try:
            while True:
                check_cancelled()
                on_level(0.5)
                time.sleep(0.005)
        except BaseException:
            self.stopped.append(line)
            raise
        finally:
            self.playing.discard(line)


@pytest.fixture
def speaker(monkeypatch):
    fake = FakeVoice()
    monkeypatch.setattr(setup_voice, "default_engine", lambda: fake)
    monkeypatch.setattr(setup_voice, "screen_reader_active", lambda: False)
    monkeypatch.setattr(orb_widget, "prefers_reduced_motion", lambda: False)
    return fake


def question(wizard):
    return wizard.currentPage().spoken_question()


def speaking(speaker, wizard):
    """Wait until the current page's question is playing, and return it."""
    wait_for(lambda: question(wizard), "nothing to say on this page")
    line = question(wizard)
    assert line
    wait_for(lambda: speaker.playing == {line}, f"never said {line!r}: {speaker.started}")
    return line


def silent(speaker, wizard):
    wait_for(lambda: not speaker.playing, f"still saying {speaker.playing}")
    QTest.qWait(60)
    assert not speaker.playing


def at_name(wizard, world):
    return reach(wizard, world, "NamePage")


# Speaking.

def test_each_question_is_said_as_its_page_opens(speaker, open_wizard, world):
    wizard = open_wizard()
    assert speaking(speaker, wizard).startswith("Hello, I'm Jarvis")
    press_next(wizard)
    assert speaking(speaker, wizard) == "What should I call you?"
    press_next(wizard)
    assert speaking(speaker, wizard) == "Anything I should know about you?"


def press_back(wizard):
    wizard.button(QWizard.WizardButton.BackButton).click()


def press_skip(wizard):
    wizard.skip_button.click()


def press_mute(wizard):
    wizard.mute_button.click()


def press_escape(wizard):
    QTest.keyClick(wizard.focusWidget() or wizard, Qt.Key.Key_Escape)


def press_exit(wizard):
    wizard.button(QWizard.WizardButton.CancelButton).click()


def close_window(wizard):
    wizard.close()


@pytest.mark.parametrize("leave", [press_next, press_back, press_skip, press_mute,
                                   press_escape, press_exit, close_window])
def test_every_way_of_leaving_stops_speech_at_once(speaker, open_wizard, world, leave):
    wizard = open_wizard()
    at_name(wizard, world)
    line = speaking(speaker, wizard)
    leave(wizard)
    wait_for(lambda: line in speaker.stopped, "the question carried on")


def test_nothing_is_said_after_setup_closes(speaker, open_wizard, world):
    wizard = open_wizard()
    speaking(speaker, wizard)
    wizard.close()
    silent(speaker, wizard)


def test_nothing_is_said_while_the_microphone_is_tested(speaker, open_wizard, world):
    opened, release = threading.Event(), threading.Event()
    playing_at_open = []

    class Stream:
        def __init__(self, **kwargs):
            self.callback = kwargs["callback"]

        def start(self):
            playing_at_open.append(set(speaker.playing))
            opened.set()

        def close(self):
            release.set()

    world.audio.InputStream = Stream
    wizard = open_wizard()
    page = reach(wizard, world, "TryItPage")
    speaking(speaker, wizard)
    wait_for(page._test.isEnabled)
    page._test.click()
    wait_for(opened.is_set)
    assert playing_at_open == [set()]
    said = len(speaker.started)
    wizard.mute_button.click()
    wizard.mute_button.click()
    silent(speaker, wizard)
    assert len(speaker.started) == said


def test_muting_lasts_for_the_rest_of_setup(speaker, open_wizard, world):
    wizard = open_wizard()
    at_name(wizard, world)
    speaking(speaker, wizard)
    wizard.mute_button.click()
    silent(speaker, wizard)
    said = len(speaker.started)
    press_next(wizard)
    press_next(wizard)
    press_back(wizard)
    silent(speaker, wizard)
    assert len(speaker.started) == said
    wizard.mute_button.click()
    speaking(speaker, wizard)


@pytest.mark.parametrize("reason", ["voice switched off", "screen reader"])
def test_setup_starts_muted_when_speech_is_unwanted(speaker, open_wizard, world, monkeypatch, reason):
    if reason == "voice switched off":
        write(world, {"_config_version": 7, "tts_enabled": False})
    else:
        monkeypatch.setattr(setup_voice, "screen_reader_active", lambda: True)
    wizard = open_wizard()
    at_name(wizard, world)
    silent(speaker, wizard)
    assert speaker.started == [] and speaker.fetches == []
    assert wizard.mute_button.isVisible()
    wizard.mute_button.click()
    speaking(speaker, wizard)


def test_nothing_is_said_until_the_voice_is_on_this_computer(speaker, open_wizard, world):
    speaker.available = False
    speaker.fetch_gate.clear()
    wizard = open_wizard()
    wait_for(lambda: speaker.fetches)
    at_name(wizard, world)  # pages never wait for the download
    QTest.qWait(60)
    assert speaker.started == []
    speaker.fetch_gate.set()
    wait_for(lambda: speaker.available)
    QTest.qWait(80)
    assert speaker.started == [], "a voice that arrives part-way starts from the next page"
    press_next(wizard)
    speaking(speaker, wizard)
    assert len(speaker.fetches) == 1


def test_a_voice_that_cannot_be_fetched_is_silence(speaker, open_wizard, world, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    dialogs = []
    for kind in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, kind, lambda *a, **k: dialogs.append(a))
    speaker.available = False
    speaker.fetch_succeeds = False
    wizard = open_wizard()
    at_name(wizard, world)
    press_next(wizard)
    silent(speaker, wizard)
    assert speaker.started == [] and dialogs == []
    assert len(speaker.fetches) == 1


def test_a_voice_that_cannot_play_is_silence(speaker, open_wizard, world, monkeypatch):
    def no_device(*_a):
        raise OSError("no sound device")

    monkeypatch.setattr(speaker, "play", no_device)
    wizard = open_wizard()
    at_name(wizard, world)
    assert wizard.currentPage().isVisible()
    wait_for(lambda: not wizard.voice.is_speaking())


def test_the_voice_being_chosen_is_the_one_that_speaks(speaker, open_wizard, world):
    write(world, {"_config_version": 7, "tts_piper_voice": "en_GB-alan-medium"})
    wizard = open_wizard()
    page = reach(wizard, world, "PersonalityPage")
    speaking(speaker, wizard)
    index = next(i for i in range(page._voice.count()) if page._voice.itemData(i)[0] == "kokoro")
    page._voice.setCurrentIndex(index)
    speaker.values.clear()
    wizard.mute_button.click()
    wizard.mute_button.click()
    speaking(speaker, wizard)
    assert speaker.values[-1]["tts_engine"] == "kokoro"


def test_notes_and_pasted_memories_are_never_said_or_logged(speaker, open_wizard, world, monkeypatch):
    logged = []
    monkeypatch.setattr(setup_voice, "debug_log", lambda message, *_a: logged.append(message))
    wizard = open_wizard()
    page = at_name(wizard, world)
    page._name.setText("Robin")
    press_next(wizard)
    wizard.currentPage()._facts.setPlainText("The user keeps bees.")
    press_next(wizard)
    memories = reach(wizard, world, "BringMemoriesPage")
    memories._paste.setPlainText("The user likes marmalade.")
    memories._review_memories()
    speaking(speaker, wizard)
    spoken = " ".join(speaker.started)
    assert "bees" not in spoken and "marmalade" not in spoken
    assert not any(line in message for line in speaker.started for message in logged)


def test_the_finish_page_greets_by_name_aloud(speaker, open_wizard, world):
    wizard = open_wizard()
    page = at_name(wizard, world)
    page._name.setText("Robin")
    press_next(wizard)
    while name_of(wizard) != "CompletePage":
        press_next(wizard)
    assert speaking(speaker, wizard) == "I'm ready, Robin."


# Skip.

def test_skip_saves_nothing_from_any_personal_page(speaker, open_wizard, world):
    world.audio.InputStream = None
    before = write(world, CUSTOM)
    wizard = open_wizard()
    page = at_name(wizard, world)
    page._name.setText("Robin")
    press_skip(wizard)
    assert name_of(wizard) == "AboutYouPage"
    wizard.currentPage()._facts.setPlainText("The user keeps bees.")
    press_skip(wizard)
    assert name_of(wizard) == "PersonalityPage"
    wizard.currentPage()._radios["friendly"].setChecked(True)
    press_skip(wizard)
    assert name_of(wizard) == "BringMemoriesPage"
    memories = wizard.currentPage()
    memories._paste.setPlainText("The user likes marmalade.")
    memories._review_memories()
    press_skip(wizard)
    # CUSTOM has a cloud mode on, so the sharing question still follows and Skip leaves it too.
    assert name_of(wizard) == "BringMemoriesPage"
    memories._sharing["codex"].setChecked(True)
    press_skip(wizard)
    assert name_of(wizard) == "ConnectPage"
    wizard.currentPage()._music.setChecked(False)
    press_skip(wizard)
    microphone = wizard.currentPage()
    assert name_of(wizard) == "TryItPage"
    wait_for(lambda: microphone._microphone.count() > 1)
    microphone._microphone.setCurrentIndex(0)
    press_skip(wizard)
    assert name_of(wizard) == "CompletePage"
    assert world.config.read_bytes() == before
    assert not world.database.exists()


def test_skip_saves_nothing_from_a_technical_page(speaker, open_wizard, world):
    wizard = open_wizard()
    choose(wizard, EVERYTHING)
    press_next(wizard)
    assert name_of(wizard) == "WhisperSetupPage"
    page = wizard.currentPage()
    page._model_slider.setValue(page._model_slider.value() - 1)
    press_skip(wizard)
    assert name_of(wizard) == "ProviderChoicePage"
    assert not world.config.exists()


def test_skip_waits_for_a_save(speaker, open_wizard, world, monkeypatch):
    started, release = threading.Event(), threading.Event()
    real = memory_import.store_facts

    def slow(*args):
        started.set()
        release.wait(5)
        return real(*args)

    monkeypatch.setattr(memory_import, "store_facts", slow)
    wizard = open_wizard()
    page = at_name(wizard, world)
    page._name.setText("Robin")
    wizard.button(QWizard.WizardButton.NextButton).click()
    try:
        wait_for(started.is_set)
        assert not wizard.skip_button.isEnabled()
        press_skip(wizard)
        assert wizard.currentPage() is page
    finally:
        release.set()
    wait_for(lambda: name_of(wizard) == "AboutYouPage")
    assert wizard.skip_button.isEnabled()


# The progress dots.

@pytest.mark.parametrize("route", [RECOMMENDED, EVERYTHING], ids=["recommended", "everything"])
def test_the_progress_dots_only_move_forwards(speaker, open_wizard, world, route):
    world.installed = []
    wizard = open_wizard()
    assert not wizard.dots.isVisible()
    choose(wizard, route)
    seen = []
    press_next(wizard)
    while name_of(wizard) != "CompletePage":
        assert wizard.dots.isVisible(), name_of(wizard)
        seen.append((wizard.dots.current, wizard.dots.count))
        satisfy(wizard, world)
        press_next(wizard)
    assert not wizard.dots.isVisible()
    positions = [current for current, _ in seen]
    assert positions == sorted(positions)
    assert len({count for _, count in seen}) == 1
    assert positions[0] == 0 and positions[-1] == seen[-1][1] - 1


def test_the_dots_say_where_you_are(speaker, open_wizard, world):
    wizard = open_wizard()
    at_name(wizard, world)
    assert wizard.dots.accessibleName() == f"Step 1 of {wizard.dots.count}: Your name"


# The orb.

def test_one_orb_stays_with_you_and_ignores_the_mouse(speaker, open_wizard, world):
    wizard = open_wizard()
    orb = wizard.orb
    clicks = []
    orb.clicked.connect(lambda: clicks.append(1))
    for page_name in ("NamePage", "PersonalityPage", "ConnectPage", "CompletePage"):
        while name_of(wizard) != page_name:
            press_next(wizard)
        assert wizard.orb is orb and orb.isVisible()
        assert len(wizard.findChildren(orb_widget.OrbWidget)) == 1
        centre = orb.mapTo(wizard, orb.rect().center())
        assert wizard.childAt(centre) is not orb
    QTest.mouseClick(wizard, Qt.MouseButton.LeftButton, pos=orb.mapTo(wizard, orb.rect().center()))
    assert clicks == []


def test_the_orb_stops_when_setup_is_hidden(speaker, open_wizard, world):
    wizard = open_wizard()
    wait_for(wizard.orb.is_animating)
    wizard.hide()
    assert not wizard.orb.is_animating()
    wizard.show()
    wait_for(wizard.orb.is_animating)


def test_the_orb_stays_still_with_reduced_motion(speaker, open_wizard, world, monkeypatch):
    monkeypatch.setattr(orb_widget, "prefers_reduced_motion", lambda: True)
    wizard = open_wizard()
    at_name(wizard, world)
    speaking(speaker, wizard)
    assert not wizard.orb.is_animating()


def test_the_orb_shows_what_jarvis_is_doing_in_setup(speaker, open_wizard, world):
    speaker.available = False
    speaker.fetch_succeeds = False
    opened = threading.Event()
    feed = []

    class Stream:
        def __init__(self, **kwargs):
            feed.append(kwargs["callback"])

        def start(self):
            opened.set()

        def close(self):
            pass

    world.audio.InputStream = Stream
    wizard = open_wizard()
    wait_for(lambda: wizard.orb.orb_state == OrbState.IDLE)
    page = reach(wizard, world, "TryItPage")
    wait_for(page._test.isEnabled)
    page._test.click()
    wait_for(opened.is_set)
    wait_for(lambda: wizard.orb.orb_state == OrbState.LISTENING)

    def heard():
        feed[0](np.full((160, 1), 0.2, dtype="float32"), 160, None, None)
        return (wizard.orb_level.current() or 0) > 0.3

    wait_for(heard)
    press_next(wizard)
    wait_for(lambda: wizard.orb.orb_state == OrbState.IDLE)


def test_the_orb_speaks_while_jarvis_does(speaker, open_wizard, world):
    wizard = open_wizard()
    speaking(speaker, wizard)
    wait_for(lambda: wizard.orb.orb_state == OrbState.SPEAKING)
    wizard.mute_button.click()
    wait_for(lambda: wizard.orb.orb_state == OrbState.IDLE)


def test_the_orb_thinks_while_something_is_saved(speaker, open_wizard, world, monkeypatch):
    release = threading.Event()
    real = memory_import.store_facts
    monkeypatch.setattr(memory_import, "store_facts", lambda *a: release.wait(5) and real(*a))
    wizard = open_wizard()
    wizard.mute_button.click()
    page = at_name(wizard, world)
    page._name.setText("Robin")
    wizard.button(QWizard.WizardButton.NextButton).click()
    try:
        wait_for(lambda: wizard.orb.orb_state == OrbState.THINKING)
    finally:
        release.set()
    wait_for(lambda: name_of(wizard) == "AboutYouPage")


# Layout.

@pytest.mark.parametrize("size", [(960, 780), (700, 600)], ids=["usual", "small"])
def test_the_footer_stays_below_the_page(speaker, open_wizard, world, size):
    world.installed = []
    wizard = open_wizard()
    wizard.resize(*size)
    choose(wizard, EVERYTHING)
    while True:
        QTest.qWait(30)
        page = wizard.currentPage()
        top = page.mapTo(wizard, page.rect().topLeft()).y()
        bottom = page.mapTo(wizard, page.rect().bottomLeft()).y()
        assert top >= wizard.top_bar.geometry().bottom(), name_of(wizard)
        assert bottom <= wizard.footer.geometry().top(), name_of(wizard)
        assert wizard.rect().contains(wizard.footer.geometry())
        if name_of(wizard) == "CompletePage":
            break
        satisfy(wizard, world)
        press_next(wizard)


# The accent.

@pytest.mark.parametrize("appearance", ["dark", "light"])
@pytest.mark.parametrize("orb", sorted(themes.ORB_VARIANTS))
def test_the_accent_reads_in_every_orb_colour(appearance, orb):
    palette = themes.PALETTES[appearance]
    accent = themes.setup_accent(orb, palette)
    for surface in ("bg_primary", "bg_tertiary"):
        needed = 4.5 if surface == "bg_primary" else 3.0
        assert themes.contrast_ratio(accent, palette[surface]) >= needed, surface


def test_the_accent_follows_the_orb_colour(speaker, open_wizard, world):
    from desktop_app.orb_widget import orb_colour

    wizard = open_wizard()
    other = next(name for name in themes.ORB_VARIANTS if name != orb_colour().name)
    before = wizard.styleSheet()
    original = orb_colour().name
    try:
        orb_colour().name = other
        orb_colour().changed.emit()
        assert wizard.styleSheet() != before
        assert themes.setup_accent(other, themes.HUD_COLORS) in wizard.styleSheet()
    finally:
        orb_colour().name = original
        orb_colour().changed.emit()


# The steps inside the memories page.

def heading(wizard):
    return wizard.currentPage().spoken_question()


def reviewed(wizard, world, text):
    page = reach(wizard, world, "BringMemoriesPage")
    page._paste.setPlainText(text)
    wizard.button(QWizard.WizardButton.NextButton).click()
    wait_for(lambda: heading(wizard) == "Here's what I found.")
    return page


def test_back_steps_through_the_memories_before_leaving_them(speaker, open_wizard, world):
    wizard = open_wizard()
    page = reviewed(wizard, world, "The user likes tea.\nThe user cycles.")
    asked = page._ASK[0]
    main = wizard.button(QWizard.WizardButton.NextButton)
    page._items[1][0].click()
    assert main.text() == "Remember 1"
    back = wizard.button(QWizard.WizardButton.BackButton)
    back.click()
    assert wizard.currentPage() is page and heading(wizard) == asked
    main.click()
    assert heading(wizard) == "Here's what I found."
    assert [box.isChecked() for box, _ in page._items] == [True, False]
    back.click()
    back.click()
    assert name_of(wizard) == "PersonalityPage"
    press_next(wizard)
    assert heading(wizard) == "Here's what I found."
    assert not world.database.exists()


def test_each_memory_step_asks_its_own_question_aloud(speaker, open_wizard, world):
    write(world, {"_config_version": 7, "claude_enabled": True})
    wizard = open_wizard()
    page = reach(wizard, world, "BringMemoriesPage")
    speaking(speaker, wizard)
    page._paste.setPlainText("The user likes marmalade.")
    wizard.button(QWizard.WizardButton.NextButton).click()
    assert speaking(speaker, wizard) == "Here's what I found."
    wizard.button(QWizard.WizardButton.NextButton).click()
    wait_for(lambda: heading(wizard) != "Here's what I found.")
    speaking(speaker, wizard)
    assert not any("marmalade" in line for line in speaker.started)
    wizard.button(QWizard.WizardButton.NextButton).click()
    wait_for(lambda: name_of(wizard) == "ConnectPage")
    assert "claude_share_long_term_memory" not in config.read_config_file()


def test_finishing_says_plainly_what_is_still_missing(speaker, open_wizard, world):
    wizard = open_wizard()
    page = at_name(wizard, world)
    world.installed = []
    while name_of(wizard) != "CompletePage":
        press_next(wizard)
    page = wizard.currentPage()
    wait_for(page._missing.isVisible)
    assert setup_wizard.get_required_models()[0] in page._missing.text()
    # Jarvis never says he is ready while something he needs is missing.
    assert speaking(speaker, wizard).startswith("Almost ready")
    assert not any(line.startswith("I'm ready") for line in speaker.started)


def test_the_finish_page_suggests_a_question_with_the_chosen_wake_word(speaker, open_wizard, world):
    path = config.default_config_path()
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    path.write_text(json.dumps({**settings, "wake_word": "friday"}), encoding="utf-8")
    page = open_wizard().complete_page
    assert any("Friday, what time is it?" in label.text() for label in page.findChildren(QLabel))


def test_the_finish_page_has_nothing_to_warn_about_when_all_is_well(speaker, open_wizard, world):
    wizard = open_wizard()
    walk(wizard, world)
    page = wizard.currentPage()
    wait_for(lambda: page.orb_activity() is None)
    assert not page._missing.isVisible()


# Keyboard.

def focus_is_safe_for_enter(wizard):
    """Enter presses a focused button, so arriving must never leave one that goes back, skips or leaves."""
    QTest.qWait(40)
    risky = [wizard.skip_button, wizard.mute_button, wizard.button(QWizard.WizardButton.BackButton),
             wizard.button(QWizard.WizardButton.CancelButton)]
    focused = wizard.focusWidget()
    assert focused not in risky, f"{name_of(wizard)}: {focused.text() or focused.accessibleName()}"


@pytest.mark.parametrize("route", [RECOMMENDED, EVERYTHING])
def test_arriving_on_a_page_never_focuses_a_way_out_of_it(speaker, open_wizard, world, route):
    wizard = open_wizard()
    choose(wizard, route)
    focus_is_safe_for_enter(wizard)
    while name_of(wizard) != "CompletePage":
        satisfy(wizard, world)
        press_next(wizard)
        focus_is_safe_for_enter(wizard)


def test_a_page_that_cannot_go_on_yet_does_not_focus_a_way_out(speaker, open_wizard, world):
    world.cli = False
    wizard = open_wizard()
    reach(wizard, world, "OllamaInstallPage")
    assert not wizard.button(QWizard.WizardButton.NextButton).isEnabled()
    focus_is_safe_for_enter(wizard)


def test_typing_keeps_the_keyboard_while_the_page_updates(speaker, open_wizard, world):
    wizard = open_wizard()
    wizard.setStartId(wizard.openai_compat_page_id)
    wizard.restart()
    QTest.qWait(40)
    field = wizard.currentPage()._base_url_input
    field.clear()
    field.setFocus()
    for typed in "http://127.0.0.1:9/v1":
        assert wizard.focusWidget() is field, f"the keyboard left after {field.text()!r}"
        QTest.keyClicks(wizard.focusWidget(), typed)
    assert field.text() == "http://127.0.0.1:9/v1"


def test_buttons_grow_with_larger_text(speaker, open_wizard, world):
    wizard = open_wizard()
    wizard.setStartId(wizard.mlx_whisper_page_id)
    wizard.restart()
    QTest.qWait(40)
    page = wizard.currentPage()
    for button in (page._english_btn, page._multilingual_btn):
        button.setStyleSheet("font-size: 30px;")
    QTest.qWait(40)
    for button in (page._english_btn, page._multilingual_btn):
        assert button.height() >= button.sizeHint().height(), button.text()


@pytest.mark.parametrize("style", ["butler", "friendly", "plain", "custom"])
def test_the_sample_line_uses_the_name_you_gave(speaker, open_wizard, world, style):
    wizard = open_wizard()
    at_name(wizard, world)._name.setText("Robin")
    press_next(wizard)
    press_next(wizard)
    page = wizard.currentPage()
    page._radios[style].click()
    assert "Robin" in page._bubble.text()
