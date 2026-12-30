"""Loaded by every Python process of a timed start: stamps each printed line and fakes the audio devices.

The harness puts this folder first on PYTHONPATH, so the desktop app and the daemon it starts both load it
and Jarvis itself is not changed.
"""
import builtins
import importlib.abc
import importlib.util
import os
import sys
import time

_TRACE = os.environ.get("JARVIS_STARTUP_TRACE")
_print = builtins.print


def _role():
    return "daemon" if "jarvis.main" in " ".join(sys.orig_argv) else "desktop"


def _stamped_print(*args, **kwargs):
    if args and kwargs.get("file") in (None, sys.stdout):
        try:
            with open(_TRACE, "a", encoding="utf-8") as trace:
                trace.write(f"{time.time():.4f}\t{_role()}\t{' '.join(' '.join(map(str, args)).split())}\n")
        except OSError:
            pass
    _print(*args, **kwargs)


class _FakeAudio(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Import the real sounddevice, then replace its streams with silent ones."""

    def find_spec(self, name, path, target=None):
        if name != "sounddevice":
            return None
        sys.meta_path.remove(self)
        self._real = importlib.util.find_spec(name)
        return importlib.util.spec_from_loader(name, self, origin=self._real.origin)

    def create_module(self, spec):
        return importlib.util.module_from_spec(self._real)

    def exec_module(self, module):
        self._real.loader.exec_module(module)
        import fake_audio
        fake_audio.install(module)


if _TRACE:
    builtins.print = _stamped_print
    sys.meta_path.insert(0, _FakeAudio())
