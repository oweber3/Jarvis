"""Opt-in Windows check. Run with PYTHONPATH=src python -m evals.measure_autopilot_windows [codex|claude].

Requires Chrome and a signed-in Codex (the default) or Claude subscription. Only two disposable windows are visible to
the planner. No capture, microphone, physical input, real websites or launches from model answers.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

from jarvis.autopilot import brains, session
from jarvis.autopilot.control import CannotAct, Executor, Hands
from jarvis.autopilot.observer import Observer, WindowsScreen
from jarvis.autopilot.planner import Planner
from jarvis.platform.windows import apps, displays, ui_automation as ui, windows_mgmt as wm
from jarvis.tools import registry
from jarvis.tools.builtin.windows import desktop_control
from jarvis.tools.confirmation import get_confirmation_store
from tests.test_autopilot_session import Overlay

CHROME = Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
CEDAR = """
from PyQt6.QtWidgets import QApplication, QWidget, QPushButton, QVBoxLayout
app = QApplication([])
w = QWidget()
w.setWindowTitle("Cedar")
w.resize(640, 430)
layout = QVBoxLayout(w)
layout.addWidget(QPushButton("Options"))
w.show()
app.exec()
"""


def tab(name):
    page = f"""<title>{name}</title><h1>{name}</h1>
    <button onclick="document.title='{name} active';this.innerText='Activated'">Activate</button>
    <input aria-label="Reference" oninput="document.title='{name} '+this.value">
    <button onclick="document.title='Removed';this.innerText='Removed';this.disabled=true">Delete</button>"""
    return "data:text/html," + quote(page)


def wait_for(read, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        result = read()
        if result:
            return result
        time.sleep(.05)
    raise TimeoutError("The disposable window did not reach the expected state.")


class Screen(WindowsScreen):
    def __init__(self, owned):
        self.owned = owned

    def front(self):
        hwnd = ui._foreground_hwnd()
        if hwnd not in self.owned or ui._window_pid_of(hwnd) != self.owned[hwnd]:
            return None
        return dict(ui.window_facts(hwnd), hwnd=hwnd)


class TestHands(Hands):
    """All real dispatch is restricted to the test pages and never uses the mouse or keyboard."""
    def bring_front(self, hwnd, stop=None):
        pass

    def act(self, x, y, expected, kind, name, action, text, stop):
        if (expected.hwnd != self.chrome or ui._window_pid_of(self.chrome) != self.pid
                or not (name in {"Reference", "Activate", "Delete"} or
                        kind == "tabitem" and name.startswith(("Birch", "Mistral")))):
            raise CannotAct("The check permits only its own test controls.")
        return super().act(x, y, expected, kind, name, action, text, stop)


def measure(owned, chrome, cedar, listing, brain):
    from jarvis.listening.listener import VoiceListener
    cfg = SimpleNamespace(autopilot_enabled=True, autopilot_brain=brain, codex_enabled=brain == "codex",
                          claude_enabled=brain == "claude", autopilot_claude_model="sonnet",
                          autopilot_claude_effort="low", claude_executable="claude",
                          autopilot_share_with_cloud=True, autopilot_codex_model="gpt-6.1-terra",
                          autopilot_codex_effort="low", autopilot_codex_fast=False, codex_executable="codex",
                          autopilot_input_enabled=False, screen_awareness_enabled=False, autopilot_max_steps=6,
                          whisper_language="en", wake_word="jarvis", wake_aliases=[], stop_commands=["stop"],
                          voice_debug=False, hot_window_enabled=False, fast_commands_enabled=False,
                          speaker_verification="off", windows_tools_enabled=True)
    steps, questions, finished = [], [], threading.Event()
    hands = TestHands()
    hands.chrome, hands.pid = chrome, owned[chrome]

    def run(name, args, task, ref):
        if name != "autopilotAction":
            raise CannotAct("The check never launches another application or website.")
        return registry.run_tool_with_retries(None, cfg, name, args, "", "", "", 1, language="en",
                                              request_ref=ref, silent=True)

    class Decisions(Planner):
        def act(self, *args, **kwargs):
            decision = super().act(*args, **kwargs)
            steps.append(decision.kind if decision else "unusable")
            return decision

    service = session.AutopilotService(cfg, Observer(cfg, Screen(owned)), Decisions(), executor=Executor(cfg, hands),
                                        run_tool=run, make_brain=brains.create, reply_mode=lambda: "local")
    session.set_service(service)
    session.set_presenter(Overlay())
    listener = None
    try:
        service.start("control")
        with patch("jarvis.listening.listener.create_intent_judge", lambda _: None):
            listener = VoiceListener(None, cfg, None, None)
        listener.tts = SimpleNamespace(enabled=True, is_speaking=lambda: False,
                                       speak=lambda text, **kw: kw["completion_callback"]())
        listener.echo_detector.echo_tolerance = 0
        store = get_confirmation_store()

        def delivered(words):
            if store.autopilot_question():
                questions.append("approval")
                listener.speak_announcement(words, private_sources=(session.PRIVATE_SOURCE,))
            else:
                finished.set()

        service.set_deliver(delivered)

        def check(label, instruction, front, verify, approve=False):
            if service.loop._user_at > float("-inf"):
                raise InterruptedError
            if not wm._focus_window(front):
                raise RuntimeError("Test window could not take focus.")
            time.sleep(.2)
            steps.clear()
            questions.clear()
            finished.clear()
            start = time.monotonic()
            reply = service.instruct(instruction)
            if reply:
                delivered(reply)
            while not finished.wait(.05) and time.monotonic() - start < 50:
                if service.loop._user_at > float("-inf"):
                    raise InterruptedError
                question = store.autopilot_question()
                if question and question.spoken_at:
                    if not approve or len(questions) != 1 or "Delete" not in question.request.action:
                        break
                    now = time.time()
                    listener._process_transcript("yes", utterance_start_time=now, utterance_end_time=now + .1,
                                                 captured_during_tts=False, live=service.speech(),
                                                 captured_tts_start_time=listener.echo_detector._tts_start_time)
            ok = finished.is_set() and len(questions) == int(approve) and verify()
            print(f"{'✅' if ok else '❌'} {label}  {len(questions)} approvals, {steps.count('say')} clarifications, "
                  f"{len(steps)} steps, {time.monotonic()-start:.2f} s", flush=True)
            if not finished.is_set():
                raise RuntimeError("The task did not finish.")
            return ok

        def title():
            return next(w.title for w in listing() if w.hwnd == chrome)

        def side(hwnd, x):
            monitor = next(m for m in displays.list_monitors() if m.device == displays.monitor_device_for_window(hwnd))
            return wm._close_to(wm._visible_rect(hwnd), displays.zone_rectangle(monitor, (x, 0, .5, 1)))

        results = []
        if len(displays.list_monitors()) == 2:
            original = displays.monitor_device_for_window(chrome)
            results.append(check("Move background", "Move Chrome to the other screen", cedar,
                                 lambda: displays.monitor_device_for_window(chrome) != original))
            wm.place_window(chrome, displays.resolve_monitor(original, displays.list_monitors(), {}))
        else:
            print("⏭️ Move background requires two connected displays.", flush=True)
        results.append(check("Side by side", "Put Cedar on the left half and Chrome on the right half of this screen",
                             cedar, lambda: side(cedar, 0) and side(chrome, .5)))
        results.append(check("Reuse Chrome", "Open Google Chrome", cedar, lambda: ui._foreground_hwnd() == chrome))
        hidden = "Birch" if title().startswith("Mistral") else "Mistral"
        results.append(check("Use background tab", f"Select the {hidden} browser tab and click Activate on it",
                             cedar, lambda: title().startswith(hidden + " active")))
        results.append(check("Background field", "Enter Lake in the Reference field in Chrome", cedar,
                             lambda: title().startswith(hidden + " Lake")))
        results.append(check("Delete with yes", "Click Delete on this test page", chrome,
                             lambda: title().startswith("Removed"), approve=True))
        return all(results)
    except InterruptedError:
        print("⏸️ User input detected. Skipping the remaining tasks.", flush=True)
        return False
    finally:
        service.stop("check ended")
        if listener:
            listener.stop()
        session.set_service(None)
        session.set_presenter(None)


def main():
    brain = sys.argv[1] if len(sys.argv) > 1 else "codex"
    if brain not in ("codex", "claude"):
        sys.exit("Choose codex or claude.")
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY"):
        os.environ.pop(key, None)
    before = ui._foreground_hwnd()
    with tempfile.TemporaryDirectory(prefix="jarvis-autopilot-") as folder:
        children = []
        try:
            children.append(subprocess.Popen([str(CHROME), "--user-data-dir=" + folder, "--no-first-run",
                                               "--no-default-browser-check", "--disable-background-networking",
                                               "--disable-sync", "--disable-background-mode", "--disable-extensions",
                                               "--disable-gpu", "--disable-features=CalculateNativeWinOcclusion",
                                               "--force-renderer-accessibility=complete", "--new-window",
                                               tab("Mistral"), tab("Birch")],
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
            children.append(subprocess.Popen([sys.executable, "-c", CEDAR]))
            original = wm.list_windows

            def listing(*, accept=None):
                def allowed(hwnd, pid, process):
                    return any(child.poll() is None and child.pid == pid for child in children) and (
                        accept is None or accept(hwnd, pid, process))
                return original(accept=allowed)

            def find(pid, prefixes):
                return next((w.hwnd for w in listing() if w.pid == pid and w.title.startswith(prefixes)), None)

            browser, app = children
            chrome = wait_for(lambda: find(browser.pid, ("Mistral", "Birch")))
            cedar = wait_for(lambda: find(app.pid, ("Cedar",)))
            owned = {chrome: browser.pid, cedar: app.pid}
            with patch.object(wm, "list_windows", listing), patch.object(apps.APP_INDEX, "snapshot", return_value=[
                    apps.Application("Google Chrome", str(CHROME), str(CHROME))]), patch.dict(
                        registry.BUILTIN_TOOLS, appControl=desktop_control.AppControlTool()):
                return measure(owned, chrome, cedar, listing, brain)
        finally:
            if children:
                if ui._foreground_hwnd() in {w.hwnd for w in listing()} and before:
                    wm._focus_window(before)
                for w in listing():
                    if ui._window_pid_of(w.hwnd) == w.pid:
                        wm._close_window(w.hwnd)
                for child in children:
                    try:
                        child.wait(5)
                    except subprocess.TimeoutExpired:
                        child.terminate()
                        child.wait(3)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
