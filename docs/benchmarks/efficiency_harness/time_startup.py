"""Times a real desktop start, from the click to "Listening!", with a silent fake microphone.

    python time_startup.py CHECKOUT CONFIG [--runs 5] [--cold-models] [--out result.json]

Runs the desktop app of CHECKOUT on the real display with CONFIG (a temporary copy of the owner's settings),
watches its windows from outside and reads the stamps `startup_shim` puts on every line Jarvis prints. The
app is ended after each run. The live Jarvis must not be running.
"""
import argparse
import ctypes
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

import psutil

HERE = Path(__file__).resolve().parent
user32 = ctypes.windll.user32
user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

LAUNCH = """
import os, sys
root = {root!r}
os.chdir(root)
sys.path.insert(0, os.path.join(root, "src"))
log = open({log!r}, "w", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = log
from desktop_app import main
raise SystemExit(main())
"""


def windows_of(pid):
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            rect = wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            if rect.right > rect.left and rect.bottom > rect.top:
                caption = ctypes.create_unicode_buffer(200)
                user32.GetWindowTextW(hwnd, caption, 200)
                found.append((hwnd, (rect.left, rect.top, rect.right, rect.bottom), caption.value))
        return True

    user32.EnumWindows(visit, 0)
    return found


def unload_models():
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=3) as r:
            for model in json.load(r).get("models", []):
                subprocess.run(["ollama", "stop", model["name"]], capture_output=True)
    except OSError:
        pass


def end_tree(pid):
    try:
        root = psutil.Process(pid)
        tree = [root, *root.children(recursive=True)]
    except psutil.Error:
        return
    for proc in tree:
        try:
            proc.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(tree, timeout=10)


def one_run(checkout, config, out_dir, index, settle, speech, speech_at):
    trace = out_dir / f"trace{index}.tsv"
    trace.unlink(missing_ok=True)
    env = os.environ | {
        "JARVIS_CONFIG_PATH": str(config), "JARVIS_STARTUP_TRACE": str(trace),
        "PYTHONPATH": os.pathsep.join([str(HERE / "startup_shim"), str(Path(checkout) / "src")]),
    }
    code = LAUNCH.format(root=str(checkout), log=str(out_dir / f"console{index}.log"))
    started = time.time()
    if speech:
        env |= {"JARVIS_STARTUP_SPEECH": str(speech), "JARVIS_STARTUP_SPEECH_AT": str(started + speech_at)}
    app = subprocess.Popen([sys.executable, "-c", code], env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    shown, stamps, seen_ready = {}, [], None
    try:
        while time.time() - started < 120 and app.poll() is None:
            now = time.time() - started
            for hwnd, rect, caption in windows_of(app.pid):
                window = shown.setdefault(hwnd, {"first": round(now, 3), "rect": rect, "captions": {}})
                window["last"] = round(now, 3)
                window["captions"].setdefault(caption, round(now, 3))
            if trace.exists():
                stamps = trace.read_text(encoding="utf-8", errors="replace").splitlines()
            if seen_ready is None and any("Listening!" in s for s in stamps):
                seen_ready = now
            if seen_ready is not None and now > seen_ready + settle:
                break
            time.sleep(0.01)
    finally:
        end_tree(app.pid)
        marker = Path(os.environ["LOCALAPPDATA"]) / "Jarvis" / ".crash_marker"
        marker.unlink(missing_ok=True)
    lines = []
    for stamp in stamps:
        when, role, text = (stamp.split("\t", 2) + ["", ""])[:3]
        lines.append((round(float(when) - started, 3), role, text))

    def at(text, role=None):
        return next((t for t, r, line in lines if text in line and role in (None, r)), None)

    return {
        "first_window": min((w["first"] for w in shown.values()), default=None),
        "daemon_started": at("Daemon started"),
        "capturing": at("Hearing you"),
        "listening": at("Listening!"),
        "windows": sorted(shown.values(), key=lambda w: w["first"]),
        "lines": lines,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkout")
    parser.add_argument("config")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--settle", type=float, default=1.0)
    parser.add_argument("--cold-models", action="store_true", help="unload the Ollama models before each run")
    parser.add_argument("--speech", type=Path, help="a phrase to say to Jarvis: raw 16 kHz mono float32")
    parser.add_argument("--speech-at", type=float, default=1.0, help="seconds after the launch it is said")
    parser.add_argument("--out", default="startup.json")
    args = parser.parse_args()
    out_dir = Path(tempfile.mkdtemp(prefix="jarvis-startup-"))
    results = []
    for index in range(args.runs):
        if args.cold_models:
            unload_models()
        result = one_run(Path(args.checkout), Path(args.config), out_dir, index, args.settle,
                         args.speech, args.speech_at)
        results.append(result)
        print({k: result[k] for k in ("first_window", "daemon_started", "capturing", "listening")}, flush=True)
        time.sleep(2)
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    for key in ("first_window", "daemon_started", "capturing", "listening"):
        values = [r[key] for r in results if r[key] is not None]
        if values:
            print(f"{key}: median {statistics.median(values):.2f} s, {min(values):.2f} to {max(values):.2f} s ({len(values)} runs)")
    print("logs:", out_dir)


if __name__ == "__main__":
    main()
