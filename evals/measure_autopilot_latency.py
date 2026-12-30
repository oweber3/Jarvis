"""Time a real Guide mark and a verified Control click on a disposable native Windows form.

Run with PYTHONPATH=src python -m evals.measure_autopilot_latency codex (or claude).
Uses the signed-in subscription. Only the off-screen test form is visible to the
planner. No microphone, screenshots, physical input, foreground changes or other apps.
"""
import argparse
import os
from pathlib import Path
from statistics import median
import tempfile
import threading
import time
from types import SimpleNamespace

from jarvis.autopilot import brains, session
from jarvis.autopilot.control import CannotAct, Executor, Hands
from jarvis.autopilot.observer import Observer, WindowsScreen
from jarvis.autopilot.planner import Planner
from jarvis.platform.windows import ui_automation as ui
from jarvis.tools.registry import run_tool_with_retries
from tests.test_autopilot_session import Overlay
from tests.test_ui_automation_native import fixture_window


def measure(form, provider, count):
    cfg = SimpleNamespace(autopilot_brain=provider, autopilot_input_enabled=False, autopilot_diagnostics=False,
                          autopilot_share_with_cloud=True, codex_enabled=provider == "codex",
                          autopilot_codex_model="gpt-6.1-terra", autopilot_codex_effort="low",
                          autopilot_codex_fast=False, claude_enabled=provider == "claude",
                          autopilot_claude_model="sonnet", autopilot_claude_effort="low", claude_executable="claude",
                          screen_awareness_enabled=False, autopilot_max_steps=3, fast_commands_enabled=True,
                          fast_commands_locales=["en"], windows_tools_enabled=True)
    pid = ui._window_pid_of(form.hwnd)
    overlay = Overlay()

    class Screen(WindowsScreen):
        def front(self):
            if ui._window_pid_of(form.hwnd) == pid:
                return {"hwnd": form.hwnd, "application": "Editor"}

    class FormHands(Hands):
        def windows(self, *args):
            return ()

        def watcher(self, on_input):
            return SimpleNamespace(start=lambda: True, stop=lambda: None, alive=True)

        def hit(self, *args):
            return None

        def focused(self):
            return None

        def bring_front(self, *args):
            raise CannotAct("Only the test checkbox may be used.")

        def act(self, x, y, expected, kind, name, action, text, stop):
            if (expected.hwnd, expected.pid, kind, name, action) != (form.hwnd, pid, "checkbox", "Word wrap", "click"):
                raise CannotAct("Only the test checkbox may be used.")
            return super().act(x, y, expected, kind, name, action, text, stop)

    def run(name, args, task, ref):
        if name != "autopilotAction":
            raise CannotAct("The test never opens applications or websites.")
        return run_tool_with_retries(None, cfg, name, args, "", "", "", 1, language="en", request_ref=ref, silent=True)

    screen = Observer(cfg, Screen())
    service = session.AutopilotService(cfg, screen, Planner(), executor=Executor(cfg, FormHands()),
                                        run_tool=run, make_brain=brains.create, reply_mode=lambda: "local",
                                        watch=False)
    session.set_service(service)
    session.set_presenter(overlay)
    finished = threading.Event()
    service.set_deliver(lambda _: finished.set())
    try:
        for level, instruction in (("guide", "Where is Word wrap?"), ("control", "Turn on Word wrap")):
            service.start(level)
            times = []
            for trial in range(count + 1):
                if level == "control" and trial:
                    ui.act("toggle", form.window, "Word wrap", "off")
                wrap = next(t for t in screen.look().targets if t.name == "Word wrap")
                if wrap.state != "off":
                    raise RuntimeError("The fixture did not reset.")
                earlier = form.events()
                overlay.events.clear()
                finished.clear()
                start = time.perf_counter()
                reply = service.instruct(instruction)
                if not reply and not finished.wait(15):
                    raise RuntimeError("No answer in time.")
                elapsed = time.perf_counter() - start
                if level == "control":
                    if screen.glance().state_of(wrap) != "on" or form.events() != earlier + ["toggle:Word wrap=1"]:
                        raise RuntimeError("The checkbox did not change exactly once.")
                elif (not overlay.last("marks") or [m["rect"] for m in overlay.last("marks")["marks"]] != [list(wrap.rect)]
                      or form.events() != earlier):
                    raise RuntimeError("The mark did not identify just the checkbox.")
                if trial:
                    times.append(elapsed)
            print(f"⏱️ {level}   {count} verified   median {median(times):.3f} s   slowest {max(times):.3f} s")
    finally:
        session.set_service(None)
        session.set_presenter(None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("codex", "claude"))
    parser.add_argument("--count", type=int, default=3)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("Choose a positive trial count.")
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY"):
        os.environ.pop(key, None)
    with tempfile.TemporaryDirectory() as folder, fixture_window(Path(folder)) as form:
        measure(form, args.provider, args.count)


if __name__ == "__main__":
    main()
