"""When setup opens at launch: a new install, a missing requirement, and never twice.

``main()`` runs for real with the machine, the start-up card, the tray and the wizard window faked.
See ``desktop_app/desktop_app.spec.md``.
"""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import startup_fakes

from desktop_app import app as app_mod
from desktop_app import setup_wizard, startup_card, updater
from jarvis import config


@pytest.fixture
def database(monkeypatch, tmp_path):
    path = tmp_path / "jarvis.db"
    monkeypatch.setattr(config, "_default_db_path", lambda: str(path))
    return path


def pending():
    return config.read_config_file().get("first_setup_pending") is True


def saved(values):
    config.default_config_path().write_text(json.dumps({"_config_version": 7, **values}), encoding="utf-8")


class TestNewInstall:
    def test_neither_settings_nor_memories_is_a_new_install(self, database):
        app_mod._mark_new_install()
        assert pending()

    def test_existing_settings_are_not_a_new_install(self, database):
        saved({})
        app_mod._mark_new_install()
        assert not pending()

    def test_existing_memories_are_not_a_new_install(self, database):
        database.write_bytes(b"memories")
        app_mod._mark_new_install()
        assert not config.default_config_path().exists()

    @pytest.mark.parametrize("which", ["settings", "memories"])
    def test_a_file_that_cannot_be_read_is_not_a_new_install(self, database, monkeypatch, which):
        hidden = config.default_config_path() if which == "settings" else database
        real = Path.stat

        def stat(path, *args, **kwargs):
            if path == hidden:
                raise PermissionError("denied")
            return real(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)
        app_mod._mark_new_install()
        monkeypatch.setattr(Path, "stat", real)
        assert not config.default_config_path().exists()

    def test_a_flag_that_cannot_be_saved_does_not_stop_start_up(self, database, monkeypatch):
        monkeypatch.setattr(config, "_save_json", lambda *_a: False)
        app_mod._mark_new_install()
        assert not pending()

    def test_the_flag_is_off_by_default(self):
        assert config.get_default_config()["first_setup_pending"] is False


@pytest.fixture
def launch(qapp, monkeypatch, database):
    """Run ``main()`` against a described machine and report what happened."""
    state = SimpleNamespace(
        provider="ollama", missing=False, server=True, wizard=[], dialogs=[], started=False, starts=0,
        accept=False, during=None, unsupported=None, start_error=None, while_stopping=None,
    )

    def settings():
        if state.provider == "openai_compatible":
            return SimpleNamespace(llm_provider="openai_compatible", embedding_provider="openai_compatible",
                                   llm_base_url="http://127.0.0.1:9/v1", llm_chat_model="served")
        return SimpleNamespace(llm_provider="ollama", embedding_provider="", llm_chat_model="",
                               llm_base_url="http://127.0.0.1:11434", ollama_chat_model="gemma4:e2b")

    def run_wizard():
        state.wizard.append(pending())
        if state.during:
            state.during()
        if state.accept:
            setup_wizard.finish_first_setup()
        return state.accept

    class Tray(startup_fakes.Tray):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            state.tray = self

        def start_daemon(self, early=None):
            super().start_daemon(early)
            if state.start_error:
                raise state.start_error
            state.started = True
            state.starts += 1

        def stop_daemon(self):
            state.started = False
            if state.while_stopping:
                act, state.while_stopping = state.while_stopping, None
                act()
            return super().stop_daemon()

    clock = [0.0]

    def needs_setup(force_server_check=False):
        return state.provider == "ollama" and (state.missing or (force_server_check and not state.server))

    for owner, name, value in [
        (app_mod.sys, "argv", ["jarvis"]),
        (app_mod, "acquire_single_instance_lock", lambda: True),
        (app_mod, "check_previous_crash", lambda: None),
        (app_mod, "setup_crash_logging", lambda: None),
        (app_mod, "mark_session_started", lambda: None),
        (app_mod, "mark_session_clean_exit", lambda: None),
        (app_mod, "apply_application_theme", lambda _app: None),
        (app_mod, "confirm_launch_location", lambda: True),
        (app_mod, "check_model_support", lambda: state.unsupported),
        (app_mod, "show_unsupported_model_dialog", lambda _m: state.dialogs.append("model") or True),
        (app_mod, "JarvisSystemTray", Tray),
        (app_mod, "_run_setup_wizard", run_wizard),
        (app_mod.subprocess, "Popen", lambda *_a, **_k: SimpleNamespace(pid=1, returncode=None, poll=lambda: None)),
        (updater, "reconcile_pending_update", lambda: None),
        (startup_card, "StartupCard", startup_fakes.Card),
        (setup_wizard, "should_show_setup_wizard", needs_setup),
        (setup_wizard, "check_ollama_cli", lambda: (True, "ollama")),
        (setup_wizard, "check_ollama_server", lambda **_k: (True, "1.0") if state.server else (False, None)),
        (setup_wizard, "get_required_models", lambda: ["gemma4:e2b"]),
        (setup_wizard, "check_installed_models", lambda _p=None: [] if state.missing else ["gemma4:e2b"]),
        (setup_wizard, "resolve_ollama_path", lambda: "ollama"),
        (config, "load_settings", settings),
        (time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + max(seconds, 15.0))),
        (time, "monotonic", lambda: clock[0]),
    ]:
        monkeypatch.setattr(owner, name, value)
    monkeypatch.setattr("jarvis.utils.vram.detect_total_vram_mb", lambda: None)
    # A start-up failure is reported in a modal box, which must not leave a test waiting.
    from PyQt6.QtWidgets import QMessageBox
    monkeypatch.setattr(QMessageBox, "exec", lambda box: pytest.fail(box.detailedText() or box.text()))

    def run():
        state.code = app_mod.main()
        return state

    state.run = run
    return state


def test_a_new_install_opens_setup_even_when_everything_is_ready(launch):
    launch.accept = True
    result = launch.run()
    assert result.wizard == [True]
    assert result.started and not pending()


def test_leaving_first_time_setup_starts_jarvis_and_does_not_ask_again(launch):
    result = launch.run()
    assert result.code == 0 and result.started
    assert result.wizard == [True]
    assert not pending()


def test_an_existing_install_is_not_interrupted(launch):
    saved({})
    result = launch.run()
    assert result.wizard == [] and result.started


def test_setup_left_unfinished_earlier_opens_again(launch):
    saved({"first_setup_pending": True})
    assert launch.run().wizard == [True]


def test_cancelling_with_a_requirement_missing_exits_and_asks_next_time(launch):
    launch.missing = True
    result = launch.run()
    assert result.code == 0 and not result.started
    assert result.wizard == [True]
    assert pending()


def test_meeting_the_requirement_and_then_leaving_still_starts_jarvis(launch):
    launch.missing = True
    launch.during = lambda: setattr(launch, "missing", False)
    result = launch.run()
    assert result.started and result.wizard == [True]
    assert not pending()


def test_setup_that_could_not_be_opened_is_offered_next_time(launch, monkeypatch):
    monkeypatch.setattr(app_mod, "_run_setup_wizard", lambda: None)
    result = launch.run()
    assert result.started and pending()


def test_skipped_models_do_not_open_a_second_copy(launch):
    launch.missing = True
    launch.accept = True
    result = launch.run()
    assert result.started and len(result.wizard) == 1


def test_a_server_that_stops_answering_after_setup_does_not_reopen_it(launch):
    launch.missing = True
    launch.accept = True
    launch.during = lambda: setattr(launch, "server", False)
    result = launch.run()
    assert result.started and len(result.wizard) == 1


def test_an_unsupported_model_does_not_reopen_finished_setup(launch):
    launch.missing = True
    launch.accept = True
    launch.unsupported = "mystery:7b"
    launch.during = lambda: setattr(launch, "missing", False)
    result = launch.run()
    assert result.started and len(result.wizard) == 1
    assert result.dialogs == []


def test_an_unsupported_model_on_an_existing_install_is_still_offered_setup(launch):
    saved({})
    launch.unsupported = "mystery:7b"
    result = launch.run()
    assert result.dialogs == ["model"] and len(result.wizard) == 1 and result.started


def test_an_unreachable_server_after_setup_offers_no_second_copy(launch, monkeypatch):
    from PyQt6.QtWidgets import QMessageBox

    offered = []
    monkeypatch.setattr(app_mod, "_check_openai_compat_reachable", lambda _cfg: False)
    monkeypatch.setattr(QMessageBox, "exec", lambda dialog: offered.append(
        [button.text() for button in dialog.buttons()]))
    launch.provider = "openai_compatible"
    saved({"first_setup_pending": True, "llm_provider": "openai_compatible"})
    result = launch.run()
    assert len(result.wizard) == 1 and result.started
    # The unreachable warning comes before first-time setup here, so it may still offer the wizard once.
    assert len(offered) == 1


def test_a_server_that_never_starts_on_a_ready_install_still_exits_when_cancelled(launch):
    saved({})
    launch.server = False
    result = launch.run()
    assert result.wizard == [False] and not result.started


class TestAnInstalledJarvisStartsFirst:
    """Everything else Jarvis needs is looked after while he is already listening."""

    @pytest.fixture(autouse=True)
    def installed(self, launch):
        saved({})

    def test_he_is_listening_before_anything_is_checked(self, launch, monkeypatch):
        seen = []
        ready = setup_wizard.should_show_setup_wizard
        monkeypatch.setattr(setup_wizard, "should_show_setup_wizard",
                            lambda *a, **k: seen.append(launch.started) or ready(*a, **k))
        result = launch.run()
        assert seen == [True] and result.starts == 1

    def test_he_is_stopped_while_setup_repairs_something_and_then_comes_back(self, launch):
        launch.missing = True
        launch.accept = True
        during = []
        launch.during = lambda: during.append(launch.started) or setattr(launch, "missing", False)
        result = launch.run()
        assert during == [False] and len(result.wizard) == 1
        assert result.started and result.starts == 2

    def test_cancelling_a_repair_quits(self, launch):
        launch.missing = True
        result = launch.run()
        assert result.code == 0 and len(result.wizard) == 1 and not result.started

    def test_a_failing_check_does_not_take_him_down(self, launch, monkeypatch):
        monkeypatch.setattr(app_mod, "_check_ollama_server_async", lambda: 1 / 0)
        result = launch.run()
        assert result.started and result.starts == 1

    @pytest.mark.parametrize("missing", [False, True])
    def test_quitting_during_the_checks_starts_and_opens_nothing(self, launch, monkeypatch, missing):
        launch.server, launch.missing = False, missing
        started = []
        monkeypatch.setattr(app_mod.subprocess, "Popen", lambda *a, **k: started.append(a))
        needed = app_mod._setup_needed

        def quit_meanwhile(*args, **kwargs):
            launch.tray.quit_app()
            return needed(*args, **kwargs)

        monkeypatch.setattr(app_mod, "_setup_needed", quit_meanwhile)
        result = launch.run()
        assert result.wizard == [] and started == [] and not result.started

    def test_quitting_while_he_is_stopped_for_setup_opens_no_setup(self, launch):
        launch.missing = True
        launch.while_stopping = lambda: launch.tray.quit_app()
        result = launch.run()
        assert result.wizard == [] and not result.started and result.starts == 1

    @pytest.mark.parametrize("error", [None, RuntimeError("no windows")])
    def test_what_started_early_is_let_go_when_the_tray_does_not_take_it(self, launch, monkeypatch, error):
        """Before the error is shown: the message can stay open for hours."""
        from PyQt6.QtWidgets import QMessageBox
        from desktop_app.launcher import EarlyStart
        from jarvis import head_start
        let_go = []
        monkeypatch.setattr("desktop_app.daemon_process.abandon", lambda daemon: let_go.append(daemon))
        monkeypatch.setattr(head_start, "_started", None)
        early_microphone = head_start.HeadStart()
        monkeypatch.setattr(early_microphone, "close", lambda: let_go.append("microphone"))
        shown = []
        monkeypatch.setattr(QMessageBox, "exec", lambda _self: shown.append(list(let_go)))
        launch.start_error = error
        monkeypatch.setattr(head_start, "_started", early_microphone)
        app_mod.main(EarlyStart(daemon="daemon", card=startup_fakes.Card()))
        assert "daemon" in let_go and ("microphone" in let_go) is bool(error)
        assert shown == ([let_go] if error else [])

    def test_an_ollama_he_starts_is_his_to_stop(self, launch, monkeypatch):
        launch.server = False
        answers = iter([(False, None), (True, "1.0")])
        monkeypatch.setattr(app_mod, "_check_ollama_server_async", lambda: next(answers))
        monkeypatch.setattr(app_mod, "_wait_for_ollama_async", lambda *a, **k: (True, "1.0"))
        launch.run()
        assert launch.tray._ollama_runtime_ownership.started_by_jarvis
