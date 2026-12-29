"""What a tool can know about the request and the call it runs in, held in context variables.

- The request scope is set by ``run_reply_engine`` for each request. ``run_tool_with_retries`` notes in
  it when a tool that returns outside content has run, so a later call in the same request can tell
  (routine changes are refused after it, ``routines.spec.md``, Prompt-injection boundary). It also holds
  where the request came from (voice, chat, phone or satellite) and the text-free target pinned by the listener,
  so a tool can refuse what only someone at the PC may do. An action approved in the desktop
  dialog runs later on its own worker, in a fresh scope that keeps only the origin of the request it came
  from.
- The call context is set by ``run_tool_with_retries`` for the duration of one call: the request's
  language, the allowed-tool snapshot of a background bridge request, the bridge request reference
  and, once the user has approved the call, the approved request.

Context variables follow the thread that runs the request, so concurrent requests never see each other.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, FrozenSet, Iterator, Optional


@dataclass
class RequestScope:
    outside_content: bool = False
    origin: Optional[str] = None
    # What the user said or typed, in memory for the request only and never logged.
    text: str = ""
    selection_target: Any = None


@dataclass(frozen=True)
class CallContext:
    language: Optional[str] = None
    # A text request: its output stays out of the console and a confirmation's outcome returns to the chat.
    quiet: bool = False
    # Set when a background bridge runs the call: the tools that request may use.
    allowed_tools: Optional[FrozenSet[str]] = None
    request_ref: Optional[str] = None
    # The ``ConfirmationRequest`` the user approved for this exact call, when there was one.
    approval: Any = None


# The tool a fixed phrase of the user's own named, while the fast path runs it. Nothing a model writes sets this.
_user_command: ContextVar[Optional[str]] = ContextVar("jarvis_user_command", default=None)
_request: ContextVar[Optional[RequestScope]] = ContextVar("jarvis_request_scope", default=None)
_call: ContextVar[Optional[CallContext]] = ContextVar("jarvis_tool_call", default=None)


@contextmanager
def request_scope(origin: Optional[str] = None, text: str = "") -> Iterator[RequestScope]:
    """A fresh scope for one request from ``origin`` saying ``text``; nothing seen in an earlier request carries into it."""
    scope = RequestScope(origin=origin, text=text)
    token = _request.set(scope)
    try:
        yield scope
    finally:
        _request.reset(token)


def note_outside_content() -> None:
    """Record that a tool returning outside content (web, files, screen, clipboard, window titles, MCP) ran in
    this request."""
    scope = _request.get()
    if scope is not None:
        scope.outside_content = True


def outside_content_seen() -> bool:
    scope = _request.get()
    return scope is not None and scope.outside_content


def current_request() -> Optional[RequestScope]:
    """The request in progress on this thread, compared by identity to tell one request from another."""
    return _request.get()


def request_origin() -> Optional[str]:
    """Where the current request came from, or ``None`` outside a request or when its caller named none."""
    scope = _request.get()
    return scope.origin if scope is not None else None


def from_phone() -> bool:
    """Whether the current request came from a paired phone, whose user may not be at the PC."""
    return request_origin() == "phone"


def selection_target():
    """The text-free target pinned before routing this PC voice request."""
    scope = _request.get()
    if scope is not None and scope.selection_target is not None:
        try:
            return scope.selection_target.result(timeout=0.5)
        except TimeoutError:
            return None
    return None


@contextmanager
def user_commanding(tool_name: Optional[str]) -> Iterator[None]:
    """The user's own words named ``tool_name`` (a deterministic fast command), for the duration of its run.
    ``None`` when they did not."""
    token = _user_command.set(tool_name)
    try:
        yield
    finally:
        _user_command.reset(token)


def user_command() -> Optional[str]:
    """The tool the user's own fixed phrase named, or ``None`` for a model's call. A routine started by phrase is
    ``routineControl`` here, whatever its steps are."""
    return _user_command.get()


@contextmanager
def tool_call(context: CallContext) -> Iterator[CallContext]:
    token = _call.set(context)
    try:
        yield context
    finally:
        _call.reset(token)


def current_call() -> CallContext:
    """The context of the tool call in progress on this thread (empty outside one)."""
    return _call.get() or CallContext()
