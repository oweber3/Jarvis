"""Read a verified foreground text range and replace it only in its original editor."""
from __future__ import annotations

import ctypes
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass, field, replace as updated

from ...debug import debug_log
from . import activity, input_control, ui_automation as uia
from ._bounded import ActionOutcomeUnknown, run_bounded

MAX_UNITS = 2000
_TIMEOUT = 6.0
_CHANGED = "The window or selection changed. Select the text and ask again."
_EMPTY = "Select some text in an editor first."
_PASSWORD = "I cannot edit password fields."
_UNSAFE_CLIPBOARD = "I cannot safely preserve this clipboard. Try an editor with accessible text."
_NATIVE = {"edit", "richedit", "richedit20w", "richedit50w", "richeditd2d", "richeditd2dpt"}


class SelectionError(ValueError):
    """A content-free reason safe to show the user."""


@dataclass(frozen=True)
class Target:
    hwnd: int
    pid: int
    focus: int
    offsets: tuple[int, int] | None
    # Input while the model routes can change the text even at the same offsets.
    input_tick: int = field(default=0, compare=False)
    stop: threading.Event | None = field(default=None, compare=False, repr=False)
    password: bool = False


@dataclass(frozen=True)
class Selection:
    target: Target
    runtime_id: tuple
    text: str = field(repr=False)
    reason: str = ""  # non-empty means the result can only be copied
    anchor: tuple = ()


class _GuiInfo(ctypes.Structure):
    _fields_ = [("cbSize", w.DWORD), ("flags", w.DWORD), ("active", w.HWND), ("focus", w.HWND),
                ("capture", w.HWND), ("menu", w.HWND), ("move", w.HWND), ("caret", w.HWND),
                ("rect", w.RECT)]


def _send(hwnd, message, first=0, second=0):
    """Send a system-marshalled message only to this HWND. No foreground keyboard injection."""
    send = uia._user32().SendMessageTimeoutW
    send.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT, ctypes.POINTER(ctypes.c_size_t)]
    send.restype = w.LPARAM
    result = ctypes.c_size_t()
    if not send(hwnd, message, first, second, 0x22, 350, ctypes.byref(result)):  # ABORTIFHUNG | ERRORONEXIT
        raise SelectionError("The editor did not respond in time.")
    return result.value


def _focus() -> Target | None:
    user = uia._user32()
    info = _GuiInfo(cbSize=ctypes.sizeof(_GuiInfo))
    hwnd = user.GetForegroundWindow()
    if not hwnd or not user.GetGUIThreadInfo(0, ctypes.byref(info)) or hwnd != info.active or not info.focus:
        return None
    pid = uia._window_pid(user, hwnd)
    if not pid or uia._window_pid(user, info.focus) != pid or user.GetAncestor(info.focus, 2) != hwnd:
        return None
    offsets = None
    native = uia._window_class(info.focus).casefold() in _NATIVE and not uia._process_elevated(pid, unknown=True)
    password = native and _native_flags(info.focus)[0]
    if native and not password:
        start, end = w.DWORD(), w.DWORD()
        _send(info.focus, 0xB0, ctypes.addressof(start), ctypes.addressof(end))  # EM_GETSEL
        offsets = start.value, end.value
    last = activity._LASTINPUTINFO(cbSize=ctypes.sizeof(activity._LASTINPUTINFO))
    if not user.GetLastInputInfo(ctypes.byref(last)):
        return None
    return Target(hwnd, pid, info.focus, offsets, last.dwTime, password=password)


def pin_for_voice(stop: threading.Event, future: Future | None = None) -> Future:
    """Stamp the target at dispatch, before queueing. Never block the microphone or read text."""
    future = future or Future()
    deadline = time.monotonic() + 0.45

    def pin():
        try:
            target = _focus()
            if target and not stop.is_set() and time.monotonic() < deadline:
                future.set_result(updated(target, stop=stop))
                return
        except Exception:
            debug_log("Selection target unavailable.", "windows")
        future.set_result(None)

    threading.Thread(target=pin, daemon=True, name="jarvis-selection-target").start()
    return future


def _native_flags(hwnd: int) -> tuple[bool, bool]:
    import win32gui
    style = win32gui.GetWindowLong(hwnd, -16)
    return bool(style & 0x20 or _send(hwnd, 0xD2)), bool(style & 0x800)  # ES_PASSWORD, EM_GETPASSWORDCHAR


def _ranges(client, element):
    pattern = client.pattern(element, "text")
    return pattern.GetSelection() if pattern is not None else None


def _word_range(target):
    """Word's native object from this document pane, never a global active document."""
    if uia._window_class(target.focus) != "_WwG":
        return None
    from comtypes.automation import IDispatch
    from comtypes.client.dynamic import Dispatch
    raw = ctypes.POINTER(IDispatch)()
    # OBJID_NATIVEOM on the document pane yields the owning Word Window.
    status = ctypes.windll.oleacc.AccessibleObjectFromWindow(
        w.HWND(target.focus), w.DWORD(0xFFFFFFF0), ctypes.byref(IDispatch._iid_), ctypes.byref(raw))
    if status or not raw:
        return None
    window = Dispatch(raw)
    if int(window.Hwnd) != target.hwnd or window.Document.ReadOnly or window.Document.ProtectionType != -1:
        return None
    return window.Selection.Range.Duplicate


def _addressed_editor(client, element, selected, target, text):
    """Return an anchor and a setter bound to this range. Neither setter leaves its COM apartment."""
    try:
        word = _word_range(target)
        if word is not None:
            if word.End - word.Start <= MAX_UNITS and word.Text == text and "\x07" not in text:
                return ("word", word.StoryType, word.Start, word.End), lambda value: setattr(word, "Text", value)
        elif element.CurrentControlType == 50004:  # UIA_EditControlTypeId
            pattern = client.pattern(element, "text")
            # ValuePattern writes a whole field. Never read or rebuild unselected surrounding text.
            if pattern.DocumentRange.Compare(selected):
                value = client.pattern(element, "value")
                if value and not value.CurrentIsReadOnly and value.CurrentValue == text:
                    return ("field",), value.SetValue
    except Exception:
        debug_log("No verified editor range. Offering Copy.", "windows")
    return (), None


def _selection(client, target, deadline, change):
    element = client.uia.GetFocusedElement()
    if not element or not element.CurrentHasKeyboardFocus or element.CurrentProcessId != target.pid:
        raise SelectionError(_CHANGED)
    # CurrentIsPassword alone defaults to false if a provider omits the property.
    if (element.CurrentIsPassword != 0
            or element.GetCurrentPropertyValueEx(client.m.UIA_IsPasswordPropertyId, True) is not False):
        raise SelectionError(_PASSWORD)
    native = target.offsets is not None
    readonly = not element.CurrentIsEnabled
    if native:
        if element.CurrentNativeWindowHandle != target.focus:
            raise SelectionError(_CHANGED)
        password, locked = _native_flags(target.focus)
        if password:
            raise SelectionError(_PASSWORD)
        readonly |= locked
        start, end = target.offsets
        if end <= start:
            raise SelectionError(_EMPTY)
        if end - start > MAX_UNITS:
            raise SelectionError(f"The selection is too long. Select at most {MAX_UNITS} UTF-16 units.")
    runtime = tuple(element.GetRuntimeId() or ())
    if not runtime or _focus() != target:
        raise SelectionError(_CHANGED)
    ranges = _ranges(client, element)
    if ranges is None:
        if not native:
            raise SelectionError("This app does not expose a text selection.")
        text = _copy(target, deadline)
    else:
        if not ranges.Length:
            raise SelectionError(_EMPTY)
        if ranges.Length != 1:
            raise SelectionError("Select just one continuous block of text.")
        selected = ranges.GetElement(0)
        readonly |= bool(selected.GetAttributeValue(client.m.UIA_IsReadOnlyAttributeId))
        text = selected.GetText(MAX_UNITS + 1)
    if not text or not text.strip():
        raise SelectionError(_EMPTY)
    if len(text.encode("utf-16-le", errors="surrogatepass")) > MAX_UNITS * 2:
        raise SelectionError(f"The selection is too long. Select at most {MAX_UNITS} UTF-16 units.")
    if "\0" in text or _focus() != target:
        raise SelectionError(_CHANGED)
    reason, anchor, setter = "", (), None
    if readonly:
        reason = "The selection is read-only."
    elif not native:
        anchor, setter = _addressed_editor(client, element, selected, target, text)
        if not setter:
            reason = "This editor has no safe replacement method."
    current = Selection(target, runtime, text, reason, anchor)
    if change is None:
        return current
    expected, result = change
    if (not setter or current != expected or element.CurrentIsPassword != 0 or not element.CurrentHasKeyboardFocus
            or not _still_valid(target, deadline)):
        return False
    try:
        setter(result)
    except Exception as exc:
        raise ActionOutcomeUnknown() from exc
    return True


def _read(target, deadline, change=None):
    if target.password:
        raise SelectionError(_PASSWORD)
    if target.pid in uia._own_pids():
        raise SelectionError(_EMPTY)
    if uia._process_elevated(target.pid, unknown=True):
        raise SelectionError("I cannot edit an administrator or protected window.")
    return uia._with_uia(_selection, target, deadline, change)


def capture(target: Target | None) -> Selection:
    def read():
        current = _focus()
        if not target or target != current or target.input_tick != current.input_tick:
            raise SelectionError(_CHANGED)
        selected = _read(target, time.monotonic() + _TIMEOUT - 0.5)
        current = _focus()
        if target != current or target.input_tick != current.input_tick:
            raise SelectionError(_CHANGED)
        return selected

    return run_bounded(read, _TIMEOUT)


def _replace_native(target, text):
    # EM_REPLACESEL with undo enabled. Windows copies the string into the editor process.
    value = ctypes.create_unicode_buffer(text)
    try:
        _send(target.focus, 0xC2, 1, ctypes.addressof(value))
    except SelectionError as exc:
        raise ActionOutcomeUnknown() from exc


def _remaining_capacity(target):
    start, end = target.offsets
    limit = _send(target.focus, 0xD5)  # EM_GETLIMITTEXT
    length = _send(target.focus, 0x0E)  # WM_GETTEXTLENGTH
    return limit - length + end - start


def _still_valid(target, deadline):
    current = _focus()
    return (current == target and current.input_tick == target.input_tick and time.monotonic() < deadline
            and (target.stop is None or not target.stop.is_set()))


def replace(selected: Selection, text: str) -> bool:
    """A fresh read and one addressed operation. A timed-out worker must never edit later."""
    deadline = time.monotonic() + _TIMEOUT - 0.5

    def apply():
        current = _focus()
        if selected.reason or current != selected.target:
            return False
        # The preview itself accepts clicks and keys. From this point, even input that leaves
        # the same offsets and visible text invalidates the replacement.
        target = updated(selected.target, input_tick=current.input_tick)
        if not _still_valid(target, deadline):
            return False
        if target.offsets is None:
            return _read(target, deadline, (selected, text))
        if (len(text.encode("utf-16-le")) // 2 > _remaining_capacity(target)
                or _read(target, deadline) != selected or not _still_valid(target, deadline)):
            return False
        _replace_native(target, text)
        return True

    return run_bounded(apply, _TIMEOUT, mutating=True)


class _Clipboard(input_control._Win32Clipboard):
    """Keep movable memory formats intact, including Unicode, HTML, RTF, file lists and DIBs."""
    @contextmanager
    def opened(self):
        import win32clipboard
        self._open(win32clipboard)
        try:
            self.api = win32clipboard
            yield self
        finally:
            win32clipboard.CloseClipboard()

    @property
    def owner(self):
        return self.api.GetClipboardOwner()

    @property
    def sequence(self):
        return input_control.clipboard_sequence()

    def snapshot(self):
        api = self.api
        saved = {}
        remaining = 16 * 1024 * 1024
        size_of = ctypes.WinDLL("kernel32").GlobalSize
        size_of.argtypes, size_of.restype = [w.HGLOBAL], ctypes.c_size_t
        fmt = 0
        while fmt := api.EnumClipboardFormats(fmt):
            if fmt == 2 and (api.IsClipboardFormatAvailable(8) or api.IsClipboardFormatAvailable(17)):
                continue  # Windows synthesises CF_BITMAP from the preserved DIB.
            if fmt not in {1, 7, 8, 13, 15, 16, 17} and fmt < 0xC000:
                raise SelectionError(_UNSAFE_CLIPBOARD)
            handle = api.GetClipboardDataHandle(fmt)
            size = size_of(handle)
            if not size or size > remaining:
                raise SelectionError(_UNSAFE_CLIPBOARD)
            saved[fmt] = api.GetGlobalMemory(handle)
            remaining -= size
        return saved

    def read(self):
        return self.api.GetClipboardData(self.api.CF_UNICODETEXT)

    def restore(self, snapshot):
        self.api.EmptyClipboard()
        failed = False
        for fmt, data in snapshot.items():
            try:
                self.api.SetClipboardData(fmt, data)
            except Exception:
                failed = True  # preserve every other format we can
        if failed:
            raise SelectionError("Windows could not restore every clipboard format.")


def copy_preserving_clipboard(clipboard, owner, copy, *, valid=lambda: True):
    with clipboard.opened():
        snapshot = clipboard.snapshot()
        before = clipboard.sequence
    if not before or not valid() or clipboard.sequence != before:
        raise SelectionError(_CHANGED)
    generation = None
    try:
        generation = copy()
    finally:
        # Sample immediately after synchronous WM_COPY, then test again under the lock. Never
        # clear a clipboard a user or another app has taken over while we wait for it.
        after = clipboard.sequence if generation is None else generation
        with clipboard.opened():
            if not after or after == before or clipboard.sequence != after or clipboard.owner != owner:
                raise SelectionError("The copy could not be verified. The clipboard was left alone.")
            try:
                text = clipboard.read()
            finally:
                clipboard.restore(snapshot)
    return text


def _copy(target, deadline):
    clip = _Clipboard()

    def copy():
        _send(target.focus, 0x301)  # WM_COPY
        return clip.sequence

    return copy_preserving_clipboard(
        clip, target.focus, copy,
        valid=lambda: not _native_flags(target.focus)[0] and _still_valid(target, deadline),
    )
