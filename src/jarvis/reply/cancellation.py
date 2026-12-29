"""The Stop signal of one request, held in a context variable.

Voice and text workers set it around the engine. The engine and tools check it between steps
and the model transport uses it to interrupt blocked reads. Background work outside the
request has no signal. See ``reply.spec.md``, Stopping a reply.
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from typing import Callable, Iterator, Optional

from ..debug import debug_log
from ..llm.backend import request_cancel
from ..llm.errors import RequestCancelled


# Queries are serial under the daemon lock. Spare workers let an action that has already
# started finish after Stop without moving the tool off its original query thread.
_queries = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jarvis-query")
_action: ContextVar[Optional[threading.Event]] = ContextVar("jarvis_action", default=None)


class Progress:
    """One disposable spoken update, shared by every stage of an instruction."""

    def __init__(self):
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._claimed = False
        self._retire = None

    def claim(self, retire=None) -> bool:
        with self._lock:
            if self._claimed or self.cancelled.is_set():
                return False
            self._claimed = True
            self._retire = retire
            return True

    def stop(self):
        with self._lock:
            self.cancelled.set()
            retire, self._retire = self._retire, None
        if retire is not None:
            retire()


class EarlyReply(threading.Event):
    """A voice request's normal Stop signal, with a gate opened only at final dispatch."""

    def __init__(self, mode: str):
        super().__init__()
        self.mode = mode
        self.progress = Progress()
        self.approved = threading.Event()
        self.selection_request = None


def wait_for_approval(still_active: Optional[Callable[[], bool]] = None) -> bool:
    """Wait only for speculative speech. Stop and the broker deadline always win."""
    event = current_cancel()
    if isinstance(event, EarlyReply):
        while not event.approved.is_set():
            check_cancelled()
            if still_active is not None and not still_active():
                return False
            event.approved.wait(.02)
    check_cancelled()
    return True


@contextmanager
def cancel_scope(event: threading.Event) -> Iterator[threading.Event]:
    """Make ``event`` the Stop signal of the request that runs inside this block."""
    token = request_cancel.set(event)
    try:
        yield event
    finally:
        request_cancel.reset(token)


def current_cancel() -> Optional[threading.Event]:
    return request_cancel.get()


def stop_request(event: threading.Event) -> None:
    """Stop this request, including a confirmation already handed to speech."""
    from ..tools.confirmation import get_confirmation_store
    event.set()
    if isinstance(progress := getattr(event, "progress", None), Progress):
        progress.stop()
    store = get_confirmation_store()
    pending = store.get_pending()
    if pending is not None and pending.execution_context.get("cancel_event") is event:
        store.discard_pending(pending.request.id, "cancelled")
        debug_log("confirmation of a stopped request discarded", "safety")


def check_cancelled() -> None:
    """Raise :class:`RequestCancelled` when Stop has been pressed for the running request."""
    event = current_cancel()
    if event is not None and event.is_set():
        raise RequestCancelled()


@contextmanager
def running_action() -> Iterator[None]:
    """Only an action inside central safety may outlive the query lock."""
    action = _action.get()
    if action is None or action.is_set():  # unscoped or nested routine step
        check_cancelled()
        yield
        return
    action.set()
    try:
        check_cancelled()
        yield
    finally:
        action.clear()


def run_query(generate: Callable[[], Optional[str]]) -> Optional[str]:
    """Keep the whole engine, including private turn state and tool execution, on one thread.

    Model calls close their own connections and unwind normally. An action already in progress
    keeps its worker until it records its outcome. The registry then raises before another step.
    """
    cancel = current_cancel()
    if cancel is None:
        return generate()
    if cancel.is_set():
        return None
    action = threading.Event()
    context = copy_context()
    context.run(_action.set, action)
    future = _queries.submit(context.run, generate)
    while not future.done():
        if cancel.is_set() and (future.cancel() or action.is_set()):
            debug_log("query stopped, leaving any running action to finish", "planning")
            return None
        wait([future], timeout=0.05)
    return future.result()
