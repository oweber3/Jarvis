"""The keys of Autopilot: Esc twice ends a session, and the optional hotkey starts Guide or ends it.

Only those keys are acted on. Nothing typed is kept, logged or passed on, and keys other programs inject are ignored.

Adapted from OpenSky's ``monitor.py`` (https://github.com/Abhishek764/opensky), Copyright (c) 2026 Abhishek and
OpenSky contributors, MIT licence; see THIRD_PARTY_NOTICES.md.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from ..debug import debug_log

ESC_WINDOW_SEC = 0.5


def hotkey_text(combo: str) -> str:
    """A combination written as in Settings (``ctrl+alt+g``) in pynput's notation (``<ctrl>+<alt>+g``)."""
    parts = [p.strip().lower() for p in str(combo or "").split("+") if p.strip()]
    names = {"win": "cmd", "windows": "cmd", "control": "ctrl", "escape": "esc"}
    return "+".join(p if len(p) == 1 else f"<{names.get(p, p)}>" for p in parts)


class DoubleEscape:
    """Two separate presses of Esc within the window. A key held down repeats its press, which is not a second one."""

    def __init__(self, on_double: Callable[[], None], clock: Callable[[], float] = time.monotonic):
        self._on_double, self._clock = on_double, clock
        self._last: Optional[float] = None
        self._down = False

    def press(self) -> None:
        if self._down:
            return
        self._down = True
        now = self._clock()
        if self._last is not None and now - self._last <= ESC_WINDOW_SEC:
            self._last = None
            self._on_double()
        else:
            self._last = now

    def release(self) -> None:
        self._down = False

    def reset(self) -> None:
        """Another key came between, so the next Esc is a first one."""
        self._last = None


class KeyWatcher:
    """Listens from ``start`` until ``stop``. The callbacks run on the listener's thread and must return at once."""

    def __init__(self, hotkey: str, on_hotkey: Callable[[], None], on_double_escape: Callable[[], None]):
        self._hotkey_text = hotkey_text(hotkey)
        self._on_hotkey = on_hotkey
        self._escape = DoubleEscape(on_double_escape)
        self._hotkey: Any = None
        self._listener: Any = None

    def start(self) -> bool:
        try:
            from pynput import keyboard
        except Exception as exc:  # noqa: BLE001 - pynput fails in several ways without a desktop
            debug_log(f"key watcher unavailable ({type(exc).__name__})", "autopilot")
            return False
        if self._hotkey_text:
            try:
                self._hotkey = keyboard.HotKey(keyboard.HotKey.parse(self._hotkey_text), self._on_hotkey)
            except ValueError:
                debug_log("Autopilot hotkey not understood; it is off", "autopilot")
                print("  ⚠️ The Autopilot hotkey in Settings is not a key combination I know, so it is off", flush=True)
        self._listener = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        self._listener.daemon = True
        self._listener.start()
        return True

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.stop()

    def _canonical(self, key: Any) -> Any:
        return self._listener.canonical(key) if self._listener is not None else key

    def on_press(self, key: Any, injected: bool = False) -> None:
        if injected:
            return
        if getattr(key, "name", None) == "esc":
            self._escape.press()
        else:
            self._escape.reset()
        if self._hotkey is not None:
            self._hotkey.press(self._canonical(key))

    def on_release(self, key: Any, injected: bool = False) -> None:
        if injected:
            return
        if getattr(key, "name", None) == "esc":
            self._escape.release()
        if self._hotkey is not None:
            self._hotkey.release(self._canonical(key))
