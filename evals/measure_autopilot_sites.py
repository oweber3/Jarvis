"""Time a whole everyday request on real websites, and say where the time went.

Run with PYTHONPATH=src python -m evals.measure_autopilot_sites [codex|claude] [--say "..." --expect "..."] [--runs N].

Opens YouTube and Google Docs in a temporary Chrome profile, signed in to nothing. Only windows of that profile reach
the model, the window list or an action. Stops when the user touches the mouse or keyboard.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from evals.measure_autopilot_windows import CHROME, Screen, wait_for
from jarvis.autopilot import brains, session
from jarvis.autopilot.control import Executor, Hands
from jarvis.autopilot.observer import Observer
from jarvis.autopilot.planner import Planner
from jarvis.platform.windows import apps, displays, ui_automation as ui, websites, windows_mgmt as wm, workspaces
from jarvis.tools import registry
from jarvis.tools.builtin.windows import desktop_control
from tests.test_autopilot_session import Overlay

REQUEST = "Open a YouTube tab on the left and a new Google Docs tab on the right"
LIMIT = 90


def config(brain):
    return SimpleNamespace(
        autopilot_enabled=True, autopilot_brain=brain, codex_enabled=brain == "codex", claude_enabled=brain == "claude",
        autopilot_claude_model="sonnet", autopilot_claude_effort="low", claude_executable="claude",
        autopilot_share_with_cloud=True, autopilot_codex_model="gpt-6.1-terra", autopilot_codex_effort="low",
        autopilot_codex_fast=False, codex_executable="codex", autopilot_input_enabled=True, screen_awareness_enabled=True,
        autopilot_max_steps=25, autopilot_diagnostics=False, fast_commands_enabled=True, fast_commands_locales=["en"],
        windows_tools_enabled=True, windows_monitor_aliases={}, windows_window_zones={}, windows_app_aliases={},
        windows_fancyzones_enabled=False)


class Clock:
    """Seconds spent per part of the work. Parts nested in another count once, for the outer one."""

    def __init__(self):
        self.spent, self.calls, self.longest, self.depth = {}, {}, {}, threading.local()
        self.steps = []

    def wrap(self, owner, name, part):
        real = getattr(owner, name)

        def timed(*args, **kwargs):
            if getattr(self.depth, "busy", False):
                return real(*args, **kwargs)
            self.depth.busy, began = True, time.perf_counter()
            try:
                return real(*args, **kwargs)
            finally:
                self.depth.busy = False
                took = time.perf_counter() - began
                self.spent[part] = self.spent.get(part, 0) + took
                self.longest[part] = max(self.longest.get(part, 0), took)
                self.calls[part] = self.calls.get(part, 0) + 1
        setattr(owner, name, timed)

    def __str__(self):
        return "   ".join(f"{part} {seconds:.1f} s in {self.calls[part]} (longest {self.longest.get(part, 0):.1f})"
                          for part, seconds in sorted(self.spent.items(), key=lambda item: -item[1]))


def run(cfg, listing, pid, request, blank, expect=""):
    class OwnScreen(Screen):
        def front(self):
            hwnd = ui._foreground_hwnd()
            return dict(ui.window_facts(hwnd), hwnd=hwnd) if ui._window_pid_of(hwnd) == pid else None

    clock = Clock()

    class Decisions(Planner):
        def act(self, *args, **kwargs):
            step = super().act(*args, **kwargs)
            clock.steps.append("unusable" if step is None else f"{step.kind} ({len(args[2].targets)} targets{', picture' if args[2].captured else ''})" + "".join(
                f" {a.kind}:{(a.target.name if a.target else a.name) or a.text[:60]!r}" for a in step.actions))
            return step

    observer, planner, hands = Observer(cfg, OwnScreen({})), Decisions(), Hands()
    clock.wrap(planner, "act", "model")
    clock.wrap(observer, "look", "look")
    clock.wrap(observer, "glance", "glance")
    clock.wrap(hands, "windows", "window list")

    def tool(name, args, task, ref):
        began = time.perf_counter()
        try:
            return registry.run_tool_with_retries(None, cfg, name, args, "", "", "", 1, language="en", request_ref=ref,
                                                  silent=True)
        finally:
            if name != "autopilotAction":
                clock.spent["launch"] = clock.spent.get("launch", 0) + time.perf_counter() - began
                clock.calls["launch"] = clock.calls.get("launch", 0) + 1

    service = session.AutopilotService(cfg, observer, planner, executor=Executor(cfg, hands), run_tool=tool,
                                       make_brain=brains.create, reply_mode=lambda: "local", watch=False)
    session.set_service(service)
    session.set_presenter(Overlay())
    finished, said = threading.Event(), []
    service.set_deliver(lambda words: (said.append(words), finished.set()))
    try:
        service.start("control")
        time.sleep(3)  # a session is warm long before anyone has finished a sentence
        wm._focus_window(blank)
        time.sleep(.3)
        before = {w.hwnd for w in listing()}
        began = time.perf_counter()
        opened = {}

        def watch():
            while not finished.wait(.05):
                for w in listing():
                    if w.hwnd not in before:
                        opened.setdefault(w.hwnd, time.perf_counter() - began)
        threading.Thread(target=watch, daemon=True).start()
        reply = service.instruct(request, typed=False)
        if reply:
            said.append(reply)
            finished.set()
        while not finished.wait(.05) and time.perf_counter() - began < LIMIT:
            if service.loop._user_at > float("-inf"):
                print("⏸️ User input detected, so I stopped", flush=True)
                return False
        took = time.perf_counter() - began
        time.sleep(1.5)
        sides = {}
        for w in listing():
            monitor = next(m for m in displays.list_monitors() if m.device == displays.monitor_device_for_window(w.hwnd))
            for side, x in (("left", 0), ("right", .5)):
                if w.hwnd != blank and wm._window_state(w.hwnd) != "minimised" and wm._close_to(
                        wm._visible_rect(w.hwnd), displays.zone_rectangle(monitor, (x, 0, .5, 1)), 12):
                    sides[side] = w.title
        titles = [w.title for w in listing()]
        ok = (any(expect.casefold() in title.casefold() for title in titles) if expect else
              "YouTube" in sides.get("left", "") and "Google" in sides.get("right", ""))
        print(f"{'✅' if ok else '❌'} {took:.1f} s   {len(clock.steps)} model calls   windows opened at "
              f"{', '.join(f'{t:.1f}' for t in opened.values()) or 'never'} s\n   ⏱️ {clock}\n   💬 {' / '.join(said) or 'no answer'}",
              flush=True)
        if expect:
            print(f"   🪟 {' / '.join(titles)}", flush=True)
        for step in clock.steps:
            print(f"      {step}", flush=True)
        return ok
    finally:
        service.stop("check ended")
        session.set_service(None)
        session.set_presenter(None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("brain", nargs="?", choices=("codex", "claude"), default="claude")
    parser.add_argument("--say", default=REQUEST)
    parser.add_argument("--expect", default="", help="words the title of a window must hold at the end, for another request")
    parser.add_argument("--runs", type=int, default=1)
    args = parser.parse_args()
    for key in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY"):
        os.environ.pop(key, None)
    before = ui._foreground_hwnd()
    with tempfile.TemporaryDirectory(prefix="jarvis-autopilot-", ignore_cleanup_errors=True) as folder:
        flags = ["--user-data-dir=" + folder, "--no-first-run", "--no-default-browser-check", "--disable-sync",
                 "--disable-background-mode", "--disable-extensions"]
        browser = subprocess.Popen([str(CHROME), *flags, "--new-window", "https://example.com/"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        every = wm.list_windows

        def listing(*, accept=None):
            return every(accept=lambda hwnd, pid, process: pid == browser.pid and (
                accept is None or accept(hwnd, pid, process)))

        def spawn(command):
            subprocess.Popen([command[0], *flags, *command[1:]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        fake_os = SimpleNamespace(**{**vars(os), "startfile": lambda address: spawn([str(CHROME), address])})
        chrome = apps.Application("Google Chrome", str(CHROME), str(CHROME))
        try:
            blank = wait_for(lambda: next((w.hwnd for w in listing()), None))
            time.sleep(2)
            with patch.object(wm, "list_windows", listing), patch.object(workspaces, "_spawn", spawn), \
                    patch.object(websites, "os", fake_os), \
                    patch.object(apps, "os", fake_os), \
                    patch.object(apps.APP_INDEX, "snapshot", return_value=[chrome]), \
                    patch.object(apps.APP_INDEX, "applications", return_value=[chrome]), \
                    patch.dict(registry.BUILTIN_TOOLS, appControl=desktop_control.AppControlTool()):
                results = []
                for _ in range(args.runs):
                    results.append(run(config(args.brain), listing, browser.pid, args.say, blank, args.expect))
                    for w in listing():
                        if w.hwnd != blank:
                            wm._close_window(w.hwnd)
                    time.sleep(1)
                return all(results)
        finally:
            for w in listing():
                wm._close_window(w.hwnd)
            try:
                browser.wait(8)
            except subprocess.TimeoutExpired:
                browser.kill()
            if before:
                wm._focus_window(before)


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
