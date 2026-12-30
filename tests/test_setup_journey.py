"""The whole first-time setup, driven through the real wizard.

Only the edges are faked: what Ollama reports and does, the audio devices, the graphics card, location
and sign-in checks. Settings and memories are real files in a temporary folder.
See ``desktop_app/setup_wizard.spec.md``.
"""

import json
import sys
import threading
from contextlib import closing
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QLabel, QWizard

from desktop_app import node_setup, settings_window, setup_wizard
from jarvis import config
from jarvis.memory import memory_import
from jarvis.output import voice_preview

PERSONAL = ["AboutYouPage", "PersonalityPage", "BringMemoriesPage", "ConnectPage", "TryItPage", "CompletePage"]
RECOMMENDED, EVERYTHING = True, False
OPENAI = {
    "_config_version": 7, "llm_provider": "openai_compatible", "llm_base_url": "http://127.0.0.1:9/v1",
    "llm_chat_model": "served-model", "embedding_model": "served-embed",
}
CUSTOM = {
    "_config_version": 7, "whisper_model": "small.en", "ollama_chat_model": "my-model:7b",
    "fast_model": "my-fast:1b", "dictation_enabled": False, "dictation_hotkey": "ctrl+alt+j",
    "mcps": {}, "wikipedia_fallback_enabled": True, "claude_enabled": False, "codex_enabled": True,
    "personality": "plain", "voice_device": "2", "apple_music_enabled": True, "unrelated": [1, 2],
}


def wait_for(predicate, message="timed out"):
    for _ in range(250):
        if predicate():
            return
        QTest.qWait(20)
    assert predicate(), message


@pytest.fixture
def world(qapp, monkeypatch, tmp_path):
    """A computer with Ollama ready, which each test can break."""
    path = config.default_config_path()
    database = tmp_path / "jarvis.db"
    monkeypatch.setattr(config, "_default_db_path", lambda: str(database))
    machine = SimpleNamespace(cli=True, server=True, installed=None, commands=[], config=path,
                              database=database, checks=[])

    def installed_models(_path=None):
        if machine.installed is None:
            return list(setup_wizard.get_required_models())
        return list(machine.installed)

    def cli():
        machine.checks.append("cli")
        return (True, "ollama") if machine.cli else (False, None)

    class Process:
        returncode = 0

        def __init__(self, command, **_kwargs):
            machine.commands.append(command[1:])
            if command[1] == "serve":
                machine.server = True
            if command[1] == "pull":
                machine.installed = [*installed_models(), command[2]]
            self.stdout = SimpleNamespace(readline=lambda: "")

        def wait(self):
            return 0

    monkeypatch.setattr(setup_wizard, "check_ollama_cli", cli)
    monkeypatch.setattr(setup_wizard, "check_ollama_server",
                        lambda timeout=5.0: (True, "1.0") if machine.server else (False, None))
    monkeypatch.setattr(setup_wizard, "check_installed_models", installed_models)
    monkeypatch.setattr(setup_wizard, "subprocess", SimpleNamespace(
        Popen=Process, PIPE=-1, STDOUT=-2, DEVNULL=-3, CREATE_NO_WINDOW=0))
    monkeypatch.setattr(setup_wizard, "detect_total_vram_mb", lambda: None)
    monkeypatch.setattr(setup_wizard.SetupWizard, "is_location_working", lambda _self: True)
    monkeypatch.setattr(setup_wizard, "get_location_context", lambda **_k: "Location: Test")
    monkeypatch.setattr(setup_wizard, "is_location_available", lambda: True)
    monkeypatch.setattr(setup_wizard, "check_cloud_mode", lambda _mode: None)
    monkeypatch.setattr(node_setup, "node_available", lambda: True)
    monkeypatch.setattr(settings_window, "get_input_devices",
                        lambda: [("", "System Default"), ("2", "Desk microphone")])
    audio = ModuleType("sounddevice")
    audio.CallbackAbort = audio.CallbackStop = type("Stop", (Exception,), {})
    machine.audio = audio
    monkeypatch.setitem(sys.modules, "sounddevice", audio)
    monkeypatch.setattr(voice_preview, "render_preview",
                        lambda *_a: SimpleNamespace(note=None, samples=np.ones(4, dtype="int16"), sample_rate=8000))
    return machine


def write(world, values):
    """Settings written in a shape no page would produce, so any rewrite shows."""
    world.config.write_text(json.dumps(values, separators=(",", ":")), encoding="utf-8")
    return world.config.read_bytes()


@pytest.fixture
def open_wizard(world):
    wizards = []

    def open_():
        wizard = setup_wizard.SetupWizard()
        wizards.append(wizard)
        wizard.show()
        QTest.qWait(20)
        return wizard

    yield open_
    for wizard in wizards:
        wizard.close()


def name_of(wizard):
    return type(wizard.currentPage()).__name__


def choose(wizard, route):
    wizard.start_page.choose(recommended=route)


def press_next(wizard):
    page = wizard.currentPage()
    next_button = wizard.button(QWizard.WizardButton.NextButton)
    wait_for(next_button.isEnabled, f"Next stayed disabled on {type(page).__name__}")
    next_button.click()
    wait_for(lambda: wizard.currentPage() is not page, f"stayed on {type(page).__name__}")


def satisfy(wizard, world):
    """Do on a technical page what the person would do to meet its requirement."""
    page = wizard.currentPage()
    name = name_of(wizard)
    if name == "OllamaInstallPage" and not world.cli:
        world.cli = True
        page._verify_installation()
    elif name == "OllamaServerPage" and not wizard.button(QWizard.WizardButton.NextButton).isEnabled():
        page._start_server()
        page._verify_server()
    elif name == "ModelsPage" and not wizard.button(QWizard.WizardButton.NextButton).isEnabled():
        page._install_models()


def walk(wizard, world, route=RECOMMENDED):
    """Press Next to the last page, returning the pages seen."""
    pages = [name_of(wizard)]
    choose(wizard, route)
    while name_of(wizard) != "CompletePage":
        satisfy(wizard, world)
        press_next(wizard)
        pages.append(name_of(wizard))
        assert len(pages) < 30, pages
    return pages


def finish(wizard):
    wizard.button(QWizard.WizardButton.FinishButton).click()
    assert wizard.result() == QWizard.DialogCode.Accepted


def test_the_recommended_route_is_chosen_to_begin_with(open_wizard):
    wizard = open_wizard()
    assert name_of(wizard) == "StartPage"
    assert wizard.start_page.recommended_chosen()


def test_recommended_with_everything_ready_goes_straight_to_the_personal_pages(open_wizard, world):
    wizard = open_wizard()
    assert walk(wizard, world) == ["StartPage", *PERSONAL]
    finish(wizard)
    assert not world.config.exists()
    assert world.commands == []


@pytest.mark.parametrize("broken,technical", [
    ({"installed": []}, ["ModelsPage"]),
    ({"server": False}, ["OllamaServerPage"]),
    ({"server": False, "installed": []}, ["OllamaServerPage", "ModelsPage"]),
    ({"cli": False, "server": False, "installed": []}, ["OllamaInstallPage", "OllamaServerPage", "ModelsPage"]),
])
def test_recommended_shows_only_what_is_missing(open_wizard, world, broken, technical):
    vars(world).update(broken)
    wizard = open_wizard()
    assert walk(wizard, world) == ["StartPage", *technical, *PERSONAL]
    finish(wizard)


def test_a_server_that_starts_with_the_install_is_not_asked_about(open_wizard, world):
    world.cli, world.server, world.installed = False, False, []
    wizard = open_wizard()
    press_next(wizard)
    assert name_of(wizard) == "OllamaInstallPage"
    world.server = True
    satisfy(wizard, world)
    press_next(wizard)
    assert name_of(wizard) == "ModelsPage"


def test_models_are_never_downloaded_without_a_click(open_wizard, world):
    world.installed = []
    wizard = open_wizard()
    press_next(wizard)
    assert name_of(wizard) == "ModelsPage"
    assert not wizard.button(QWizard.WizardButton.NextButton).isEnabled()
    assert world.commands == []


def test_a_saved_openai_server_skips_the_ollama_pages(open_wizard, world):
    world.cli, world.server, world.installed = False, False, []
    before = write(world, OPENAI)
    wizard = open_wizard()
    assert walk(wizard, world) == ["StartPage", *PERSONAL]
    finish(wizard)
    assert world.config.read_bytes() == before
    assert world.checks == []


def test_next_waits_for_the_check_before_choosing_the_recommended_route(open_wizard, world, monkeypatch):
    release = threading.Event()
    threads = []

    def slow_cli():
        threads.append(threading.current_thread())
        release.wait(5)
        return True, "ollama"

    monkeypatch.setattr(setup_wizard, "check_ollama_cli", slow_cli)
    wizard = open_wizard()
    next_button = wizard.button(QWizard.WizardButton.NextButton)
    try:
        assert not next_button.isEnabled()
        choose(wizard, EVERYTHING)
        assert next_button.isEnabled()
        choose(wizard, RECOMMENDED)
        assert not next_button.isEnabled()
    finally:
        release.set()
    wait_for(next_button.isEnabled)
    assert threads and threading.main_thread() not in threads


def test_a_failed_check_still_lets_setup_continue(open_wizard, world, monkeypatch):
    def broken():
        raise OSError("no access")

    monkeypatch.setattr(setup_wizard, "check_ollama_status", broken)
    wizard = open_wizard()
    press_next(wizard)
    assert name_of(wizard) == "OllamaInstallPage"


def test_choosing_everything_keeps_the_technical_order(open_wizard, world):
    wizard = open_wizard()
    assert walk(wizard, world, EVERYTHING) == [
        "StartPage", "WhisperSetupPage", "ProviderChoicePage", "WelcomePage", "ModelsPage",
        "CloudModesPage", "DictationPage", "MCPPage", "SearchProvidersPage", *PERSONAL,
    ]
    finish(wizard)


def test_choosing_everything_with_a_saved_openai_server(open_wizard, world):
    write(world, OPENAI)
    wizard = open_wizard()
    assert walk(wizard, world, EVERYTHING) == [
        "StartPage", "WhisperSetupPage", "ProviderChoicePage", "OpenAICompatiblePage",
        "CloudModesPage", "DictationPage", "MCPPage", "SearchProvidersPage", *PERSONAL,
    ]
    finish(wizard)


def test_location_is_still_asked_about_when_detection_fails(open_wizard, world, monkeypatch):
    monkeypatch.setattr(setup_wizard.SetupWizard, "is_location_working", lambda _self: False)
    monkeypatch.setattr(setup_wizard.LocationPage, "initializePage", lambda _self: None)
    wizard = open_wizard()
    pages = walk(wizard, world, EVERYTHING)
    assert pages[pages.index("LocationPage") + 1] == "AboutYouPage"


@pytest.mark.parametrize("route", [RECOMMENDED, EVERYTHING])
@pytest.mark.parametrize("saved", [CUSTOM, OPENAI], ids=["ollama", "openai"])
def test_running_setup_again_and_editing_nothing_changes_nothing(open_wizard, world, route, saved):
    before = write(world, saved)
    wizard = open_wizard()
    walk(wizard, world, route)
    finish(wizard)
    assert world.config.read_bytes() == before
    assert not world.database.exists()


@pytest.mark.parametrize("route", [RECOMMENDED, EVERYTHING], ids=["recommended", "everything"])
def test_back_works_all_the_way_to_the_start_and_forward_again(open_wizard, world, route):
    world.installed = [] if route == RECOMMENDED else None
    wizard = open_wizard()
    forward = walk(wizard, world, route)
    backward = [name_of(wizard)]
    back = wizard.button(QWizard.WizardButton.BackButton)
    while name_of(wizard) != "StartPage":
        assert back.isEnabled() and back.isVisible()
        back.click()
        backward.append(name_of(wizard))
        assert wizard.button(QWizard.WizardButton.CancelButton).isVisible(), name_of(wizard)
    assert backward == forward[::-1]
    assert walk(wizard, world, route)[-1] == "CompletePage"


def test_the_last_page_offers_no_way_to_abandon_setup(open_wizard, world):
    wizard = open_wizard()
    walk(wizard, world)
    QTest.qWait(30)
    assert not wizard.button(QWizard.WizardButton.CancelButton).isVisible()


def _stage(wizard):
    labels = [label for label in wizard.currentPage().findChildren(QLabel) if label.objectName() == "setupStage"]
    return next(index for index, label in enumerate(labels) if label.property("active"))


@pytest.mark.parametrize("route", [RECOMMENDED, EVERYTHING], ids=["recommended", "everything"])
def test_the_stage_header_only_moves_forwards(open_wizard, world, route):
    world.installed = []
    wizard = open_wizard()
    choose(wizard, route)
    stages = [_stage(wizard)]
    while name_of(wizard) != "CompletePage":
        satisfy(wizard, world)
        press_next(wizard)
        stages.append(_stage(wizard))
    assert stages == sorted(stages)


def test_only_finishing_ends_first_time_setup(open_wizard, world):
    write(world, {"_config_version": 7, "first_setup_pending": True})
    wizard = open_wizard()
    wizard.button(QWizard.WizardButton.CancelButton).click()
    assert config.read_config_file()["first_setup_pending"] is True
    wizard = open_wizard()
    walk(wizard, world)
    assert config.read_config_file()["first_setup_pending"] is True
    finish(wizard)
    assert "first_setup_pending" not in config.read_config_file()


def test_setup_still_finishes_when_the_flag_cannot_be_cleared(open_wizard, world, monkeypatch):
    write(world, {"_config_version": 7, "first_setup_pending": True})
    wizard = open_wizard()
    walk(wizard, world)
    monkeypatch.setattr(config, "_save_json", lambda *_a: False)
    finish(wizard)


# Leaving while something is running.

def reach(wizard, world, page_name):
    choose(wizard, RECOMMENDED)
    while name_of(wizard) != page_name:
        press_next(wizard)
    return wizard.currentPage()


def press_escape(wizard):
    QTest.keyClick(wizard.focusWidget() or wizard, Qt.Key.Key_Escape)


def press_exit(wizard):
    wizard.button(QWizard.WizardButton.CancelButton).click()


def close_window(wizard):
    wizard.close()


LEAVE = [press_escape, press_exit, close_window]


@pytest.mark.parametrize("leave", LEAVE)
@pytest.mark.parametrize("page_name", ["AboutYouPage", "BringMemoriesPage"])
def test_leaving_during_a_save_waits_for_it(open_wizard, world, monkeypatch, leave, page_name):
    started, release = threading.Event(), threading.Event()
    real = memory_import.store_facts

    def slow(*args):
        started.set()
        release.wait(5)
        return real(*args)

    monkeypatch.setattr(memory_import, "store_facts", slow)
    wizard = open_wizard()
    page = reach(wizard, world, page_name)
    if page_name == "AboutYouPage":
        page._name.setText("Robin")
        wizard.button(QWizard.WizardButton.NextButton).click()
    else:
        page._paste.setPlainText("The user likes tea.")
        page._review_memories()
        page._remember_memories()
    try:
        wait_for(started.is_set)
        leave(wizard)
        QTest.qWait(30)
        assert wizard.isVisible() and wizard.currentPage() is page
    finally:
        release.set()
    wait_for(lambda: wizard.button(QWizard.WizardButton.CancelButton).isEnabled())
    assert world.database.exists()
    leave(wizard)
    wait_for(lambda: not wizard.isVisible())


@pytest.mark.parametrize("leave", LEAVE)
def test_leaving_during_a_voice_preview_stops_it(open_wizard, world, monkeypatch, leave):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    opened = threading.Event()

    def slow(*_args):
        started.set()
        release.wait(5)
        finished.set()
        return SimpleNamespace(note=None, samples=np.ones(4, dtype="int16"), sample_rate=8000)

    world.audio.OutputStream = lambda **_k: opened.set()
    monkeypatch.setattr(voice_preview, "render_preview", slow)
    wizard = open_wizard()
    page = reach(wizard, world, "PersonalityPage")
    page._preview()
    try:
        wait_for(started.is_set)
        leave(wizard)
        assert not wizard.isVisible()
    finally:
        release.set()
    wait_for(finished.is_set)
    QTest.qWait(50)
    assert not opened.is_set()


@pytest.mark.parametrize("leave", LEAVE)
def test_leaving_during_a_microphone_test_releases_it(open_wizard, world, leave):
    opened, closed = threading.Event(), threading.Event()

    class Stream:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            opened.set()

        def close(self):
            closed.set()

    world.audio.InputStream = Stream
    wizard = open_wizard()
    page = reach(wizard, world, "TryItPage")
    wait_for(page._test.isEnabled)
    page._start_test()
    wait_for(opened.is_set)
    leave(wizard)
    assert not wizard.isVisible()
    wait_for(closed.is_set)


# Help > Setup Wizard while Jarvis is running, with the daemon and desktop in one process.

def test_memories_added_from_help_reach_the_restarted_daemon(world, monkeypatch):
    from desktop_app import app as app_module
    from jarvis import daemon
    from jarvis.memory.conversation import DialogueMemory
    from jarvis.memory.graph import GraphMemoryStore
    from jarvis.memory.graph_ops import build_warm_profile
    from jarvis.memory import vector_backfill
    from jarvis.remote import runtime as remote_runtime
    from jarvis.scheduler import runtime as scheduler_runtime
    from jarvis.voice_link import runtime as voice_link_runtime
    from jarvis.webchat import runtime as web_chat_runtime

    write(world, {"_config_version": 7, "tts_enabled": False, "location_enabled": False,
                  "dictation_enabled": False, "db_path": str(world.database)})
    voice = MagicMock()
    voice.is_alive.return_value = False
    tts = MagicMock(enabled=False)
    for owner, name, value in [
        (daemon, "Database", MagicMock()), (daemon, "VoiceListener", lambda *_a: voice),
        (daemon, "create_tts_engine", lambda **_k: tts), (daemon, "_start_listener_then_tts", MagicMock()),
        (daemon, "start_mcp_discovery", MagicMock()), (daemon, "_install_signal_handlers", lambda: None),
        (scheduler_runtime, "start", MagicMock()), (vector_backfill, "start", MagicMock()),
        (web_chat_runtime, "start", lambda _cfg: None), (remote_runtime, "start", MagicMock()),
        (voice_link_runtime, "start", MagicMock()),
    ]:
        monkeypatch.setattr(owner, name, value)
    running = []

    def start_daemon():
        previous = daemon._global_dialogue_memory  # each run makes its own, replacing the last one
        thread = threading.Thread(target=daemon.main, daemon=True)
        running.append(thread)
        thread.start()
        wait_for(lambda: daemon._global_dialogue_memory not in (None, previous))

    def stop_daemon():
        daemon.request_stop()
        running[-1].join(20)
        return not running[-1].is_alive()

    def use_the_wizard(wizard):
        assert not running[0].is_alive(), "Jarvis must be stopped while setup is open"
        wizard.show()
        page = reach(wizard, world, "AboutYouPage")
        page._name.setText("Robin")
        press_next(wizard)
        while name_of(wizard) != "CompletePage":
            press_next(wizard)
        wizard.button(QWizard.WizardButton.FinishButton).click()
        return wizard.result()

    monkeypatch.setattr(setup_wizard.SetupWizard, "exec", use_the_wizard)
    tray = SimpleNamespace(is_listening=True, stop_daemon=stop_daemon, start_daemon=start_daemon,
                           _set_face_asleep=lambda: None)
    key = DialogueMemory.WARM_PROFILE_CACHE_KEY
    try:
        start_daemon()
        before = daemon._global_dialogue_memory
        before.hot_cache_put(key, "")  # an empty profile, as cached by a turn before setup

        app_module.JarvisSystemTray.show_setup_wizard(tray)

        after = daemon._global_dialogue_memory
        assert len(running) == 2 and after is not before
        assert after.hot_cache_get(key) is None
        with closing(GraphMemoryStore(str(world.database))) as store:
            assert "The user's name is Robin." in build_warm_profile(store)["user"]
    finally:
        if running and running[-1].is_alive():
            stop_daemon()


@pytest.mark.parametrize("was_listening", [True, False])
@pytest.mark.parametrize("accepted", [True, False])
def test_help_setup_brings_back_a_jarvis_that_was_running(monkeypatch, was_listening, accepted):
    """Pages save as they are passed, so leaving part-way must not switch Jarvis off."""
    from desktop_app import app as app_module

    events = []
    monkeypatch.setattr(setup_wizard, "SetupWizard", lambda: SimpleNamespace(
        exec=lambda: events.append("setup") or int(accepted)))
    tray = SimpleNamespace(is_listening=was_listening, _set_face_asleep=lambda: None,
                           stop_daemon=lambda: events.append("stop"), start_daemon=lambda: events.append("start"))

    app_module.JarvisSystemTray.show_setup_wizard(tray)

    expected = (["stop"] if was_listening else []) + ["setup"]
    assert events == expected + (["start"] if was_listening or accepted else [])
