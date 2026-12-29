"""openPath and path_safety refuse network and device paths before any filesystem call."""
from __future__ import annotations

import ntpath
import os
import sys

import pytest

from jarvis.platform.windows import files
from jarvis.utils.path_safety import is_network_or_device_path

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows path semantics")

_HOST = "203.0.113.7"
_NETWORK_PATHS = [
    rf"\\{_HOST}\share\secret.txt",
    f"//{_HOST}/share/secret.txt",
    rf"\/{_HOST}\share\secret.txt",
    rf"/\{_HOST}\share\secret.txt",
    rf"\\?\UNC\{_HOST}\share\secret.txt",
    f"//?/UNC/{_HOST}/share/secret.txt",
    r"\\.\pipe\jarvis_test",
    r"\\?\GLOBALROOT\Device\HarddiskVolume1\test.txt",
    r"\\?\c:relative.txt",
]


@pytest.fixture
def fs_guard(monkeypatch):
    """Fail if any filesystem or shell call touches a network, device or file-URL path."""
    touched: list[str] = []

    def is_blocked(value) -> bool:
        try:
            text = os.fspath(value)
        except TypeError:
            return False
        if not isinstance(text, str):
            return False
        stripped = text.strip()
        if stripped.casefold().startswith("file:"):
            return True
        norm = stripped.replace("/", "\\")
        return norm.startswith("\\\\") and not (
            norm.startswith("\\\\?\\") and len(norm) >= 7 and norm[4].isalpha() and norm[5:7] == ":\\"
        )

    def wrap(real):
        def guarded(path, *args, **kwargs):
            if is_blocked(path):
                touched.append(os.fspath(path))
                raise AssertionError(f"touched blocked path: {path!r}")
            return real(path, *args, **kwargs)
        return guarded

    monkeypatch.setattr(ntpath, "_getfinalpathname", wrap(ntpath._getfinalpathname))
    monkeypatch.setattr(ntpath, "_nt_readlink", wrap(ntpath._nt_readlink), raising=False)
    monkeypatch.setattr(os, "stat", wrap(os.stat))
    monkeypatch.setattr(os, "lstat", wrap(os.lstat))
    for name in ("exists", "isdir", "isfile"):
        monkeypatch.setattr(ntpath, name, wrap(getattr(ntpath, name)))
    monkeypatch.setattr(files, "_shell_open", lambda target: touched.append(f"startfile:{target}"))
    return touched


@windows_only
@pytest.mark.unit
@pytest.mark.parametrize("raw", _NETWORK_PATHS)
def test_is_network_or_device_path_detects_all_slash_styles(raw):
    assert is_network_or_device_path(raw) is True


@windows_only
@pytest.mark.unit
@pytest.mark.parametrize("raw", [r"\\?\C:\Users\demo\notes.txt", r"C:\Users\demo\notes.txt", "~/notes.txt"])
def test_is_network_or_device_path_allows_local_paths(raw):
    assert is_network_or_device_path(raw) is False


@windows_only
@pytest.mark.unit
@pytest.mark.parametrize("raw", _NETWORK_PATHS + [
    f"file://{_HOST}/share/secret.txt",
    f"file://///{_HOST}/share/secret.txt",
])
def test_open_path_refuses_direct_network_device_and_file_urls(fs_guard, raw):
    with pytest.raises((ValueError, PermissionError)):
        files.open_path(raw)
    assert fs_guard == []


@windows_only
@pytest.mark.unit
@pytest.mark.parametrize("raw", [
    rf"\\{_HOST}\share\secret.txt",
    f"//{_HOST}/share/secret.txt",
    rf"\\?\UNC\{_HOST}\share\secret.txt",
    f"file://{_HOST}/share/secret.txt",
])
def test_open_path_refuses_network_targets_from_alias_saved_and_env(fs_guard, monkeypatch, raw):
    with pytest.raises((ValueError, PermissionError)):
        files.open_path("my doc", aliases={"my doc": raw})
    assert fs_guard == []

    with pytest.raises((ValueError, PermissionError)):
        files.open_path("saved doc", saved=lambda name: raw if name == "saved doc" else None)
    assert fs_guard == []

    monkeypatch.setenv("JARVIS_TEST_NET_TARGET", raw)
    with pytest.raises((ValueError, PermissionError)):
        files.open_path("%JARVIS_TEST_NET_TARGET%")
    assert fs_guard == []

    # Also catch env var expansion hiding behind an alias or saved place.
    with pytest.raises((ValueError, PermissionError)):
        files.open_path("env alias", aliases={"env alias": "%JARVIS_TEST_NET_TARGET%"})
    assert fs_guard == []
