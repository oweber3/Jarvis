"""The personal setup pages: name, personality, memories, connections and microphone."""

from functools import partial
import sys
from threading import Event
from time import monotonic

from PyQt6.QtCore import QEvent, QPointF, QRectF, QSize, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen, QTextCursor
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QPlainTextEdit, QPushButton, QRadioButton, QSizePolicy, QVBoxLayout, QWidget, QWizard,
)

from desktop_app.orb_light import OrbState
from desktop_app.orb_widget import orb_colour
from desktop_app.qt_worker import KeepAliveWorker
from desktop_app.setup_look import ScrollableWizardPage, rule, text_label
from desktop_app.setup_voice import Cancelled, audio_stream, play_samples
from desktop_app.setup_wizard import _edit_config
from desktop_app.themes import HUD_COLORS, line_icon, set_state, setup_accent
from desktop_app.voice_panel import PREVIEW_KEYS
from jarvis import config
from jarvis.debug import debug_log
from jarvis.memory import memory_import
from jarvis.output import voice_preview
from jarvis.output.kokoro import KOKORO_DOWNLOAD_MB, KOKORO_VOICES
from jarvis.output.piper_voices import piper_voices
from jarvis.personality import effective, normalise, voice_overrides
from jarvis.voice_levels import level_from_rms


_LOG = "setup"
_MIC_TEST_SECONDS = 5
_HEARD = "Heard you."
_MIC_TIMEOUT_MESSAGE = "The microphone took too long to respond. Try again or choose a different one."
_CLOUD_MODES = {"codex": "Codex", "claude": "Claude", "api": "Custom API"}
_VOICE_SELECTION_KEYS = {"tts_engine", "tts_piper_voice", "tts_piper_model_path", "tts_kokoro_voice"}
_SAVE_ERROR = "Could not save these settings. Check that Jarvis can read and write its settings file."


def _field(layout, title, widget, *, shown=True):
    """A control named for what it asks; the name is drawn above it unless the page already asks it."""
    widget.setAccessibleName(title)
    if shown:
        label = text_label(title, "heading_large")
        label.setBuddy(widget)
        layout.addWidget(label)
    layout.addWidget(widget)
    return widget


class _MultilineEdit(QPlainTextEdit):
    def __init__(self, lines):
        super().__init__()
        self._lines = lines
        self.setTabChangesFocus(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self):
        size = self.minimumSizeHint()
        size.setHeight(max(size.height(), self.fontMetrics().lineSpacing() * self._lines + 24))
        return size


def _button(text, *, name="secondary", icon=None):
    button = QPushButton(text)
    button.setObjectName(name)
    if icon:
        button.setIcon(line_icon(icon))
    button.setAutoDefault(False)
    return button


def _centred(layout, *widgets):
    row = QHBoxLayout()
    row.setSpacing(8)
    row.addStretch()
    for widget in widgets:
        row.addWidget(widget)
    row.addStretch()
    layout.addLayout(row)
    return row


class _WorkCancelled(Cancelled):
    """Unwind the worker even through a downloader that ignores progress callback errors."""


class _PageWorker(KeepAliveWorker):
    progress = pyqtSignal(object)

    def __init__(self, name, operation):
        super().__init__()
        self.name = name
        self.operation = operation
        self.stop = Event()
        self.outcome = None
        self.error = None

    def check_cancelled(self):
        if self.stop.is_set():
            raise _WorkCancelled

    def report(self, value):
        self.check_cancelled()
        self.progress.emit(value)

    def run(self):
        try:
            self.check_cancelled()
            self.outcome = self.operation(self)
        except _WorkCancelled:
            debug_log(f"{self.name} stopped", _LOG)
        except Exception as exc:
            self.error = exc
            debug_log(f"{self.name} failed ({type(exc).__name__})", _LOG)


class _OptionalPage(ScrollableWizardPage):
    """A personal page: everything on it can be skipped, and saving never blocks the window."""

    column_width = 520

    def __init__(self, title, helper="", parent=None):
        super().__init__(parent)
        self.question(title, helper)
        self._body = QVBoxLayout()
        self._body.setSpacing(12)
        self._status = text_label("", "hint", centred=True)
        self._status.hide()
        self._reveal_status = QTimer(self)
        self._reveal_status.setSingleShot(True)
        self._reveal_status.timeout.connect(self._scroll_to_status)
        self._worker = None
        self._storing = False
        self._blocked_buttons = []

    def _finish_layout(self):
        self._body.addWidget(self._status)
        self.setLayout(self._body)

    def orb_activity(self):
        return OrbState.THINKING if self._storing else None

    def _announce(self):
        """A new question within this page."""
        wizard = self.wizard()
        if hasattr(wizard, "announce") and wizard.currentPage() is self:
            wizard.announce()

    def _move_on(self):
        """Continue after a save that held the page open."""
        wizard = self.wizard()
        if wizard is not None and wizard.currentPage() is self and wizard.isVisible():
            if self.nextId() >= 0:
                wizard.next()
            else:
                wizard.button(QWizard.WizardButton.FinishButton).click()

    def _show_status(self, message, tone=""):
        self._status.setText(message)
        set_state(self._status, "tone", tone)
        self._status.setVisible(bool(message))
        if message and tone:
            self._reveal_status.start(0)

    def _scroll_to_status(self):
        if self._status.isVisible() and self.scroll is not None:
            self.scroll.ensureWidgetVisible(self._status)

    def _read_settings(self):
        try:
            return config._read_json_object(config.default_config_path())
        except (OSError, ValueError, RecursionError):
            self._show_status("Could not read your settings.", "error")
            return {}

    def _save_settings(self, changes, *, paired_voice=None):
        if not changes and paired_voice is None:
            return True
        defaults = config.get_default_config()
        try:
            with _edit_config(config.default_config_path()) as settings:
                for mode in _CLOUD_MODES:
                    key = f"{mode}_share_long_term_memory"
                    if key in changes and settings.get(f"{mode}_enabled") is not True:
                        self._show_status(f"{_CLOUD_MODES[mode]} is no longer enabled in Settings.", "error")
                        return False
                for key, value in changes.items():
                    if value == defaults[key]:
                        settings.pop(key, None)
                    else:
                        settings[key] = value
                if paired_voice is not None:
                    personality, overrides = paired_voice
                    voices = settings.get("personality_voices")
                    voices = dict(voices) if isinstance(voices, dict) else {}
                    entry = voices.get(personality)
                    entry = dict(entry) if isinstance(entry, dict) else {}
                    for key, value in overrides.items():
                        if value == settings.get(key, defaults[key]):
                            entry.pop(key, None)
                        else:
                            entry[key] = value
                    if entry:
                        voices[personality] = entry
                    else:
                        voices.pop(personality, None)
                    if voices:
                        settings["personality_voices"] = voices
                    else:
                        settings.pop("personality_voices", None)
        except Exception as exc:
            debug_log(f"Optional setup settings save failed ({type(exc).__name__})", _LOG)
            self._show_status(_SAVE_ERROR, "error")
            return False
        debug_log("Optional setup settings saved", _LOG)
        self._show_status("")
        return True

    def _start_work(self, name, operation, *, storing=False):
        worker = _PageWorker(name, operation)
        self._worker = worker
        worker.progress.connect(self._on_work_progress)
        worker.finished.connect(self._on_work_finished)
        if storing:
            self._set_storing(True)
        debug_log(f"{name} started", _LOG)
        worker.start()

    def _on_work_finished(self):
        worker = self.sender()
        if worker is None or worker is not self._worker:
            return
        self._worker = None
        if self._storing:
            self._set_storing(False)
        self._work_finished(worker)

    def _on_work_progress(self, value):
        worker = self.sender()
        if worker is not None and worker is self._worker and not worker.stop.is_set():
            self._work_progress(value)

    def _work_progress(self, value):
        pass

    def _work_finished(self, worker):
        pass

    def _set_storing(self, storing):
        self._storing = storing
        self.completeChanged.emit()
        wizard = self.wizard()
        if wizard is not None:
            if storing:
                wizard.installEventFilter(self)
                blocked = [wizard.button(key) for key in
                           (QWizard.WizardButton.BackButton, QWizard.WizardButton.CancelButton)]
                if hasattr(wizard, "skip_button"):
                    blocked.append(wizard.skip_button)
                for button in blocked:
                    self._blocked_buttons.append((button, button.isEnabled()))
                    button.setEnabled(False)
            else:
                wizard.removeEventFilter(self)
                if wizard.currentPage() is self:
                    for button, enabled in self._blocked_buttons:
                        button.setEnabled(enabled)
                self._blocked_buttons.clear()

    def eventFilter(self, watched, event):
        if self._storing and watched is self.wizard():
            if event.type() == QEvent.Type.Close:
                event.ignore()
                return True
            if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
                return True
        return super().eventFilter(watched, event)

    def isComplete(self):
        return not self._storing

    def hideEvent(self, event):
        # The wizard also hides its whole page area for a moment when it re-lays itself out,
        # which is not leaving the page.
        wizard = self.wizard()
        leaving = self.isHidden() or wizard is None or not wizard.isVisible()
        if leaving and self._worker is not None and not self._storing:
            self._worker.stop.set()
            self._worker = None
            self._work_stopped()
        super().hideEvent(event)

    def _work_stopped(self):
        pass


def _store_facts(facts, _worker):
    return memory_import.store_facts(config.load_settings().db_path, facts)


def _memory_error(error):
    if isinstance(error, memory_import.ImportFailed):
        return str(error)
    return "Could not save your memories. Please try again."


def _refusal(fact):
    """Why the memory import would not keep this fact whole, or None when it will.

    The import refuses a whole batch over one such fact, so each is checked with the import's own
    cleaning and limits first, and the person is told which one to change.
    """
    cleaned = memory_import.clean_fact(fact)
    if len(cleaned) > memory_import.MAX_ITEM_CHARS:
        return (f"is too long to save ({len(cleaned)} characters, the limit is "
                f"{memory_import.MAX_ITEM_CHARS}). Shorten it")
    if not memory_import.has_content(cleaned):
        return "has nothing Jarvis can remember (passwords and keys are never saved). Change it"
    return None


class _AnswerPage(_OptionalPage):
    """Typed answers saved as memories when the page is passed, each only once."""

    dot = "name"

    def __init__(self, title, helper="", parent=None):
        super().__init__(title, helper, parent)
        self._saved_facts = set()
        self._pending = ()

    def _answers(self):
        """What is typed, as ``(line number or None, fact)`` pairs."""
        raise NotImplementedError

    def validatePage(self):
        if self._storing:
            return False
        pending = {}
        for number, fact in self._answers():
            if fact not in self._saved_facts:
                pending.setdefault(fact, number)
        if not self._accept(pending):
            return False
        self._pending = tuple(pending)
        if not self._pending:
            return True
        self._set_editable(False)
        self._show_status("Saving your memories…")
        self._start_work("Save typed memories", partial(_store_facts, self._pending), storing=True)
        return False

    def _accept(self, pending):
        """Whether every answer can be saved whole; if not, say which one and leave it to be edited."""
        if len(pending) > memory_import.MAX_ITEMS:
            self._show_status(f"That is {len(pending)} things to remember, and Jarvis can save at most "
                              f"{memory_import.MAX_ITEMS} at once. Please remove some.", "error")
            return False
        for fact, number in pending.items():
            reason = _refusal(fact)
            if reason is None:
                continue
            self._point_at(number, reason)
            debug_log("Typed answers not saved: one needs editing", _LOG)
            return False
        return True

    def _work_finished(self, worker):
        self._set_editable(True)
        if worker.error is not None:
            self._show_status(_memory_error(worker.error), "error")
            return
        self._saved_facts.update(self._pending)
        self._stored()
        debug_log("Typed memories saved", _LOG)
        self._show_status("")
        self._move_on()

    def _stored(self):
        pass


class NamePage(_AnswerPage):
    orb_size = "medium"

    def __init__(self, parent=None):
        super().__init__("What should I call you?", parent=parent)
        self._name = QLineEdit()
        self._name.setObjectName("setupName")
        self._name.setAccessibleName("What should I call you?")
        self._name.setPlaceholderText("Your name")
        self._name.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._name.setFixedWidth(300)
        self._body.addWidget(self._name, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.saved_name = ""
        self._pending_name = ""
        self._finish_layout()

    def first_focus(self):
        return self._name

    def _answers(self):
        name = self._pending_name = self._name.text().strip()
        if not name or name == self.saved_name:
            return []
        # Saved memories are not edited here, so a later name says that it replaces the earlier one.
        if self.saved_name:
            return [(None, f"The user now prefers to be called {name}.")]
        return [(None, f"The user's name is {name}.")]

    def _point_at(self, _number, _reason):
        self._show_status("Your name is too long to save. Please shorten it.", "error")
        self._name.setFocus()

    def _set_editable(self, editable):
        self._name.setEnabled(editable)

    def _stored(self):
        self.saved_name = self._pending_name


class AboutYouPage(_AnswerPage):
    def __init__(self, parent=None):
        super().__init__("Anything I should know about you?",
                         "A few lines, one thing on each. I keep them as memories on this PC.", parent)
        self._facts = _field(self._body, "Anything I should know about you?", _MultilineEdit(4), shown=False)
        self._facts.setPlaceholderText("I teach chemistry.\nI like short answers.")
        self._finish_layout()

    def first_focus(self):
        return self._facts

    def _answers(self):
        return [(number, line.strip())
                for number, line in enumerate(self._facts.toPlainText().split("\n"), 1) if line.strip()]

    def _point_at(self, number, reason):
        self._show_status(f"Line {number} {reason}.", "error")
        # Put the cursor on that line. No selection: highlighted text is hard to read.
        cursor = QTextCursor(self._facts.document().findBlockByNumber(number - 1))
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
        self._facts.setTextCursor(cursor)
        self._facts.setFocus()

    def _set_editable(self, editable):
        self._facts.setEnabled(editable)


def _play_preview(values, line, on_level, worker):
    def check_download(_message):
        worker.check_cancelled()

    result = voice_preview.render_preview(values, line, check_download)
    worker.check_cancelled()
    worker.report("Playing sample…")
    play_samples(result.samples, result.sample_rate, worker.check_cancelled, on_level)
    return result.note


class PersonalityPage(_OptionalPage):
    orb_size = "medium"
    dot = "style"

    _STYLES = (
        ("butler", "Butler", "Polite, composed and dry."),
        ("friendly", "Friendly", "Warm and relaxed."),
        ("plain", "Plain", "Brief and direct."),
        ("custom", "Custom", "Describe your own style."),
    )
    # One line in each style: without a name, then with one.
    _SAMPLES = {
        "butler": ("It's raining. An umbrella would be the dignified choice.",
                   "It's raining, {name}. An umbrella would be the dignified choice."),
        "friendly": ("Morning! It's raining, so grab a brolly on your way out.",
                     "Morning, {name}! It's raining, so grab a brolly on your way out."),
        "plain": ("Rain today. Take an umbrella.", "{name}, rain today. Take an umbrella."),
        "custom": ("I'll talk the way you describe.", "I'll talk the way you describe, {name}."),
    }

    def __init__(self, parent=None):
        super().__init__("How should I talk?", parent=parent)
        self._settings = None
        self._shown_style = None
        self._initial_voice = None
        self._playing = False
        self._defaults = config.get_default_config()
        self._radios = {}
        self._group = QButtonGroup(self)
        pills = []
        for key, title, description in self._STYLES:
            radio = QRadioButton(title)
            radio.setObjectName("setupPill")
            radio.setAccessibleDescription(description)
            radio.setToolTip(description)
            self._group.addButton(radio)
            self._radios[key] = radio
            pills.append(radio)
        _centred(self._body, *pills)
        self._radios["butler"].setChecked(True)
        self._bubble = text_label("", "setupBubble", centred=True)
        self._body.addWidget(self._bubble)
        self._custom_body = QFrame()
        custom = QVBoxLayout(self._custom_body)
        custom.setContentsMargins(0, 0, 0, 0)
        self._custom = _field(custom, "Describe how Jarvis should talk", _MultilineEdit(2))
        self._custom.setPlaceholderText("For example, use short sentences and a calm tone.")
        self._custom_body.hide()
        self._body.addWidget(self._custom_body)
        self._radios["custom"].toggled.connect(self._custom_body.setVisible)

        self._voice = QComboBox()
        self._voice.setAccessibleName("Voice")
        self._voice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._voice.setMinimumContentsLength(30)
        self._play = _button("Play", icon="play")
        self._play.setAccessibleName("Play")
        label = text_label("Voice", "hint")
        label.setWordWrap(False)
        label.setBuddy(self._voice)
        _centred(self._body, label, self._voice, self._play)
        self._voice_info = text_label("", "hint", centred=True)
        self._body.addWidget(self._voice_info)
        self._piper = piper_voices()
        self._group.buttonToggled.connect(self._style_changed)
        self._custom.textChanged.connect(self._style_changed)
        self._voice.currentIndexChanged.connect(self._voice_option_changed)
        self._play.clicked.connect(self._preview)
        self._finish_layout()

    def initializePage(self):
        self._settings = None
        self._show_status("")
        settings = self._read_settings()
        self._initial_style = normalise(settings.get("personality"))
        self._radios[self._initial_style].setChecked(True)
        custom = settings.get("personality_custom_text")
        self._initial_custom = custom if isinstance(custom, str) else ""
        self._custom.setPlainText(self._initial_custom)
        self._settings = settings
        self._initial_voice = self._voice.currentData()
        self._shown_style = None
        self._style_changed()

    def first_focus(self):
        return self._radios[self._selected_style()]

    def _selected_style(self):
        return next(key for key, radio in self._radios.items() if radio.isChecked())

    def _voice_values(self, style):
        paired = voice_overrides(self._settings.get("personality_voices"), style, self._defaults)
        values = {key: self._settings.get(key, self._defaults[key]) for key in PREVIEW_KEYS}
        values.update(paired)
        return values, paired

    def voice_values(self):
        """The voice being chosen here, for the questions Jarvis says on this page."""
        if self._settings is None or self._voice.currentData() is None:
            return None
        values, _ = self._voice_values(self._shown_style)
        values.update(self._voice_changes())
        return values

    def _sample_line(self):
        name_page = getattr(self.wizard(), "name_page", None)
        name = name_page.saved_name if name_page is not None else ""
        plain, named = self._SAMPLES[self._selected_style()]
        return named.format(name=name) if name else plain

    def _style_changed(self, *_):
        self._bubble.setText(self._sample_line())
        if self._settings is None:
            return
        style, _ = effective(self._selected_style(), self._custom.toPlainText())
        if style == self._shown_style:
            return
        self._shown_style = style
        self._populate_voices(style)

    def showEvent(self, event):
        super().showEvent(event)
        self._bubble.setText(self._sample_line())

    def _populate_voices(self, style):
        values, _ = self._voice_values(style)
        previous = self._voice.currentData()
        edited = previous if previous != self._initial_voice else None
        self._voice.blockSignals(True)
        self._voice.clear()
        if values["tts_piper_model_path"]:
            self._voice.addItem("Your custom voice file", ("piper", None))
        for key, voice in self._piper.items():
            self._voice.addItem(voice.label, ("piper", key))
        for key, name in KOKORO_VOICES.items():
            self._voice.addItem(name, ("kokoro", key))
        engine = str(values["tts_engine"]).lower()
        if engine == "chatterbox":
            saved = ("chatterbox", None)
            self._voice.addItem("Your Chatterbox voice", saved)
        elif engine == "kokoro":
            saved = ("kokoro", str(values["tts_kokoro_voice"]))
        else:
            saved = ("piper", None if values["tts_piper_model_path"] else str(values["tts_piper_voice"]))
        choices = {self._voice.itemData(index): index for index in range(self._voice.count())}
        fallback = (saved[0], self._defaults.get(f"tts_{saved[0]}_voice"))
        initial_index = choices.get(saved, choices.get(fallback, 0))
        self._initial_voice = self._voice.itemData(initial_index)
        self._voice.setCurrentIndex(choices.get(edited, initial_index))
        self._voice.blockSignals(False)
        self._voice_changed()

    def _voice_option_changed(self):
        self._show_status("")
        self._voice_changed()

    def _voice_changed(self):
        if self._voice.currentData() is None:
            return
        engine, key = self._voice.currentData()
        info = "The sample plays on this PC."
        if engine == "chatterbox":
            info = "A sample is unavailable for this voice."
        elif engine == "kokoro":
            info += f" This voice may need a one-time download ({KOKORO_DOWNLOAD_MB} MB)."
        elif engine == "piper" and key is not None:
            info += f" This voice may need a one-time download ({self._piper[key].download_mb} MB)."
        self._voice_info.setText(info)
        self._play.setEnabled(engine != "chatterbox" and self._worker is None)

    def _voice_changes(self):
        engine, key = self._voice.currentData()
        changes = {"tts_engine": engine}
        if engine == "piper" and key is not None:
            changes.update(tts_piper_model_path=None, tts_piper_voice=key)
        if engine == "kokoro":
            changes["tts_kokoro_voice"] = key
        return changes

    def orb_activity(self):
        if self._worker is not None:
            return OrbState.SPEAKING if self._playing else OrbState.THINKING
        return super().orb_activity()

    def _preview(self):
        if self._worker is not None:
            return
        values, _ = self._voice_values(self._shown_style)
        values.update(self._voice_changes())
        self._play.setEnabled(False)
        self._voice.setEnabled(False)
        self._show_status("Getting the voice ready…")
        wizard = self.wizard()
        on_level = None
        if hasattr(wizard, "voice"):
            wizard.voice.stop()
            on_level = wizard.orb_level.push
        self._start_work("Voice preview", partial(_play_preview, values, self._sample_line(), on_level))

    def _work_progress(self, value):
        self._playing = True
        self._show_status(value)

    def _work_stopped(self):
        self._playing = False
        self._voice.setEnabled(True)
        self._voice_changed()
        self._show_status("")

    def _work_finished(self, worker):
        self._work_stopped()
        if worker.error is not None:
            self._show_status("Could not play the sample. Check your sound output and try again.", "error")
        elif worker.outcome:
            self._show_status("Played with a different voice because the chosen voice was unavailable.", "warning")
        else:
            self._show_status("Played sample.", "success")

    def validatePage(self):
        selected = self._selected_style()
        custom = self._custom.toPlainText().strip()
        changes = {}
        if selected != self._initial_style:
            changes["personality"] = selected
        if custom != self._initial_custom.strip():
            changes["personality_custom_text"] = custom
        paired_voice = None
        if self._voice.currentData() != self._initial_voice:
            values, paired = self._voice_values(self._shown_style)
            updates = {key: value for key, value in self._voice_changes().items() if value != values[key]}
            if updates and _VOICE_SELECTION_KEYS.intersection(paired):
                paired_voice = (self._shown_style, updates)
            else:
                changes.update(updates)
        if not self._save_settings(changes, paired_voice=paired_voice):
            return False
        if changes or paired_voice is not None:
            self.initializePage()
        return True


class FactRow(QCheckBox):
    """One thing Jarvis read: a tick and the line, struck through once it is left out.

    Tapping anywhere on the line leaves it out or brings it back. To a screen reader it is a check
    box named by the line.
    """

    _INSET = 30
    _PAD = 9

    def __init__(self, fact):
        super().__init__()
        self.shows_text = True
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.set_fact(fact)

    def set_fact(self, fact):
        self._fact = fact
        self.setAccessibleName(fact)
        self.updateGeometry()
        self.update()

    def set_compact(self, compact):
        """Only the tick, beside an editor holding the words."""
        self.shows_text = not compact
        policy = QSizePolicy(QSizePolicy.Policy.Fixed if compact else QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Fixed)
        policy.setHeightForWidth(not compact)
        self.setSizePolicy(policy)
        self.updateGeometry()
        self.update()

    def _text_flags(self):
        return int(Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft)

    def heightForWidth(self, width):
        line = self.fontMetrics().height()
        if not self.shows_text:
            return line + 2 * self._PAD
        bounds = self.fontMetrics().boundingRect(0, 0, max(1, width - self._INSET - 4), 10_000,
                                                 self._text_flags(), self._fact)
        return max(line, bounds.height()) + 2 * self._PAD

    def sizeHint(self):
        width = 420 if self.shows_text else self._INSET
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self):
        return QSize(self._INSET if not self.shows_text else 120, self.fontMetrics().height() + 2 * self._PAD)

    def hitButton(self, position):
        return self.rect().contains(position)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.hasFocus():
            painter.setPen(QPen(QColor(setup_accent(orb_colour().name, HUD_COLORS)), 2))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 8, 8)
        if self.isChecked():
            pen = QPen(QColor(setup_accent(orb_colour().name, HUD_COLORS)), 2.2)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            middle = self._PAD + self.fontMetrics().height() / 2
            painter.drawPolyline(*(QPointF(x, middle + y) for x, y in ((9, 0), (13, 4), (20, -4))))
        else:
            painter.setPen(QPen(QColor(HUD_COLORS["control_border"]), 1.4))
            middle = self._PAD + self.fontMetrics().height() / 2
            painter.drawEllipse(QRectF(10, middle - 4.5, 9, 9))
        if not self.shows_text:
            return
        font = self.font()
        font.setStrikeOut(not self.isChecked())
        painter.setFont(font)
        painter.setPen(QColor(HUD_COLORS["text_primary" if self.isChecked() else "text_muted"]))
        painter.drawText(self.rect().adjusted(self._INSET, self._PAD, -4, -self._PAD),
                         self._text_flags(), self._fact)


class BringMemoriesPage(_OptionalPage):
    """Three steps in one page: ask the other assistant, pick what to keep, decide on sharing."""

    orb_size = "small"
    column_width = 580      # keeps the opening question on one line
    dot = "memories"

    _ASK = ("Does another assistant already know you?",
            "Copy this question, ask it there, then paste the reply here.")
    _SHARE = ("May your other reply modes use my memories?",
              "Allowing a mode sends matching memories to its provider, "
              "and without permission that mode cannot use them.")
    _HINT = "Tap anything you'd rather I didn't keep."
    _TRUNCATED_HINT = "The reply was long, so this is only the first part. Tap anything to leave it out."

    def __init__(self, parent=None):
        super().__init__(*self._ASK, parent=parent)
        self._review_hint = self._HINT
        self._items = []
        self._sharing = {}
        self._enabled_modes = set()
        self._step = "ask"
        self._reviewed_text = None
        self._stored = None

        self._ask_panel = QWidget()
        ask = QVBoxLayout(self._ask_panel)
        ask.setContentsMargins(0, 0, 0, 0)
        ask.setSpacing(10)
        self._prompt = text_label(memory_import.EXPORT_PROMPT, "hint", centred=True)
        self._prompt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        ask.addWidget(self._prompt)
        self._copy = _button("Copy question", icon="document")
        self._copy.clicked.connect(self._copy_question)
        _centred(ask, self._copy)
        self._paste = _field(ask, "Paste the reply", _MultilineEdit(3), shown=False)
        self._paste.setPlaceholderText("Paste the reply")
        ask.addWidget(text_label("Paste only text you trust. It stays on this PC.", "hint", centred=True))
        self._paste.textChanged.connect(self._paste_changed)
        self._body.addWidget(self._ask_panel)

        self._review_panel = QWidget()
        review = QVBoxLayout(self._review_panel)
        review.setContentsMargins(0, 0, 0, 0)
        self._rows = QVBoxLayout()
        self._rows.setSpacing(0)
        review.addLayout(self._rows)
        self._edit = _button("Edit wording", name="setupQuiet")
        self._edit.setCheckable(True)
        self._edit.toggled.connect(self._show_editors)
        _centred(review, self._edit)
        self._review_panel.hide()
        self._body.addWidget(self._review_panel)

        self._sharing_panel = QWidget()
        sharing = QVBoxLayout(self._sharing_panel)
        sharing.setContentsMargins(0, 0, 0, 0)
        sharing.setSpacing(10)
        self._already_shared = text_label("", "hint", centred=True)
        sharing.addWidget(self._already_shared)
        for key, name in _CLOUD_MODES.items():
            box = QCheckBox(f"Let {name} use my memories")
            box.setObjectName("option")
            self._sharing[key] = box
            _centred(sharing, box)
        self._sharing_panel.hide()
        self._body.addWidget(self._sharing_panel)
        self._finish_layout()

    def initializePage(self):
        self._show_status("")
        settings = self._read_settings()
        self._enabled_modes = {key for key in _CLOUD_MODES if settings.get(f"{key}_enabled") is True}
        already_shared = []
        for key, box in self._sharing.items():
            box.setChecked(False)
            box.setVisible(key in self._enabled_modes)
            if key in self._enabled_modes and settings.get(f"{key}_share_long_term_memory") is True:
                already_shared.append(_CLOUD_MODES[key])
        self._already_shared.setText(f"Already allowed in Settings: {', '.join(already_shared)}.")
        self._already_shared.setVisible(bool(already_shared))
        # A review of what is still pasted waits where it was left.
        self._go("found" if self._items and self._paste.toPlainText() == self._reviewed_text else "ask")

    def first_focus(self):
        if self._step == "ask":
            return self._copy
        # Enter keeps what is ticked, or moves on; the lines and boxes are a Tab away.
        return super().first_focus()

    def _go(self, step):
        changed = step != self._step
        self._step = step
        self._ask_panel.setVisible(step == "ask")
        self._review_panel.setVisible(step == "found")
        self._sharing_panel.setVisible(step == "share")
        if step == "ask":
            self.question(*self._ASK)
        elif step == "found":
            self.question("Here's what I found.", self._review_hint)
        else:
            self.question(*self._SHARE)
        self._update_main_button()
        if changed:
            self._show_status("")
            self._announce()

    def _update_main_button(self):
        text = "Next"
        if self._step == "ask" and self._paste.toPlainText().strip():
            text = "Review"
        elif self._step == "found" and self._unsaved():
            text = f"Remember {len(self._selection())}"
        self.setButtonText(QWizard.WizardButton.NextButton, text)

    def step_back(self) -> bool:
        """Go back a step within the page; False when already on its first."""
        if self._storing:
            return True
        if self._step == "found":
            self._go("ask")
        elif self._step == "share":
            self._go("found" if self._items else "ask")
        else:
            return False
        return True

    def skip(self) -> bool:
        """Leave this step unsaved; the sharing question still follows the others."""
        if self._step != "share" and self._enabled_modes:
            self._go("share")
            return True
        return False

    def _copy_question(self):
        QApplication.clipboard().setText(self._prompt.text())
        self._show_status("Question copied.")

    def _paste_changed(self):
        if self._step != "ask":
            self._go("ask")
        self._update_main_button()

    def _review_memories(self):
        text = self._paste.toPlainText()
        if text == self._reviewed_text and self._items:
            self._go("found")
            return
        try:
            parsed = memory_import.parse_import(text)
        except Exception as exc:
            debug_log(f"Memory review failed ({type(exc).__name__})", _LOG)
            self._show_status("Could not read the pasted reply.", "error")
            return
        while self._rows.count():
            row = self._rows.takeAt(0).widget()
            row.hide()
            row.deleteLater()
        self._items.clear()
        self._reviewed_text, self._stored = text, None
        if not parsed.items:
            self._show_status("No memories found. Try pasting one thing per line.", "warning")
            return
        for index, fact in enumerate(parsed.items, 1):
            wrapper = QWidget()
            column = QVBoxLayout(wrapper)
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(0)
            row = QHBoxLayout()
            box = FactRow(fact)
            box.setAccessibleDescription(f"Memory {index}")
            box.setChecked(True)
            editor = _MultilineEdit(2)
            editor.setAccessibleName(f"Memory {index}")
            editor.setPlainText(fact)
            editor.hide()
            row.addWidget(box, alignment=Qt.AlignmentFlag.AlignTop)
            row.addWidget(editor, 1)
            column.addLayout(row)
            if index < len(parsed.items):
                column.addWidget(rule())
            self._rows.addWidget(wrapper)
            self._items.append((box, editor))
            editor.textChanged.connect(partial(self._edited, box, editor))
            box.toggled.connect(self._update_main_button)
        self._review_hint = self._TRUNCATED_HINT if parsed.truncated else self._HINT
        self._edit.setChecked(False)
        self._go("found")

    def _edited(self, box, editor):
        box.set_fact(editor.toPlainText().strip())
        self._update_main_button()

    def _show_editors(self, editing):
        for box, editor in self._items:
            box.set_compact(editing)
            editor.setVisible(editing)

    def _selection(self):
        return tuple(editor.toPlainText().strip() for box, editor in self._items
                     if box.isChecked() and editor.toPlainText().strip())

    def _unsaved(self):
        selection = self._selection()
        return bool(selection) and selection != self._stored

    def _set_editable(self, editable):
        self._paste.setEnabled(editable)
        self._edit.setEnabled(editable)
        for box, editor in self._items:
            box.setEnabled(editable)
            editor.setEnabled(editable)

    def _remember_memories(self):
        facts = self._selection()
        if not facts or self._storing:
            return
        for index, (box, editor) in enumerate(self._items, 1):
            fact = editor.toPlainText().strip()
            reason = _refusal(fact) if box.isChecked() and fact else None
            if reason is not None:
                self._edit.setChecked(True)
                self._show_status(f"Memory {index} {reason}, or untick it.", "error")
                editor.setFocus()
                debug_log("Reviewed memories not saved: one needs editing", _LOG)
                return
        self._set_editable(False)
        self._show_status("Saving your memories…")
        self._pending = facts
        self._start_work("Import reviewed memories", partial(_store_facts, facts), storing=True)

    def _work_finished(self, worker):
        self._set_editable(True)
        if worker.error is not None:
            self._show_status(_memory_error(worker.error), "error")
            return
        self._stored = self._pending
        self._update_main_button()
        debug_log(f"Reviewed memories imported ({worker.outcome.stored} new)", _LOG)
        self._show_status("")
        if self._enabled_modes:
            self._go("share")
        else:
            self._move_on()

    def validatePage(self):
        if self._storing:
            return False
        if self._step == "ask":
            if self._paste.toPlainText().strip():
                self._review_memories()
                return False
            if self._enabled_modes:
                self._go("share")
                return False
            return True
        if self._step == "found":
            if self._unsaved():
                self._remember_memories()
                return False
            if self._enabled_modes:
                self._go("share")
                return False
            return True
        return self._save_settings({
            f"{key}_share_long_term_memory": True
            for key, box in self._sharing.items() if key in self._enabled_modes and box.isChecked()
        })


class ConnectPage(_OptionalPage):
    dot = "connect"

    def __init__(self, parent=None):
        super().__init__("What else do you use?", "You can change any of this later in Settings.", parent)
        self._body.setSpacing(0)
        calendar = self._connection_row(
            "Calendar and email", "calendar",
            "Ask about your next meeting or what’s in your inbox. Connect your accounts in "
            "Settings › Connections › Calendar and email.",
        )
        self._calendar_state = text_label("", "hint")
        calendar.addWidget(self._calendar_state)
        self._body.addWidget(rule())
        music = self._connection_row(
            "Apple Music", "play",
            "Ask Jarvis to play music in the Apple Music app. Search words for songs, albums and artists go to Apple.",
        )
        self._music = QCheckBox("Enable Apple Music")
        self._music.setObjectName("option")
        music.addWidget(self._music, alignment=Qt.AlignmentFlag.AlignLeft)
        self._body.addWidget(rule())
        home = self._connection_row(
            "Smart home", "home",
            "Control connected devices on your home network. Set them up in Settings › Connections › Smart home.",
        )
        self._home_state = text_label("", "hint")
        home.addWidget(self._home_state)
        self._finish_layout()

    def _connection_row(self, title, icon_name, description):
        frame = QFrame()
        frame.setAccessibleName(title)
        row = QHBoxLayout(frame)
        row.setContentsMargins(4, 12, 4, 12)
        row.setSpacing(16)
        icon = QLabel()
        icon.setPixmap(line_icon(icon_name, "text_muted").pixmap(22, 22))
        row.addWidget(icon, alignment=Qt.AlignmentFlag.AlignTop)
        words = QVBoxLayout()
        words.setSpacing(4)
        words.addWidget(text_label(title, "heading_large"))
        words.addWidget(text_label(description, "hint"))
        row.addLayout(words, 1)
        self._body.addWidget(frame)
        return words

    def initializePage(self):
        settings = self._read_settings()
        self._saved_music = settings.get("apple_music_enabled") is True
        self._music.setChecked(self._saved_music)
        calendar = "on" if settings.get("calendar_enabled") is True else "off"
        email = "on" if settings.get("email_enabled") is True else "off"
        home = "on" if settings.get("smarthome_enabled") is True else "off"
        self._calendar_state.setText(f"Calendar is {calendar}. Email is {email}.")
        self._home_state.setText(f"Smart home is {home}.")

    def validatePage(self):
        enabled = self._music.isChecked()
        if enabled != self._saved_music and not self._save_settings({"apple_music_enabled": enabled}):
            return False
        self._saved_music = enabled
        return True


def _microphone_permission_place():
    if sys.platform == "win32":
        return "Windows Settings > Privacy & security > Microphone"
    if sys.platform == "darwin":
        return "System Settings > Privacy & Security > Microphone"
    return "your system sound settings"


def _list_microphones(_worker):
    from desktop_app.settings_window import get_input_devices

    return get_input_devices()


def _test_microphone(device, wait_until_quiet, worker):
    """Listen for a few seconds, reporting the loudness, and say in plain words what was heard."""
    wait_until_quiet(worker.check_cancelled)
    import numpy as np
    import sounddevice as sd

    from jarvis.utils.audio_capture import resolve_input_device

    level = peak = 0.0
    deadline = monotonic() + _MIC_TEST_SECONDS

    def measure(indata, *_):
        nonlocal level, peak
        if worker.stop.is_set() or monotonic() >= deadline:
            raise sd.CallbackAbort
        level = float(np.sqrt(np.mean(indata * indata)))
        peak = max(peak, level)

    options = resolve_input_device(sd, device)
    with audio_stream(sd.InputStream, worker.check_cancelled, deadline=deadline, channels=1, dtype="float32",
                      callback=measure, **options):
        while (remaining := deadline - monotonic()) > 0:
            worker.report(level_from_rms(level))
            if worker.stop.wait(min(0.05, remaining)):
                break
    worker.check_cancelled()
    if peak >= 0.02:
        return _HEARD
    if peak >= 0.002:
        return "Very quiet. Try speaking closer to the microphone."
    # A blocked microphone can open and deliver only silence, so permission is named here too.
    return ("Nothing heard. Check that your microphone is connected and unmuted, and that microphone "
            f"permission is on in {_microphone_permission_place()}.")


class TryItPage(_OptionalPage):
    """The microphone test: the orb and its rings show the level."""

    orb_size = "listening"
    rings = True
    dot = "mic"

    _ASK = ("Say something.", "I'll show you that I can hear you.")

    def __init__(self, parent=None):
        super().__init__(*self._ASK, parent=parent)
        self._test = _button("Test microphone", icon="microphone")
        self._test.clicked.connect(self._start_test)
        self._test.setEnabled(False)
        _centred(self._body, self._test)
        self._status.setObjectName("setupLarge")
        self._body.addWidget(self._status)
        self._change = _button("Change microphone", name="setupQuiet")
        self._change.setCheckable(True)
        _centred(self._body, self._change)
        self._microphone = QComboBox()
        self._microphone.setAccessibleName("Microphone")
        self._microphone.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._microphone.setMinimumContentsLength(24)
        self._microphone.hide()
        self._change.toggled.connect(self._microphone.setVisible)
        self._microphone.activated.connect(self._microphone_chosen)
        _centred(self._body, self._microphone)
        self._body.addWidget(text_label(
            "The test listens for up to five seconds. It only checks the sound level.", "hint", centred=True))
        self._loaded_devices = False
        self._test_timeout = QTimer(self)
        self._test_timeout.setSingleShot(True)
        self._test_timeout.timeout.connect(self._microphone_timed_out)
        self.setLayout(self._body)

    def initializePage(self):
        self.question(*self._ASK)
        settings = self._read_settings()
        saved = settings.get("voice_device")
        self._saved_device = str(saved) if saved not in (None, "", "system", "default") else ""
        self._set_devices([("", "System Default")], self._saved_device)
        self._change.setChecked(False)
        self._loaded_devices = False

    def showEvent(self, event):
        super().showEvent(event)
        if not self._loaded_devices and self._worker is None:
            self._test.setEnabled(False)
            self._start_work("List microphones", _list_microphones)

    def first_focus(self):
        return self._test

    def orb_activity(self):
        testing = self._worker is not None and self._worker.name == "Test microphone"
        return OrbState.LISTENING if testing else super().orb_activity()

    def _set_devices(self, devices, selected):
        from desktop_app.settings_window import _saved_device_label

        self._microphone.clear()
        for value, name in devices:
            self._microphone.addItem(name, value)
        index = self._microphone.findData(selected)
        if index < 0 and selected:
            self._microphone.addItem(_saved_device_label(selected, devices), selected)
            index = self._microphone.count() - 1
        self._microphone.setCurrentIndex(max(0, index))

    def _microphone_chosen(self, _index):
        """What an earlier test heard says nothing about a different microphone."""
        self.question(*self._ASK)
        self._show_status("")

    def _quiet(self, quiet):
        """Jarvis never speaks into an open microphone."""
        voice = getattr(self.wizard(), "voice", None)
        if voice is not None:
            voice.hold() if quiet else voice.release()
        return voice

    def _start_test(self):
        if self._worker is not None:
            return
        self._test.setEnabled(False)
        self._microphone.setEnabled(False)
        self.question(*self._ASK)
        voice = self._quiet(True)
        wait_until_quiet = voice.wait_until_quiet if voice is not None else lambda _check: None
        self._show_status("Listening… speak normally.")
        self._start_work("Test microphone",
                         partial(_test_microphone, self._microphone.currentData(), wait_until_quiet))
        self._test_timeout.start(round(_MIC_TEST_SECONDS * 1000) + 250)

    def _microphone_timed_out(self):
        if self._worker is not None:
            self._worker.stop.set()
            debug_log("Microphone test timed out", _LOG)
            self._show_status(_MIC_TIMEOUT_MESSAGE, "warning")

    def _work_progress(self, value):
        level = getattr(self.wizard(), "orb_level", None)
        if level is not None:
            level.push(value)

    def _work_stopped(self):
        self._test_timeout.stop()
        self._microphone.setEnabled(True)
        self._test.setEnabled(self._loaded_devices)
        self._quiet(False)
        self._show_status("")

    def _work_finished(self, worker):
        if worker.name == "List microphones":
            self._loaded_devices = True
            self._test.setEnabled(True)
            if worker.error is None:
                self._set_devices(worker.outcome, self._microphone.currentData())
            else:
                self._show_status("Could not list microphones. You can try the system default.", "warning")
            wizard = self.wizard()
            if wizard is not None and wizard.currentPage() is self and not self._microphone.isVisible():
                self._test.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self._work_stopped()
        if worker.stop.is_set() or isinstance(worker.error, TimeoutError):
            self._show_status(_MIC_TIMEOUT_MESSAGE, "warning")
            return
        if worker.error is None:
            if worker.outcome == _HEARD:
                self.question("I can hear you.", "Your microphone is working.")
                self._show_status("")
            else:
                self._show_status(worker.outcome)
            debug_log("Microphone test finished", _LOG)
            return
        message = str(worker.error).casefold()
        if isinstance(worker.error, PermissionError) or any(
            term in message for term in ("permission", "access denied", "access is denied", "0x80070005", "-2147024891")
        ):
            self._show_status(f"No microphone permission. Check microphone access in {_microphone_permission_place()}.",
                              "error")
        else:
            self._show_status("Could not open the microphone. Check that it is connected and available.", "error")

    def validatePage(self):
        selected = self._microphone.currentData() or ""
        if selected != self._saved_device and not self._save_settings({"voice_device": selected or None}):
            return False
        self._saved_device = selected
        return True
