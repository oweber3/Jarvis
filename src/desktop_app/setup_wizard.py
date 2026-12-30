"""
Jarvis Setup Wizard

A setup wizard that checks for Ollama installation, running server, and required models.
Guides users through the setup process with automated actions where possible.
"""

from __future__ import annotations
from contextlib import contextmanager
import copy
import subprocess
import shutil
import sys
import os
import platform
import ipaddress
import webbrowser
import json
from pathlib import Path
from typing import Optional, List, Tuple, Dict
from dataclasses import dataclass
from enum import Enum, auto
from urllib.parse import urlsplit

import requests

from jarvis.credentials import store_name
from jarvis.debug import debug_log
from jarvis.config import SUPPORTED_CHAT_MODELS, DEFAULT_CHAT_MODEL, DEFAULT_FAST_MODEL
from jarvis.utils.vram import (
    detect_total_vram_mb,
    get_recommended_model_id,
    required_vram_mb,
)


def is_apple_silicon() -> bool:
    """Check if running on Apple Silicon Mac."""
    return sys.platform == "darwin" and platform.machine() == "arm64"


def check_ffmpeg_installed() -> Tuple[bool, Optional[str]]:
    """Check if FFmpeg is installed (required for MLX Whisper)."""
    ffmpeg_path = shutil.which("ffmpeg")
    if ffmpeg_path:
        return True, ffmpeg_path

    # Check common macOS paths
    macos_paths = [
        "/usr/local/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
    ]
    for path in macos_paths:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return True, path

    return False, None


def check_mlx_whisper_installed() -> bool:
    """Check if mlx-whisper is installed."""
    try:
        import mlx_whisper
        return True
    except Exception:
        return False


@dataclass
class MLXWhisperStatus:
    """Status of MLX Whisper setup."""
    is_apple_silicon: bool = False
    is_ffmpeg_installed: bool = False
    ffmpeg_path: Optional[str] = None
    is_mlx_whisper_installed: bool = False

    @property
    def is_fully_setup(self) -> bool:
        """Check if MLX Whisper is fully set up."""
        if not self.is_apple_silicon:
            return True  # Not applicable on non-Apple Silicon
        return self.is_ffmpeg_installed and self.is_mlx_whisper_installed


def check_mlx_whisper_status() -> MLXWhisperStatus:
    """Check MLX Whisper setup status."""
    status = MLXWhisperStatus()
    status.is_apple_silicon = is_apple_silicon()

    if status.is_apple_silicon:
        status.is_ffmpeg_installed, status.ffmpeg_path = check_ffmpeg_installed()
        status.is_mlx_whisper_installed = check_mlx_whisper_installed()

    return status


# Import config early (no PyQt6 dependency) - needed for detection functions
from jarvis.config import load_settings, get_default_config, default_config_path


class SetupStatus(Enum):
    """Status of a setup check."""
    PENDING = auto()
    CHECKING = auto()
    SUCCESS = auto()
    FAILED = auto()
    INSTALLING = auto()


@dataclass
class OllamaStatus:
    """Current status of Ollama setup."""
    is_cli_installed: bool = False
    cli_path: Optional[str] = None
    is_server_running: bool = False
    server_version: Optional[str] = None
    installed_models: List[str] = None
    missing_models: List[str] = None

    def __post_init__(self):
        if self.installed_models is None:
            self.installed_models = []
        if self.missing_models is None:
            self.missing_models = []

    @property
    def is_fully_setup(self) -> bool:
        """Check if Ollama is fully set up and ready."""
        return (
            self.is_cli_installed
            and self.is_server_running
            and len(self.missing_models) == 0
        )


def check_ollama_cli() -> Tuple[bool, Optional[str]]:
    """
    Check if Ollama CLI is installed.
    Returns (is_installed, path_to_ollama).
    """
    # Check common installation paths
    ollama_path = shutil.which("ollama")
    if ollama_path:
        return True, ollama_path

    # Check macOS-specific paths
    macos_paths = [
        "/usr/local/bin/ollama",
        "/opt/homebrew/bin/ollama",
        os.path.expanduser("~/bin/ollama"),
    ]

    for path in macos_paths:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return True, path

    # Check Windows paths
    if sys.platform == "win32":
        windows_paths = [
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe"),
            os.path.join(os.environ.get("PROGRAMFILES", ""), "Ollama", "ollama.exe"),
        ]
        for path in windows_paths:
            if os.path.isfile(path):
                return True, path

    return False, None


def check_ollama_server(timeout: float = 5.0) -> Tuple[bool, Optional[str]]:
    """
    Check if Ollama server is running.
    Returns (is_running, version).
    """
    try:
        cfg = load_settings()
        base_url = cfg.ollama_base_url
    except Exception:
        base_url = "http://127.0.0.1:11434"

    from jarvis.llm import check_version
    return check_version(base_url, timeout=timeout)


def get_required_models() -> List[str]:
    """Get the Ollama models that must be present locally, given the active
    providers.

    Only models that actually run on Ollama are required:
    - Chat model + intent-judge model — when the chat provider is Ollama
      (both run through the chat backend). Skipped for an OpenAI-compatible
      chat provider, where those are remote model names, not Ollama pulls.
    - Embedding model — when the effective embedding provider is Ollama
      (covers the advanced split where chat is remote but embeddings are
      local). Skipped when embeddings are remote.

    A pure OpenAI-compatible setup therefore requires nothing locally.
    """
    try:
        cfg = load_settings()
        llm_provider = getattr(cfg, "llm_provider", "ollama") or "ollama"
        embed_provider = getattr(cfg, "embedding_provider", "") or llm_provider
        models = []

        # Chat model runs on the chat provider's backend.
        if llm_provider != "openai_compatible":
            if cfg.ollama_chat_model:
                models.append(cfg.ollama_chat_model)

        # Embedding model runs on the embedding provider's backend.
        if embed_provider != "openai_compatible":
            if cfg.ollama_embed_model and cfg.ollama_embed_model not in models:
                models.append(cfg.ollama_embed_model)

        # The fast model powers voice intent classification and the other
        # real-time passes, but is only an Ollama pull when the chat
        # provider is Ollama (config load resolves it per provider).
        if llm_provider != "openai_compatible":
            fast_model = getattr(cfg, "fast_model", DEFAULT_FAST_MODEL)
            if fast_model and fast_model not in models:
                models.append(fast_model)

        return models
    except Exception:
        # Default models if config can't be loaded
        defaults = [DEFAULT_CHAT_MODEL, "nomic-embed-text"]
        if DEFAULT_FAST_MODEL not in defaults:
            defaults.append(DEFAULT_FAST_MODEL)
        return defaults


def resolve_ollama_path() -> str:
    """Resolve the ollama CLI path for subprocess invocation.

    PATH first, then platform-specific install locations via check_ollama_cli,
    then a literal "ollama" as last resort. Frozen .app launches on macOS get
    a sanitised PATH that excludes /usr/local/bin and /opt/homebrew/bin, so
    shutil.which alone is not enough.
    """
    path = shutil.which("ollama")
    if path:
        return path
    _, resolved = check_ollama_cli()
    return resolved or "ollama"


def check_installed_models(ollama_path: Optional[str] = None) -> List[str]:
    """
    Get list of installed Ollama models.
    Returns list of model names.
    """
    if ollama_path is None:
        ollama_path = resolve_ollama_path()

    try:
        # Hide console window on Windows
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0

        result = subprocess.run(
            [ollama_path, "list"],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=30,
            creationflags=creationflags
        )

        if result.returncode != 0:
            return []

        # Parse output - format is "NAME ID SIZE MODIFIED"
        lines = result.stdout.strip().split("\n")
        models = []

        for line in lines[1:]:  # Skip header
            if line.strip():
                parts = line.split()
                if parts:
                    # Model name is the first column, may include :tag
                    model_name = parts[0]
                    models.append(model_name)

        return models
    except Exception:
        return []


def check_ollama_status() -> OllamaStatus:
    """Perform a complete check of Ollama status."""
    status = OllamaStatus()

    # Check CLI
    is_installed, cli_path = check_ollama_cli()
    status.is_cli_installed = is_installed
    status.cli_path = cli_path

    # Check server
    is_running, version = check_ollama_server()
    status.is_server_running = is_running
    status.server_version = version

    # Check models (only if CLI is installed AND server is running)
    # Running 'ollama list' when server isn't running causes it to hang
    if is_installed and is_running:
        required = get_required_models()
        installed = check_installed_models(cli_path)

        # Normalize model names (remove :latest suffix for comparison)
        def normalize_model(name: str) -> str:
            return name[:-len(":latest")] if name.endswith(":latest") else name

        installed_normalized = {normalize_model(m) for m in installed}

        status.installed_models = installed
        status.missing_models = [
            m for m in required
            if normalize_model(m) not in installed_normalized and m not in installed
        ]
    else:
        status.missing_models = get_required_models()

    return status


def should_show_setup_wizard(force_server_check: bool = False) -> bool:
    """
    Check if the setup wizard should be shown.

    Returns True only if user intervention is needed:
    - CLI not installed (user must install Ollama)
    - Models missing (user must download models)
    - Server unreachable after auto-start already failed (force_server_check)

    Does NOT return True just because server isn't running,
    since the app can auto-start the server if CLI is installed.
    Pass ``force_server_check=True`` after auto-start has already been
    attempted and failed to re-evaluate the unreachable-server case.
    """
    # An OpenAI-compatible user has opted out of the local Ollama stack,
    # so the Ollama-centric prerequisites don't apply — never auto-show.
    # (The wizard is available under Help in the tray to switch back.)
    try:
        cfg = load_settings()
        if getattr(cfg, "llm_provider", "ollama") == "openai_compatible":
            return False
    except Exception:
        pass

    status = check_ollama_status()

    # If CLI not installed, user needs to install Ollama
    if not status.is_cli_installed:
        return True

    # If server is running and models are missing, user needs to download them
    if status.is_server_running and len(status.missing_models) > 0:
        return True

    # If auto-start already failed and server is still unreachable,
    # the user needs to intervene to diagnose the problem.
    if force_server_check and not status.is_server_running:
        return True

    # If CLI is installed but server not running, we can start it ourselves
    # No need for wizard in this case
    return False


def first_setup_pending() -> bool:
    """Whether first-time setup on this computer has not been finished or left yet."""
    from jarvis.config import read_config_file
    return read_config_file().get("first_setup_pending") is True


def finish_first_setup() -> None:
    """Stop offering first-time setup at launch. A failed save only means it is offered again."""
    if not first_setup_pending():
        return
    from jarvis.config import update_config_values
    saved = update_config_values({"first_setup_pending": False})
    debug_log(f"first-time setup {'done' if saved else 'could not be recorded as done'}", "setup")


def _uses_openai_compatible() -> bool:
    from jarvis.config import default_config_path, _load_json
    return _load_json(default_config_path()).get("llm_provider") == "openai_compatible"


def check_cloud_mode(mode: str) -> Optional[str]:
    """Whether the CLI behind a cloud reply mode ("claude" or "codex") is installed and signed in.

    Runs the bridge's own sign-in check (``check_sign_in`` in its ``lifecycle`` module): None when
    ready, else its failure reason. No session or turn starts and no request content is sent.
    """
    if mode == "claude":
        from jarvis.claude_bridge.lifecycle import check_sign_in
    else:
        from jarvis.codex_bridge.lifecycle import check_sign_in
    return check_sign_in(load_settings())


# --- PyQt6 UI components below ---
# These imports are wrapped to avoid import errors when only detection functions are needed
# (e.g., on headless CI systems where system Qt libraries may be missing)

import sys as _sys

try:
    from PyQt6.QtWidgets import (
        QApplication, QWizard, QWizardPage, QVBoxLayout, QHBoxLayout,
        QLabel, QPushButton, QProgressBar, QTextEdit, QWidget, QFrame,
        QSizePolicy, QScrollArea, QLineEdit, QSlider, QComboBox, QCheckBox,
        QDoubleSpinBox, QMessageBox,
        QRadioButton, QButtonGroup, QStackedWidget, QGridLayout, QGraphicsOpacityEffect,
        QStyle, QStyleOptionSlider
    )
    from PyQt6.QtCore import (
        Qt, QTimer, pyqtSignal, QThread, QObject, QEvent, QSize, QSignalBlocker, QRect, QPoint,
        QVariantAnimation, QPropertyAnimation, QAbstractAnimation, QEasingCurve,
    )
    from PyQt6.QtGui import QFont, QColor, QPalette, QPixmap, QPainter

    from desktop_app.qt_worker import KeepAliveWorker
    from desktop_app.themes import HUD_COLORS, line_icon, link, set_role, set_state, apply_theme
    from desktop_app.mcp_catalogue import get_wizard_entries, MCPEntry
    from desktop_app import node_setup, orb_widget, setup_voice
    from desktop_app.orb_light import OrbState
    from desktop_app.setup_look import (
        ORB_SIZES, SHORT_WINDOW, Footer, OrbStage, ProgressDots, ScrollableWizardPage, TopBar, text_label,
    )
    from desktop_app.themes import setup_accent, setup_stylesheet

    # Import location utilities with crash protection for Windows native modules
    try:
        from jarvis.utils.location import (
            get_location_info,
            get_location_context,
            is_location_available,
            _get_database_path,
            _is_private_ip,
            _is_cgnat_ip,
            GEOIP2_AVAILABLE,
        )
    except Exception as e:
        if _sys.platform == 'win32':
            print(f"  ⚠️  Location utilities import failed: {e}", flush=True)
        # Provide stubs so the wizard can still run without location features
        get_location_info = lambda *a, **k: {}
        get_location_context = lambda *a, **k: "Location: Unknown"
        is_location_available = lambda: False
        _get_database_path = lambda: None
        _is_private_ip = lambda ip: True
        _is_cgnat_ip = lambda ip: False
        GEOIP2_AVAILABLE = False

    _PYQT6_AVAILABLE = True
except ImportError:
    _PYQT6_AVAILABLE = False
    # Define stubs so module can be imported for detection functions only
    # These stubs allow the class definitions to parse without errors
    QThread = object
    QWizard = object
    QWizardPage = object
    QWidget = object
    QFrame = object
    Qt = None
    QTimer = None
    QObject = None
    KeepAliveWorker = object
    ScrollableWizardPage = object

    def pyqtSignal(*args, **kwargs):
        """Stub for pyqtSignal when PyQt6 is not available."""
        return None

    # Stub location utilities
    get_location_info = lambda *a, **k: {}
    get_location_context = lambda *a, **k: "Location: Unknown"
    is_location_available = lambda: False
    _get_database_path = lambda: None
    _is_private_ip = lambda ip: True
    _is_cgnat_ip = lambda ip: False
    GEOIP2_AVAILABLE = False


class StatusCheckWorker(KeepAliveWorker):
    """Worker thread for checking Ollama status."""
    status_ready = pyqtSignal(OllamaStatus)

    def run(self):
        try:
            status = check_ollama_status()
        except Exception as exc:
            # The wizard waits for this answer: a failed check reads as nothing ready yet.
            debug_log(f"Ollama status check failed ({type(exc).__name__})", "setup")
            status = OllamaStatus()
        self.status_ready.emit(status)


class CommandWorker(KeepAliveWorker):
    """Worker thread for running commands."""
    output = pyqtSignal(str)
    completed = pyqtSignal(bool, str)

    def __init__(self, command: List[str], parent=None):
        super().__init__(parent)
        self.command = command

    def run(self):
        try:
            # Use UTF-8 encoding with error replacement for cross-platform compatibility
            # Windows defaults to cp1252 which can't handle Ollama's UTF-8 output
            # Hide console window on Windows
            creationflags = 0
            if sys.platform == 'win32':
                creationflags = subprocess.CREATE_NO_WINDOW

            process = subprocess.Popen(
                self.command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                errors='replace',
                bufsize=1,
                creationflags=creationflags
            )

            for line in iter(process.stdout.readline, ""):
                if line:
                    self.output.emit(line.rstrip())

            process.wait()

            if process.returncode == 0:
                self.completed.emit(True, "Command completed successfully")
            else:
                self.completed.emit(False, f"Command failed with exit code {process.returncode}")
        except Exception as e:
            self.completed.emit(False, f"Error: {str(e)}")


@contextmanager
def _edit_config(path):
    """Hold the writer lock from the strict read through the atomic save.

    The file is written only when the edit changes something.
    """
    from jarvis.config import _config_lock, _read_json_object, _save_json

    with _config_lock(path):
        config = _read_json_object(path)
        original = copy.deepcopy(config)
        yield config
        if config != original and not _save_json(path, config):
            raise OSError("Could not save config.json")


def _set_if_changed(config, key, value):
    """Write a page's choice only when it differs from the setting already in effect."""
    if value != config.get(key, get_default_config()[key]):
        config[key] = value


def _choice_card(radio, description):
    """A card holding one of a set of choices, highlighted while it is chosen."""
    card = QFrame()
    card.setObjectName("card")
    card_layout = QVBoxLayout(card)
    card_layout.setContentsMargins(16, 14, 16, 14)
    card_layout.setSpacing(6)
    radio.setObjectName("heading_large")
    radio.setAccessibleDescription(description)
    card_layout.addWidget(radio)
    label = QLabel(description)
    label.setWordWrap(True)
    label.setObjectName("description")
    card_layout.addWidget(label)
    card_layout.addStretch()
    radio.toggled.connect(lambda checked: set_state(card, "selected", checked))
    set_state(card, "selected", radio.isChecked())
    return card


def _save_failed(page):
    QMessageBox.warning(page, "Settings not saved",
                        "Could not save config.json. Check that it is readable, valid and writable.")
    return False


_DOT_LABELS = {
    "setup": "Setting up", "name": "Your name", "style": "How Jarvis talks", "memories": "Memories",
    "connect": "Connections", "mic": "Microphone",
}
_GLIDE_MS = 320
_FADE_MS = 180


def _saved_settings() -> dict:
    from jarvis.config import read_config_file
    try:
        return read_config_file()
    except (OSError, ValueError, RecursionError):
        debug_log("settings unreadable while setting up", "setup")
        return {}


class SetupWizard(QWizard):
    """Meeting Jarvis: one orb, one question at a time (``setup_wizard.spec.md``)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("setupWindow")
        self.setWindowTitle("Jarvis Setup")
        self.setWizardStyle(QWizard.WizardStyle.ClassicStyle)
        # Everything is saved by the last page, so it offers only Back and Start Jarvis.
        self.setOption(QWizard.WizardOption.NoCancelButtonOnLastPage)
        self.setOption(QWizard.WizardOption.NoBackButtonOnStartPage)
        available = self.screen().availableGeometry()
        self.setMinimumSize(min(700, available.width() - 40),
                            min(500, available.height() - 80))
        self.resize(min(960, available.width() - 40),
                    min(780, available.height() - 80))
        self._apply_theme()

        # The personal pages build on this module, so they are loaded once it is complete.
        from desktop_app import meet_pages

        # Add pages and store their IDs
        self.start_page = StartPage(self)
        self.welcome_page = WelcomePage(self)
        self.provider_choice_page = ProviderChoicePage(self)
        self.openai_compat_page = OpenAICompatiblePage(self)
        self.ollama_install_page = OllamaInstallPage(self)
        self.ollama_server_page = OllamaServerPage(self)
        self.models_page = ModelsPage(self)
        self.cloud_modes_page = CloudModesPage(self)
        self.mlx_whisper_page = WhisperSetupPage(self)
        self.dictation_page = DictationPage(self)
        self.mcp_page = MCPPage(self)
        self.search_providers_page = SearchProvidersPage(self)
        self.location_page = LocationPage(self)
        self.name_page = meet_pages.NamePage(self)
        self.about_you_page = meet_pages.AboutYouPage(self)
        self.personality_page = meet_pages.PersonalityPage(self)
        self.bring_memories_page = meet_pages.BringMemoriesPage(self)
        self.connect_page = meet_pages.ConnectPage(self)
        self.try_it_page = meet_pages.TryItPage(self)
        self.complete_page = CompletePage(self)

        # A page without its own nextId leads to the one added after it.
        self.start_page_id = self.addPage(self.start_page)
        self.welcome_page_id = self.addPage(self.welcome_page)
        self.mlx_whisper_page_id = self.addPage(self.mlx_whisper_page)
        self.provider_choice_page_id = self.addPage(self.provider_choice_page)
        self.openai_compat_page_id = self.addPage(self.openai_compat_page)
        self.ollama_install_page_id = self.addPage(self.ollama_install_page)
        self.ollama_server_page_id = self.addPage(self.ollama_server_page)
        self.models_page_id = self.addPage(self.models_page)
        self.cloud_modes_page_id = self.addPage(self.cloud_modes_page)
        self.dictation_page_id = self.addPage(self.dictation_page)
        self.mcp_page_id = self.addPage(self.mcp_page)
        self.search_providers_page_id = self.addPage(self.search_providers_page)
        self.location_page_id = self.addPage(self.location_page)
        self.name_page_id = self.addPage(self.name_page)
        self.about_you_page_id = self.addPage(self.about_you_page)
        self.personality_page_id = self.addPage(self.personality_page)
        self.bring_memories_page_id = self.addPage(self.bring_memories_page)
        self.connect_page_id = self.addPage(self.connect_page)
        self.try_it_page_id = self.addPage(self.try_it_page)
        self.complete_page_id = self.addPage(self.complete_page)

        self.setStartId(self.start_page_id)

        # Store status for sharing between pages
        self.ollama_status: Optional[OllamaStatus] = None
        self.mlx_whisper_status: Optional[MLXWhisperStatus] = None
        self._location_working: Optional[bool] = None

        self._build_frame()

    # The shared frame: the bars, the orb and the voice.

    def _build_frame(self):
        self._skipping = False
        self._orb_state = OrbState.IDLE
        self._body_widget = None
        self._watched = set()
        self._glide_from = None
        self._fading = None

        self.orb_level = orb_widget.AudioLevelSource()
        self.orb = orb_widget.OrbWidget(audio_source=self.orb_level)
        self.orb.set_state_override(self._orb_state)
        self.top_bar = TopBar(self)
        self.footer = Footer(self)
        self.stage = OrbStage(self, self.orb, self.orb_level)

        muted = _saved_settings().get("tts_enabled") is False or setup_voice.screen_reader_active()
        self.voice = setup_voice.SetupVoice(self.orb_level.push, muted=muted, parent=self)
        self.voice.changed.connect(self._refresh_orb)

        self.mute_button = QPushButton()
        self.mute_button.setObjectName("setupIcon")
        self.mute_button.setCheckable(True)
        self.mute_button.setChecked(muted)
        self.mute_button.setAccessibleName("Mute Jarvis's voice")
        self.mute_button.setIconSize(QSize(20, 20))
        self.mute_button.setAutoDefault(False)
        self.mute_button.toggled.connect(self._set_muted)
        self.skip_button = QPushButton("Skip")
        self.skip_button.setObjectName("setupQuiet")
        self.skip_button.setAutoDefault(False)
        self.skip_button.clicked.connect(self._skip)
        self.dots = ProgressDots()

        buttons = QWizard.WizardButton
        for which, text in ((buttons.NextButton, "Next"), (buttons.BackButton, "Back"),
                            (buttons.FinishButton, "Start Jarvis"), (buttons.CancelButton, "Exit")):
            self.setButtonText(which, text)
        self.setButtonLayout([buttons.CancelButton, buttons.BackButton, buttons.NextButton, buttons.FinishButton])
        # Back first steps back within a page that has steps, so it replaces the wizard's own handling.
        self.button(buttons.BackButton).clicked.disconnect()
        self.button(buttons.BackButton).clicked.connect(self._go_back)
        for which, name in ((buttons.NextButton, "setupNext"), (buttons.FinishButton, "setupNext"),
                            (buttons.BackButton, "setupQuiet"), (buttons.CancelButton, "setupQuiet")):
            self.button(which).setObjectName(name)
            self.button(which).clicked.connect(self.voice.stop)
        self.top_bar.left_row.addWidget(self.button(buttons.BackButton))
        self.top_bar.left_row.addStretch()
        self.top_bar.right_row.addWidget(self.mute_button)
        self.top_bar.right_row.addWidget(self.button(buttons.CancelButton))
        self.footer.left_row.addWidget(self.skip_button)
        self.footer.left_row.addStretch()
        self.footer.middle.addWidget(self.dots)
        for which in (buttons.NextButton, buttons.FinishButton):
            self.footer.right_row.addWidget(self.button(which))
        for button in (*(self.button(which) for which in (buttons.BackButton, buttons.CancelButton)),
                       self.button(buttons.NextButton), self.button(buttons.FinishButton)):
            button.setStyle(button.style())  # the object name chooses its rules

        self._glide = QVariantAnimation(self)
        self._glide.setStartValue(0.0)
        self._glide.setEndValue(1.0)
        self._glide.setDuration(_GLIDE_MS)
        self._glide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._glide.valueChanged.connect(self._place_orb)
        self._activity = QTimer(self)
        self._activity.setInterval(120)
        self._activity.timeout.connect(self._refresh_orb)

        orb_widget.orb_colour().changed.connect(self._apply_theme)
        self.currentIdChanged.connect(self._on_page_changed)
        self._apply_theme()

    def _apply_theme(self):
        """The shared Jarvis theme with the setup window's rules in the chosen orb colour."""
        colour = orb_widget.orb_colour().name
        apply_theme(self, setup_stylesheet(colour))
        if hasattr(self, "dots"):
            self.dots.accent = setup_accent(colour, HUD_COLORS)
            self.dots.update()
            self.stage.orb_name = colour
            self.stage.update()
            self._show_mute()

    def _show_mute(self):
        self.mute_button.setIcon(line_icon("muted" if self.voice.muted else "volume", "text_muted"))
        self.mute_button.setToolTip("Unmute" if self.voice.muted else "Mute")

    def refresh_appearance(self, _previous):
        self._apply_theme()

    def _set_muted(self, muted):
        self.voice.set_muted(muted)
        self._show_mute()
        if not muted:
            self.speak()

    def speak(self):
        """Say the current page's question, in the voice being chosen or the configured one."""
        page = self.currentPage()
        if page is None or not self.isVisible() or self.voice.muted:
            return
        chosen = getattr(page, "voice_values", None)
        values = (chosen() if chosen else None) or setup_voice.configured_voice_values(_saved_settings())
        self.voice.say(page.spoken_question(), values)

    def announce(self):
        """The current page shows a question, either newly opened or a new step within it."""
        page = self.currentPage()
        if page is None:
            return
        self.voice.stop()
        self._show_dots(page)
        self.skip_button.setVisible(page.skippable)
        QTimer.singleShot(0, self._arrive)

    def _arrive(self):
        page = self.currentPage()
        if page is None or not self.isVisible():
            return
        self._place_orb()
        target = page.first_focus()
        if target is None or not target.isVisible() or not target.isEnabled():
            # Qt would hand the keyboard to Back or Skip, where Enter would press them.
            target = self
        target.setFocus(Qt.FocusReason.TabFocusReason)
        self.speak()
        self._refresh_orb()

    def _on_page_changed(self, page_id):
        page = self.page(page_id)
        if page is None:
            return
        if page is self.start_page and not page.recommended_chosen():
            page.choose(recommended=True)  # coming back offers the recommended route again
        self._end_fade()
        self._glide.stop()
        self._glide_from = self.stage.geometry() if self.stage.width() > 0 else None
        self._place_buttons(page)
        # The orb's slot moves when anything round it does: the page scrolling or the column re-centring.
        for watched in (page.scroll.widget(), page.column, page.orb_slot):
            if watched not in self._watched:
                self._watched.add(watched)
                watched.installEventFilter(self)
        self._size_orb(page)
        self.stage.set_rings(page.rings)
        self._arrange()
        if self.isVisible() and self._glide_from is not None and not orb_widget.prefers_reduced_motion():
            self._glide.start()
            self._fade_in(page)
        else:
            self._glide_from = None
        self.announce()

    def _place_buttons(self, page):
        """The first page shows its main button among its content; the others in the footer."""
        button = self.button(QWizard.WizardButton.NextButton)
        row = self.start_page.actions if page is self.start_page else self.footer.right_row
        if row.indexOf(button) < 0:
            row.insertWidget(1, button)
        button.setVisible(page is not self.complete_page)
        chain = [self.skip_button, button, self.button(QWizard.WizardButton.FinishButton),
                 self.button(QWizard.WizardButton.BackButton), self.mute_button,
                 self.button(QWizard.WizardButton.CancelButton)]
        for first, second in zip(chain, chain[1:]):
            QWidget.setTabOrder(first, second)

    def _show_dots(self, page):
        if page.dot is None:
            self.dots.hide()
            return
        steps = ["name", "style", "memories", "connect", "mic"]
        if any(self.page(page_id).dot == "setup" for page_id in [*self.visitedIds(), self.currentId()]):
            steps.insert(0, "setup")
        self.dots.show_steps([_DOT_LABELS[step] for step in steps], steps.index(page.dot))
        self.dots.show()

    def _fade_in(self, page):
        effect = QGraphicsOpacityEffect(page)
        page.setGraphicsEffect(effect)
        fade = QPropertyAnimation(effect, b"opacity", effect)
        fade.setDuration(_FADE_MS)
        fade.setStartValue(0.0)
        fade.setEndValue(1.0)
        fade.finished.connect(self._end_fade)
        self._fading = page
        fade.start()

    def _end_fade(self):
        page, self._fading = self._fading, None
        if page is not None:
            page.setGraphicsEffect(None)

    def _size_orb(self, page):
        side = ORB_SIZES[page.orb_size]
        if self.height() < SHORT_WINDOW:
            side = round(side * 0.72)
        page.set_orb_size(side)

    def _place_orb(self, *_):
        page = self.currentPage()
        if page is None or page.scroll is None:
            return
        slot = page.orb_slot
        target = QRect(slot.mapTo(self, QPoint()), slot.size())
        viewport = page.scroll.viewport()
        area = QRect(viewport.mapTo(self, QPoint()), viewport.size())
        progress = self._glide.currentValue() if self._glide.state() == QAbstractAnimation.State.Running else None
        if progress is not None and self._glide_from is not None:
            start = self._glide_from
            target = QRect(*(round(a + (b - a) * progress) for a, b in zip(
                (start.x(), start.y(), start.width(), start.height()),
                (target.x(), target.y(), target.width(), target.height()))))
            area = self.rect()
        self.stage.place(target, area)

    def _body(self):
        """The wizard's own page area, which is placed between the two bars."""
        if self._body_widget is None:
            self._body_widget = next(
                (child for child in self.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly)
                 if child.findChild(QGridLayout) is not None and child not in (self.top_bar, self.footer)), None)
            if self._body_widget is not None and self._body_widget.layout() is not None:
                self._body_widget.layout().setContentsMargins(0, 0, 0, 0)
        return self._body_widget

    def _arrange(self):
        if not hasattr(self, "footer"):
            return
        width, height = self.width(), self.height()
        top, bottom = self.top_bar.height(), self.footer.height()
        self.top_bar.setGeometry(0, 0, width, top)
        self.footer.setGeometry(0, height - bottom, width, bottom)
        body = self._body()
        if body is not None:
            body.setGeometry(0, top, width, height - top - bottom)
            body.layout().activate()
            # The only childless widget there is the wizard's own rule above its buttons; the footer needs none.
            for line in body.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
                if not line.children():
                    line.setFixedHeight(0)
        for widget in (self.top_bar, self.footer, self.stage):
            widget.raise_()
        self._place_orb()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        page = self.currentPage()
        if page is not None and hasattr(self, "stage"):
            self._size_orb(page)
        self._arrange()

    def event(self, event):
        result = super().event(event)
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.Show):
            self._arrange()
        return result

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Move, QEvent.Type.Resize):
            self._place_orb()
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        self._activity.start()
        self.announce()

    def hideEvent(self, event):
        self._activity.stop()
        self.voice.stop()
        super().hideEvent(event)

    def _refresh_orb(self):
        page = self.currentPage()
        activity = page.orb_activity() if page is not None else None
        if activity != OrbState.LISTENING and self.voice.is_speaking():
            activity = OrbState.SPEAKING
        state = activity or OrbState.IDLE
        if state != self._orb_state:
            self._orb_state = state
            self.orb.set_state_override(state)

    def _go_back(self):
        step_back = getattr(self.currentPage(), "step_back", None)
        if step_back is None or not step_back():
            self.back()

    def _skip(self):
        """Move on without saving anything from this page. A save under way is never interrupted."""
        page = self.currentPage()
        if page is None or not page.skippable or getattr(page, "_storing", False):
            return
        self.voice.stop()
        if page.skip():
            return
        debug_log(f"setup page skipped ({type(page).__name__})", "setup")
        self._skipping = True
        try:
            self.next()
        finally:
            self._skipping = False

    def validateCurrentPage(self):
        return True if self._skipping else super().validateCurrentPage()

    def focusNextPrevChild(self, forwards):
        focused = self.focusWidget()
        if focused is not None:
            if not focused.isEnabled():
                # A control disabled while focused would hand the keyboard to Back or Skip.
                self.setFocus(Qt.FocusReason.OtherFocusReason)
                return True
            body = getattr(self, "_body_widget", None)
            if body is not None and body.isHidden() and body.isAncestorOf(focused):
                # QWizard hides its whole page area for a moment to redraw it; the keyboard stays put.
                return True
        return super().focusNextPrevChild(forwards)

    # Routes.

    def ollama_entry_page_id(self) -> int:
        """First Ollama-flow page to show, based on detection status:
        install (CLI missing) → server (not running) → models. Shared by the
        provider-choice page so the Ollama branch lands on the right step."""
        status = self.ollama_status
        if status is None or not status.is_cli_installed:
            return self.ollama_install_page_id
        if not status.is_server_running:
            return self.ollama_server_page_id
        return self.models_page_id

    @property
    def recommended(self) -> bool:
        """Whether the technical part is limited to what this computer still needs."""
        return self.start_page.recommended_chosen()

    def recommended_page_after(self, current: int) -> int:
        """The next unmet requirement on the recommended route, else the first personal page."""
        if not _uses_openai_compatible():
            status = self.ollama_status
            steps = (
                (self.ollama_install_page_id, status is None or not status.is_cli_installed),
                (self.ollama_server_page_id, status is None or not status.is_server_running),
                (self.models_page_id, status is None or bool(status.missing_models)),
            )
            ids = [page_id for page_id, _ in steps]
            done = ids.index(current) + 1 if current in ids else 0
            for page_id, unmet in steps[done:]:
                if unmet:
                    return page_id
        return self.name_page_id

    def done(self, result: int):
        self.voice.shutdown()
        if result == QWizard.DialogCode.Accepted:
            finish_first_setup()
        super().done(result)

    def is_location_working(self) -> bool:
        """Check if location detection is working (cached)."""
        if self._location_working is None:
            try:
                cfg = load_settings()
                # If location is disabled, treat as "working" so we skip the page
                if not getattr(cfg, 'location_enabled', True):
                    self._location_working = True
                else:
                    context = get_location_context(
                        config_ip=cfg.location_ip_address,
                        auto_detect=cfg.location_auto_detect,
                        resolve_cgnat_public_ip=cfg.location_cgnat_resolve_public_ip,
                    )
                    self._location_working = context != "Location: Unknown"
            except Exception:
                self._location_working = False
        return self._location_working


class StartPage(ScrollableWizardPage):
    """The first page: hello, and one button to get started."""

    orb_size = "large"
    column_width = 520
    dot = None
    skippable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        self._checking: Optional[StatusCheckWorker] = None
        self._recommended = True
        self.setButtonText(QWizard.WizardButton.NextButton, "Get started")
        self.question("Hello, I'm Jarvis.", "Let's get to know each other. It takes about two minutes.")

        layout = QVBoxLayout()
        layout.setSpacing(12)
        self.actions = QHBoxLayout()  # holds the wizard's main button while this page is open
        self.actions.addStretch()
        self.actions.addStretch()
        layout.addLayout(self.actions)
        self._status = text_label("Checking this computer…", "hint", centred=True)
        self._status.hide()
        layout.addWidget(self._status)
        self._everything = QPushButton("I'd rather choose every setting")
        self._everything.setObjectName("setupQuiet")
        self._everything.setAutoDefault(False)
        self._everything.clicked.connect(self._choose_everything)
        layout.addWidget(self._everything, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.setLayout(layout)

    def recommended_chosen(self) -> bool:
        return self._recommended

    def choose(self, *, recommended: bool):
        self._recommended = recommended
        self.completeChanged.emit()

    def _choose_everything(self):
        self.choose(recommended=False)
        self.wizard().next()

    def orb_activity(self):
        return OrbState.THINKING if self._checking is not None else None

    def showEvent(self, event):
        super().showEvent(event)
        wizard = self.wizard()
        if (self._checking is None and isinstance(wizard, SetupWizard)
                and wizard.ollama_status is None and not _uses_openai_compatible()):
            self._checking = StatusCheckWorker()
            self._checking.status_ready.connect(self._on_checked)
            self._status.show()
            self._checking.start()
            # Inside the guard: the wizard re-shows the page when its completeness changes.
            self.completeChanged.emit()

    def _on_checked(self, status: OllamaStatus):
        self._checking = None
        self._status.hide()
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            wizard.ollama_status = status
        self.completeChanged.emit()
        if isinstance(wizard, SetupWizard) and wizard.currentPage() is self:
            self.first_focus().setFocus(Qt.FocusReason.OtherFocusReason)

    def isComplete(self) -> bool:
        # The recommended route depends on what the check finds.
        return not (self.recommended_chosen() and self._checking is not None)

    def nextId(self) -> int:
        wizard = self.wizard()
        if not isinstance(wizard, SetupWizard):
            return super().nextId()
        if not self.recommended_chosen():
            return wizard.mlx_whisper_page_id
        return wizard.recommended_page_after(wizard.start_page_id)


class _OllamaStepPage(ScrollableWizardPage):
    """An Ollama requirement. The recommended route checks again once it is met."""

    _rechecking = False

    def _recheck_for_recommended(self):
        wizard = self.wizard()
        if self._rechecking or not (isinstance(wizard, SetupWizard) and wizard.recommended):
            return
        self._rechecking = True
        self._recheck_worker = StatusCheckWorker()
        self._recheck_worker.status_ready.connect(self._on_rechecked)
        self._recheck_worker.start()

    def _on_rechecked(self, status: OllamaStatus):
        self._rechecking = False
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            wizard.ollama_status = status
        self.completeChanged.emit()


class WelcomePage(ScrollableWizardPage):
    """Welcome page with status overview."""

    skippable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")

        layout = QVBoxLayout()
        layout.setSpacing(20)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question(
            "Is Ollama ready?",
            "Jarvis looks for Ollama, its server and the models it needs. "
            "The next steps fix anything missing.",
        )

        # Status card
        self.status_card = QFrame()
        self.status_card.setObjectName("card")
        status_layout = QVBoxLayout(self.status_card)
        status_layout.setContentsMargins(18, 16, 18, 16)
        status_layout.setSpacing(12)

        status_title = QLabel("What Jarvis found")
        status_title.setObjectName("section_title")
        status_layout.addWidget(status_title)
        status_layout.addSpacing(8)

        # Status items
        self.cli_status = self._create_status_row("Ollama CLI", "Checking...")
        self.server_status = self._create_status_row("Ollama Server", "Checking...")
        self.models_status = self._create_status_row("AI Models", "Checking...")
        self.location_status = self._create_status_row("Location", "Checking...")

        # MLX Whisper status (only shown on Apple Silicon)
        self.mlx_whisper_status = self._create_status_row("MLX Whisper", "Checking...")
        self._is_apple_silicon = is_apple_silicon()

        status_layout.addWidget(self.cli_status)
        status_layout.addWidget(self.server_status)
        status_layout.addWidget(self.models_status)

        if self._is_apple_silicon:
            status_layout.addWidget(self.mlx_whisper_status)
        else:
            self.mlx_whisper_status.setVisible(False)

        status_layout.addWidget(self.location_status)

        layout.addWidget(self.status_card)

        # Refresh button
        self.refresh_btn = QPushButton("Refresh Status")
        self.refresh_btn.setObjectName("secondary")
        self.refresh_btn.clicked.connect(self._refresh_status)

        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        btn_layout.addWidget(self.refresh_btn)
        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        layout.addStretch()

        # Info label
        info = QLabel("Next takes you to the first step that needs attention.")
        info.setWordWrap(True)
        info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        set_role(info, "muted")
        layout.addWidget(info)

        self.setLayout(layout)

        # Worker for background status check
        self.worker: Optional[StatusCheckWorker] = None

    def _create_status_row(self, label_text: str, status_text: str) -> QWidget:
        """Create a status row widget."""
        row = QWidget()
        row.setObjectName("status_row")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 8, 0, 8)

        label = QLabel(label_text)
        layout.addWidget(label)

        layout.addStretch()

        status = QLabel(status_text)
        status.setObjectName("status_label")
        set_state(status, "tone", "muted")
        layout.addWidget(status)

        return row

    def _update_status_row(self, row: QWidget, status_text: str, is_success: bool):
        """Update a status row with new status."""
        status_label = row.findChild(QLabel, "status_label")
        if status_label:
            status_label.setText(status_text)
            set_state(status_label, "tone", "success" if is_success else "warning")

    def initializePage(self):
        """Called when page is shown."""
        self._refresh_status()

    def _refresh_status(self):
        """Refresh Ollama status."""
        self.refresh_btn.setEnabled(False)
        self.refresh_btn.setText("Checking...")

        # Reset status labels
        for row in [self.cli_status, self.server_status, self.models_status]:
            status_label = row.findChild(QLabel, "status_label")
            if status_label:
                status_label.setText("Checking...")
                set_state(status_label, "tone", "muted")

        # Start background check
        self.worker = StatusCheckWorker()
        self.worker.status_ready.connect(self._on_status_checked)
        self.worker.start()

    def _on_status_checked(self, status: OllamaStatus):
        """Handle status check completion."""
        self.refresh_btn.setEnabled(True)
        self.refresh_btn.setText("Refresh Status")

        # Store status in wizard
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            wizard.ollama_status = status

        # Update CLI status
        if status.is_cli_installed:
            self._update_status_row(self.cli_status, f"Installed ({status.cli_path})", True)
        else:
            self._update_status_row(self.cli_status, "Not installed", False)

        # Update server status
        if status.is_server_running:
            self._update_status_row(self.server_status, f"Running (v{status.server_version})", True)
        else:
            self._update_status_row(self.server_status, "Not running", False)

        # Update models status
        if not status.missing_models:
            self._update_status_row(self.models_status, f"All models ready ({len(status.installed_models)} installed)", True)
        else:
            self._update_status_row(self.models_status, f"Missing: {', '.join(status.missing_models)}", False)

        # Update location status
        if not is_location_available():
            self._update_status_row(self.location_status, "Database not installed", False)
        else:
            try:
                cfg = load_settings()
                location_context = get_location_context(
                    config_ip=cfg.location_ip_address,
                    auto_detect=cfg.location_auto_detect,
                    resolve_cgnat_public_ip=cfg.location_cgnat_resolve_public_ip,
                )
            except Exception:
                location_context = get_location_context(auto_detect=True, resolve_cgnat_public_ip=True)
            if location_context == "Location: Unknown":
                self._update_status_row(self.location_status, "Not configured", False)
            else:
                # Extract just the location part after "Location: "
                loc_text = location_context.replace("Location: ", "")
                self._update_status_row(self.location_status, f"{loc_text}", True)

        # Update MLX Whisper status (Apple Silicon only)
        if self._is_apple_silicon:
            mlx_status = check_mlx_whisper_status()
            if isinstance(wizard, SetupWizard):
                wizard.mlx_whisper_status = mlx_status

            if mlx_status.is_fully_setup:
                self._update_status_row(self.mlx_whisper_status, "Ready (GPU acceleration)", True)
            elif not mlx_status.is_ffmpeg_installed:
                self._update_status_row(self.mlx_whisper_status, "FFmpeg not installed", False)
            elif not mlx_status.is_mlx_whisper_installed:
                self._update_status_row(self.mlx_whisper_status, "Not installed", False)
            else:
                self._update_status_row(self.mlx_whisper_status, "Setup incomplete", False)

        # Enable/disable navigation based on status
        self.completeChanged.emit()

    def isComplete(self) -> bool:
        """Page is always complete - user can proceed."""
        return True

    def nextId(self) -> int:
        """The Welcome/status page is reached only on the Ollama branch (after
        the provider choice), so it leads into the Ollama install/server/models
        flow based on the detected status."""
        wizard = self.wizard()
        if not isinstance(wizard, SetupWizard):
            return super().nextId()
        return wizard.ollama_entry_page_id()


class ProviderChoicePage(ScrollableWizardPage):
    """Choose which local runtime serves the LLM: Ollama (the bundled
    default) or an OpenAI-compatible server (LM Studio, oMLX, llama.cpp's
    ``llama-server``, vLLM, LocalAI). The choice branches the rest of the
    wizard — Ollama continues to the install/server/models flow, while
    OpenAI-compatible jumps to a connection-config page and skips the
    Ollama-specific pages entirely."""

    column_width = 860
    skippable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")
        self._selected = "ollama"

        layout = QVBoxLayout()
        layout.setSpacing(16)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question(
            "Where should my models run?",
            "Pick what runs Jarvis's language models: Ollama on this computer, or a "
            "model server you already use. Either way they stay on hardware you "
            "control. You choose the models themselves on a later step.",
        )

        # A QButtonGroup makes the radios mutually exclusive even though each
        # lives in its own card (Qt's auto-exclusivity only applies to radios
        # sharing a direct parent, which these do not).
        self._button_group = QButtonGroup(self)
        choices = QHBoxLayout()
        self._responsive_columns = choices
        choices.setSpacing(20)

        self._ollama_radio = QRadioButton("Ollama (recommended)")
        self._ollama_radio.setChecked(True)
        self._button_group.addButton(self._ollama_radio)
        ollama_card = _choice_card(
            self._ollama_radio,
            "Runs open models locally on this machine. The wizard installs "
            "Ollama and downloads the models for you. Best if you have no "
            "model server already.",
        )
        choices.addWidget(ollama_card, 1)

        self._openai_radio = QRadioButton("OpenAI-compatible server")
        self._button_group.addButton(self._openai_radio)
        openai_card = _choice_card(
            self._openai_radio,
            "Point Jarvis at a server that speaks the OpenAI API. This is "
            "usually another local app (LM Studio, oMLX, llama.cpp, vLLM, "
            "LocalAI) running on your own machine or network. You provide its "
            "URL and model name on the next step.",
        )
        choices.addWidget(openai_card, 1)
        layout.addLayout(choices)

        self._ollama_radio.toggled.connect(self._on_toggle)
        self._openai_radio.toggled.connect(self._on_toggle)

        layout.addStretch()
        self.setLayout(layout)

        self._preselect_from_config()

    def _preselect_from_config(self):
        try:
            from jarvis.config import default_config_path, _load_json
            config = _load_json(default_config_path()) or {}
            provider = str(config.get("llm_provider", "ollama") or "ollama")
        except Exception:
            provider = "ollama"
        if provider == "openai_compatible":
            self._openai_radio.setChecked(True)
            self._selected = "openai_compatible"
        else:
            self._ollama_radio.setChecked(True)
            self._selected = "ollama"

    def _on_toggle(self):
        self._selected = (
            "openai_compatible" if self._openai_radio.isChecked() else "ollama"
        )

    def validatePage(self) -> bool:
        """Change the provider, keeping credentials and the other connection."""
        try:
            from jarvis.config import default_config_path
            with _edit_config(default_config_path()) as config:
                if self._selected == "openai_compatible":
                    config["llm_provider"] = self._selected
                elif config.pop("llm_provider", None) == "openai_compatible":
                    # Memory text must not keep going to a separate server after choosing Ollama.
                    config.pop("embedding_provider", None)
                    config.pop("embedding_base_url", None)
        except Exception:
            return _save_failed(self)
        return True

    def isComplete(self) -> bool:
        return True

    def nextId(self) -> int:
        wizard = self.wizard()
        if not isinstance(wizard, SetupWizard):
            return super().nextId()
        if self._selected == "openai_compatible":
            return wizard.openai_compat_page_id
        return wizard.welcome_page_id


class _ModelFetchWorker(KeepAliveWorker):
    """Fetches the model list from an OpenAI-compatible server off the UI
    thread so the wizard never freezes while connecting."""

    done = pyqtSignal(bool, list)  # (reached, model_ids)

    def __init__(self, base_url: str, api_key: str):
        super().__init__()
        self._base_url = base_url
        self._api_key = api_key

    def run(self):
        models = OpenAICompatiblePage._fetch_models(self._base_url, self._api_key)
        self.done.emit(bool(models), models)


class _DiscoveryWorker(KeepAliveWorker):
    """Probes well-known local ports for a running OpenAI-compatible server so
    the wizard can offer a one-click pick instead of asking for a URL."""

    done = pyqtSignal(list)  # list of (label, url)

    def __init__(self, candidates: list):
        super().__init__()
        self._candidates = candidates

    def run(self):
        self.done.emit(OpenAICompatiblePage._discover_servers(self._candidates))


class _CapabilityWorker(KeepAliveWorker):
    """Probes what the chosen server+model can actually do (chat, tools,
    embeddings) off the UI thread, so the wizard catches a dud model or a
    missing embeddings endpoint before setup finishes rather than at runtime."""

    done = pyqtSignal(object)  # ServerCapabilities

    def __init__(self, base_url: str, api_key: str, chat_model: str, embed_model: str):
        super().__init__()
        self._base_url = base_url
        self._api_key = api_key
        self._chat_model = chat_model
        self._embed_model = embed_model

    def run(self):
        try:
            from jarvis.llm import OpenAICompatibleBackend, ServerCapabilities
            backend = OpenAICompatibleBackend(self._base_url, api_key=self._api_key or None)
            caps = backend.check_capabilities(self._chat_model, self._embed_model or None)
        except Exception:
            from jarvis.llm import ServerCapabilities
            caps = ServerCapabilities()
        self.done.emit(caps)


class OpenAICompatiblePage(ScrollableWizardPage):
    """Collect the OpenAI-compatible server's connection and model details.

    Guided rather than freeform: the page auto-discovers running local
    servers, offers a one-click app preset, and (after Connect) fetches the
    server's actual model list into editable dropdowns with sensible defaults.
    A single Connect then probes the chosen model so the user learns up front
    whether chat, tool calling, and embeddings work, and is offered the
    Ollama-embeddings fallback when the server can't embed. Power users can
    still type any base URL or model id by hand.
    """

    orb_size = "tiny"
    column_width = 860
    skippable = False

    _DEFAULT_BASE_URL = "http://localhost:1234/v1"  # LM Studio default

    # Well-known local OpenAI-compatible servers, used both for the app preset
    # picker and for auto-discovery. All loopback, so probing never leaves the
    # machine.
    _KNOWN_SERVERS = [
        ("LM Studio", "http://localhost:1234/v1"),
        ("Ollama (OpenAI API)", "http://localhost:11434/v1"),
        ("Jan", "http://localhost:1337/v1"),
        ("llama.cpp / LocalAI", "http://localhost:8080/v1"),
        ("vLLM", "http://localhost:8000/v1"),
        ("oMLX (ol.mlx)", "http://localhost:9876/v1"),
    ]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")
        self._fetch_worker = None
        self._discovery_worker = None
        self._cap_worker = None

        layout = QVBoxLayout()
        layout.setSpacing(14)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question("Which server should I use?",
                      "Choose your local server, then select the models Jarvis will use.")

        columns = QHBoxLayout()
        self._responsive_columns = columns
        columns.setSpacing(20)
        form_card = QFrame()
        form_card.setObjectName("card")
        form = QVBoxLayout(form_card)
        form.setContentsMargins(16, 14, 16, 14)
        form.setSpacing(10)
        connection_title = QLabel("01  Connection")
        connection_title.setObjectName("section_title")
        form.addWidget(connection_title)

        # App preset: prefills the base URL for a known server so the user
        # never has to remember a port.
        preset_label = QLabel("Your app")
        preset_label.setObjectName("heading")
        form.addWidget(preset_label)
        self._preset_combo = QComboBox()
        self._preset_combo.addItem("Select your app (optional)…")
        for label, _url in self._KNOWN_SERVERS:
            self._preset_combo.addItem(label)
        self._preset_combo.addItem("Other / custom")
        self._preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        form.addWidget(self._preset_combo)

        self._base_url_input = self._labelled_edit(
            form, "Base URL",
            "http://localhost:1234/v1")
        self._api_key_input = self._labelled_edit(
            form, "API key (optional)", "leave empty if your server needs none",
            password=True)

        # Connect button + status: fetch the model list, then probe the model.
        self._connect_btn = QPushButton("Connect && load models")
        self._connect_btn.setObjectName("secondary")
        self._connect_btn.clicked.connect(self._on_connect)
        form.addWidget(self._connect_btn)
        self._connect_status = QLabel("")
        self._connect_status.setWordWrap(True)
        self._connect_status.setObjectName("detail")
        form.addWidget(self._connect_status)
        form.addStretch()
        columns.addWidget(form_card, 1)

        model_card = QFrame()
        model_card.setObjectName("card")
        form = QVBoxLayout(model_card)
        form.setContentsMargins(20, 20, 20, 20)
        form.setSpacing(10)
        models_title = QLabel("02  Models")
        models_title.setObjectName("section_title")
        form.addWidget(models_title)

        self._chat_model_combo = self._labelled_combo(
            form, "Chat model", "Select or enter a model")
        self._embed_model_combo = self._labelled_combo(
            form, "Embedding model (optional)",
            "Optional, for memory search")

        # Fast model link toggle + selector
        self._openai_linked = False
        self._openai_link_cb = QCheckBox(
            "Use chat model for fast tasks")
        self._openai_link_cb.setChecked(False)
        self._openai_link_cb.setObjectName("option")
        self._openai_link_cb.toggled.connect(self._on_openai_link_toggled)
        form.addWidget(self._openai_link_cb)

        # Fast model selector: label + combo stored for visibility toggling
        self._fast_label = QLabel("Fast model · voice & tools")
        self._fast_label.setObjectName("heading")
        form.addWidget(self._fast_label)
        self._fast_model_combo = QComboBox()
        self._fast_model_combo.setEditable(True)
        self._fast_model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._fast_model_combo.setMinimumContentsLength(16)
        self._fast_model_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._fast_model_combo.lineEdit().setPlaceholderText(
            "leave empty to use the chat model")
        self._fast_model_combo.currentTextChanged.connect(
            lambda *_: self.completeChanged.emit())
        form.addWidget(self._fast_model_combo)
        self._fast_label.setVisible(True)
        self._fast_model_combo.setVisible(True)

        # Shown only when the probe finds the server can't embed: a one-click
        # way to keep full semantic memory by routing embeddings to Ollama.
        self._use_ollama_embed = QCheckBox(
            "Use Ollama for memory embeddings")
        self._use_ollama_embed.setVisible(False)
        self._use_ollama_embed.toggled.connect(lambda *_: self.completeChanged.emit())
        form.addWidget(self._use_ollama_embed)

        form.addStretch()
        columns.addWidget(model_card, 1)
        layout.addLayout(columns)

        memory_card = QFrame()
        memory_card.setObjectName("card")
        memory_layout = QVBoxLayout(memory_card)
        memory_layout.setContentsMargins(20, 10, 20, 10)
        memory_layout.setSpacing(4)
        memory_header = QHBoxLayout()
        memory_title = QLabel("03  Memory budget")
        memory_title.setObjectName("section_title")
        memory_header.addWidget(memory_title)
        memory_header.addStretch()
        self._memory_toggle = QPushButton("Edit estimates ↓")
        self._memory_toggle.setObjectName("secondary")
        self._memory_toggle.clicked.connect(self._toggle_memory_details)
        memory_header.addWidget(self._memory_toggle)
        memory_layout.addLayout(memory_header)
        self._memory_summary = QLabel()
        self._memory_summary.setObjectName("memory_summary")
        self._memory_summary.setWordWrap(True)
        memory_layout.addWidget(self._memory_summary)

        self._memory_details = QWidget()
        self._memory_details.setObjectName("memoryDetails")
        detail_layout = QVBoxLayout(self._memory_details)
        detail_layout.setContentsMargins(0, 8, 0, 0)
        detail_layout.setSpacing(8)
        memory_hint = QLabel(
            "Model lists do not report memory needs. Adjust these estimates "
            "for your model, quantisation and context length."
        )
        memory_hint.setWordWrap(True)
        memory_hint.setObjectName("detail")
        detail_layout.addWidget(memory_hint)
        self._memory_estimates = {}
        self._memory_model_ids = {}
        self._manual_memory_estimates = {}
        for role, label_text in (
            ("chat", "Chat model"),
            ("fast", "Fast model"),
            ("embed", "Embeddings"),
        ):
            row = QHBoxLayout()
            row.setSpacing(12)
            label = QLabel(label_text)
            row.addWidget(label, 1)
            estimate = QDoubleSpinBox()
            estimate.setObjectName(f"memory_{role}")
            estimate.setAccessibleName(f"{label_text} memory estimate in GB")
            estimate.setRange(0, 1024)
            estimate.setDecimals(1)
            estimate.setSingleStep(0.5)
            estimate.setSuffix(" GB")
            estimate.setSpecialValueText("Unknown")
            estimate.setKeyboardTracking(False)
            estimate.setMinimumWidth(116)
            estimate.valueChanged.connect(
                lambda value, role=role: self._on_memory_estimate_changed(role, value))
            row.addWidget(estimate)
            self._memory_estimates[role] = estimate
            detail_layout.addLayout(row)
        memory_layout.addWidget(self._memory_details)
        self._memory_details.setVisible(False)
        layout.addWidget(memory_card)
        self._detected_vram_mb = detect_total_vram_mb()
        self._refresh_memory_runtime()

        self._chat_model_combo.currentTextChanged.connect(self._refresh_memory_display)
        self._fast_model_combo.currentTextChanged.connect(self._refresh_memory_display)
        self._embed_model_combo.currentTextChanged.connect(self._refresh_memory_display)
        self._base_url_input.textChanged.connect(self._refresh_memory_display)
        self._use_ollama_embed.toggled.connect(self._refresh_memory_display)
        self._openai_link_cb.toggled.connect(self._refresh_memory_display)

        tip = QLabel(
            "Only a server URL and chat model are required. "
            "Without embeddings, memory uses keyword search."
        )
        tip.setWordWrap(True)
        tip.setObjectName("tip")
        layout.addWidget(tip)

        layout.addStretch()
        self.setLayout(layout)
        self._refresh_memory_display()

    def _toggle_memory_details(self):
        expanded = self._memory_details.isHidden()
        self._memory_details.setVisible(expanded)
        self._memory_toggle.setText("Hide estimates ↑" if expanded else "Edit estimates ↓")

    @staticmethod
    def _server_is_loopback(base_url: str) -> bool:
        """Only compare a model server with the local GPU on loopback URLs."""
        try:
            host = urlsplit(base_url).hostname
            if host == "localhost":
                return True
            return bool(host and ipaddress.ip_address(host).is_loopback)
        except ValueError:
            return False

    @staticmethod
    def _known_memory_mb(model_id: str) -> Optional[int]:
        """Known local model estimates; unknown server ids stay editable."""
        if model_id == "nomic-embed-text":
            return 1024
        return required_vram_mb(model_id)

    def _refresh_memory_runtime(self):
        """Read the local Whisper and Ollama setup for the current wizard visit."""
        try:
            settings = load_settings()
        except Exception:
            settings = None
        whisper_id = getattr(settings, "whisper_model", "small") or "small"
        self._whisper_memory_mb = WhisperSetupPage.get_whisper_vram_mb(whisper_id)
        self._ollama_embed_model_id = (
            getattr(settings, "ollama_embed_model", "nomic-embed-text")
            or "nomic-embed-text"
        )
        self._ollama_embed_base_url = (
            getattr(settings, "ollama_base_url", "http://localhost:11434")
            or "http://localhost:11434"
        )

    def _on_memory_estimate_changed(self, role: str, value: float):
        model_id = self._memory_model_ids.get(role)
        if model_id:
            self._manual_memory_estimates[model_id] = value
        self._refresh_memory_display()

    def _refresh_memory_display(self, *_):
        if not hasattr(self, "_memory_estimates"):
            return
        chat_id = self._chat_model_combo.currentText().strip()
        fast_id = self._fast_model_combo.currentText().strip()
        embed_on_ollama = self._use_ollama_embed.isChecked()
        embed_id = (
            self._ollama_embed_model_id if embed_on_ollama
            else self._embed_model_combo.currentText().strip()
        )
        ids = {"chat": chat_id, "fast": fast_id, "embed": embed_id}
        for role, model_id in ids.items():
            field = self._memory_estimates[role]
            estimate = self._manual_memory_estimates.get(
                model_id, (self._known_memory_mb(model_id) or 0) / 1024)
            if (self._memory_model_ids.get(role) == model_id
                    and field.value() == estimate):
                continue
            field.blockSignals(True)
            field.setValue(estimate)
            field.blockSignals(False)
            self._memory_model_ids[role] = model_id

        distinct_fast = bool(fast_id and not self._openai_linked and fast_id != chat_id)
        self._memory_estimates["fast"].setEnabled(distinct_fast)
        self._memory_estimates["embed"].setEnabled(bool(embed_id))
        if not chat_id:
            self._memory_summary.setText("Choose a chat model to see its memory budget.")
            return

        needed = ["chat"]
        if distinct_fast:
            needed.append("fast")
        if embed_id:
            needed.append("embed")
        unknown = [role for role in needed if self._memory_estimates[role].value() == 0]
        if unknown:
            names = {"chat": "chat", "fast": "fast", "embed": "embeddings"}
            missing = ", ".join(names[role] for role in unknown)
            self._memory_summary.setText(
                f"Add a GB estimate for {missing} to see a total. "
                "The server does not provide memory requirements."
            )
            return

        chat_gb = self._memory_estimates["chat"].value()
        fast_gb = self._memory_estimates["fast"].value() if distinct_fast else 0
        embed_gb = self._memory_estimates["embed"].value() if embed_id else 0
        whisper_gb = self._whisper_memory_mb / 1024
        local_server = self._server_is_loopback(self._base_url_input.text().strip())
        local_ollama = embed_on_ollama and self._server_is_loopback(self._ollama_embed_base_url)
        server_gb = chat_gb + fast_gb + (0 if embed_on_ollama else embed_gb)
        local_gb = whisper_gb + (server_gb if local_server else 0)
        if local_ollama:
            local_gb += embed_gb
        if local_server:
            detail = (
                f"Estimated model memory: {server_gb:.1f} GB. "
                f"Whisper ~{whisper_gb:.1f} GB locally. "
            )
            if local_ollama:
                detail += f"Ollama embeddings: {embed_gb:.1f} GB locally. "
            detail += f"Combined ~{local_gb:.1f} GB if they share a GPU."
            if self._detected_vram_mb is not None:
                gpu_gb = self._detected_vram_mb / 1024
                if local_gb > gpu_gb:
                    detail += f" About {local_gb - gpu_gb:.1f} GB over the detected {gpu_gb:.1f} GB GPU."
                else:
                    detail += f" Detected GPU: {gpu_gb:.1f} GB."
            if embed_on_ollama and not local_ollama:
                detail += f" Ollama embeddings: {embed_gb:.1f} GB on its server."
        else:
            detail = f"Server model estimate: {server_gb:.1f} GB. "
            if embed_on_ollama:
                location = "locally" if local_ollama else "on its server"
                detail += f"Ollama embeddings: {embed_gb:.1f} GB {location}. "
            detail += f"Whisper ~{whisper_gb:.1f} GB locally. Check which servers share a GPU."
        self._memory_summary.setText(detail)

    def _labelled_edit(self, form, label_text, placeholder, password=False):
        label = QLabel(label_text)
        label.setObjectName("heading")
        form.addWidget(label)
        field = QLineEdit()
        field.setPlaceholderText(placeholder)
        if password:
            field.setEchoMode(QLineEdit.EchoMode.Password)
        # Re-evaluate Next: the base URL is half of isComplete, so editing it
        # must refresh the button (the chat-model combo does the same).
        field.textChanged.connect(lambda *_: self.completeChanged.emit())
        form.addWidget(field)
        return field

    def _labelled_combo(self, form, label_text, placeholder):
        label = QLabel(label_text)
        label.setObjectName("heading")
        form.addWidget(label)
        combo = QComboBox()
        combo.setEditable(True)  # power users can type a model the listing omits
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(16)
        combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        combo.lineEdit().setPlaceholderText(placeholder)
        combo.currentTextChanged.connect(lambda *_: self.completeChanged.emit())
        form.addWidget(combo)
        return combo

    @staticmethod
    def _fetch_models(base_url: str, api_key: str, timeout: float = 6.0) -> list:
        """Return the model ids the server advertises at ``/v1/models``, or
        an empty list if it is unreachable. Fail-soft: never raises, so the
        user can still type a model id by hand."""
        base_url = (base_url or "").strip()
        if not base_url:
            return []
        try:
            from jarvis.llm import OpenAICompatibleBackend
            backend = OpenAICompatibleBackend(base_url, api_key=(api_key or "").strip() or None)
            return list(backend.list_models(timeout_sec=timeout))
        except Exception:
            return []

    @staticmethod
    def _discover_servers(candidates: list, timeout: float = 1.5) -> list:
        """Probe well-known local ports for a running OpenAI-compatible server.
        Only loopback addresses are probed, so discovery never touches the
        network. Returns the reachable ``(label, url)`` pairs."""
        found = []
        for label, url in candidates:
            if OpenAICompatiblePage._fetch_models(url, "", timeout=timeout):
                found.append((label, url))
        return found

    @staticmethod
    def _classify_models(models: list) -> tuple:
        """Split advertised ids into ``(chat, embed)`` by an id heuristic.
        Model ids are vendor tokens rather than natural language, so matching
        ``embed`` in the id stays language-agnostic."""
        embed = [m for m in models if "embed" in m.lower()]
        chat = [m for m in models if "embed" not in m.lower()]
        return chat, embed

    @staticmethod
    def _preferred_fast_default(models: list) -> str:
        """Return ``gemma4:e2b`` when it appears in the model list, otherwise
        empty string (user picks or types)."""
        for m in models:
            if m == "gemma4:e2b":
                return m
        return ""

    def _on_preset_changed(self, idx: int):
        # idx 0 is the placeholder and the last item is "Other / custom"; the
        # ones in between map to _KNOWN_SERVERS and prefill the base URL.
        if 1 <= idx <= len(self._KNOWN_SERVERS):
            _label, url = self._KNOWN_SERVERS[idx - 1]
            self._base_url_input.setText(url)

    def _on_openai_link_toggled(self, linked: bool):
        """Show/hide the fast model selector when toggling the link checkbox."""
        self._openai_linked = linked
        self._fast_label.setVisible(not linked)
        self._fast_model_combo.setVisible(not linked)
        if linked:
            self._fast_model_combo.setCurrentText("")
        self.completeChanged.emit()

    def _on_connect(self):
        base_url = (self._base_url_input.text() or "").strip()
        if not base_url:
            self._connect_status.setText("Enter a base URL first.")
            return
        self._connect_btn.setEnabled(False)
        self._connect_status.setText("Connecting…")
        worker = _ModelFetchWorker(base_url, self._effective_api_key())
        worker.done.connect(self._on_models_fetched)
        self._fetch_worker = worker  # keep a reference so it isn't GC'd
        worker.start()

    def _on_models_fetched(self, reached: bool, models: list):
        self._populate_models(models)
        if not (reached and models):
            self._connect_btn.setEnabled(True)
            self._connect_status.setText(
                "Couldn't load models. Check the URL/key and that the server "
                "is running, or type the model id manually below.")
            self.completeChanged.emit()
            return
        # Models loaded and a sensible chat default is selected — probe the
        # model so the user learns up front what works.
        chat = (self._chat_model_combo.currentText() or "").strip()
        base = (self._base_url_input.text() or "").strip()
        if base and chat:
            self._connect_status.setText(
                f"Connected: {len(models)} model(s). Checking {chat}…")
            self._start_capability_probe()
        else:
            self._connect_btn.setEnabled(True)
            self._connect_status.setText(f"Connected: {len(models)} model(s) found.")
        self.completeChanged.emit()

    def _start_capability_probe(self):
        base = (self._base_url_input.text() or "").strip()
        chat = (self._chat_model_combo.currentText() or "").strip()
        if not (base and chat):
            self._connect_btn.setEnabled(True)
            return
        self._connect_btn.setEnabled(False)
        worker = _CapabilityWorker(
            base, self._effective_api_key(),
            chat, (self._embed_model_combo.currentText() or "").strip())
        worker.done.connect(self._on_capabilities)
        self._cap_worker = worker  # keep a reference so it isn't GC'd
        worker.start()

    def _on_capabilities(self, caps):
        self._connect_btn.setEnabled(True)
        self._connect_status.setText(self._capability_summary(caps))
        # Offer the Ollama-embeddings split only when the server clearly works
        # for chat but cannot embed.
        needs_split = bool(getattr(caps, "reachable", False)
                           and getattr(caps, "chat", False)
                           and not getattr(caps, "embeddings", False))
        self._use_ollama_embed.setVisible(needs_split)
        if not needs_split:
            self._use_ollama_embed.setChecked(False)
        self.completeChanged.emit()

    @staticmethod
    def _capability_summary(caps) -> str:
        """Honest one-line verdict on what the chosen server+model can do."""
        if not getattr(caps, "reachable", False):
            return ("Couldn't get a response with that model. Check the URL, "
                    "key, and that the model id is loaded on the server.")
        mark = lambda ok: "yes" if ok else "no"
        parts = [f"Chat: {mark(caps.chat)}", f"Tool calling: {mark(caps.tools)}"]
        parts.append("Embeddings: yes" if caps.embeddings
                     else "Embeddings: no (memory uses keyword search)")
        return "  ·  ".join(parts)

    def _populate_models(self, models: list):
        """Fill the dropdowns with fetched model ids. Embedding-named ids go to
        the embedding box and the rest to chat; if the heuristic finds none of
        a kind, both boxes get the full list. A value the user already
        typed/selected is preserved, otherwise a sensible default is applied so
        the common case is just Connect then Next."""
        chat_models, embed_models = self._classify_models(models)
        # The chat box lists chat models (or the full list if the heuristic
        # found none), but only auto-selects a real chat model — never an
        # embedding model, which would be a wrong default.
        self._fill_combo(self._chat_model_combo, chat_models or models, blank=False,
                         default=(chat_models[0] if chat_models else ""))
        self._fill_combo(self._embed_model_combo, embed_models or models, blank=True,
                         default=(embed_models[0] if embed_models else ""))
        self._fill_combo(self._fast_model_combo, models, blank=True,
                         default=self._preferred_fast_default(models))
        self._refresh_memory_display()

    def _fill_combo(self, combo, items, *, blank: bool, default: str):
        current = (combo.currentText() or "").strip()
        combo.blockSignals(True)
        combo.clear()
        if blank:
            combo.addItem("")  # "(none)" — embeddings optional
        for it in items:
            combo.addItem(it)
        combo.setCurrentText(current or default)
        combo.blockSignals(False)

    def initializePage(self):
        """Pre-fill from any existing config so re-running the wizard keeps the
        user's values. With no saved URL, default to the common LM Studio
        address and kick off auto-discovery of running local servers."""
        try:
            from jarvis.config import default_config_path, _move_secrets_to_store
            with _edit_config(default_config_path()) as config:
                _move_secrets_to_store(config)
        except Exception:
            _save_failed(self)
            config = {}
        saved_url = str(config.get("llm_base_url", "") or "")
        self._base_url_input.setText(saved_url or self._DEFAULT_BASE_URL)
        # A stored key is never shown: the field only says that one is kept.
        from jarvis import credentials
        self._api_key_input.setText("")
        if credentials.has_secret("llm_api_key"):
            self._api_key_input.setPlaceholderText(
                f"Stored in {store_name()}. Type a new key to replace it.")
        self._chat_model_combo.setCurrentText(str(config.get("llm_chat_model", "") or ""))
        self._embed_model_combo.setCurrentText(str(config.get("embedding_model", "") or ""))
        saved_fast = str(config.get("fast_model", "") or "")
        self._fast_model_combo.setCurrentText(saved_fast)
        if saved_fast:
            self._openai_linked = False
            self._openai_link_cb.setChecked(False)
            self._fast_label.setVisible(True)
            self._fast_model_combo.setVisible(True)
        self._use_ollama_embed.setChecked(config.get("embedding_provider") == "ollama")
        self._use_ollama_embed.setVisible(False)
        self._connect_status.setText("")
        self._refresh_memory_runtime()
        self._refresh_memory_display()
        # Only auto-discover when the user hasn't already saved a custom URL.
        if not saved_url:
            self._start_discovery()

    def _start_discovery(self):
        self._connect_status.setText("Looking for local servers…")
        worker = _DiscoveryWorker(list(self._KNOWN_SERVERS))
        worker.done.connect(self._on_discovered)
        self._discovery_worker = worker  # keep a reference so it isn't GC'd
        worker.start()

    def _on_discovered(self, found: list):
        if not found:
            self._connect_status.setText("")  # nothing running; user enters details
            return
        label, url = found[0]
        # Prefill the first hit unless the user already changed the default.
        if (self._base_url_input.text() or "").strip() in ("", self._DEFAULT_BASE_URL):
            self._base_url_input.setText(url)
        if len(found) == 1:
            self._connect_status.setText(
                f"Found {label} at {url}. Click Connect to load its models.")
        else:
            names = ", ".join(l for l, _ in found)
            self._connect_status.setText(
                f"Found {len(found)} servers ({names}). Pick one above, then Connect.")

    @staticmethod
    def _is_ready(base_url: str, chat_model: str) -> bool:
        return bool((base_url or "").strip()) and bool((chat_model or "").strip())

    def _effective_api_key(self) -> str:
        """The typed key, or the stored one when the field is left empty."""
        typed = (self._api_key_input.text() or "").strip()
        if typed:
            return typed
        from jarvis import credentials
        return credentials.get_secret("llm_api_key")

    def _read_inputs(self):
        return (
            (self._base_url_input.text() or "").strip(),
            (self._api_key_input.text() or "").strip(),
            (self._chat_model_combo.currentText() or "").strip(),
            (self._embed_model_combo.currentText() or "").strip(),
            (self._fast_model_combo.currentText() or "").strip(),
        )

    def isComplete(self) -> bool:
        base_url, _, chat_model, _, _ = self._read_inputs()
        return self._is_ready(base_url, chat_model)

    def validatePage(self) -> bool:
        """Persist the connection details. Required fields are always
        written; optional ones (API key, embedding model) are omitted when
        empty to keep config.json minimal."""
        base_url, api_key, chat_model, embed_model, fast_model = self._read_inputs()
        if not self._is_ready(base_url, chat_model):
            return False
        try:
            from jarvis.config import default_config_path
            with _edit_config(default_config_path()) as config:
                config["llm_provider"] = "openai_compatible"
                config["llm_base_url"] = base_url
                config["llm_chat_model"] = chat_model
                # The key goes to the credential store; an empty field keeps a stored key, and a key the
                # store could not take stays in the config rather than being lost.
                from jarvis import credentials
                if api_key:
                    if credentials.set_secret("llm_api_key", api_key):
                        config.pop("llm_api_key", None)
                    else:
                        QMessageBox.warning(self, "Credential store",
                                            f"The API key could not be saved to {store_name()}.")

                # A hidden capability offer says nothing about the saved embedding route.
                offered = self._use_ollama_embed.isVisible()
                split = config.get("embedding_provider") == "ollama"
                if offered and self._use_ollama_embed.isChecked() != split:
                    if split:
                        config.pop("embedding_provider")
                    else:
                        config["embedding_provider"] = "ollama"
                        config.pop("embedding_model", None)
                if not (offered and self._use_ollama_embed.isChecked()):
                    if embed_model:
                        config["embedding_model"] = embed_model
                    else:
                        config.pop("embedding_model", None)

                # Save fast model: when linked it's left empty (defaults to chat)
                # Save fast model: write only when unlinked and non-empty
                is_linked = True  # safe default (backward compat for __new__-constructed pages)
                try:
                    is_linked = self._openai_linked
                except Exception:
                    pass
                if fast_model or "fast_model" in config:
                    config["fast_model"] = "" if is_linked else fast_model
        except Exception:
            return _save_failed(self)
        return True

    def nextId(self) -> int:
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            return wizard.cloud_modes_page_id
        return super().nextId()


class OllamaInstallPage(_OllamaStepPage):
    """Page for installing Ollama CLI."""

    skippable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")

        layout = QVBoxLayout()
        layout.setSpacing(20)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question("Will you install Ollama?", "Ollama is required to run local AI models for Jarvis.")

        # Instructions card
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(12)

        instructions_title = QLabel("Installation Instructions")
        instructions_title.setObjectName("panel_title")
        card_layout.addWidget(instructions_title)
        card_layout.addSpacing(8)

        if sys.platform == "darwin":
            instructions = QLabel(
                "1. Click the button below to open the Ollama download page\n"
                "2. Download and install Ollama for macOS\n"
                "3. After installation, click 'Verify Installation' to continue"
            )
        elif sys.platform == "win32":
            instructions = QLabel(
                "1. Click the button below to open the Ollama download page\n"
                "2. Download and run the Windows installer\n"
                "3. After installation, click 'Verify Installation' to continue"
            )
        else:
            instructions = QLabel(
                "1. Open a terminal and run: curl -fsSL https://ollama.ai/install.sh | sh\n"
                "2. Or click the button below to open the download page\n"
                "3. After installation, click 'Verify Installation' to continue"
            )

        instructions.setWordWrap(True)
        card_layout.addWidget(instructions)

        layout.addWidget(card)

        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(12)

        self.download_btn = QPushButton("Open Download Page")
        self.download_btn.clicked.connect(self._open_download_page)
        btn_layout.addWidget(self.download_btn)

        self.verify_btn = QPushButton("Verify Installation")
        self.verify_btn.setObjectName("success")
        self.verify_btn.clicked.connect(self._verify_installation)
        btn_layout.addWidget(self.verify_btn)

        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        # Status label
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        layout.addStretch()

        self.setLayout(layout)
        self._is_installed = False

    def _open_download_page(self):
        """Open Ollama download page in browser."""
        webbrowser.open("https://ollama.ai/download")
        self.status_label.setText("Download page opened. Please install Ollama and then click 'Verify Installation'.")
        set_role(self.status_label, "muted")

    def _verify_installation(self):
        """Verify Ollama installation."""
        self.verify_btn.setEnabled(False)
        self.verify_btn.setText("Checking...")

        is_installed, path = check_ollama_cli()

        if is_installed:
            self._is_installed = True
            self.status_label.setText(f"Ollama is installed at: {path}")
            set_role(self.status_label, "status-success")

            # Update wizard status
            wizard = self.wizard()
            if isinstance(wizard, SetupWizard) and wizard.ollama_status:
                wizard.ollama_status.is_cli_installed = True
                wizard.ollama_status.cli_path = path
            self._recheck_for_recommended()
        else:
            self._is_installed = False
            self.status_label.setText("Ollama not found. Please install it and try again.")
            set_role(self.status_label, "status-error")

        self.verify_btn.setEnabled(True)
        self.verify_btn.setText("Verify Installation")
        self.completeChanged.emit()

    def isComplete(self) -> bool:
        """Page is complete when Ollama is installed."""
        return self._is_installed and not self._rechecking

    def initializePage(self):
        """Check installation status when page is shown."""
        is_installed, path = check_ollama_cli()
        self._is_installed = is_installed

        if is_installed:
            self.status_label.setText(f"Ollama is already installed at: {path}")
            set_role(self.status_label, "status-success")
            self._recheck_for_recommended()
        else:
            self.status_label.setText("")

        self.completeChanged.emit()

    def nextId(self) -> int:
        """Go to server page next."""
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            if wizard.recommended:
                return wizard.recommended_page_after(wizard.ollama_install_page_id)
            return wizard.ollama_server_page_id
        return super().nextId()


class OllamaServerPage(_OllamaStepPage):
    """Page for starting Ollama server."""

    skippable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")

        layout = QVBoxLayout()
        layout.setSpacing(20)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question("Shall we start Ollama?",
                      "The Ollama server needs to be running for Jarvis to use AI models.")

        # Instructions card
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(12)

        instructions_title = QLabel("Starting the Server")
        instructions_title.setObjectName("panel_title")
        card_layout.addWidget(instructions_title)
        card_layout.addSpacing(8)

        if sys.platform == "darwin":
            instructions = QLabel(
                "The Ollama server should start automatically when you use it.\n\n"
                "If it's not running, you can:\n"
                "• Open the Ollama app from your Applications folder\n"
                "• Or run 'ollama serve' in a terminal\n"
                "• Or click the button below to start it automatically"
            )
        else:
            instructions = QLabel(
                "The Ollama server should start automatically when you use it.\n\n"
                "If it's not running, you can:\n"
                "• Run 'ollama serve' in a terminal\n"
                "• Or click the button below to start it automatically"
            )

        instructions.setWordWrap(True)
        card_layout.addWidget(instructions)

        layout.addWidget(card)

        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(12)

        self.start_btn = QPushButton("Start Server")
        self.start_btn.clicked.connect(self._start_server)
        btn_layout.addWidget(self.start_btn)

        self.verify_btn = QPushButton("Verify Server")
        self.verify_btn.setObjectName("success")
        self.verify_btn.clicked.connect(self._verify_server)
        btn_layout.addWidget(self.verify_btn)

        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        # Status label
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        layout.addStretch()

        self.setLayout(layout)
        self._is_running = False

    def _start_server(self):
        """Start the Ollama server."""
        self.start_btn.setEnabled(False)
        self.start_btn.setText("Starting...")
        self.status_label.setText("Starting Ollama server...")
        set_role(self.status_label, "muted")

        try:
            # Get ollama path
            wizard = self.wizard()
            ollama_path = "ollama"
            if isinstance(wizard, SetupWizard) and wizard.ollama_status and wizard.ollama_status.cli_path:
                ollama_path = wizard.ollama_status.cli_path

            # Note: We intentionally detach the Ollama server process so it keeps
            # running after Jarvis exits. Ollama is a system service that should
            # persist. The serve command is idempotent - it won't spawn duplicates.
            if sys.platform == "darwin":
                # On macOS, try to open the Ollama app first
                try:
                    subprocess.Popen(
                        ["open", "-a", "Ollama"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
                except Exception:
                    # Fall back to running serve command
                    subprocess.Popen(
                        [ollama_path, "serve"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True
                    )
            elif sys.platform == "win32":
                # On Windows, hide the console window
                subprocess.Popen(
                    [ollama_path, "serve"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                # On Linux and other platforms, run serve command
                subprocess.Popen(
                    [ollama_path, "serve"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True
                )

            # Wait a bit and then verify
            QTimer.singleShot(3000, self._verify_server)

        except Exception as e:
            self.status_label.setText(f"Failed to start server: {str(e)}")
            set_role(self.status_label, "status-error")
            self.start_btn.setEnabled(True)
            self.start_btn.setText("Start Server")

    def _verify_server(self):
        """Verify the server is running."""
        self.verify_btn.setEnabled(False)
        self.verify_btn.setText("Checking...")
        self.start_btn.setEnabled(False)

        is_running, version = check_ollama_server()

        if is_running:
            self._is_running = True
            self.status_label.setText(f"Ollama server is running (version {version})")
            set_role(self.status_label, "status-success")

            # Update wizard status
            wizard = self.wizard()
            if isinstance(wizard, SetupWizard) and wizard.ollama_status:
                wizard.ollama_status.is_server_running = True
                wizard.ollama_status.server_version = version
            self._recheck_for_recommended()
        else:
            self._is_running = False
            self.status_label.setText("Server not responding. Please try starting it again.")
            set_role(self.status_label, "status-error")

        self.verify_btn.setEnabled(True)
        self.verify_btn.setText("Verify Server")
        self.start_btn.setEnabled(True)
        self.start_btn.setText("Start Server")
        self.completeChanged.emit()

    def isComplete(self) -> bool:
        """Page is complete when server is running."""
        return self._is_running and not self._rechecking

    def initializePage(self):
        """Check server status when page is shown."""
        is_running, version = check_ollama_server()
        self._is_running = is_running

        if is_running:
            self.status_label.setText(f"Ollama server is already running (version {version})")
            set_role(self.status_label, "status-success")
            self._recheck_for_recommended()
        else:
            self.status_label.setText("")

        self.completeChanged.emit()

    def nextId(self) -> int:
        """Go to models page next."""
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            if wizard.recommended:
                return wizard.recommended_page_after(wizard.ollama_server_page_id)
            return wizard.models_page_id
        return super().nextId()


class ModelsPage(ScrollableWizardPage):
    """Page for installing required AI models — dual-category (fast + chat)."""

    orb_size = "tiny"
    column_width = 860
    skippable = False

    MODEL_OPTIONS = SUPPORTED_CHAT_MODELS
    _ALL_MODELS = MODEL_OPTIONS
    _FAST_MODEL_IDS = ["qwen3.5:0.8b", "qwen3.5:4b", "gemma4:e2b"]

    # VRAM overhead for always-running companion models (MB).
    # nomic-embed-text: ~1 GB for ~1.5K dim semantic search.
    # Whisper small: ~2 GB (the wizard balance default).
    _EMBED_VRAM_MB = 1024
    _WHISPER_VRAM_MB = 2048

    def _whisper_vram_mb(self) -> int:
        """VRAM in MB for the currently-configured whisper model.

        Reads the saved whisper model from config (set by WhisperSetupPage
        which now runs before this page).  Falls back to ``_WHISPER_VRAM_MB``
        (2048 MB = whisper small) when unavailable.
        """
        try:
            cfg = load_settings()
            model_id = getattr(cfg, "whisper_model", None)
            if model_id:
                return WhisperSetupPage.get_whisper_vram_mb(model_id)
        except Exception:
            pass
        return self._WHISPER_VRAM_MB

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")
        self._linked = False
        self._chat_model = DEFAULT_CHAT_MODEL
        self._fast_model = DEFAULT_FAST_MODEL
        self._initial_fast_model = self._fast_model
        self._detected_vram_mb = None

        layout = QVBoxLayout()
        layout.setSpacing(16)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question(
            "Which models should I use?",
            "Pick which models Ollama downloads and Jarvis uses: a chat model "
            "for conversations and a fast model for quick commands. Separate "
            "models make the best use of graphics memory.",
        )

        # Link toggle (off by default — separate models recommended)
        self._link_cb = QCheckBox("Use same model for both roles")
        self._link_cb.setChecked(False)
        self._link_cb.setObjectName("option")
        self._link_cb.toggled.connect(self._on_link_toggled)
        layout.addWidget(self._link_cb)

        hint = QLabel(
            "When linked, one model handles both chat and fast tasks "
            "(shares VRAM). Separate models let you pick a lightweight "
            "fast model."
        )
        hint.setWordWrap(True)
        hint.setObjectName("hint_indented")
        layout.addWidget(hint)
        layout.addSpacing(8)

        # Model selection card with dropdowns
        selection_card = QFrame()
        selection_card.setObjectName("card")
        model_columns = QHBoxLayout(selection_card)
        self._responsive_columns = model_columns
        model_columns.setContentsMargins(20, 20, 20, 20)
        model_columns.setSpacing(24)
        card_layout = QVBoxLayout()
        model_columns.addLayout(card_layout, 1)
        card_layout.setSpacing(10)

        # Chat model dropdown
        chat_label = QLabel("Chat Model (conversations)")
        chat_label.setObjectName("model_role")
        card_layout.addWidget(chat_label)

        self._chat_combo = QComboBox()
        self._chat_combo.setMinimumHeight(36)
        self._chat_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for mid in self._ALL_MODELS:
            info = self._ALL_MODELS[mid]
            self._chat_combo.addItem(f"{info['name']}  •  VRAM: {info['vram']}", mid)
        self._chat_combo.setCurrentIndex(self._chat_combo.findData(self._chat_model))
        self._chat_combo.currentIndexChanged.connect(self._on_chat_combo_changed)
        card_layout.addWidget(self._chat_combo)

        card_layout = QVBoxLayout()
        card_layout.setSpacing(10)
        model_columns.addLayout(card_layout, 1)

        # Fast model dropdown
        fast_label = QLabel("Fast Model (voice intent, tool routing)")
        fast_label.setObjectName("model_role_fast")
        card_layout.addWidget(fast_label)

        self._fast_combo = QComboBox()
        self._fast_combo.setMinimumHeight(36)
        self._fast_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for mid in self._FAST_MODEL_IDS:
            info = self._ALL_MODELS[mid]
            self._fast_combo.addItem(f"{info['name']}  •  VRAM: {info['vram']}", mid)
        self._fast_combo.setCurrentIndex(self._fast_combo.findData(self._fast_model))
        # A long custom identifier must not set the minimum width of the page.
        for combo in (self._chat_combo, self._fast_combo):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._fast_combo.currentIndexChanged.connect(self._on_fast_combo_changed)
        card_layout.addWidget(self._fast_combo)

        layout.addWidget(selection_card)

        # VRAM bar
        self._detected_vram_mb = detect_total_vram_mb()
        self._vram_bar = QFrame()
        self._vram_bar.setObjectName("card")
        vl = QVBoxLayout(self._vram_bar)
        vl.setContentsMargins(24, 16, 24, 16)
        vl.setSpacing(4)
        self._vram_label = QLabel("")
        self._vram_label.setObjectName("emphasis")
        vl.addWidget(self._vram_label)
        self._vram_detail = QLabel("")
        self._vram_detail.setWordWrap(True)
        set_role(self._vram_detail, "detail_muted")
        vl.addWidget(self._vram_detail)
        layout.addWidget(self._vram_bar)

        # Required models card
        card = QFrame()
        card.setObjectName("card")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(18, 16, 18, 16)
        cl.setSpacing(12)
        mt = QLabel("Required Models")
        mt.setObjectName("panel_title")
        cl.addWidget(mt)
        cl.addSpacing(8)
        self.models_label = QLabel("Loading...")
        self.models_label.setWordWrap(True)
        cl.addWidget(self.models_label)
        layout.addWidget(card)

        # Progress + log
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setVisible(False)
        self.log_output.setMaximumHeight(150)
        layout.addWidget(self.log_output)

        # Buttons
        bl = QHBoxLayout()
        bl.setSpacing(12)
        self.install_btn = QPushButton("Install Missing Models")
        self.install_btn.clicked.connect(self._install_models)
        bl.addWidget(self.install_btn)
        self.skip_btn = QPushButton("Skip")
        self.skip_btn.setObjectName("secondary")
        self.skip_btn.clicked.connect(self._skip_models)
        bl.addWidget(self.skip_btn)
        bl.addStretch()
        layout.addLayout(bl)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        layout.addStretch()
        self.setLayout(layout)

        self._is_complete = False
        self._missing_models = []
        self._pulling = False
        self._current_model_index = 0
        self._worker = None

        if self._detected_vram_mb is not None:
            # Account for companion-model overhead so the recommendation
            # leaves room for embeddings + whisper alongside the chat model.
            overhead = self._EMBED_VRAM_MB + self._whisper_vram_mb()
            usable_mb = self._detected_vram_mb - overhead
            rec = get_recommended_model_id(usable_mb if usable_mb > 0 else None)
            if rec in self._ALL_MODELS:
                self._chat_model = rec
                # Fast model stays the default unless VRAM constrains it
                cv = required_vram_mb(rec) or 0
                fv = required_vram_mb(self._fast_model) or 0
                if cv + fv + overhead > self._detected_vram_mb:
                    for c in self._FAST_MODEL_IDS:
                        rc = required_vram_mb(c) or 0
                        if rc <= cv and cv + rc + overhead <= self._detected_vram_mb:
                            self._fast_model = c
                            break
                self._sync_combo_states()
        self._refresh_vram_display()
        self._update_models_display()

    def _build_linked_view(self):
        """No-op — kept for backward compat. Selection uses dropdowns."""
        pass

    def _build_unlinked_view(self):
        """No-op — kept for backward compat. Selection uses dropdowns."""
        pass

    def _make_button(self, info, compact=False):
        """No-op — kept for backward compat. Selection uses dropdowns."""
        pass

    def _on_link_toggled(self, linked):
        self._linked = linked
        if linked:
            self._fast_model = self._chat_model
        self._sync_combo_states()
        self._refresh_vram_display()
        self._update_models_display()

    def _on_linked_selected(self, mid):
        """No-op — selection uses dropdowns."""
        pass

    def _on_fast_combo_changed(self, idx):
        """Handle fast model combo change."""
        mid = self._fast_combo.itemData(idx)
        if mid:
            self._fast_model = mid
            if self._linked:
                self._chat_model = mid
                self._chat_combo.setCurrentIndex(self._chat_combo.findData(mid))
            self._refresh_vram_display()
            self._update_models_display()

    def _on_chat_combo_changed(self, idx):
        """Handle chat model combo change with auto-downgrade for fast model."""
        mid = self._chat_combo.itemData(idx)
        if not mid:
            return
        self._chat_model = mid
        if self._linked:
            self._fast_model = mid
            self._fast_combo.setCurrentIndex(self._fast_combo.findData(mid))
        else:
            # Auto-downgrade: if fast model needs more VRAM than chat model,
            # or the total (chat + fast + embed + whisper) exceeds our GPU,
            # pick the smallest fast-suitable model that fits.
            overhead = self._EMBED_VRAM_MB + self._whisper_vram_mb()
            cv = required_vram_mb(mid) or 0
            fv = required_vram_mb(self._fast_model) or 0
            exceeds_vram = (
                self._detected_vram_mb is not None
                and cv + fv + overhead > self._detected_vram_mb
            )
            if fv > cv or exceeds_vram:
                for c in self._FAST_MODEL_IDS:
                    rc = required_vram_mb(c) or 0
                    fits_vram = (
                        self._detected_vram_mb is None
                        or cv + rc + overhead <= self._detected_vram_mb
                    )
                    if rc <= cv and fits_vram:
                        self._fast_model = c
                        self._fast_combo.setCurrentIndex(self._fast_combo.findData(c))
                        break
        self._refresh_vram_display()
        self._update_models_display()

    def _sync_combo_states(self):
        """Sync combo selections to reflect current model choices."""
        ci = self._chat_combo.findData(self._chat_model)
        if ci >= 0:
            self._chat_combo.setCurrentIndex(ci)
        fi = self._fast_combo.findData(self._fast_model)
        if fi >= 0:
            self._fast_combo.setCurrentIndex(fi)
        self._refresh_vram_display()
        self._update_models_display()

    def _refresh_vram_display(self):
        overhead = self._EMBED_VRAM_MB + self._whisper_vram_mb()
        fv = required_vram_mb(self._fast_model) or 0
        cv = required_vram_mb(self._chat_model) or 0
        if self._linked or self._fast_model == self._chat_model:
            total = cv + overhead
            detail = f"(chat {cv // 1024} GB + embed+whisper {overhead // 1024} GB, shared VRAM)"
        else:
            total = fv + cv + overhead
            detail = (f"(fast {fv // 1024} GB + chat {cv // 1024} GB "
                      f"+ embed+whisper {overhead // 1024} GB)")
        tg = total / 1024
        if self._detected_vram_mb is not None:
            dg = self._detected_vram_mb / 1024
            self._vram_label.setText(
                f"Total VRAM Required: {tg:.1f} GB    "
                f"Your GPU: {dg:.1f} GB"
            )
            if total > self._detected_vram_mb:
                sg = (total - self._detected_vram_mb) / 1024
                self._vram_detail.setText(
                    f"Your GPU has {dg:.1f} GB VRAM but the selected "
                    f"models need {tg:.1f} GB ({sg:.1f} GB over). "
                    "Switch to smaller models or use CPU fallback."
                )
                set_role(self._vram_detail, "detail_error")
            else:
                self._vram_detail.setText(detail)
                set_role(self._vram_detail, "detail_muted")
        else:
            self._vram_label.setText(f"Total VRAM Required: {tg:.1f} GB")
            self._vram_detail.setText(detail)

    def _update_models_display(self):
        wiz = self.wizard()
        em = "nomic-embed-text"
        try:
            em = load_settings().ollama_embed_model
        except Exception:
            pass
        req = [self._chat_model]
        if self._fast_model not in req:
            req.append(self._fast_model)
        if em not in req:
            req.append(em)
        installed = []
        if isinstance(wiz, SetupWizard) and wiz.ollama_status:
            installed = wiz.ollama_status.installed_models
        def norm(n):
            return n[:-(len(":latest"))] if n.endswith(":latest") else n
        inorm = {norm(m) for m in installed}
        self._missing_models = [m for m in req if norm(m) not in inorm and m not in installed]
        rinst = [m for m in req if norm(m) in inorm or m in installed]
        if self._missing_models:
            self.models_label.setText(
                f"Missing: {', '.join('X ' + m for m in self._missing_models)}"
            )
            self._is_complete = False
            self.install_btn.setVisible(True)
            self.install_btn.setEnabled(True)
            self.skip_btn.setVisible(True)
        else:
            self.models_label.setText(f"All required models are installed: {', '.join(rinst)}")
            self._is_complete = True
            self.install_btn.setVisible(False)
            self.skip_btn.setVisible(False)
        self.completeChanged.emit()

    def _save_model_to_config(self, *, pin=False):
        """Save the chosen models. ``pin`` records them even when they are the defaults, because
        they are about to be downloaded."""
        try:
            with _edit_config(default_config_path()) as config:
                save = dict.__setitem__ if pin else _set_if_changed
                save(config, "ollama_chat_model", self._chat_model)
                if config.get("fast_model") != "" or self._fast_model != self._initial_fast_model:
                    save(config, "fast_model", self._fast_model)
            return True
        except Exception:
            return False

    def initializePage(self):
        from jarvis.config import _load_json

        if self._pulling:
            return  # Back and Next must not replace the active download list.
        saved = _load_json(default_config_path())
        # Keep the hardware recommendation for a new installation only. Populating
        # a combo must not trigger the downgrade logic for a manual selection.
        self._chat_model = saved.get("ollama_chat_model") or self._chat_model
        self._fast_model = saved.get("fast_model") or self._fast_model
        self._initial_fast_model = self._fast_model
        self._linked = False
        with QSignalBlocker(self._link_cb), QSignalBlocker(self._chat_combo), QSignalBlocker(self._fast_combo):
            self._link_cb.setChecked(False)
            for combo, model in ((self._chat_combo, self._chat_model), (self._fast_combo, self._fast_model)):
                if combo.findData(model) < 0:
                    combo.addItem(f"{model} (current)", model)
            self._sync_combo_states()

    def _set_pulling(self, active):
        self._pulling = active
        for control in (self._chat_combo, self._fast_combo, self._link_cb, self.install_btn, self.skip_btn):
            control.setEnabled(not active)

    def _install_models(self):
        if self._pulling:
            return
        if not self._save_model_to_config(pin=True):
            self.status_label.setText("Could not save the model selection. Check config.json.")
            set_role(self.status_label, "status-warning")
            return
        if not self._missing_models:
            self._is_complete = True
            self.completeChanged.emit()
            return
        self._current_model_index = 0
        self._set_pulling(True)
        self._install_next_model()

    def _install_next_model(self):
        if self._current_model_index >= len(self._missing_models):
            self._set_pulling(False)
            self.progress.setVisible(False)
            self.log_output.setVisible(False)
            self.log_output.clear()
            self._update_models_display()
            self.status_label.setText("All models installed!")
            set_role(self.status_label, "status-success")
            return
        m = self._missing_models[self._current_model_index]
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.log_output.setVisible(True)
        self.status_label.setText(f"Installing {m}... ({self._current_model_index + 1}/{len(self._missing_models)})")
        set_role(self.status_label, "muted")
        op = "ollama"
        w = self.wizard()
        if isinstance(w, SetupWizard) and w.ollama_status and w.ollama_status.cli_path:
            op = w.ollama_status.cli_path
        self._worker = CommandWorker([op, "pull", m])
        self._worker.output.connect(self._on_install_output)
        self._worker.completed.connect(self._on_install_finished)
        self._worker.start()

    def _on_install_output(self, text):
        self.log_output.append(text)
        self.log_output.verticalScrollBar().setValue(self.log_output.verticalScrollBar().maximum())

    def _on_install_finished(self, success, message):
        if success:
            m = self._missing_models[self._current_model_index]
            w = self.wizard()
            if isinstance(w, SetupWizard) and w.ollama_status:
                if m not in w.ollama_status.installed_models:
                    w.ollama_status.installed_models.append(m)
            self._current_model_index += 1
            self._install_next_model()
        else:
            self.progress.setVisible(False)
            self.status_label.setText(f"Failed to install model. {message}")
            set_role(self.status_label, "status-error")
            self._set_pulling(False)

    def _skip_models(self):
        self._is_complete = True
        self.status_label.setText("Skipped model installation. Jarvis may not work correctly.")
        set_role(self.status_label, "status-warning")
        self.completeChanged.emit()

    def isComplete(self):
        return self._is_complete

    def validatePage(self):
        return self._save_model_to_config() or _save_failed(self)

    def nextId(self):
        w = self.wizard()
        if isinstance(w, SetupWizard):
            return w.name_page_id if w.recommended else w.cloud_modes_page_id
        return super().nextId()


class _SliderScale(QWidget):
    """A row of labels, each centred on one stop of a horizontal slider.

    Labels are kept inside the row (the first and last align to its edges) and
    the row's minimum width is the narrowest that keeps neighbours apart, so a
    narrow window scrolls rather than drawing labels over each other.
    """

    _GAP = 8

    def __init__(self, slider, label_role: str, parent=None):
        super().__init__(parent)
        self.setObjectName("clear")
        self._slider = slider
        self._role = label_role
        self._labels: List[QLabel] = []
        self._count = 0
        slider.installEventFilter(self)

    def set_texts(self, texts: List[str]):
        while len(self._labels) < len(texts):
            label = QLabel(self)
            label.setObjectName(self._role)
            self._labels.append(label)
        self._count = len(texts)
        for index, label in enumerate(self._labels):
            label.setVisible(index < self._count)
            if index < self._count:
                label.setText(texts[index])
                if index == 0:
                    label.setAlignment(Qt.AlignmentFlag.AlignLeft)
                elif index == self._count - 1:
                    label.setAlignment(Qt.AlignmentFlag.AlignRight)
                else:
                    label.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.updateGeometry()
        self._place()

    def _shown(self) -> List[QLabel]:
        return self._labels[:self._count]

    def _handle_length(self) -> int:
        option = QStyleOptionSlider()
        self._slider.initStyleOption(option)
        return self._slider.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self._slider
        ).width()

    def _stop_x(self, value: int) -> int:
        option = QStyleOptionSlider()
        self._slider.initStyleOption(option)
        option.sliderPosition = option.sliderValue = value
        handle = self._slider.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, self._slider
        )
        return self.mapFromGlobal(self._slider.mapToGlobal(handle.center())).x()

    def minimumSizeHint(self) -> QSize:
        labels = self._shown()
        height = max((label.sizeHint().height() for label in labels), default=0)
        if len(labels) < 2:
            return QSize(max((l.sizeHint().width() for l in labels), default=0), height)
        widths = [label.sizeHint().width() for label in labels]
        half_handle = self._handle_length() / 2
        # Smallest distance between stops that keeps every pair apart; the end
        # labels are pinned to the row's edges rather than centred on their stop.
        spacing = max((widths[i] + widths[i + 1]) / 2 for i in range(len(widths) - 1))
        spacing = max(spacing,
                      widths[0] + widths[1] / 2 - half_handle,
                      widths[-1] + widths[-2] / 2 - half_handle)
        width = 2 * half_handle + (len(widths) - 1) * (spacing + self._GAP)
        return QSize(int(width + 1), height)

    def sizeHint(self) -> QSize:
        return self.minimumSizeHint()

    def eventFilter(self, watched, event):
        if watched is self._slider and event.type() in (QEvent.Type.Resize, QEvent.Type.Move):
            self._place()
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place()

    def _place(self):
        for value, label in enumerate(self._shown()):
            hint = label.sizeHint()
            left = self._stop_x(value) - hint.width() // 2
            left = max(0, min(left, self.width() - hint.width()))
            label.setGeometry(left, 0, hint.width(), self.height())


class WhisperSetupPage(ScrollableWizardPage):
    """Page for setting up Whisper speech recognition (all platforms)."""

    orb_size = "tiny"
    column_width = 720

    # Multilingual models - support ~99 languages
    # File sizes from HuggingFace (Systran/faster-whisper-*), VRAM from OpenAI
    # (id, name, file_size, vram_required, description)
    WHISPER_MODEL_OPTIONS = [
        ("tiny", "Tiny", "~75MB", "~1GB VRAM", "Fastest, lower accuracy"),
        ("base", "Base", "~140MB", "~1GB VRAM", "Fast, decent accuracy"),
        ("small", "Small", "~465MB", "~2GB VRAM", "Good balance of speed and accuracy"),
        ("medium", "Medium", "~1.5GB", "~5GB VRAM", "Best balance (Recommended)"),
        ("large-v3-turbo", "Turbo", "~1.5GB", "~6GB VRAM", "Large v3 Turbo recognises speech quickly and needs more memory"),
    ]

    # English-only models - optimised for English, slightly better accuracy
    # Note: large/turbo models don't have .en variants
    WHISPER_MODEL_OPTIONS_EN = [
        ("tiny.en", "Tiny", "~75MB", "~1GB VRAM", "Fastest, English optimised"),
        ("base.en", "Base", "~140MB", "~1GB VRAM", "Fast, English optimised"),
        ("small.en", "Small", "~465MB", "~2GB VRAM", "Good balance of speed and accuracy"),
        ("medium.en", "Medium", "~1.5GB", "~5GB VRAM", "Best balance (Recommended)"),
    ]

    # VRAM in MB per whisper model ID (used by ModelsPage for total VRAM budget).
    _WHISPER_VRAM_MAP: dict[str, int] = {
        "tiny": 1024,
        "base": 1024,
        "small": 2048,
        "medium": 5120,
        "large-v3-turbo": 6144,
    }

    @staticmethod
    def get_whisper_vram_mb(model_id: str) -> int:
        """Return VRAM in MB for a given whisper model ID.

        Strips the ``.en`` suffix for lookup so ``small.en`` maps to the same
        VRAM as ``small``.  Returns 2048 (small default) for unknown IDs.
        """
        base = model_id.replace(".en", "")
        return WhisperSetupPage._WHISPER_VRAM_MAP.get(base, 2048)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")
        self._is_apple_silicon = is_apple_silicon()
        self._is_bundled = getattr(sys, 'frozen', False)
        self._is_english_only = False  # Default to multilingual for broader language support

        layout = QVBoxLayout()
        layout.setSpacing(10)

        self.question(
            "How well should I hear you?",
            "GPU-accelerated speech recognition. Choose language and model size."
            if self._is_apple_silicon else "Choose language mode and model size for speech recognition.",
        )

        # Language selection card
        lang_card = QFrame()
        lang_card.setObjectName("card")
        lang_layout = QVBoxLayout(lang_card)
        lang_layout.setContentsMargins(16, 12, 16, 12)
        lang_layout.setSpacing(8)

        lang_title = QLabel("01  Language")
        lang_title.setObjectName("section_title")
        lang_layout.addWidget(lang_title)

        # Language toggle buttons
        lang_btn_layout = QHBoxLayout()
        lang_btn_layout.setSpacing(8)

        self._english_btn = QPushButton("English only")
        self._english_btn.setCheckable(True)
        self._english_btn.setChecked(True)
        self._english_btn.setMinimumHeight(36)
        self._english_btn.clicked.connect(lambda: self._on_language_changed(True))

        self._multilingual_btn = QPushButton("Multilingual (99 languages)")
        self._multilingual_btn.setCheckable(True)
        self._multilingual_btn.setMinimumHeight(36)
        self._multilingual_btn.clicked.connect(lambda: self._on_language_changed(False))

        self._english_btn.setObjectName("toggle")
        self._multilingual_btn.setObjectName("toggle")

        lang_btn_layout.addWidget(self._english_btn)
        lang_btn_layout.addWidget(self._multilingual_btn)
        lang_layout.addLayout(lang_btn_layout)

        # Language info label
        self._lang_info_label = QLabel()
        self._lang_info_label.setWordWrap(True)
        self._lang_info_label.setObjectName("caption")
        lang_layout.addWidget(self._lang_info_label)

        layout.addWidget(lang_card)

        # Model selection card with slider
        selection_card = QFrame()
        selection_card.setObjectName("card")
        selection_layout = QVBoxLayout(selection_card)
        selection_layout.setContentsMargins(16, 12, 16, 12)
        selection_layout.setSpacing(4)

        selection_title = QLabel("02  Accuracy & speed")
        selection_title.setObjectName("section_title")
        selection_layout.addWidget(selection_title)

        self._model_slider = QSlider(Qt.Orientation.Horizontal)
        self._model_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self._model_slider.setTickInterval(1)
        self._model_slider.setFixedHeight(36)
        self._model_slider.valueChanged.connect(self._on_slider_changed)

        # Names above the slider's stops, sizes below them (refilled on language change)
        self._name_scale = _SliderScale(self._model_slider, "model_name")
        self._size_scale = _SliderScale(self._model_slider, "model_size")
        selection_layout.addSpacing(4)
        selection_layout.addWidget(self._name_scale)
        selection_layout.addWidget(self._model_slider)
        selection_layout.addWidget(self._size_scale)
        selection_layout.addSpacing(8)

        # Selected model info
        self._model_info_label = QLabel()
        self._model_info_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._model_info_label.setWordWrap(True)
        self._model_info_label.setTextFormat(Qt.TextFormat.PlainText)
        self._model_info_label.setObjectName("model_info")
        selection_layout.addWidget(self._model_info_label)

        layout.addWidget(selection_card)

        # Store selected model (default to medium for best balance)
        self._custom_model = None
        self._selected_whisper_model: str = "medium"

        # Build initial slider UI
        self._rebuild_slider_ui()
        self._update_language_info()

        # MLX-specific installation section (only for Apple Silicon)
        self._mlx_section = QFrame()
        self._mlx_section.setObjectName("card")
        mlx_layout = QVBoxLayout(self._mlx_section)
        mlx_layout.setContentsMargins(16, 12, 16, 12)
        mlx_layout.setSpacing(6)

        status_title = QLabel("03  Local acceleration")
        status_title.setObjectName("section_title")
        mlx_layout.addWidget(status_title)

        self.ffmpeg_status = self._create_status_row("FFmpeg", "Checking...")
        self.mlx_status = self._create_status_row("MLX Whisper", "Checking...")

        mlx_layout.addWidget(self.ffmpeg_status)
        mlx_layout.addWidget(self.mlx_status)

        # Progress bar for installations
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setFixedHeight(16)
        mlx_layout.addWidget(self.progress)

        # Log output for installations
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setVisible(False)
        self.log_output.setMaximumHeight(60)
        self.log_output.setObjectName("console")
        mlx_layout.addWidget(self.log_output)

        # Installation buttons
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(8)

        self.install_ffmpeg_btn = QPushButton("FFmpeg")
        self.install_ffmpeg_btn.clicked.connect(self._install_ffmpeg)
        btn_layout.addWidget(self.install_ffmpeg_btn)

        self.install_mlx_btn = QPushButton("MLX Whisper")
        self.install_mlx_btn.clicked.connect(self._install_mlx_whisper)
        btn_layout.addWidget(self.install_mlx_btn)

        btn_layout.addStretch()
        mlx_layout.addLayout(btn_layout)

        layout.addWidget(self._mlx_section)

        # Hide MLX section on non-Apple Silicon
        if not self._is_apple_silicon:
            self._mlx_section.setVisible(False)

        # Status label
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("body")
        layout.addWidget(self.status_label)

        self.setLayout(layout)

        self._is_complete = True  # Always complete - model selection can always proceed
        self._worker: Optional[CommandWorker] = None

    def _get_current_model_options(self) -> list:
        """Turbo is multilingual on both Whisper backends."""
        options = self.WHISPER_MODEL_OPTIONS_EN if self._is_english_only else self.WHISPER_MODEL_OPTIONS
        if self._custom_model and self._custom_model.endswith(".en") == self._is_english_only:
            return [*options, (self._custom_model, "Current", "Unknown", "Unknown", self._custom_model)]
        return options

    def _on_language_changed(self, is_english: bool):
        """Handle language mode change."""
        self._is_english_only = is_english
        self._english_btn.setChecked(is_english)
        self._multilingual_btn.setChecked(not is_english)

        # Update the language info text
        self._update_language_info()

        # Rebuild slider with new model options
        self._rebuild_slider_ui()

    def _update_language_info(self):
        """Update the language info label based on current selection."""
        if self._is_english_only:
            self._lang_info_label.setText(
                "English-only models are optimised for English and may have slightly better accuracy."
            )
        else:
            self._lang_info_label.setText(
                "Multilingual models support 99 languages including: Spanish, French, German, Chinese, "
                "Japanese, Korean, Arabic, Hindi, Portuguese, Russian, and many more."
            )

    def _rebuild_slider_ui(self):
        """Rebuild the slider labels based on current language mode."""
        options = self._get_current_model_options()

        # The scales reuse their labels: deleting them here would leave the old
        # ones on screen, because the wizard opens inside the app's running event
        # loop and Qt holds deferred deletions until the dialog closes.
        self._model_slider.setMinimum(0)
        self._model_slider.setMaximum(len(options) - 1)
        self._name_scale.set_texts([name for _, name, _, _, _ in options])
        self._size_scale.set_texts([f"{size}\n{vram}" for _, _, size, vram, _ in options])

        model_ids = [m[0] for m in options]
        current_base = self._selected_whisper_model.removesuffix(".en")

        # Try to find matching model
        if self._is_english_only:
            target = f"{current_base}.en" if not current_base.endswith(".en") else current_base
        else:
            target = current_base

        if target in model_ids:
            slider_pos = model_ids.index(target)
        elif current_base == "large-v3-turbo" and "medium.en" in model_ids:
            slider_pos = model_ids.index("medium.en")
        elif "tiny.en" in model_ids:
            slider_pos = model_ids.index("tiny.en")
        elif "tiny" in model_ids:
            slider_pos = model_ids.index("tiny")
        else:
            slider_pos = 0  # Default to first (smallest) model

        self._model_slider.setValue(slider_pos)
        self._selected_whisper_model = options[slider_pos][0]
        self._update_model_info()

    def _on_slider_changed(self, value: int):
        """Handle slider value change."""
        options = self._get_current_model_options()
        if 0 <= value < len(options):
            model_id, name, file_size, ram, desc = options[value]
            self._selected_whisper_model = model_id
            self._update_model_info()

    def _update_model_info(self):
        """Update the model info label based on current selection."""
        options = self._get_current_model_options()
        for model_id, name, file_size, ram, desc in options:
            if model_id == self._selected_whisper_model:
                lang_note = "English only" if self._is_english_only else "99 languages"
                self._model_info_label.setText(f"Selected: {name} ({file_size}, {ram}). {desc} [{lang_note}]")
                break

    def _create_status_row(self, label_text: str, status_text: str) -> QWidget:
        """Create a status row widget."""
        row = QWidget()
        row.setObjectName("status_row")
        row.setFixedHeight(28)
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 4, 0, 4)

        label = QLabel(label_text)
        row_layout.addWidget(label)

        row_layout.addStretch()

        status = QLabel(status_text)
        status.setObjectName("status_label")
        set_state(status, "tone", "muted")
        row_layout.addWidget(status)

        return row

    def _update_status_row(self, row: QWidget, status_text: str, is_success: bool):
        """Update a status row with new status."""
        status_label = row.findChild(QLabel, "status_label")
        if status_label:
            status_label.setText(status_text)
            set_state(status_label, "tone", "success" if is_success else "warning")

    def _save_whisper_model_to_config(self):
        """Save the selected whisper model to config file."""
        try:
            with _edit_config(default_config_path()) as config:
                _set_if_changed(config, "whisper_model", self._selected_whisper_model)
            return True
        except Exception:
            return False

    def initializePage(self):
        """Check status when page is shown."""
        # Load the currently configured whisper model
        current_whisper_model = "medium"  # Default to medium multilingual
        try:
            cfg = load_settings()
            current_whisper_model = cfg.whisper_model
        except Exception:
            pass

        # Keep the exact saved spelling, including unexpanded local paths.
        from jarvis.config import _load_json
        current_whisper_model = _load_json(default_config_path()).get("whisper_model") or current_whisper_model
        known = {row[0] for row in (*self.WHISPER_MODEL_OPTIONS, *self.WHISPER_MODEL_OPTIONS_EN)}
        self._custom_model = None if current_whisper_model in known else current_whisper_model

        # Detect language mode from the model name
        self._is_english_only = current_whisper_model.endswith(".en")
        self._english_btn.setChecked(self._is_english_only)
        self._multilingual_btn.setChecked(not self._is_english_only)
        self._update_language_info()

        # Set the selected model and rebuild slider
        self._selected_whisper_model = current_whisper_model
        self._rebuild_slider_ui()

        # Refresh MLX status only on Apple Silicon
        if self._is_apple_silicon:
            self._refresh_mlx_status()

    def _refresh_mlx_status(self):
        """Refresh MLX Whisper installation status (Apple Silicon only)."""
        status = check_mlx_whisper_status()

        # Update wizard status
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            wizard.mlx_whisper_status = status

        # Update FFmpeg status
        if status.is_ffmpeg_installed:
            self._update_status_row(self.ffmpeg_status, f"Installed ({status.ffmpeg_path})", True)
            self.install_ffmpeg_btn.setEnabled(False)
            self.install_ffmpeg_btn.setText("FFmpeg Installed")
        else:
            self._update_status_row(self.ffmpeg_status, "Not installed", False)
            self.install_ffmpeg_btn.setEnabled(True)
            self.install_ffmpeg_btn.setText("Install FFmpeg")

        # Update MLX Whisper status
        if status.is_mlx_whisper_installed:
            self._update_status_row(self.mlx_status, "Installed", True)
            self.install_mlx_btn.setEnabled(False)
            self.install_mlx_btn.setText("MLX Whisper Installed")
            self.install_mlx_btn.setVisible(True)
        elif self._is_bundled:
            # In bundled mode, can't pip install - hide the button
            self._update_status_row(self.mlx_status, "Using faster-whisper", True)
            self.install_mlx_btn.setVisible(False)
        else:
            self._update_status_row(self.mlx_status, "Not installed", False)
            self.install_mlx_btn.setEnabled(True)
            self.install_mlx_btn.setText("Install MLX Whisper")
            self.install_mlx_btn.setVisible(True)

        # Update status message based on setup state
        if status.is_fully_setup:
            self.status_label.setText("MLX Whisper is ready! GPU-accelerated speech recognition enabled.")
            set_role(self.status_label, "status-success")
        elif self._is_bundled and not status.is_mlx_whisper_installed:
            # In bundled mode without MLX, faster-whisper is used automatically
            self.status_label.setText("Speech recognition ready using faster-whisper.")
            set_role(self.status_label, "status-success")
        else:
            if not status.is_ffmpeg_installed:
                self.status_label.setText(
                    "Install FFmpeg for audio processing, or continue to save your model selection."
                )
            elif not status.is_mlx_whisper_installed:
                self.status_label.setText(
                    "Install MLX Whisper for GPU acceleration, or continue to save your model selection."
                )
            set_role(self.status_label, "muted")

        self.completeChanged.emit()

    def _install_ffmpeg(self):
        """Install FFmpeg via Homebrew."""
        # Check if Homebrew is installed
        brew_path = shutil.which("brew")
        if not brew_path:
            self.status_label.setText(
                "Homebrew not found. Please install Homebrew first:\n"
                "/bin/bash -c \"$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)\""
            )
            set_role(self.status_label, "status-error")
            return

        self.install_ffmpeg_btn.setEnabled(False)
        self.install_ffmpeg_btn.setText("Installing...")
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.log_output.setVisible(True)
        self.log_output.clear()

        self._worker = CommandWorker([brew_path, "install", "ffmpeg"])
        self._worker.output.connect(self._on_output)
        self._worker.completed.connect(self._on_ffmpeg_installed)
        self._worker.start()

    def _install_mlx_whisper(self):
        """Install MLX Whisper via pip."""
        self.install_mlx_btn.setEnabled(False)
        self.install_mlx_btn.setText("Installing...")
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.log_output.setVisible(True)
        self.log_output.clear()

        # Use the current Python interpreter
        python_path = sys.executable
        self._worker = CommandWorker([python_path, "-m", "pip", "install", "mlx-whisper"])
        self._worker.output.connect(self._on_output)
        self._worker.completed.connect(self._on_mlx_installed)
        self._worker.start()

    def _on_output(self, text: str):
        """Handle command output."""
        self.log_output.append(text)
        scrollbar = self.log_output.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _on_ffmpeg_installed(self, success: bool, message: str):
        """Handle FFmpeg installation completion."""
        self.progress.setVisible(False)
        self.install_ffmpeg_btn.setEnabled(True)
        self.install_ffmpeg_btn.setText("Install FFmpeg")

        if success:
            self._refresh_mlx_status()
        else:
            self.status_label.setText(f"Failed to install FFmpeg: {message}")
            set_role(self.status_label, "status-error")

    def _on_mlx_installed(self, success: bool, message: str):
        """Handle MLX Whisper installation completion."""
        self.progress.setVisible(False)
        self.install_mlx_btn.setEnabled(True)
        self.install_mlx_btn.setText("Install MLX Whisper")

        if success:
            self._refresh_mlx_status()
        else:
            self.status_label.setText(f"Failed to install MLX Whisper: {message}")
            set_role(self.status_label, "status-error")

    def isComplete(self) -> bool:
        """Page is complete when setup is done or skipped."""
        return self._is_complete

    def validatePage(self) -> bool:
        """Save whisper model selection when leaving the page."""
        return self._save_whisper_model_to_config() or _save_failed(self)

    def nextId(self) -> int:
        """Go to Provider Choice so the user can confirm or change
        their LLM runtime before continuing."""
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            return wizard.provider_choice_page_id
        return super().nextId()


class LocationPage(ScrollableWizardPage):
    """Page for configuring location detection."""

    orb_size = "tiny"
    column_width = 720

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")

        layout = QVBoxLayout()
        layout.setSpacing(16)

        self.question("Roughly where are you?",
                      "Location helps Jarvis provide weather, local services, and time-aware responses.")

        # Status card
        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(12)

        status_title = QLabel("Detection Status")
        status_title.setObjectName("panel_title")
        card_layout.addWidget(status_title)
        card_layout.addSpacing(8)

        self.status_label = QLabel("Checking location detection...")
        self.status_label.setWordWrap(True)
        card_layout.addWidget(self.status_label)

        layout.addWidget(card)

        # IP configuration section
        config_card = QFrame()
        config_card.setObjectName("card")
        config_layout = QVBoxLayout(config_card)
        config_layout.setContentsMargins(18, 16, 18, 16)
        config_layout.setSpacing(12)

        config_title = QLabel("Manual Configuration (Optional)")
        config_title.setObjectName("panel_title")
        config_layout.addWidget(config_title)
        config_layout.addSpacing(8)

        config_info = QLabel("If automatic detection fails, you can manually enter your public IP address.")
        config_info.setWordWrap(True)
        set_role(config_info, "muted")
        config_layout.addWidget(config_info)

        config_layout.addSpacing(8)

        # IP input row
        ip_layout = QHBoxLayout()
        ip_layout.setSpacing(12)

        self.ip_input = QLineEdit()
        self.ip_input.setPlaceholderText("Enter your public IP (e.g., 203.0.113.45)")
        self.ip_input.setMinimumHeight(44)
        ip_layout.addWidget(self.ip_input, stretch=1)

        self.test_btn = QPushButton("Test")
        self.test_btn.clicked.connect(self._test_ip)
        self.test_btn.setMinimumHeight(44)
        ip_layout.addWidget(self.test_btn)

        config_layout.addLayout(ip_layout)

        layout.addWidget(config_card)

        # Test result label
        self.test_result_label = QLabel("")
        self.test_result_label.setWordWrap(True)
        layout.addWidget(self.test_result_label)

        # Buttons
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(12)

        self.open_ip_btn = QPushButton("Detect My IP")
        self.open_ip_btn.setObjectName("secondary")
        self.open_ip_btn.setMinimumHeight(44)
        self.open_ip_btn.clicked.connect(self._open_ip_lookup)
        btn_layout.addWidget(self.open_ip_btn)

        self.save_btn = QPushButton("Save IP to Config")
        self.save_btn.setObjectName("success")
        self.save_btn.setMinimumHeight(44)
        self.save_btn.clicked.connect(self._save_ip_to_config)
        self.save_btn.setEnabled(False)
        btn_layout.addWidget(self.save_btn)

        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        # Save status label
        self.save_status_label = QLabel("")
        self.save_status_label.setWordWrap(True)
        layout.addWidget(self.save_status_label)

        self.setLayout(layout)
        self._validated_ip: Optional[str] = None

    def initializePage(self):
        """Check location status when page is shown."""
        self._check_location_status()

    def _check_location_status(self):
        """Check current location detection status."""
        status_parts = []

        if not GEOIP2_AVAILABLE:
            status_parts.append("GeoIP2 library not installed (pip install geoip2)")
        elif not is_location_available():
            db_path = _get_database_path()
            status_parts.append("Jarvis needs a free location file (GeoLite2) to work this out on your PC.")
            status_parts.append("You can skip this and name the place when you ask.")
            status_parts.append("")
            status_parts.append("1. Sign up at maxmind.com/en/geolite2/signup")
            status_parts.append("2. Download GeoLite2-City (MMDB format)")
            status_parts.append(f"3. Save it as {db_path}")
        else:
            status_parts.append("GeoLite2 database found")
            try:
                cfg = load_settings()
                location_context = get_location_context(
                    config_ip=cfg.location_ip_address,
                    auto_detect=cfg.location_auto_detect,
                    resolve_cgnat_public_ip=cfg.location_cgnat_resolve_public_ip,
                )
            except Exception:
                location_context = get_location_context(auto_detect=True, resolve_cgnat_public_ip=True)

            if location_context == "Location: Unknown":
                status_parts.append("Could not detect public IP address")
                status_parts.append("")
                status_parts.append("   Your network likely uses NAT without UPnP support.")
                status_parts.append("   Enter your public IP below to enable location features.")
            else:
                status_parts.append(f"{location_context}")
                status_parts.append("")
                status_parts.append("   Location is working! You can skip this step.")

        self.status_label.setText("\n".join(status_parts))

    def _open_ip_lookup(self):
        """Resolve public IP via OpenDNS and populate the input field."""
        from jarvis.utils.location import _resolve_public_ip_via_opendns
        resolved = _resolve_public_ip_via_opendns()
        if resolved:
            self.ip_input.setText(resolved)
            self.test_result_label.setText(f"Detected public IP: {resolved}")
            set_role(self.test_result_label, "status-success")
        else:
            self.test_result_label.setText("Could not detect public IP via DNS")
            set_role(self.test_result_label, "status-warning")

    def _test_ip(self):
        """Test the entered IP address."""
        ip = self.ip_input.text().strip()

        if not ip:
            self.test_result_label.setText("Please enter an IP address")
            set_role(self.test_result_label, "status-error")
            self.save_btn.setEnabled(False)
            self._validated_ip = None
            return

        import re
        ip_pattern = r'^(\d{1,3}\.){3}\d{1,3}$'
        if not re.match(ip_pattern, ip):
            self.test_result_label.setText("Invalid IP format. Use format: 203.0.113.45")
            set_role(self.test_result_label, "status-error")
            self.save_btn.setEnabled(False)
            self._validated_ip = None
            return

        octets = ip.split('.')
        for octet in octets:
            if int(octet) > 255:
                self.test_result_label.setText("Invalid IP: octets must be 0-255")
                set_role(self.test_result_label, "status-error")
                self.save_btn.setEnabled(False)
                self._validated_ip = None
                return

        if _is_private_ip(ip):
            self.test_result_label.setText("This appears to be a private IP. Use your public IP instead.")
            set_role(self.test_result_label, "status-warning")
            self.save_btn.setEnabled(False)
            self._validated_ip = None
            return

        if _is_cgnat_ip(ip):
            self.test_result_label.setText("This is a CGNAT IP (100.64.0.0/10). Use your true public IP instead.")
            set_role(self.test_result_label, "status-warning")
            self.save_btn.setEnabled(False)
            self._validated_ip = None
            return

        if not is_location_available():
            self.test_result_label.setText("Cannot test: GeoLite2 database not installed")
            set_role(self.test_result_label, "status-warning")
            self.save_btn.setEnabled(True)
            self._validated_ip = ip
            return

        location_info = get_location_info(ip_address=ip)

        if "error" in location_info:
            self.test_result_label.setText("IP not found in database. It may still work.")
            set_role(self.test_result_label, "status-warning")
            self.save_btn.setEnabled(True)
            self._validated_ip = ip
        else:
            city = location_info.get("city", "Unknown")
            country = location_info.get("country", "Unknown")
            self.test_result_label.setText(f"Location: {city}, {country}")
            set_role(self.test_result_label, "status-success")
            self.save_btn.setEnabled(True)
            self._validated_ip = ip

    def _save_ip_to_config(self):
        """Save the validated IP to config file."""
        if not self._validated_ip:
            self.save_status_label.setText("Please test an IP address first")
            set_role(self.save_status_label, "status-error")
            return

        try:
            config_path = default_config_path()
            with _edit_config(config_path) as config:
                config["location_ip_address"] = self._validated_ip

            self.save_status_label.setText(f"Saved to {config_path}")
            set_role(self.save_status_label, "status-success")
            self._check_location_status()

        except Exception:
            self.save_status_label.setText("Could not save config.json. Check the file and try again.")
            set_role(self.save_status_label, "status-error")

    def isComplete(self) -> bool:
        """Page is always complete - location is optional."""
        return True

    def nextId(self) -> int:
        """Go to the personal pages next."""
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            return wizard.name_page_id
        return super().nextId()


class _CloudCheckWorker(KeepAliveWorker):
    """Runs one cloud mode's sign-in check off the UI thread."""
    checked = pyqtSignal(str, object)

    def __init__(self, mode: str, parent=None):
        super().__init__(parent)
        self.mode = mode

    def run(self):
        try:
            reason = check_cloud_mode(self.mode)
        except Exception as exc:
            from jarvis.debug import debug_log
            debug_log(f"{self.mode} sign-in check raised {type(exc).__name__}", "setup")
            reason = "start_failed"
        self.checked.emit(self.mode, reason)


class CloudModesPage(ScrollableWizardPage):
    """Optional step that allows the Claude and Codex reply modes (``bridge/bridge.spec.md``).

    Ticking a switch sets only ``claude_enabled`` / ``codex_enabled``: Jarvis still starts in
    local mode and the user switches when they want to. Each card shows whether the CLI is
    installed and signed in, and how to fix it when it is not.
    """

    column_width = 720

    MODES = {
        "claude": ("Allow Claude Mode", "Claude Code",
                   "Lets you switch Jarvis to Claude. In Claude mode, your requests, the context you "
                   "choose to share and tool results are sent to Anthropic using your own Claude "
                   "subscription sign-in."),
        "codex": ("Allow Codex Mode", "Codex",
                  "Lets you switch Jarvis to ChatGPT through Codex. In Codex mode, your requests, the "
                  "context you choose to share and tool results are sent to OpenAI using your own "
                  "ChatGPT sign-in."),
    }
    STATUS = {
        None: "installed and signed in",
        "not_found": "not installed",
        "signed_out": "not signed in",
        "api_key_auth": "signed in with an API key",
        "unsupported": "needs a newer version",
        "start_failed": "could not be checked",
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")
        self._switches: Dict[str, QCheckBox] = {}
        self._status: Dict[str, QLabel] = {}
        self._fix: Dict[str, QLabel] = {}
        self._workers: Dict[str, _CloudCheckWorker] = {}

        layout = QVBoxLayout()
        layout.setSpacing(16)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question(
            "May I ask Claude or ChatGPT?",
            "Optional. Jarvis answers on this computer and works fully offline. If you use Claude or ChatGPT, "
            "you can also allow Jarvis to hand requests to them. Leave both off to keep "
            "everything local.",
        )

        for mode, (switch_text, cli, about) in self.MODES.items():
            card = QFrame()
            card.setObjectName("card")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(18, 14, 18, 14)
            card_layout.setSpacing(6)

            row = QHBoxLayout()
            switch = QCheckBox(switch_text)
            switch.setObjectName("option")
            self._switches[mode] = switch
            row.addWidget(switch)
            row.addStretch()
            status = QLabel(f"{cli}: checking...")
            set_state(status, "tone", "muted")
            self._status[mode] = status
            row.addWidget(status)
            recheck = QPushButton("Check again")
            recheck.setObjectName("secondary")
            recheck.clicked.connect(lambda _=False, m=mode: self.recheck(m))
            row.addWidget(recheck)
            card_layout.addLayout(row)

            description = QLabel(about)
            description.setWordWrap(True)
            description.setObjectName("description")
            card_layout.addWidget(description)

            fix = QLabel("")
            fix.setWordWrap(True)
            fix.setOpenExternalLinks(True)
            fix.setObjectName("detail_panel")
            fix.setVisible(False)
            self._fix[mode] = fix
            card_layout.addWidget(fix)
            layout.addWidget(card)

        note = QLabel(
            "Allowing a mode does not switch to it: Jarvis starts in local mode. Say \"use Claude\" "
            "or \"use ChatGPT\", or choose a mode from the tray, when you want one. You can change "
            "this later in Settings. For a separately billed model API, use Settings > Assistant > Custom API. "
            "In API mode requests, shared context and tool results go to your chosen provider."
        )
        note.setWordWrap(True)
        set_role(note, "muted")
        layout.addWidget(note)
        layout.addStretch()
        self.setLayout(layout)

    @staticmethod
    def _fix_text(mode: str, reason: str) -> str:
        cli = CloudModesPage.MODES[mode][1]
        fixes = {
            "claude": {
                "not_found": f"Install {link('https://claude.com/claude-code', 'Claude Code')}, "
                             "then press Check again.",
                "signed_out": "Run <b>claude auth login</b> in a terminal and sign in with your Claude "
                              "subscription, then press Check again.",
                "api_key_auth": "Claude mode only uses a Claude subscription sign-in, never an API key. "
                                "Run <b>claude auth login</b> and sign in with your subscription, then "
                                "press Check again.",
            },
            "codex": {
                "not_found": f"Install the {link('https://developers.openai.com/codex', 'Codex app or CLI')}, "
                             "then press Check again.",
                "signed_out": "Open the Codex app, or run <b>codex login</b>, and sign in with ChatGPT, "
                              "then press Check again.",
                "api_key_auth": "Codex mode only uses a ChatGPT sign-in, never an API key. Sign in with "
                                "ChatGPT in the Codex app or with <b>codex login</b>, then press Check again.",
                "unsupported": "This Codex version is too old for Jarvis. Update Codex, then press "
                               "Check again.",
            },
        }
        return fixes[mode].get(reason, f"{cli} could not be checked. You can still allow it now; "
                                       "Jarvis checks again when you switch to it.")

    def initializePage(self):
        try:
            from jarvis.config import default_config_path, _load_json
            config = _load_json(default_config_path()) or {}
        except Exception:
            config = {}
        for mode, switch in self._switches.items():
            switch.setChecked(config.get(f"{mode}_enabled") is True)
            self.recheck(mode)

    def recheck(self, mode: str):
        """Check one CLI again in the background."""
        if mode in self._workers:
            return
        cli = self.MODES[mode][1]
        self._status[mode].setText(f"{cli}: checking...")
        set_state(self._status[mode], "tone", "muted")
        worker = _CloudCheckWorker(mode)
        worker.checked.connect(self._on_checked)
        self._workers[mode] = worker
        worker.start()

    def _on_checked(self, mode: str, reason):
        self._workers.pop(mode, None)
        cli = self.MODES[mode][1]
        reason = reason if reason in self.STATUS else "start_failed"
        self._status[mode].setText(f"{cli}: {self.STATUS[reason]}")
        set_state(self._status[mode], "tone", "success" if reason is None else "warning")
        fix = self._fix[mode]
        fix.setText("" if reason is None else self._fix_text(mode, reason))
        fix.setVisible(reason is not None)

    def checking(self) -> bool:
        return bool(self._workers)

    def status_tone(self, mode: str) -> str:
        return str(self._status[mode].property("tone"))

    def fix_text(self, mode: str) -> str:
        fix = self._fix[mode]
        return fix.text() if fix.isVisibleTo(self) else ""

    def isComplete(self) -> bool:
        return True

    def validatePage(self) -> bool:
        """Write only the ``<mode>_enabled`` permissions; ``reply_mode`` is never touched."""
        try:
            from jarvis.config import default_config_path
            with _edit_config(default_config_path()) as config:
                for mode, switch in self._switches.items():
                    if switch.isChecked():
                        config[f"{mode}_enabled"] = True
                    elif config.get(f"{mode}_enabled") is True:
                        del config[f"{mode}_enabled"]
        except Exception:
            return _save_failed(self)
        return True

    def nextId(self) -> int:
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            return wizard.dictation_page_id
        return super().nextId()


class DictationPage(ScrollableWizardPage):
    """Page for configuring dictation (hold-to-dictate) settings."""

    orb_size = "tiny"
    column_width = 720

    @staticmethod
    def _hotkey_options():
        from jarvis.dictation.dictation_engine import format_hotkey_display
        from jarvis.config import _default_dictation_hotkey
        default = _default_dictation_hotkey()
        options = [
            ("ctrl+alt", format_hotkey_display("ctrl+alt")),
            ("ctrl+cmd", format_hotkey_display("ctrl+cmd")),
            ("ctrl+shift+d", format_hotkey_display("ctrl+shift+d")),
            ("ctrl+shift", format_hotkey_display("ctrl+shift")),
        ]
        # Tag the platform default
        return [
            (val, f"{label} (default)" if val == default else label)
            for val, label in options
        ]

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")

        layout = QVBoxLayout()
        layout.setSpacing(12)

        self.question(
            "Want to type by talking?",
            "Hold a hotkey to record speech, release to paste the transcription "
            "into any app. Private, local, and ready when you are.",
        )

        # Enabled checkbox
        self._enabled_check = QCheckBox("  Enable dictation mode")
        self._enabled_check.setChecked(self._load_current_enabled())
        self._enabled_check.setObjectName("option")
        layout.addWidget(self._enabled_check)

        layout.addSpacing(4)

        # Filler removal checkbox
        self._filler_check = QCheckBox("  Remove filler words (um, uh, like) using local LLM")
        self._filler_check.setChecked(self._load_current_filler_removal())
        self._filler_check.setObjectName("option")
        layout.addWidget(self._filler_check)

        filler_note = QLabel(
            "Uses your chat model to clean up dictation output. "
            "Adds a small delay (~1–3 s) after each dictation."
        )
        filler_note.setWordWrap(True)
        filler_note.setObjectName("hint_indented")
        layout.addWidget(filler_note)

        layout.addSpacing(8)

        # Hotkey selection
        hotkey_card = QFrame()
        hotkey_card.setObjectName("card")
        hotkey_layout = QVBoxLayout(hotkey_card)
        hotkey_layout.setContentsMargins(18, 16, 18, 16)
        hotkey_layout.setSpacing(12)

        hotkey_title = QLabel("Dictation Hotkey")
        hotkey_title.setObjectName("panel_title")
        hotkey_layout.addWidget(hotkey_title)

        hotkey_desc = QLabel(
            "Choose the key combination you hold down while speaking. "
            "Double-tap the same hotkey for hands-free mode (continuous recording)."
        )
        hotkey_desc.setWordWrap(True)
        hotkey_desc.setObjectName("description")
        hotkey_layout.addWidget(hotkey_desc)

        self._hotkey_combo = QComboBox()
        for value, label in self._hotkey_options():
            self._hotkey_combo.addItem(label, value)

        # Pre-select the current/default hotkey
        current_hotkey = self._load_current_hotkey()
        if self._hotkey_combo.findData(current_hotkey) < 0:
            from jarvis.dictation.dictation_engine import format_hotkey_display
            self._hotkey_combo.addItem(f"{format_hotkey_display(current_hotkey)} (current)", current_hotkey)
        self._hotkey_combo.setCurrentIndex(self._hotkey_combo.findData(current_hotkey))

        hotkey_layout.addWidget(self._hotkey_combo)
        layout.addWidget(hotkey_card)

        # Tips
        tips_card = QFrame()
        tips_card.setObjectName("card")
        tips_layout = QVBoxLayout(tips_card)
        tips_layout.setContentsMargins(18, 16, 18, 16)
        tips_layout.setSpacing(8)

        tips_title = QLabel("How it Works")
        tips_title.setObjectName("panel_title")
        tips_layout.addWidget(tips_title)

        tips = QLabel(
            "<b>Hold to speak.</b> Release to transcribe and paste.<br><br>"
            "<b>Double-tap for hands-free.</b> Tap again or press Esc to stop.<br><br>"
            "Find past dictations in the tray, and customise your dictionary in Settings."
        )
        tips.setWordWrap(True)
        tips.setObjectName("body")
        tips_layout.addWidget(tips)

        layout.addWidget(tips_card)
        layout.addStretch()
        self.setLayout(layout)

    def _load_current_enabled(self) -> bool:
        from jarvis.config import default_config_path, _load_json
        default = get_default_config()["dictation_enabled"]
        return bool(_load_json(default_config_path()).get("dictation_enabled", default))

    def _load_current_filler_removal(self) -> bool:
        """Load the current filler removal setting from config, defaulting to False."""
        try:
            from jarvis.config import default_config_path, _load_json
            config = _load_json(default_config_path())
            if config and "dictation_filler_removal" in config:
                return bool(config["dictation_filler_removal"])
            return False
        except Exception:
            return False

    def _load_current_hotkey(self) -> str:
        """Load the current hotkey from config, or platform default."""
        try:
            from jarvis.config import default_config_path, _load_json, _default_dictation_hotkey
            config = _load_json(default_config_path())
            if config and "dictation_hotkey" in config:
                return config["dictation_hotkey"]
            return _default_dictation_hotkey()
        except Exception:
            if sys.platform == "win32":
                return "ctrl+cmd"
            return "ctrl+alt"

    def validatePage(self) -> bool:
        """Save dictation settings to config before leaving page."""
        try:
            from jarvis.config import default_config_path
            with _edit_config(default_config_path()) as config:
                enabled = self._enabled_check.isChecked()
                hotkey = self._hotkey_combo.currentData()
                filler_removal = self._filler_check.isChecked()

                _set_if_changed(config, "dictation_enabled", enabled)
                if hotkey:
                    _set_if_changed(config, "dictation_hotkey", hotkey)
                _set_if_changed(config, "dictation_filler_removal", filler_removal)
        except Exception:
            return _save_failed(self)
        return True

    def isComplete(self) -> bool:
        return True

    def nextId(self) -> int:
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            return wizard.mcp_page_id
        return super().nextId()


class MCPPage(ScrollableWizardPage):
    """Page for selecting popular MCP servers to enable."""

    orb_size = "tiny"
    column_width = 720

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")

        layout = QVBoxLayout()
        layout.setSpacing(16)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question(
            "What else should I be able to do?",
            "Optional MCP (Model Context Protocol) servers give Jarvis extra abilities. "
            "Tick any you want, or none; you can change them later in Settings.",
        )

        # Node.js note: only while a ticked server needs Node.js and this computer has none
        self._node_ok = True
        self._node_worker: Optional[CommandWorker] = None
        self._node_box = QWidget()
        self._node_box.setObjectName("clear")
        node_layout = QVBoxLayout(self._node_box)
        node_layout.setContentsMargins(0, 0, 0, 0)
        node_layout.setSpacing(8)
        self._node_note = QLabel("")
        self._node_note.setOpenExternalLinks(True)
        self._node_note.setWordWrap(True)
        self._node_note.setObjectName("detail_panel")
        node_layout.addWidget(self._node_note)
        node_buttons = QHBoxLayout()
        self._install_node_btn = QPushButton("Install Node.js")
        self._install_node_btn.clicked.connect(self._install_node)
        node_buttons.addWidget(self._install_node_btn)
        self._recheck_node_btn = QPushButton("Check again")
        self._recheck_node_btn.setObjectName("secondary")
        self._recheck_node_btn.clicked.connect(self._recheck_node)
        node_buttons.addWidget(self._recheck_node_btn)
        node_buttons.addStretch()
        node_layout.addLayout(node_buttons)
        self._node_progress = QProgressBar()
        self._node_progress.setRange(0, 0)
        self._node_progress.setFixedHeight(6)
        self._node_progress.setTextVisible(False)
        self._node_progress.setVisible(False)
        node_layout.addWidget(self._node_progress)
        self._node_box.setVisible(False)
        self._node_status = QLabel("")
        self._node_status.setWordWrap(True)
        self._node_status.setOpenExternalLinks(True)
        self._node_status.setVisible(False)

        # One row for each wizard-featured entry
        inner_layout = QVBoxLayout()
        inner_layout.setSpacing(18)

        self._checkboxes: Dict[str, QCheckBox] = {}
        for entry in get_wizard_entries():
            card = QFrame()
            card.setObjectName("card")
            card_layout = QHBoxLayout(card)
            card_layout.setContentsMargins(16, 14, 16, 14)
            card_layout.setSpacing(14)

            cb = QCheckBox()
            cb.setChecked(self._is_already_configured(entry.name))
            cb.toggled.connect(self._update_node_note)
            self._checkboxes[entry.name] = cb
            card_layout.addWidget(cb)

            text_layout = QVBoxLayout()
            text_layout.setSpacing(2)

            name_label = QLabel(entry.display_name)
            name_label.setObjectName("heading_large")
            text_layout.addWidget(name_label)

            desc_label = QLabel(entry.description)
            desc_label.setWordWrap(True)
            desc_label.setObjectName("description")
            text_layout.addWidget(desc_label)

            card_layout.addLayout(text_layout, 1)
            inner_layout.addWidget(card)

        # The note sits under the servers it is about.
        inner_layout.addWidget(self._node_box)
        inner_layout.addWidget(self._node_status)
        layout.addLayout(inner_layout)

        # Tip about more MCPs in settings
        tip = QLabel(
            "Many more MCP servers are available in <b>Settings → Connections → Tool servers (MCP)</b>, "
            "including GitHub, Slack, Spotify, and custom servers."
        )
        tip.setWordWrap(True)
        tip.setObjectName("tip")
        layout.addWidget(tip)

        self.setLayout(layout)

    def initializePage(self):
        self._recheck_node()

    def _node_servers_ticked(self) -> List[str]:
        return [e.display_name for e in get_wizard_entries()
                if e.needs_node and e.name in self._checkboxes and self._checkboxes[e.name].isChecked()]

    def _update_node_note(self, *_):
        names = self._node_servers_ticked()
        installing = self._node_worker is not None
        self._node_box.setVisible(installing or (bool(names) and not self._node_ok))
        if not names:
            return
        listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        need = "needs" if len(names) == 1 else "need"
        can_install = node_setup.install_command() is not None
        if can_install:
            how = ("Jarvis can install the official LTS release for you with winget. "
                   "Windows may ask for permission.")
        else:
            how = (f"{link(node_setup.NODE_DOWNLOAD_URL, 'Download Node.js')}, install it, "
                   "then press Check again.")
        self._node_note.setText(f"{listed} {need} Node.js, which this computer does not have yet. {how}")
        self._install_node_btn.setVisible(can_install)
        self._install_node_btn.setEnabled(not installing)
        self._recheck_node_btn.setEnabled(not installing)

    def _show_node_status(self, text: str, tone: str):
        self._node_status.setText(text)
        set_state(self._node_status, "tone", tone)
        self._node_status.setVisible(bool(text))

    def _recheck_node(self):
        self._node_ok = node_setup.node_available()
        if self._node_ok and self._node_status.isVisibleTo(self):
            self._show_node_status("Node.js is ready. The servers you ticked can run.", "success")
        self._update_node_note()

    def _install_node(self):
        """Install Node.js with winget, only because the user pressed the button."""
        command = node_setup.install_command()
        if command is None or self._node_worker is not None:
            return
        self._show_node_status("Installing Node.js with winget...", "muted")
        self._node_progress.setVisible(True)
        self._node_worker = CommandWorker(command)
        self._node_worker.completed.connect(self._on_node_installed)
        self._update_node_note()
        self._node_worker.start()

    def _on_node_installed(self, success: bool, message: str):
        self._node_worker = None
        self._node_progress.setVisible(False)
        self._node_ok = node_setup.node_available()
        if self._node_ok:
            self._show_node_status("Node.js is installed. The servers you ticked can run.", "success")
        elif success:
            self._show_node_status(
                "Node.js was installed, but Jarvis cannot find it yet. Restart Jarvis to finish.",
                "warning")
        else:
            self._show_node_status(
                f"Node.js could not be installed ({message}). You can "
                f"{link(node_setup.NODE_DOWNLOAD_URL, 'download it from nodejs.org')} instead.",
                "warning")
        self._update_node_note()

    def node_note_shown(self) -> bool:
        return self._node_box.isVisibleTo(self)

    def node_status_tone(self) -> str:
        return str(self._node_status.property("tone"))

    @staticmethod
    def _is_already_configured(name: str) -> bool:
        """Check if an MCP server is already in the user's config."""
        try:
            from jarvis.config import default_config_path, _load_json
            config = _load_json(default_config_path())
            return name in (config.get("mcps") or {})
        except Exception:
            return False

    def validatePage(self) -> bool:
        """Save selected MCPs to config before leaving page."""
        try:
            from jarvis.config import default_config_path
            with _edit_config(default_config_path()) as config:
                saved = config.get("mcps")
                saved = saved if isinstance(saved, dict) else {}
                mcps = dict(saved)

                for entry in get_wizard_entries():
                    cb = self._checkboxes.get(entry.name)
                    if cb and cb.isChecked() and entry.name not in mcps:
                        mcps[entry.name] = entry.to_config()
                    elif cb and not cb.isChecked() and entry.name in mcps:
                        del mcps[entry.name]

                if mcps != saved:
                    if mcps:
                        config["mcps"] = mcps
                    else:
                        config.pop("mcps", None)
        except Exception:
            return _save_failed(self)
        return True

    def isComplete(self) -> bool:
        return True

    def nextId(self) -> int:
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            return wizard.search_providers_page_id
        return super().nextId()


class SearchProvidersPage(ScrollableWizardPage):
    """Explain and configure web-search fallback providers.

    Ordering mirrors the runtime fallback chain: DDG → Brave → Wikipedia →
    honest "blocked" envelope. The page is always shown (even when nothing
    needs configuring) because the explainer itself is the point — users
    should understand what Jarvis will and won't reach over the network
    before they start using it.
    """

    orb_size = "tiny"
    column_width = 720

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setTitle("")

        layout = QVBoxLayout()
        layout.setSpacing(16)
        layout.setContentsMargins(28, 20, 28, 20)

        self.question(
            "Where else should I search?",
            "If DuckDuckGo blocks a search or finds nothing useful, Jarvis can send "
            "the search to these services. Only Wikipedia is on by default.",
        )

        # --- Brave Search card ---
        brave_card = QFrame()
        brave_card.setObjectName("card")
        brave_layout = QVBoxLayout(brave_card)
        brave_layout.setContentsMargins(16, 14, 16, 14)
        brave_layout.setSpacing(8)

        brave_title = QLabel("Brave Search (optional)")
        brave_title.setObjectName("heading_large")
        brave_layout.addWidget(brave_title)

        brave_desc = QLabel(
            "When set, Brave becomes the first fallback the moment "
            "DuckDuckGo is rate-limited. Free tier: 2,000 queries/month. "
            "Get a key at "
            f"{link('https://api.search.brave.com/app/keys', 'api.search.brave.com')}."
        )
        brave_desc.setOpenExternalLinks(True)
        brave_desc.setWordWrap(True)
        brave_desc.setObjectName("description")
        brave_layout.addWidget(brave_desc)

        self._brave_input = QLineEdit()
        self._brave_input.setPlaceholderText("BSA... (leave empty to skip)")
        self._brave_input.setEchoMode(QLineEdit.EchoMode.Password)
        if self._brave_key_stored():
            self._brave_input.setPlaceholderText(
                f"Stored in {store_name()}. Type a new key to replace it.")
        brave_layout.addWidget(self._brave_input)

        layout.addWidget(brave_card)

        # --- Wikipedia card ---
        wiki_card = QFrame()
        wiki_card.setObjectName("card")
        wiki_layout = QVBoxLayout(wiki_card)
        wiki_layout.setContentsMargins(16, 14, 16, 14)
        wiki_layout.setSpacing(8)

        wiki_title = QLabel("Wikipedia (zero-config)")
        wiki_title.setObjectName("heading_large")
        wiki_layout.addWidget(wiki_title)

        wiki_desc = QLabel(
            "Last-resort fallback. No key, no account, privacy-light. Uses "
            "the Wikipedia host matching the language Whisper detects in "
            "your utterance, so a Turkish question gets a Turkish answer."
        )
        wiki_desc.setWordWrap(True)
        wiki_desc.setObjectName("description")
        wiki_layout.addWidget(wiki_desc)

        self._wiki_check = QCheckBox("  Enable Wikipedia fallback")
        self._wiki_check.setChecked(self._load_current_wikipedia_enabled())
        wiki_layout.addWidget(self._wiki_check)

        layout.addWidget(wiki_card)

        tip = QLabel(
            "When every provider fails, Jarvis tells you the search was "
            "blocked rather than making something up."
        )
        tip.setWordWrap(True)
        tip.setObjectName("tip")
        layout.addWidget(tip)

        layout.addStretch()

        self.setLayout(layout)

    @staticmethod
    def _brave_key_stored() -> bool:
        try:
            from jarvis import credentials
            from jarvis.config import default_config_path, _load_json
            return (credentials.has_secret("brave_search_api_key")
                    or bool(_load_json(default_config_path()).get("brave_search_api_key")))
        except Exception:
            return False

    @staticmethod
    def _load_current_wikipedia_enabled() -> bool:
        try:
            from jarvis.config import default_config_path, _load_json
            config = _load_json(default_config_path())
            # Default True to match config.py's default.
            val = config.get("wikipedia_fallback_enabled", True)
            return bool(val)
        except Exception:
            return True

    def validatePage(self) -> bool:
        """Persist Brave key + Wikipedia toggle. Only writes non-default
        values to keep config.json minimal (consistent with the settings
        window's "only non-default values written" invariant)."""
        try:
            from jarvis.config import default_config_path
            with _edit_config(default_config_path()) as config:
                # A key left in config.json moves to the credential store; a typed key replaces it.
                from jarvis import credentials
                from jarvis.config import _move_secrets_to_store
                _move_secrets_to_store(config)
                brave_key = (self._brave_input.text() or "").strip()
                if brave_key:
                    if credentials.set_secret("brave_search_api_key", brave_key):
                        config.pop("brave_search_api_key", None)
                    else:
                        QMessageBox.warning(self, "Credential store",
                                            f"The Brave key could not be saved to {store_name()}.")

                wiki_on = bool(self._wiki_check.isChecked())
                # Default is True; only persist when the user diverges from it.
                if wiki_on != bool(config.get("wikipedia_fallback_enabled", True)):
                    if wiki_on:
                        config.pop("wikipedia_fallback_enabled", None)
                    else:
                        config["wikipedia_fallback_enabled"] = False
        except Exception:
            return _save_failed(self)
        return True

    def isComplete(self) -> bool:
        return True

    def nextId(self) -> int:
        wizard = self.wizard()
        if isinstance(wizard, SetupWizard):
            if not wizard.is_location_working():
                return wizard.location_page_id
            return wizard.name_page_id
        return super().nextId()


class CompletePage(ScrollableWizardPage):
    """The last page: ready, what to try, and anything still missing."""

    orb_size = "large"
    column_width = 520
    dot = None
    skippable = False

    _TIPS = (
        "Say \"{wake_word}, what time is it?\" to try me out.",
        "After I reply, carry straight on. There's no need to say my name again.",
        "I live in your system tray (the menu bar on macOS). Right-click me for settings.",
        "Open History > Memory there to see what I remember.",
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFinalPage(True)
        self._checking: Optional[StatusCheckWorker] = None
        self._check_due = False
        self.question("I'm ready.")

        layout = QVBoxLayout()
        layout.setSpacing(12)
        self._missing = text_label("", "notice_warning", centred=True)
        self._missing.hide()
        layout.addWidget(self._missing)
        wake_word = str(_saved_settings().get("wake_word") or get_default_config()["wake_word"]).strip().title()
        for tip in self._TIPS:
            layout.addWidget(text_label(tip.format(wake_word=wake_word), "setupTip", centred=True))
        self.setLayout(layout)

    def initializePage(self):
        wizard = self.wizard()
        self._name = wizard.name_page.saved_name if isinstance(wizard, SetupWizard) else ""
        self._headline("I'm ready")
        self._missing.hide()
        # Shown on its own, as the screenshot tools do, there was no setup whose result needs checking.
        self._check_due = isinstance(wizard, SetupWizard) and wizard.startId() != wizard.complete_page_id

    def showEvent(self, event):
        super().showEvent(event)
        # Start-up does not reopen setup for a missing model, so anything missing is said here.
        if self._check_due and not _uses_openai_compatible():
            self._check_due = False
            self._checking = StatusCheckWorker()
            self._checking.status_ready.connect(self._on_checked)
            self._checking.start()

    def _headline(self, words: str):
        self.question(f"{words}, {self._name}." if self._name else f"{words}.")

    def spoken_question(self) -> str:
        # Nothing is claimed aloud until the check says it is true.
        return "" if self._checking is not None else super().spoken_question()

    def _on_checked(self, status: OllamaStatus):
        self._checking = None
        wizard = self.wizard()
        if not status.is_cli_installed:
            missing = "Ollama isn't installed yet, so I can't answer."
        elif not status.is_server_running:
            missing = "Ollama isn't running, so I can't answer yet. Start it before you talk to me."
        elif status.missing_models:
            missing = ("Some models aren't downloaded yet, so I can't answer properly: "
                       f"{', '.join(status.missing_models)}.")
        else:
            missing = ""
        if missing:
            self._headline("Almost ready")
            self._missing.setText(f"{missing} Help > Setup Wizard in my tray menu sorts it out.")
            self._missing.show()
            debug_log("setup finished with something still missing", "setup")
        if isinstance(wizard, SetupWizard) and wizard.currentPage() is self:
            wizard.speak()

    def first_focus(self):
        wizard = self.wizard()
        return wizard.button(QWizard.WizardButton.FinishButton) if wizard else None

    def orb_activity(self):
        return OrbState.THINKING if self._checking is not None else None

    def nextId(self) -> int:
        """No next page."""
        return -1


def run_setup_wizard() -> bool:
    """
    Run the setup wizard.
    Returns True if setup completed successfully, False if cancelled.
    """
    if not _PYQT6_AVAILABLE:
        raise ImportError(
            "PyQt6 is not available. Install it with: pip install PyQt6\n"
            "On Linux, you may also need: apt-get install libegl1"
        )

    # Create app if not exists
    app = QApplication.instance()
    if app is None:
        app = QApplication([])

    wizard = SetupWizard()
    result = wizard.exec()

    return result == QWizard.DialogCode.Accepted


if __name__ == "__main__":
    # For testing
    app = QApplication(sys.argv)
    wizard = SetupWizard()
    result = wizard.exec()
    print(f"Wizard result: {result}")
    sys.exit(0)
