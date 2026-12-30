import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# Robustly locate repository root (directory containing src/jarvis)
_this_file = Path(__file__).resolve()
ROOT = None
for parent in _this_file.parents:
    if (parent / "src" / "jarvis").exists():
        ROOT = parent
        break
if ROOT is None:
    # Fallback to two levels up
    ROOT = _this_file.parent.parent

SRC = ROOT / "src"
# Both ROOT and SRC are on sys.path so tests can write either
#   ``from src.jarvis.x import ...``  (older style, ``src.`` prefix)
# or
#   ``from jarvis.x import ...``      (newer style, no prefix)
# CAUTION: those two import paths resolve to *distinct module instances*.
# A monkeypatch on ``src.jarvis.memory.conversation.X`` does NOT take
# effect on ``jarvis.memory.conversation.X`` and vice versa. When a test
# stubs out a symbol the production code calls, you MUST patch the same
# module instance the production code resolves at runtime. Production code
# in ``src/`` imports without the ``src.`` prefix (e.g. inside endpoint
# handlers it's ``from jarvis.memory.conversation import ...``), so a test
# that monkeypatches a symbol used by production should also import
# without the prefix. This is the convention going forward; the older
# ``from src.X`` style is left in place to avoid a churn-only sweep, but
# do not adopt it for new tests that monkeypatch.
# Add repository root so that 'src' is a package prefix.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
# Also add the src directory (optional, for backwards compatibility with direct 'jarvis' imports)
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


def _sandboxed_config_path() -> Path:
    """Where the running test keeps its settings; an error outside a test, never the user's own file."""
    return Path(os.environ["JARVIS_CONFIG_PATH"])


# Replaced before any test module is imported: ``from jarvis.config import default_config_path`` at the top
# of one keeps whatever it finds then, which the per-test fixture below cannot change.
os.environ.pop("JARVIS_CONFIG_PATH", None)
import jarvis.config  # noqa: E402
jarvis.config.default_config_path = _sandboxed_config_path


def pytest_addoption(parser):
    parser.addoption(
        "--quick", action="store_true", default=False,
        help="leave out tests marked slow (real subprocesses, real waits); the full run keeps them",
    )


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--quick"):
        return
    slow = [item for item in items if item.get_closest_marker("slow")]
    if slow:
        config.hook.pytest_deselected(items=slow)
        items[:] = [item for item in items if not item.get_closest_marker("slow")]


@dataclass
class MockConfig:
    """Minimal config object for unit tests that need a config."""
    # Provider-aware fields. Default to Ollama at localhost so tests
    # that don't care about providers keep the historical behaviour.
    llm_provider: str = "ollama"
    llm_base_url: str = "http://localhost:11434"
    llm_api_key: str = ""
    # ``llm_chat_model`` defaults to empty so tests that pin
    # ``ollama_chat_model = "gpt-oss:20b"`` to exercise the LARGE-model
    # branch get the legacy alias promoted into ``llm_chat_model`` by
    # ``__post_init__`` — same shape ``load_settings()`` produces.
    llm_chat_model: str = ""
    whisper_model: str = "small"
    embedding_provider: str = ""
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = "nomic-embed-text"
    ollama_base_url: str = "http://localhost:11434"
    ollama_chat_model: str = "gemma4:e2b"
    ollama_embed_model: str = "nomic-embed-text"
    db_path: str = ":memory:"
    sqlite_vss_path: Optional[str] = None
    voice_debug: bool = True
    tts_enabled: bool = False
    tts_engine: str = "piper"
    tts_voice: Optional[str] = None
    tts_rate: int = 200
    tts_piper_model_path: Optional[str] = None
    tts_piper_speaker: Optional[int] = None
    tts_piper_length_scale: float = 1.0
    tts_piper_noise_scale: float = 0.667
    tts_piper_noise_w: float = 0.8
    tts_piper_sentence_silence: float = 0.2
    tts_piper_voice: str = "en_GB-alan-medium"
    tts_kokoro_voice: str = "bm_george"
    tts_kokoro_speed: float = 1.0
    tts_kokoro_device: str = "gpu"
    tts_chatterbox_device: str = "cpu"
    tts_chatterbox_audio_prompt: Optional[str] = None
    tts_chatterbox_exaggeration: float = 0.5
    tts_chatterbox_cfg_weight: float = 0.5
    web_search_enabled: bool = True
    brave_search_api_key: str = ""
    wikipedia_fallback_enabled: bool = True
    windows_tools_enabled: bool = True
    windows_app_aliases: Dict[str, str] = field(default_factory=dict)
    windows_monitor_aliases: Dict[str, str] = field(default_factory=dict)
    windows_audio_aliases: Dict[str, str] = field(default_factory=dict)
    windows_window_zones: Dict[str, Dict[str, list]] = field(default_factory=dict)
    windows_workspaces: Dict[str, dict] = field(default_factory=dict)
    routines: Dict[str, dict] = field(default_factory=dict)
    windows_fancyzones_enabled: bool = True
    roku_host: str = ""
    apple_music_enabled: bool = False
    apple_music_country: str = ""
    tts_pc_speakers_enabled: bool = True
    fast_commands_enabled: bool = True
    fast_commands_locales: List[str] = field(default_factory=lambda: ['en'])
    llm_tools_timeout_sec: float = 8.0
    llm_embedding_timeout_sec: float = 10.0
    llm_chat_timeout_sec: float = 45.0
    agentic_max_turns: int = 8
    tool_selection_strategy: str = "embedding"
    fast_model: str = ""
    tool_model: str = ""
    memory_enrichment_max_results: int = 5
    memory_enrichment_source: str = "diary"
    location_enabled: bool = True
    location_ip_address: Optional[str] = None
    location_auto_detect: bool = False
    location_cgnat_resolve_public_ip: bool = False
    location_cache_minutes: int = 60
    dialogue_memory_timeout: int = 300
    llm_thinking_enabled: bool = False
    intent_judge_thinking_enabled: bool = False
    dictation_thinking_enabled: bool = False
    dictation_hotkey: str = "ctrl+alt+space"
    mcps: Dict[str, Any] = field(default_factory=dict)
    use_stdin: bool = True

    def __post_init__(self) -> None:
        # Mirror ``load_settings``: when the provider-aware fields are
        # left empty, promote the legacy ``ollama_*`` aliases. Tests can
        # set either pair and end up with consistent reads on either side.
        if not self.llm_chat_model:
            self.llm_chat_model = self.ollama_chat_model
        if not self.llm_base_url:
            self.llm_base_url = self.ollama_base_url
        if not self.embedding_model:
            self.embedding_model = self.ollama_embed_model


@pytest.fixture(scope="session", autouse=True)
def _quick_server_shutdown():
    """Loopback HTTP servers in tests (fakes and Jarvis's own) notice ``shutdown()`` within 10 ms.

    ``serve_forever`` checks for shutdown once per poll interval (0.5 s by default, 0.25 s for the web
    chat and phone servers), and ``shutdown()`` blocks until it does, so every server a test stopped cost
    up to that long. The interval changes nothing else these servers do.
    """
    import socketserver

    original = socketserver.BaseServer.serve_forever

    def serve_forever(self, poll_interval=0.5):
        return original(self, poll_interval=min(poll_interval, 0.01))

    socketserver.BaseServer.serve_forever = serve_forever
    yield
    socketserver.BaseServer.serve_forever = original


@pytest.fixture(scope="session")
def _sandbox_root(tmp_path_factory):
    return tmp_path_factory.mktemp("jarvis_test_sandboxes")


@pytest.fixture
def _test_sandbox(_sandbox_root):
    """A fresh empty directory for this test's isolation files.

    ``tmp_path_factory.mktemp`` scans every directory already made in the session to pick the next
    number, so calling it from an autouse fixture makes each test slower than the last. ``mkdtemp``
    in one session directory costs the same for the first test and the ten-thousandth.
    """
    import tempfile
    return Path(tempfile.mkdtemp(dir=_sandbox_root))


@pytest.fixture(autouse=True)
def _isolate_user_config_path(_test_sandbox, monkeypatch):
    """Redirect ``default_config_path`` to a per-test sandbox so a test
    that calls ``load_settings`` (or any other code path that resolves the
    user's config) cannot read or overwrite ``~/.config/jarvis/config.json``.

    Tests that need to exercise the loader against specific JSON should
    monkey-patch ``_load_json`` (and ``_save_json`` if the migration would
    trigger a write) directly. This fixture is a belt-and-braces guard so
    a half-mocked test cannot reach the real config file.
    """
    sandbox = _test_sandbox
    monkeypatch.setattr(
        "jarvis.config.default_config_path", lambda: sandbox / "config.json"
    )
    monkeypatch.setenv("JARVIS_CONFIG_PATH", str(sandbox / "config.json"))


class _SilentSetupVoice:
    """A setup voice that is never on this computer: nothing plays and nothing downloads."""

    def ready(self, values):
        return False

    def fetch(self, values, check_cancelled):
        pass


@pytest.fixture(autouse=True)
def _silence_setup_voice(monkeypatch):
    """A test that opens the setup window never speaks through the speakers or fetches a voice."""
    try:
        from desktop_app import setup_voice
    except ImportError:
        return  # no Qt here, so no setup window either
    monkeypatch.setattr(setup_voice, "default_engine", _SilentSetupVoice)


@pytest.fixture(autouse=True)
def _isolate_desktop_referents():
    """Desktop actions can widen the next turn's tool selection only within the same test."""
    from jarvis.memory.desktop_referents import get_desktop_referents

    store = get_desktop_referents()
    store.clear()
    yield
    store.clear()


@pytest.fixture(autouse=True)
def _isolate_routines():
    """Each test starts with no live routines loaded and an empty recent-actions journal."""
    from jarvis.routines import store
    from jarvis.routines.journal import get_journal
    store.reset()
    get_journal().clear()
    yield
    store.reset()
    get_journal().clear()


class _InMemoryCredentialStore:
    """The keyring API over a dict, so no test reads or writes the real credential store."""

    def __init__(self):
        self.items = {}

    def get_password(self, service, username):
        return self.items.get((service, username))

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def delete_password(self, service, username):
        self.items.pop((service, username), None)


@pytest.fixture(autouse=True)
def _isolate_credential_store(monkeypatch):
    """Keep tests away from Windows Credential Manager (API keys live there, not in config)."""
    import jarvis.credentials as credentials
    monkeypatch.setattr(credentials, "_backend", _InMemoryCredentialStore())


@pytest.fixture(autouse=True)
def _never_touch_a_real_tv(request, monkeypatch):
    """Automated runs never press a key on, launch an app on or type into a real TV.

    Unit tests may reach only loopback fakes. ``integration`` tests may also read from a real device
    (GET only). Anything that commands the real TV is ``interactive`` and run by hand."""
    from jarvis.devices import roku

    def guard(method, host):
        if request.node.get_closest_marker("interactive"):
            return
        if host.startswith("127."):
            return
        if method == "GET" and request.node.get_closest_marker("integration"):
            return
        raise AssertionError(f"Automated tests must not send {method} to a real TV ({host})")

    monkeypatch.setattr(roku, "_SEND_GUARD", guard)


@pytest.fixture(autouse=True)
def _never_touch_a_real_hub(request, monkeypatch):
    """Automated runs reach only loopback fakes of Home Assistant and MQTT brokers (smarthome.spec.md).

    Checks against the user's real hub are ``interactive`` and run by hand."""
    import ipaddress
    from jarvis.smarthome import network

    def guard(ip):
        if request.node.get_closest_marker("interactive"):
            return
        if not ipaddress.ip_address(ip).is_loopback:
            raise AssertionError("Automated tests must not connect to a real smart home hub")

    monkeypatch.setattr(network, "_CONNECT_GUARD", guard)


@pytest.fixture
def fake_tv(monkeypatch):
    """A fake Roku TV on loopback (``tests/fake_roku.py``) with the client pointed at it.

    Loopback is allowed here only; production accepts private LAN ranges. Configure a test with
    ``mock_config.roku_host = "127.0.0.1"``."""
    import ipaddress
    from fake_roku import FakeRoku
    from jarvis.devices import roku

    device = FakeRoku()
    monkeypatch.setattr(roku, "ECP_PORT", device.port)
    monkeypatch.setattr(roku, "ALLOWED_NETWORKS", roku.ALLOWED_NETWORKS + (ipaddress.ip_network("127.0.0.0/8"),))
    monkeypatch.setattr(roku, "REPEAT_PAUSE_SEC", 0)
    monkeypatch.setattr(roku, "PLAY_CONFIRM_SEC", 0.3)
    monkeypatch.setattr(roku, "PLAY_POLL_SEC", 0.05)
    roku.reset_devices()
    yield device
    roku.reset_devices()
    device.close()


@pytest.fixture(scope="session")
def _voice_levels_sandbox(tmp_path_factory):
    return tmp_path_factory.mktemp("voice_levels")


@pytest.fixture(autouse=True)
def _isolate_gesture_snap_state(_voice_levels_sandbox, request, monkeypatch):
    """Keep tests from showing the pointer ring of a Jarvis running on this machine: each test gets its own flag."""
    import zlib
    from jarvis.gestures import snap_state

    sandbox = str(_voice_levels_sandbox / f"snap-{zlib.crc32(request.node.nodeid.encode()):08x}")
    monkeypatch.setattr(snap_state, "_channel", snap_state.SnapStateChannel(sandbox))


@pytest.fixture(autouse=True)
def _isolate_voice_levels(_voice_levels_sandbox, request, monkeypatch):
    """Keep tests from moving the orb of a Jarvis running on this machine: each test gets its own levels file."""
    import importlib
    import zlib
    from jarvis.voice_levels import LevelChannel

    sandbox = str(_voice_levels_sandbox / f"levels-{zlib.crc32(request.node.nodeid.encode()):08x}")
    for name in ("jarvis.voice_levels", "src.jarvis.voice_levels"):   # some tests import through ``src.``
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        monkeypatch.setattr(module, "_channel", LevelChannel(sandbox))


@pytest.fixture(autouse=True)
def _isolate_powertoys_files(monkeypatch):
    """Keep tests from reading the developer's real PowerToys FancyZones folder."""
    monkeypatch.setattr("jarvis.platform.windows.displays.fancyzones_directory", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_file_search(request, monkeypatch):
    """Keep unit tests from querying the developer's real Windows Search or Everything index.
    Integration tests query the real index read-only."""
    if request.node.get_closest_marker("integration"):
        return

    def _no_index(query):
        from jarvis.platform.windows.file_search import SearchUnavailable
        raise SearchUnavailable("file search is disabled in unit tests")

    monkeypatch.setattr("jarvis.platform.windows.file_search.find", _no_index)

    # localFiles find: no index answers, so only a scan of a named folder works.
    def _index_offline(sql):
        from jarvis.platform.windows.file_search import SearchUnavailable
        raise SearchUnavailable("the Windows Search index is disabled in unit tests")

    monkeypatch.setattr("jarvis.platform.windows.file_search._everything_running", lambda: False)
    monkeypatch.setattr("jarvis.platform.windows.file_search._execute_windows_search", _index_offline)


@pytest.fixture(autouse=True)
def _never_look_up_the_public_address(request, monkeypatch):
    """Keep unit tests from asking the router (UPnP discovery) or OpenDNS for this PC's public address.

    Location detection falls back to both when a test reaches it without a configured IP (the setup
    wizard's location check does); each waits seconds for an answer and sends packets off the PC.
    Integration tests may still look it up."""
    if request.node.get_closest_marker("integration"):
        return
    from jarvis.utils import location

    monkeypatch.setattr(location, "_get_external_ip_via_upnp", lambda: None)
    monkeypatch.setattr(location, "_resolve_public_ip_via_opendns", lambda timeout=1.5: None)


@pytest.fixture(autouse=True)
def _isolate_orb_state_file(_test_sandbox, monkeypatch):
    """Keep tests from writing the state file a running Jarvis's orb reads."""
    try:
        import desktop_app.face_widget as face_widget
    except Exception:
        return
    monkeypatch.setattr(face_widget, "_get_jarvis_state_file", lambda: str(_test_sandbox / "jarvis_state"))
    monkeypatch.setattr(face_widget, "_jarvis_state_instance", None)


@pytest.fixture
def mock_config():
    """Provide a mock configuration for unit tests."""
    return MockConfig()


@pytest.fixture
def db():
    """Provide an in-memory database for unit tests."""
    from jarvis.memory.db import Database
    database = Database(":memory:", sqlite_vss_path=None)
    yield database
    database.close()


@pytest.fixture
def dialogue_memory():
    """Provide a dialogue memory instance for unit tests."""
    from jarvis.memory.conversation import DialogueMemory
    return DialogueMemory(inactivity_timeout=300, max_interactions=20)


@pytest.fixture(scope="session")
def _qapplication():
    """Keep one QApplication alive for the entire test process.

    Qt requires exactly one QApplication per process.  Re-uses an existing
    instance when present so repeated test runs inside a single session
    don't error.  The offscreen platform is set as a default so headless CI
    (no DISPLAY, no xvfb) can construct a real QApplication instead of
    aborting; machines with a real display are unaffected because the
    platform is only set when it is not already configured.
    """
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    if app.platformName() == "offscreen":
        # Match the screenshot harness. Without fonts Qt measures a box for every character.
        from scripts.ui_windows import load_fonts
        load_fonts()
    app.setQuitOnLastWindowClosed(False)
    yield app


@pytest.fixture
def qapp(_qapplication):
    """Dispose each test's widgets while the shared application is still alive."""
    from PyQt6 import sip
    from PyQt6.QtCore import QCoreApplication, QEvent

    existing = set(_qapplication.topLevelWidgets())
    yield _qapplication
    for widget in _qapplication.topLevelWidgets():
        if widget not in existing and not sip.isdeleted(widget):
            widget.deleteLater()
    # Flush deferred destruction, not unrelated timers or application callbacks.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
