"""Optional personal setup pages for the desktop wizard."""

from contextlib import contextmanager
from functools import partial
import sys
from threading import Event
from time import monotonic

from PyQt6.QtCore import QEvent, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QScrollArea, QSizePolicy,
    QVBoxLayout, QWizard,
)

from desktop_app.qt_worker import KeepAliveWorker
from desktop_app.setup_wizard import ScrollableWizardPage, _edit_config
from desktop_app.themes import line_icon, set_state, window_heading
from desktop_app.voice_panel import PREVIEW_KEYS
from jarvis import config
from jarvis.debug import debug_log
from jarvis.memory import memory_import
from jarvis.output import voice_preview
from jarvis.output.kokoro import KOKORO_DOWNLOAD_MB, KOKORO_VOICES
from jarvis.output.piper_voices import piper_voices
from jarvis.personality import effective, normalise, voice_overrides


_LOG = "setup"
_MIC_TEST_SECONDS = 5
_MIC_TIMEOUT_MESSAGE = "The microphone took too long to respond. Try again or choose a different one."
_CLOUD_MODES = {"codex": "Codex", "claude": "Claude", "api": "Custom API"}
_VOICE_SELECTION_KEYS = {"tts_engine", "tts_piper_voice", "tts_piper_model_path", "tts_kokoro_voice"}
_SAVE_ERROR = "Could not save these settings. Check that Jarvis can read and write its settings file."


def _label(text="", role="description"):
    label = QLabel(text)
    label.setObjectName(role)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _card(layout):
    frame = QFrame()
    frame.setObjectName("card")
    body = QVBoxLayout(frame)
    body.setContentsMargins(16, 12, 16, 12)
    body.setSpacing(7)
    layout.addWidget(frame)
    return body


def _field(layout, title, widget):
    label = _label(title, "heading_large")
    label.setBuddy(widget)
    widget.setAccessibleName(title)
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


def _action(text, icon):
    button = QPushButton(text)
    button.setIcon(line_icon(icon))
    button.setAutoDefault(False)
    return button


class _WorkCancelled(BaseException):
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
    def __init__(self, title, subtitle, parent=None):
        super().__init__(parent)
        self.setTitle("")
        self.setAccessibleName(title)
        self._body = QVBoxLayout()
        self._body.setContentsMargins(28, 20, 28, 20)
        self._body.setSpacing(12)
        self._body.addWidget(window_heading(title, subtitle)[0])
        self._status = _label("", "hint")
        self._status.hide()
        self._reveal_status = QTimer(self)
        self._reveal_status.setSingleShot(True)
        self._reveal_status.timeout.connect(self._scroll_to_status)
        self._worker = None
        self._storing = False
        self._blocked_buttons = []

    def _finish_layout(self):
        self._body.addWidget(self._status)
        self._body.addStretch()
        self.setLayout(self._body)

    def _show_status(self, message, tone=""):
        self._status.setText(message)
        set_state(self._status, "tone", tone)
        self._status.setVisible(bool(message))
        if message and tone:
            self._reveal_status.start(0)

    def _scroll_to_status(self):
        if self._status.isVisible():
            self.findChild(QScrollArea).ensureWidgetVisible(self._status)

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
                for key in (QWizard.WizardButton.BackButton, QWizard.WizardButton.CancelButton):
                    button = wizard.button(key)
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
        if self._worker is not None and not self._storing:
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
    cleaned = memory_import._clean_fact(fact)
    if len(cleaned) > memory_import.MAX_ITEM_CHARS:
        return (f"is too long to save ({len(cleaned)} characters, the limit is "
                f"{memory_import.MAX_ITEM_CHARS}). Shorten it")
    if not memory_import._has_content(cleaned):
        return "has nothing Jarvis can remember (passwords and keys are never saved). Change it"
    return None


class AboutYouPage(_OptionalPage):
    setup_stage: int = 2

    def __init__(self, parent=None):
        super().__init__("About you", "Give Jarvis a little context for future conversations. You can skip this.", parent)
        body = _card(self._body)
        self._name = _field(body, "What should Jarvis call you?", QLineEdit())
        body.addSpacing(4)
        self._facts = _field(body, "Anything Jarvis should know about you?", _MultilineEdit(4))
        self._facts.setPlaceholderText("Optional. One thing per line.")
        body.addWidget(_label("Jarvis saves these as memories on this PC.", "hint"))
        self._saved_facts = set()
        self._saved_name = ""
        self._pending = ()
        self._pending_name = ""
        self._finish_layout()

    def validatePage(self):
        if self._storing:
            return False
        name = self._name.text().strip()
        entries = []
        if name and name != self._saved_name:
            # Saved memories are not edited here, so a later name says that it replaces the earlier one.
            wording = "now prefers to be called" if self._saved_name else None
            entries.append((None, f"The user {wording} {name}." if wording else f"The user's name is {name}."))
        entries.extend((number, line.strip())
                       for number, line in enumerate(self._facts.toPlainText().split("\n"), 1) if line.strip())
        pending = {}
        for number, fact in entries:
            if fact not in self._saved_facts:
                pending.setdefault(fact, number)
        if not self._accept(pending):
            return False
        self._pending = tuple(pending)
        self._pending_name = name
        if not self._pending:
            return True
        self._name.setEnabled(False)
        self._facts.setEnabled(False)
        self._show_status("Saving your memories…")
        self._start_work("Save about-you memories", partial(_store_facts, self._pending), storing=True)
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
            if number is None:
                self._show_status("Your name is too long to save. Please shorten it.", "error")
                self._name.setFocus()
            else:
                self._show_status(f"Line {number} {reason}.", "error")
                # Put the cursor on that line. No selection: highlighted text is hard to read.
                cursor = QTextCursor(self._facts.document().findBlockByNumber(number - 1))
                cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
                self._facts.setTextCursor(cursor)
                self._facts.setFocus()
            debug_log("About-you answers not saved: one needs editing", _LOG)
            return False
        return True

    def _work_finished(self, worker):
        self._name.setEnabled(True)
        self._facts.setEnabled(True)
        if worker.error is not None:
            self._show_status(_memory_error(worker.error), "error")
            return
        self._saved_facts.update(self._pending)
        self._saved_name = self._pending_name or self._saved_name
        debug_log("About-you memories saved", _LOG)
        self._show_status("")
        wizard = self.wizard()
        if wizard is not None and wizard.currentPage() is self and wizard.isVisible():
            if self.nextId() >= 0:
                wizard.next()
            else:
                wizard.button(QWizard.WizardButton.FinishButton).click()


@contextmanager
def _audio_stream(factory, worker, *, deadline=None, **options):
    from jarvis.utils.audio_lock import portaudio_lock, stream_closed, stream_opened

    def check_ready():
        worker.check_cancelled()
        if deadline is not None and monotonic() >= deadline:
            raise TimeoutError

    with portaudio_lock:
        check_ready()
        stream = factory(**options)
        stream_opened(stream)
    try:
        with portaudio_lock:
            check_ready()
            stream.start()
        yield stream
    finally:
        with portaudio_lock:
            try:
                stream.close()
            finally:
                stream_closed(stream)


def _play_preview(values, worker):
    def check_download(_message):
        worker.check_cancelled()

    result = voice_preview.render_preview(values, voice_preview.SAMPLE_LINE.format(name="Jarvis"), check_download)
    worker.check_cancelled()
    import sounddevice as sd

    samples = result.samples.reshape(-1)
    offset = 0

    def output(outdata, frames, *_):
        nonlocal offset
        if worker.stop.is_set():
            raise sd.CallbackAbort
        count = min(frames, len(samples) - offset)
        outdata[:count, 0] = samples[offset:offset + count]
        outdata[count:] = 0
        offset += count
        if offset == len(samples):
            raise sd.CallbackStop

    worker.report("Playing sample…")
    with _audio_stream(sd.OutputStream, worker, samplerate=result.sample_rate, channels=1,
                       dtype="int16", callback=output) as stream:
        while stream.active and not worker.stop.wait(0.03):
            pass
    worker.check_cancelled()
    return result.note


class PersonalityPage(_OptionalPage):
    setup_stage: int = 2

    _STYLES = (
        ("butler", "Butler", "Polite, composed and dry."),
        ("friendly", "Friendly", "Warm and relaxed."),
        ("plain", "Plain", "Brief and direct."),
        ("custom", "Custom", "Describe your own style."),
    )

    def __init__(self, parent=None):
        super().__init__("Make Jarvis yours", "Choose how Jarvis talks and listen to a sample.", parent)
        self._settings = None
        self._shown_style = None
        self._initial_voice = None
        self._defaults = config.get_default_config()
        self._radios = {}
        self._group = QButtonGroup(self)
        self._responsive_columns = QHBoxLayout()
        self._responsive_columns.setSpacing(10)
        self._body.addLayout(self._responsive_columns)
        pair = None
        for index, (key, title, description) in enumerate(self._STYLES):
            if index % 2 == 0:
                pair = QHBoxLayout()
                pair.setSpacing(10)
                self._responsive_columns.addLayout(pair, 1)
            card = _card(pair)
            radio = QRadioButton(title)
            radio.setObjectName("heading_large")
            radio.setAccessibleDescription(description)
            self._group.addButton(radio)
            self._radios[key] = radio
            card.addWidget(radio)
            card.addWidget(_label(description))
            radio.toggled.connect(partial(set_state, card.parentWidget(), "selected"))
        self._radios["butler"].setChecked(True)
        self._custom_body = QFrame()
        custom = QVBoxLayout(self._custom_body)
        custom.setContentsMargins(0, 0, 0, 0)
        self._custom = _field(custom, "Describe how Jarvis should talk", _MultilineEdit(2))
        self._custom.setPlaceholderText("For example, use short sentences and a calm tone.")
        self._custom_body.hide()
        self._body.addWidget(self._custom_body)
        self._radios["custom"].toggled.connect(self._custom_body.setVisible)

        voice = _card(self._body)
        row = QHBoxLayout()
        picker = QVBoxLayout()
        self._voice = _field(picker, "Voice", QComboBox())
        self._voice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._voice.setMinimumContentsLength(14)
        row.addLayout(picker, 1)
        self._play = _action("Play", "play")
        self._play.setAccessibleName("Play")
        row.addWidget(self._play, alignment=Qt.AlignmentFlag.AlignBottom)
        voice.addLayout(row)
        self._voice_info = _label("", "hint")
        voice.addWidget(self._voice_info)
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

    def _selected_style(self):
        return next(key for key, radio in self._radios.items() if radio.isChecked())

    def _voice_values(self, style):
        paired = voice_overrides(self._settings.get("personality_voices"), style, self._defaults)
        values = {key: self._settings.get(key, self._defaults[key]) for key in PREVIEW_KEYS}
        values.update(paired)
        return values, paired

    def _style_changed(self, *_):
        if self._settings is None:
            return
        style, _ = effective(self._selected_style(), self._custom.toPlainText())
        if style == self._shown_style:
            return
        self._shown_style = style
        self._populate_voices(style)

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

    def _preview(self):
        if self._worker is not None:
            return
        values, _ = self._voice_values(self._shown_style)
        values.update(self._voice_changes())
        self._play.setEnabled(False)
        self._voice.setEnabled(False)
        self._show_status("Getting the voice ready…")
        self._start_work("Voice preview", partial(_play_preview, values))

    def _work_progress(self, value):
        self._show_status(value)

    def _work_stopped(self):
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


class BringMemoriesPage(_OptionalPage):
    setup_stage: int = 2

    def __init__(self, parent=None):
        super().__init__("Bring your memories", "Bring things another assistant knows about you, if you want to.", parent)
        self._items = []
        self._warned = None
        self._sharing = {}
        question = _card(self._body)
        question.addWidget(_label("1. Ask your other assistant", "heading_large"))
        self._prompt = _label(memory_import.EXPORT_PROMPT)
        self._prompt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        question.addWidget(self._prompt)
        self._copy = _action("Copy question", "document")
        self._copy.clicked.connect(self._copy_question)
        question.addWidget(self._copy, alignment=Qt.AlignmentFlag.AlignLeft)

        paste = _card(self._body)
        self._paste = _field(paste, "Paste the reply", _MultilineEdit(3))
        paste.itemAt(0).widget().setText("2. Paste the reply")
        paste.addWidget(_label("Paste only text you trust. The pasted text stays on this PC.", "hint"))
        self._review = _action("Review memories", "search")
        self._review.clicked.connect(self._review_memories)
        self._paste.textChanged.connect(self._paste_changed)
        self._review.setEnabled(False)
        paste.addWidget(self._review, alignment=Qt.AlignmentFlag.AlignLeft)

        self._review_panel = QFrame()
        self._review_panel.setObjectName("card")
        review = QVBoxLayout(self._review_panel)
        review.setContentsMargins(16, 12, 16, 12)
        review.addWidget(_label("3. Choose what to remember", "heading_large"))
        self._review_hint = _label()
        review.addWidget(self._review_hint)
        self._rows = QVBoxLayout()
        review.addLayout(self._rows)
        actions = QHBoxLayout()
        self._select_none = QPushButton("Select none")
        self._select_none.setAutoDefault(False)
        self._select_none.clicked.connect(self._uncheck_all)
        actions.addWidget(self._select_none)
        self._remember = _action("Remember these", "check")
        self._remember.clicked.connect(self._remember_memories)
        actions.addWidget(self._remember)
        actions.addStretch()
        review.addLayout(actions)
        self._review_panel.hide()
        self._body.addWidget(self._review_panel)

        self._sharing_panel = QFrame()
        self._sharing_panel.setObjectName("card")
        sharing = QVBoxLayout(self._sharing_panel)
        sharing.setContentsMargins(16, 12, 16, 12)
        sharing.addWidget(_label("Use memories in other reply modes", "heading_large"))
        sharing.addWidget(_label("Allowing a mode sends matching memories to its provider, "
                                 "and without permission that mode cannot use them."))
        self._already_shared = _label("", "hint")
        sharing.addWidget(self._already_shared)
        for key, name in _CLOUD_MODES.items():
            box = QCheckBox(f"Let {name} use my memories")
            self._sharing[key] = box
            sharing.addWidget(box)
        self._sharing_panel.hide()
        self._body.addWidget(self._sharing_panel)
        self._finish_layout()

    def initializePage(self):
        self._warned = None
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
        self._sharing_panel.setVisible(bool(self._enabled_modes))

    def _copy_question(self):
        QApplication.clipboard().setText(self._prompt.text())
        self._show_status("Question copied.")

    def _paste_changed(self):
        self._review.setEnabled(bool(self._paste.toPlainText().strip()))
        self._review_panel.hide()
        self._remember.setEnabled(False)

    def _review_memories(self):
        try:
            parsed = memory_import.parse_import(self._paste.toPlainText())
        except Exception as exc:
            debug_log(f"Memory review failed ({type(exc).__name__})", _LOG)
            self._show_status("Could not read the pasted reply.", "error")
            return
        self._show_status("")
        while self._rows.count():
            row = self._rows.takeAt(0).widget()
            row.hide()
            row.deleteLater()
        self._items.clear()
        previous = self._review
        for index, fact in enumerate(parsed.items, 1):
            wrapper = QFrame()
            row = QHBoxLayout(wrapper)
            row.setContentsMargins(0, 0, 0, 0)
            box = QCheckBox()
            box.setAccessibleName(f"Include memory {index}")
            box.setChecked(True)
            editor = _MultilineEdit(2)
            editor.setAccessibleName(f"Memory {index}")
            editor.setPlainText(fact)
            row.addWidget(box, alignment=Qt.AlignmentFlag.AlignTop)
            row.addWidget(editor, 1)
            self._rows.addWidget(wrapper)
            self.setTabOrder(previous, box)
            self.setTabOrder(box, editor)
            previous = editor
            self._items.append((box, editor))
            editor.textChanged.connect(self._update_review_actions)
            box.toggled.connect(self._update_review_actions)
        self.setTabOrder(previous, self._select_none)
        self.setTabOrder(self._select_none, self._remember)
        if not parsed.items:
            hint = "No memories found. Try pasting one thing per line."
        elif parsed.truncated:
            hint = "The reply was long, so only the first part is shown. Edit or untick anything you want to leave out."
        else:
            hint = "Edit or untick anything you want to leave out."
        self._review_hint.setText(hint)
        self._select_none.setVisible(bool(parsed.items))
        self._remember.setVisible(bool(parsed.items))
        self._review_panel.show()
        self._update_review_actions()
        if self._items:
            self._items[0][0].setFocus(Qt.FocusReason.OtherFocusReason)

    def _selection(self):
        return tuple(editor.toPlainText().strip() for box, editor in self._items
                     if box.isChecked() and editor.toPlainText().strip())

    def _update_review_actions(self):
        self._remember.setEnabled(not self._storing and bool(self._selection()))
        self._select_none.setEnabled(not self._storing and any(box.isChecked() for box, _ in self._items))

    def _uncheck_all(self):
        for box, _ in self._items:
            box.setChecked(False)

    def _remember_memories(self):
        facts = self._selection()
        if not facts or self._storing or not self._review_panel.isVisible():
            return
        for index, (box, editor) in enumerate(self._items, 1):
            fact = editor.toPlainText().strip()
            reason = _refusal(fact) if box.isChecked() and fact else None
            if reason is not None:
                self._show_status(f"Memory {index} {reason}, or untick it.", "error")
                editor.setFocus()
                debug_log("Reviewed memories not saved: one needs editing", _LOG)
                return
        self._paste.setEnabled(False)
        self._review.setEnabled(False)
        for box, editor in self._items:
            box.setEnabled(False)
            editor.setEnabled(False)
        self._show_status("Saving your memories…")
        self._start_work("Import reviewed memories", partial(_store_facts, facts), storing=True)
        self._update_review_actions()

    def _work_finished(self, worker):
        self._paste.setEnabled(True)
        self._review.setEnabled(True)
        for box, editor in self._items:
            box.setEnabled(True)
            editor.setEnabled(True)
        if worker.error is not None:
            self._show_status(_memory_error(worker.error), "error")
        else:
            result = worker.outcome
            self._uncheck_all()
            self._show_status(f"{result.stored} stored, {result.already_known} already known.", "success")
            debug_log("Reviewed memories imported", _LOG)
        self._update_review_actions()

    def validatePage(self):
        if self._storing:
            return False
        waiting = self._selection() if self._review_panel.isVisibleTo(self) else ()
        if waiting and waiting != self._warned:
            # One warning for this selection; Next again leaves them out.
            self._warned = waiting
            self._show_status("These memories are not saved yet. Press “Remember these” to keep them, "
                              "or press Next again to leave them out.", "warning")
            debug_log("Ticked memories are unsaved: warned before moving on", _LOG)
            return False
        return self._save_settings({
            f"{key}_share_long_term_memory": True
            for key, box in self._sharing.items() if key in self._enabled_modes and box.isChecked()
        })


class ConnectPage(_OptionalPage):
    setup_stage: int = 2

    def __init__(self, parent=None):
        super().__init__("Connect what you use", "Choose what helps you. You can come back to this in Settings.", parent)
        self._responsive_columns = QHBoxLayout()
        self._responsive_columns.setSpacing(12)
        self._body.addLayout(self._responsive_columns)
        calendar = self._connection_card(
            "Calendar and email", "calendar",
            "Ask about your next meeting or what’s in your inbox. Connect your accounts in "
            "Settings › Connections › Calendar and email.",
        )
        self._calendar_state = _label("", "hint")
        calendar.addWidget(self._calendar_state)
        music = self._connection_card(
            "Apple Music", "play",
            "Ask Jarvis to play music in the Apple Music app. Search words for songs, albums and artists go to Apple.",
        )
        self._music = QCheckBox("Enable Apple Music")
        music.addWidget(self._music)
        home = self._connection_card(
            "Smart home", "home",
            "Control connected devices on your home network. Set them up in Settings › Connections › Smart home.",
        )
        self._home_state = _label("", "hint")
        home.addWidget(self._home_state)
        self._finish_layout()

    def _connection_card(self, title, icon_name, description):
        card = _card(self._responsive_columns)
        heading = QHBoxLayout()
        icon = QLabel()
        icon.setPixmap(line_icon(icon_name, "accent_primary").pixmap(20, 20))
        heading.addWidget(icon)
        heading.addWidget(_label(title, "heading_large"), 1)
        card.addLayout(heading)
        card.addWidget(_label(description))
        return card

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


def _test_microphone(device, worker):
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
    with _audio_stream(sd.InputStream, worker, deadline=deadline, channels=1, dtype="float32",
                       callback=measure, **options):
        while (remaining := deadline - monotonic()) > 0:
            worker.report(min(100, round(level * 500)))
            if worker.stop.wait(min(0.05, remaining)):
                break
    worker.check_cancelled()
    if peak >= 0.02:
        return "Heard you."
    if peak >= 0.002:
        return "Very quiet. Try speaking closer to the microphone."
    # A blocked microphone can open and deliver only silence, so permission is named here too.
    return ("Nothing heard. Check that your microphone is connected and unmuted, and that microphone "
            f"permission is on in {_microphone_permission_place()}.")


class TryItPage(_OptionalPage):
    setup_stage: int = 3

    def __init__(self, parent=None):
        super().__init__("Try it", "Check your microphone before you start Jarvis.", parent)
        body = _card(self._body)
        self._microphone = _field(body, "Microphone", QComboBox())
        self._microphone.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._microphone.setMinimumContentsLength(14)
        self._test = _action("Test microphone", "microphone")
        self._test.clicked.connect(self._start_test)
        self._test.setEnabled(False)
        body.addWidget(self._test, alignment=Qt.AlignmentFlag.AlignLeft)
        self._level = QProgressBar()
        self._level.setAccessibleName("Microphone level")
        self._level.setTextVisible(False)
        self._level.setRange(0, 100)
        self._level.setValue(0)
        self._level.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        _field(body, "Microphone level", self._level)
        body.addWidget(_label("The test listens for up to five seconds. It only checks the sound level.", "hint"))
        tip = _card(self._body)
        tip.addWidget(_label("Once Jarvis starts", "heading_large"))
        tip.addWidget(_label("Say “Jarvis, what time is it?”"))
        self._loaded_devices = False
        self._test_timeout = QTimer(self)
        self._test_timeout.setSingleShot(True)
        self._test_timeout.timeout.connect(self._microphone_timed_out)
        self._finish_layout()

    def initializePage(self):
        settings = self._read_settings()
        saved = settings.get("voice_device")
        self._saved_device = str(saved) if saved not in (None, "", "system", "default") else ""
        self._set_devices([("", "System Default")], self._saved_device)
        self._loaded_devices = False

    def showEvent(self, event):
        super().showEvent(event)
        if not self._loaded_devices and self._worker is None:
            self._test.setEnabled(False)
            self._start_work("List microphones", _list_microphones)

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

    def _start_test(self):
        if self._worker is not None:
            return
        self._test.setEnabled(False)
        self._microphone.setEnabled(False)
        self._level.setValue(0)
        self._show_status("Listening… speak normally.")
        self._start_work("Test microphone", partial(_test_microphone, self._microphone.currentData()))
        self._test_timeout.start(round(_MIC_TEST_SECONDS * 1000) + 250)

    def _microphone_timed_out(self):
        if self._worker is not None:
            self._worker.stop.set()
            debug_log("Microphone test timed out", _LOG)
            self._level.setValue(0)
            self._show_status(_MIC_TIMEOUT_MESSAGE, "warning")

    def _work_progress(self, value):
        self._level.setValue(value)

    def _work_stopped(self):
        self._test_timeout.stop()
        self._microphone.setEnabled(True)
        self._test.setEnabled(self._loaded_devices)
        self._level.setValue(0)
        self._show_status("")

    def _work_finished(self, worker):
        if worker.name == "List microphones":
            self._loaded_devices = True
            self._test.setEnabled(True)
            if worker.error is None:
                self._set_devices(worker.outcome, self._microphone.currentData())
            else:
                self._show_status("Could not list microphones. You can try the system default.", "warning")
            return
        self._work_stopped()
        if worker.stop.is_set() or isinstance(worker.error, TimeoutError):
            self._show_status(_MIC_TIMEOUT_MESSAGE, "warning")
            return
        if worker.error is None:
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
