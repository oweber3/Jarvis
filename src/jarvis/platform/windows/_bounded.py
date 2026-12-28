"""Run a blocking OS call on a worker thread with a hard time limit.

Tools execute on the listener thread, so a stuck COM or WinRT call must never
be able to freeze the microphone loop. The worker is a daemon thread: if the
call hangs the caller stops waiting and the worker retains its slot.
"""

from __future__ import annotations

import threading
from typing import Callable, TypeVar

from ...debug import debug_log

T = TypeVar("T")


_WORKER_SLOTS = threading.BoundedSemaphore(16)


class ActionOutcomeUnknown(RuntimeError):
    """A Windows action may have changed state after its wait ended."""

    def __init__(self):
        super().__init__(
            "The Windows action timed out and its outcome is unknown. "
            "The action may still complete. Do not repeat it automatically. "
            "Report the uncertainty and wait for the user to request any further action."
        )


def run_bounded(fn: Callable[[], T], timeout_sec: float, *, mutating: bool = False) -> T:
    """Return the worker's result, or report the caller's deadline."""
    if not _WORKER_SLOTS.acquire(blocking=False):
        debug_log("Windows OS workers are busy", "windows")
        raise TimeoutError("Windows OS workers are busy. This call did not start.")
    box: dict = {}

    def _worker() -> None:
        try:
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
        debug_log(f"Windows OS call exceeded {timeout_sec:g}s (mutating={mutating})", "windows")
        if mutating:
            raise ActionOutcomeUnknown()
        raise TimeoutError(f"OS call did not finish within {timeout_sec:g}s")
    if "error" in box:
        raise box["error"]
    return box["value"]
