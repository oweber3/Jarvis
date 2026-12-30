"""Run a blocking OS call on a worker thread with a hard time limit.

Tools execute on the listener thread, so a stuck COM or WinRT call must never
be able to freeze the microphone loop. The worker is a daemon thread: if the
call hangs the caller stops waiting and the worker retains its slot.
"""

from __future__ import annotations

import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

from ...debug import debug_log

T = TypeVar("T")


_WORKER_SLOTS = threading.BoundedSemaphore(16)


@dataclass(frozen=True)
class LaunchGuard:
    """The exact destination and cancellation signal of a confirmed launch."""
    destination: Any
    stop: Any
    zone: Any = None  # the exact part of the display for the new window, ahead of any named zone
    expired: threading.Event = field(default_factory=threading.Event)

    def check(self, destination: Any) -> None:
        if self.destination != destination or self.stop.is_set() or self.expired.is_set():
            raise PermissionError("The launch target changed or the request ended.")


launch_guard: ContextVar[LaunchGuard | None] = ContextVar("launch_guard", default=None)


class ActionOutcomeUnknown(RuntimeError):
    """A Windows action may have changed state after its wait ended."""


class WorkerUnavailable(TimeoutError):
    """All worker slots are occupied, so the requested operation did not start."""


def run_bounded(fn: Callable[[], T], timeout_sec: float, *, mutating: bool = False) -> T:
    """Return the worker's result, or report the caller's deadline."""
    if not _WORKER_SLOTS.acquire(blocking=False):
        debug_log("Windows OS workers are busy", "windows")
        raise WorkerUnavailable("Windows OS workers are busy. This call did not start.")
    box: dict = {}
    guard = launch_guard.get()

    def _worker() -> None:
        try:
            if guard is not None:
                launch_guard.set(guard)
                guard.check(guard.destination)
            box["value"] = fn()
        except BaseException as exc:  # propagate to the caller's thread
            box["error"] = exc
        finally:
            _WORKER_SLOTS.release()

    thread = threading.Thread(target=_worker, name="windows-os-call", daemon=True)
    try:
        thread.start()
    except BaseException:
        _WORKER_SLOTS.release()
        raise
    thread.join(timeout_sec)
    if thread.is_alive():
        if guard is not None:
            guard.expired.set()
        debug_log(f"Windows OS call exceeded {timeout_sec:g}s (mutating={mutating})", "windows")
        if mutating:
            raise ActionOutcomeUnknown(f"Windows action exceeded {timeout_sec:g}s")
        raise TimeoutError(f"OS call did not finish within {timeout_sec:g}s")
    if "error" in box:
        raise box["error"]
    return box["value"]
