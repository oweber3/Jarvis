"""A scratch home folder, a scratch Windows Recent folder with real shell links, and a scratch database.

Nothing here reads the real Recent folder or the real activity history.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from types import SimpleNamespace

from jarvis.memory import activity_log as al
from jarvis.tools.registry import configure_activity_log_tool, run_tool_with_retries


def iso(ts):
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def make_link(link: os.PathLike, target: os.PathLike, opened: float) -> None:
    import comtypes.client
    from comtypes.persist import IPersistFile
    from comtypes.shelllink import IShellLinkW, ShellLink

    shortcut = comtypes.client.CreateObject(ShellLink, interface=IShellLinkW)
    shortcut.SetPath(str(target))
    shortcut.QueryInterface(IPersistFile).Save(str(link), True)
    del shortcut
    os.utime(link, (opened, opened))


def make_env(cfg, tmp_path, monkeypatch):
    """Point Jarvis's home and Recent folder at ``tmp_path`` and turn the activity log on in ``cfg``."""
    home = tmp_path / "home"
    (home / "Documents").mkdir(parents=True)
    recent = tmp_path / "appdata" / "Microsoft" / "Windows" / "Recent"
    recent.mkdir(parents=True)
    # Not through USERPROFILE: the shell caches the known folders it first resolves for the whole process,
    # so a scratch profile would stay behind for later tests.
    expand = os.path.expanduser
    monkeypatch.setattr(os.path, "expanduser", lambda path: str(home) + str(path)[1:]
                        if str(path) == "~" or str(path).startswith(("~/", "~\\")) else expand(path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    cfg.db_path = str(tmp_path / "jarvis.db")
    cfg.activity_log_enabled = True
    cfg.activity_log_retention_days = 30
    cfg.activity_log_excluded_processes = al.default_excluded_processes()
    cfg.activity_log_private_title_markers = al.default_private_title_markers()
    return SimpleNamespace(cfg=cfg, home=home, recent=recent, tmp=tmp_path)


def opened(env, name, when, *, folder=None, is_dir=False):
    """Create a file (or folder) and a Recent link saying it was opened at ``when``."""
    parent = folder if folder is not None else env.home / "Documents"
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / name
    if is_dir:
        target.mkdir(exist_ok=True)
    else:
        target.write_text("x", encoding="utf-8")
    make_link(env.recent / f"{name}.lnk", target, when)
    return target


def recording(env, start, end):
    """The activity log was recording an ordinary application from ``start`` to ``end``."""
    store = al.ActivityStore(env.cfg.db_path)
    store.open_session(start, "explorer", "File Explorer", "Documents", end=end)
    store.close()


def call(cfg, **args):
    configure_activity_log_tool(cfg, platform="win32")
    return run_tool_with_retries(
        db=None, cfg=cfg, tool_name="activityLog", tool_args=args, system_prompt="", original_prompt="",
        redacted_text="", max_retries=0)


def files_of(result):
    assert result.success, result.error_message
    return json.loads(result.reply_text)


def names_of(result):
    return [f["name"] for f in files_of(result)["files"]]
