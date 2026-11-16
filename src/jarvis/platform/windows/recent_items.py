"""Windows' own list of recently opened files and folders (Recent items), read on request.

Windows keeps one shell link per recently opened item in ``%APPDATA%\\Microsoft\\Windows\\Recent`` and
rewrites it each time the item is opened, so a link's last-write time is when its target was last
opened. This module lists the links written in a range and resolves their targets. Read only: nothing
is created, changed or kept. OS functions only; see ``memory/activity_log.spec.md``.
"""
from __future__ import annotations

import ctypes
import os
import threading
from functools import lru_cache
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional, Tuple

from ...debug import debug_log

SCAN_LIMIT = 5000           # directory entries looked at, at most
RESOLVE_TIMEOUT_SEC = 5.0   # for resolving every wanted link together

_ASSOCSTR_EXECUTABLE = 2
_DRIVE_REMOTE = 4


class RecentItem(NamedTuple):
    opened: float   # epoch seconds: when the item was last opened
    target: str     # the resolved file system path
    kind: str       # file, folder, network (not looked at) or missing (the target no longer exists)


class RecentItemsUnavailable(Exception):
    """The links could not be resolved at all."""


def recent_dir() -> Optional[Path]:
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "Microsoft" / "Windows" / "Recent" if appdata else None


def target_kind(path: str) -> str:
    """What ``path`` is, without contacting another computer to find out."""
    if path.startswith("\\\\"):
        return "network"
    drive = os.path.splitdrive(path)[0]
    if drive and os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == _DRIVE_REMOTE:
        return "network"
    return "folder" if os.path.isdir(path) else "file" if os.path.isfile(path) else "missing"


@lru_cache(maxsize=256)
def _handler_for(extension: str) -> str:
    size = ctypes.c_uint(1024)
    buffer = ctypes.create_unicode_buffer(size.value)
    try:
        failed = ctypes.windll.shlwapi.AssocQueryStringW(
            0, _ASSOCSTR_EXECUTABLE, extension, None, buffer, ctypes.byref(size))
    except (AttributeError, OSError):
        return ""
    return "" if failed else Path(buffer.value).stem


def default_handler(path: str) -> str:
    """Executable stem of the application that opens ``path``'s file type, "" when there is none."""
    extension = os.path.splitext(path)[1].lower()
    return _handler_for(extension) if extension else ""


def _links_in_range(folder: Path, start: float, end: float,
                    recorded: Callable[[float], bool]) -> List[Tuple[float, str]]:
    """``(last written, link path)`` for the top-level links written in ``[start, end]`` at a time that
    ``recorded`` accepts, newest first."""
    found: List[Tuple[float, str]] = []
    try:
        entries = os.scandir(folder)
    except OSError:
        return found
    with entries:
        for count, entry in enumerate(entries):
            if count >= SCAN_LIMIT:
                break
            if not entry.name.lower().endswith(".lnk"):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                written = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if start <= written <= end and recorded(written):
                found.append((written, entry.path))
    found.sort(reverse=True)
    return found


def _resolve(links: List[Tuple[float, str]], allowed: Callable[[str], bool],
             out: List[RecentItem], skipped: List[str]) -> None:
    """Resolve ``links`` in order into ``out``, in one COM apartment. ``skipped`` collects the links that
    are not to be counted: no file system target, unreadable, or refused by ``allowed``."""
    import comtypes.client
    from comtypes.persist import IPersistFile
    from comtypes.shelllink import SLGP_UNCPRIORITY, IShellLinkW, ShellLink

    from .ui_automation import com_apartment

    with com_apartment():
        for written, link in links:
            try:
                shortcut = comtypes.client.CreateObject(ShellLink, interface=IShellLinkW)
                shortcut.QueryInterface(IPersistFile).Load(link, 0)
                path = shortcut.GetPath(SLGP_UNCPRIORITY)
                del shortcut
                target = path[0] if isinstance(path, tuple) else path
                if not target or not allowed(target):  # no target: a Control Panel page, a search
                    skipped.append(link)
                    continue
                out.append(RecentItem(written, target, target_kind(target)))
            except Exception:  # noqa: BLE001 - an unreadable link is skipped
                skipped.append(link)


def recent_items(start: float, end: float, limit: int, folder: Optional[Path] = None, *,
                 recorded: Callable[[float], bool] = lambda opened: True,
                 allowed: Callable[[str], bool] = lambda path: True) -> Tuple[List[RecentItem], int]:
    """Items last opened in ``[start, end]``, newest first, at most ``limit`` of them, and how many the
    range holds. Only times ``recorded`` accepts and paths ``allowed`` accepts are listed or counted.
    Links that do not point into the file system are skipped. Resolution is bounded to
    ``RESOLVE_TIMEOUT_SEC``; what was resolved by then is returned."""
    folder = recent_dir() if folder is None else Path(folder)
    links = [] if folder is None else _links_in_range(folder, start, end, recorded)
    if not links:
        return [], 0
    resolved: List[RecentItem] = []
    skipped: List[str] = []
    failed: List[str] = []

    def work() -> None:
        try:
            _resolve(links, allowed, resolved, skipped)
        except Exception as exc:  # noqa: BLE001 - only the type: the message can name a file
            failed.append(type(exc).__name__)

    worker = threading.Thread(target=work, name="recent-items", daemon=True)
    worker.start()
    worker.join(RESOLVE_TIMEOUT_SEC)
    if failed:
        debug_log(f"recent items could not be resolved: {failed[0]}", "activity")
        raise RecentItemsUnavailable()
    return list(resolved[:limit]), len(links) - len(skipped)
