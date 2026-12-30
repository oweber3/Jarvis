"""
Auto-update functionality for Jarvis Desktop App.

Checks GitHub Releases for new versions and handles the update process.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Event
from typing import BinaryIO, Optional

import requests
from PyQt6.QtCore import QObject, pyqtSignal

from jarvis import get_version
from jarvis.debug import debug_log

from .paths import get_log_dir
from .qt_worker import KeepAliveWorker
from .repository import GITHUB_REPO

UPDATER_LOG_NAME = "updater.log"
# Truncate the updater log above this size before appending a new run. Each
# run writes ~10 lines, so 1 MiB keeps hundreds of update histories without
# unbounded growth.
UPDATER_LOG_MAX_BYTES = 1024 * 1024


def _archive_path(name: str, directory: Path) -> Path:
    relative = PurePosixPath(name)
    if relative.is_absolute() or ".." in relative.parts or re.search(r"[\\:\x00]", name):
        raise ValueError("Unsafe update archive path")
    if os.name == "nt" and any(
        PureWindowsPath(part).is_reserved() or part.endswith((" ", "."))
        for part in relative.parts
    ):
        raise ValueError("Unsafe update archive path")
    return directory.joinpath(*relative.parts)


def _zip_link_target(member: BinaryIO) -> str:
    target = os.fsdecode(member.read(4097))
    if not target or len(target) > 4096 or target.startswith("/") or re.search(r"[\\:\x00]", target):
        raise ValueError("Unsafe update archive link")
    return target


def _extract_zip(source: BinaryIO, directory: Path, *, preserve_unix: bool = False) -> None:
    """Extract a ZIP into a fresh directory, preserving bundle links and modes on macOS."""
    links: list[tuple[Path, str]] = []
    directories: list[tuple[Path, int]] = []
    with zipfile.ZipFile(source) as archive:
        for entry in archive.infolist():
            dest = _archive_path(entry.orig_filename, directory)
            mode = entry.external_attr >> 16 if entry.create_system == 3 else 0
            if entry.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                if preserve_unix and mode:
                    directories.append((dest, mode & 0o777))
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as member:
                if preserve_unix and stat.S_ISLNK(mode):
                    links.append((dest, _zip_link_target(member)))
                    continue
                if stat.S_IFMT(mode) not in (0, stat.S_IFREG):
                    raise ValueError("Unsupported update archive entry")
                with dest.open("xb") as output:
                    shutil.copyfileobj(member, output)
                if preserve_unix and mode:
                    dest.chmod(mode & 0o777)

    # No archive member is written through a symlink, including one elsewhere in the ZIP.
    for dest, target in links:
        dest.symlink_to(target)
    for dest, _ in links:
        if not dest.resolve().is_relative_to(directory):
            raise ValueError("Unsafe update archive link")
    for dest, mode in sorted(directories, key=lambda item: len(item[0].parts), reverse=True):
        dest.chmod(mode)


def _extract_macos_bundle(source: BinaryIO, dest_dir: Path) -> None:
    _extract_zip(source, dest_dir, preserve_unix=True)


def _extract_linux_bundle(source: BinaryIO, dest_dir: Path) -> None:
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Safe TAR extraction is unavailable")

    def filter_member(member, path):
        _archive_path(member.name, dest_dir)
        if member.islnk():
            _archive_path(member.linkname, dest_dir)
        return tarfile.data_filter(member, path)

    with tarfile.open(fileobj=source, mode="r:gz") as archive:
        archive.extractall(dest_dir, filter=filter_member)


def _escape_applescript_path(path: Path) -> str:
    """Escape a path for use in AppleScript POSIX file strings.

    AppleScript POSIX file paths are enclosed in double quotes, so we need to
    escape backslashes and double quotes.
    """
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


# The update script holds no paths: cmd reads batch files in the console code page, which
# mangles or misreads names such as "José" or "A&B". They arrive as Unicode environment
# variables instead, always used inside quotes with delayed expansion off.
WINDOWS_UPDATE_SCRIPT = r'''@echo off
setlocal DisableDelayedExpansion
cd /d "%SystemRoot%"
echo Updating Jarvis...
echo Waiting for process %JARVIS_UPDATE_PID% to exit...
:wait_loop
tasklist /fi "pid eq %JARVIS_UPDATE_PID%" 2>nul | "%SystemRoot%\System32\find.exe" "%JARVIS_UPDATE_PID%" >nul
if not errorlevel 1 (
    ping -n 2 127.0.0.1 >nul
    goto wait_loop
)
echo Process exited, running installer...
start "" /wait "%JARVIS_UPDATE_SETUP%" /SILENT /SUPPRESSMSGBOXES /NORESTART
set "INSTALL_RC=%errorlevel%"
> "%JARVIS_UPDATE_RESULT%" echo %INSTALL_RC%
echo Launching updated Jarvis...
start "" "%JARVIS_UPDATE_APP%"
rmdir /s /q "%JARVIS_UPDATE_DIR%"
'''


def _escape_shell_path(path: Path) -> str:
    """Escape a path for use in shell scripts.

    Uses single quotes which prevent all interpretation except for single quotes
    themselves, which we escape by ending the string, adding escaped quote, and
    starting a new string.
    """
    # Single quotes prevent interpretation, escape embedded single quotes
    return "'" + str(path).replace("'", "'\"'\"'") + "'"
GITHUB_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases"


def _get_update_state_path() -> Path:
    """Get path to update state file."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        config_dir = Path(xdg) / "jarvis"
    else:
        config_dir = Path.home() / ".config" / "jarvis"
    config_dir.mkdir(parents=True, exist_ok=True)
    return config_dir / "update_state.json"


def get_update_result_path() -> Path:
    """Path where the detached update script writes the installer exit code."""
    return _get_update_state_path().parent / "update_result.txt"


def _read_update_state() -> dict:
    state_path = _get_update_state_path()
    if state_path.exists():
        with state_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    return {}


def _write_update_state(data: dict) -> None:
    state_path = _get_update_state_path()
    with state_path.open("w", encoding="utf-8") as f:
        json.dump(data, f)


def get_last_installed_asset_id() -> Optional[int]:
    """Get the asset ID of the last installed update.

    We track the asset ID rather than release ID because for the "latest"
    prerelease tag, the release ID stays the same when updated, but each
    uploaded asset gets a new unique ID.
    """
    try:
        return _read_update_state().get("last_installed_asset_id")
    except Exception:
        debug_log("Failed to read update state", "updater")
    return None


def save_installed_asset_id(asset_id: int) -> None:
    """Save the asset ID after a verified update."""
    try:
        data = _read_update_state()
        data["last_installed_asset_id"] = asset_id
        _write_update_state(data)
        debug_log("Saved installed asset ID", "updater")
    except Exception:
        debug_log("Failed to save update state", "updater")


def save_pending_update(
    asset_id: int,
    version: str,
    commit: Optional[str] = None,
) -> None:
    """Record an update attempt before the detached installer runs."""
    try:
        get_update_result_path().unlink(missing_ok=True)
    except OSError:
        debug_log("Could not clear stale update result file", "updater")
    try:
        _, current_channel = get_version()
        data = _read_update_state()
        data["pending_update"] = {
            "asset_id": asset_id,
            "version": version,
            "commit": commit,
            "channel": current_channel,
        }
        _write_update_state(data)
        debug_log("Saved pending update", "updater")
    except Exception:
        debug_log("Failed to save pending update", "updater")


def clear_pending_update() -> None:
    """Remove any pending update record without marking it installed."""
    try:
        data = _read_update_state()
        if data.pop("pending_update", None) is not None:
            _write_update_state(data)
            debug_log("Cleared pending update", "updater")
    except Exception:
        debug_log("Failed to clear pending update", "updater")


def _was_target_version_installed(
    pending: dict,
    current_version: str,
    current_channel: str,
) -> bool:
    """True when the running build is provably the pending update, or newer."""
    if pending.get("channel") != current_channel:
        return False
    if current_channel == "stable":
        target_tuple = parse_version(str(pending.get("version") or ""))
        return target_tuple != (0, 0, 0) and parse_version(current_version) >= target_tuple
    installed_commit = _extract_commit_from_version(current_version)
    return bool(installed_commit) and str(pending.get("commit") or "").startswith(installed_commit)


def _read_installer_exit_code() -> Optional[int]:
    result_file = get_update_result_path()
    try:
        raw = result_file.read_text(encoding="utf-8", errors="replace").strip()
        return int(raw)
    except (OSError, ValueError):
        return None
    finally:
        try:
            result_file.unlink(missing_ok=True)
        except OSError:
            pass


def reconcile_pending_update() -> Optional[str]:
    """Verify the last update attempt on launch.

    Saves ``last_installed_asset_id`` only when the installer reported exit
    code 0 or the running version matches the attempted update. Otherwise clears
    the pending record without marking it installed so the update is offered
    again, and returns a plain-word message for the user.
    """
    try:
        data = _read_update_state()
    except Exception:
        debug_log("Failed to read update state for reconciliation", "updater")
        return None

    pending = data.pop("pending_update", None)
    if not isinstance(pending, dict):
        return None

    exit_code = _read_installer_exit_code()
    current_version, current_channel = get_version()
    installed = exit_code == 0 or _was_target_version_installed(
        pending, current_version, current_channel
    )

    if installed:
        asset_id = pending.get("asset_id")
        if asset_id is not None:
            data["last_installed_asset_id"] = asset_id
        debug_log("Pending update verified as installed", "updater")
        try:
            _write_update_state(data)
        except Exception:
            debug_log("Failed to persist verified update state", "updater")
        return None

    try:
        _write_update_state(data)
    except Exception:
        debug_log("Failed to clear failed pending update state", "updater")

    target_label = str(pending.get("version") or "the latest version")
    debug_log("Pending update did not install", "updater")
    if exit_code in (2, 5, 1223):
        return (
            f"The update to {target_label} was cancelled, so Jarvis stayed on {current_version}. "
            "You can try again from Help > Check for Updates."
        )
    if exit_code is not None:
        return (
            f"The update to {target_label} could not be installed (error code {exit_code}), "
            f"so Jarvis stayed on {current_version}. You can try again from Help > Check for Updates."
        )
    return (
        f"The update to {target_label} did not finish, so Jarvis stayed on {current_version}. "
        "You can try again from Help > Check for Updates."
    )


class UpdateChannel(Enum):
    """Update channel for the application."""

    STABLE = "stable"
    DEVELOP = "develop"


@dataclass
class ReleaseInfo:
    """Information about a GitHub release."""

    asset_id: int  # Unique GitHub asset ID for tracking updates (changes on each upload)
    tag_name: str
    version: str
    name: str
    prerelease: bool
    html_url: str
    download_url: str
    asset_name: str
    asset_size: int
    release_notes: str
    asset_sha256: Optional[str] = None

    def verification_error(self) -> Optional[str]:
        if not isinstance(self.asset_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.asset_sha256):
            return "Jarvis can't verify this update. GitHub hasn't provided a valid checksum."
        if type(self.asset_size) is not int or self.asset_size <= 0:
            return "Jarvis can't verify this update. GitHub hasn't provided a valid file size."
        return None


@dataclass
class UpdateStatus:
    """Result of checking for updates."""

    update_available: bool
    current_version: str
    current_channel: str
    latest_release: Optional[ReleaseInfo]
    releases_since_current: list[ReleaseInfo] = field(default_factory=list)
    error: Optional[str] = None


def get_platform_asset_name() -> str:
    """Get the expected asset name for the current platform."""
    if sys.platform == "darwin":
        arch = platform.machine()
        if arch == "arm64":
            return "Jarvis-macOS-arm64.zip"
        return "Jarvis-macOS-x64.zip"
    elif sys.platform == "win32":
        return "Jarvis-Windows-x64.zip"
    else:
        return "Jarvis-Linux-x64.tar.gz"


def parse_version(tag: str) -> tuple[int, ...]:
    """Parse version string to tuple for comparison.

    Handles both 'v1.2.3' and 'latest' (develop) formats.
    """
    if tag == "latest":
        return (0, 0, 0)

    version_str = tag.lstrip("v")

    try:
        parts = version_str.split(".")
        return tuple(int(p) for p in parts)
    except ValueError:
        return (0, 0, 0)


def _extract_commit_from_version(version: str) -> Optional[str]:
    """Extract the git commit SHA a develop build was stamped with.

    CI stamps develop builds as ``dev-<full sha>`` (``version: dev-${{
    github.sha }}`` in ``release.yml``); local builds via
    ``scripts/build_installer.sh``/``.bat`` use ``dev-<7-hex sha>``. Returns
    None when the version carries no commit hash (e.g. ``dev-local`` from a
    source run).
    """
    match = re.match(r"^dev-([0-9a-f]{7,40})$", version)
    return match.group(1) if match else None


def extract_commit_from_release_notes(body: str) -> Optional[str]:
    """Extract the git commit a develop release was built from.

    The release workflow stamps ``**Commit**: <full sha>`` into the release
    body. Returns None when the body doesn't carry the stamp (e.g. releases
    published before the stamp was added).
    """
    match = re.search(r"\*\*Commit\*\*:\s*([0-9a-f]{40})", body)
    return match.group(1) if match else None


def _make_release_info(release: dict, asset: dict) -> ReleaseInfo:
    digest = asset.get("digest")
    sha256 = re.fullmatch(r"sha256:([0-9a-fA-F]{64})", digest) if isinstance(digest, str) else None
    size = asset.get("size")
    return ReleaseInfo(
        asset_id=asset["id"],
        tag_name=release["tag_name"],
        version=release["tag_name"].lstrip("v"),
        name=release.get("name", release["tag_name"]),
        prerelease=release.get("prerelease", False),
        html_url=release["html_url"],
        download_url=asset["browser_download_url"],
        asset_name=asset["name"],
        asset_size=size if type(size) is int and size > 0 else 0,
        release_notes=release.get("body", ""),
        asset_sha256=sha256[1].lower() if sha256 else None,
    )


def check_for_updates(channel: Optional[UpdateChannel] = None) -> UpdateStatus:
    """Check GitHub Releases for available updates.

    Args:
        channel: Update channel to check. If None, uses current app's channel.

    Returns:
        UpdateStatus with update information.
    """
    current_version, current_channel = get_version()

    if channel is None:
        channel = (
            UpdateChannel.DEVELOP
            if current_channel == "develop"
            else UpdateChannel.STABLE
        )

    try:
        response = requests.get(
            GITHUB_API_URL,
            params={"per_page": 100},
            headers={"Accept": "application/vnd.github.v3+json"},
            timeout=10,
        )
        if response.status_code == 404:
            # A repository that publishes no releases (or is not public) has nothing to update to.
            debug_log("Update check: repository has no public releases", "updater")
            return UpdateStatus(
                update_available=False,
                current_version=current_version,
                current_channel=current_channel,
                latest_release=None,
            )
        response.raise_for_status()
        releases = response.json()

        platform_asset_name = get_platform_asset_name()

        if channel == UpdateChannel.DEVELOP:
            target_release = None
            for release in releases:
                if release.get("draft", False):
                    continue
                if release.get("tag_name") != "latest":
                    continue
                for asset in release.get("assets", []):
                    if asset["name"] == platform_asset_name:
                        target_release = _make_release_info(release, asset)
                        break
                if target_release:
                    break

            if not target_release:
                return UpdateStatus(
                    update_available=False,
                    current_version=current_version,
                    current_channel=current_channel,
                    latest_release=None,
                )

            # Compare the commit the installed build was stamped with against
            # the commit the latest release was built from. Asset IDs are not
            # a reliable "new build?" signal for develop: every CI run
            # re-uploads the assets (fresh IDs even for the same commit) and a
            # fresh install from the release page never records an asset ID —
            # both used to make the update prompt appear on every startup.
            # When either commit can't be determined, fall back to tracking
            # the GitHub asset ID.
            installed_commit = _extract_commit_from_version(current_version)
            release_commit = extract_commit_from_release_notes(
                target_release.release_notes
            )
            if installed_commit and release_commit:
                update_available = not release_commit.startswith(installed_commit)
            else:
                last_installed_id = get_last_installed_asset_id()
                update_available = (
                    last_installed_id is None
                    or target_release.asset_id != last_installed_id
                )
            return UpdateStatus(
                update_available=update_available,
                current_version=current_version,
                current_channel=current_channel,
                latest_release=target_release,
                releases_since_current=[target_release] if update_available else [],
            )

        # STABLE: collect every release newer than the current version so the
        # dialog can show a full changelog spanning multiple skipped versions.
        current_tuple = parse_version(current_version)
        newer_releases: list[ReleaseInfo] = []
        for release in releases:
            if release.get("draft", False) or release.get("prerelease", False):
                continue
            for asset in release.get("assets", []):
                if asset["name"] == platform_asset_name:
                    if parse_version(release["tag_name"]) > current_tuple:
                        newer_releases.append(_make_release_info(release, asset))
                    break  # found the platform asset for this release

        if not newer_releases:
            return UpdateStatus(
                update_available=False,
                current_version=current_version,
                current_channel=current_channel,
                latest_release=None,
            )

        return UpdateStatus(
            update_available=True,
            current_version=current_version,
            current_channel=current_channel,
            latest_release=newer_releases[0],
            releases_since_current=newer_releases,
        )

    except requests.RequestException as e:
        debug_log("Failed to check for updates", "updater")
        return UpdateStatus(
            update_available=False,
            current_version=current_version,
            current_channel=current_channel,
            latest_release=None,
            error=str(e),
        )


class DownloadSignals(QObject):
    """Signals for download progress updates."""

    progress = pyqtSignal(object, object)  # Python byte counts can exceed a Qt int
    completed = pyqtSignal(str)  # path to a verified download
    error = pyqtSignal(str)  # error message


class UpdateVerificationError(Exception):
    """The update archive failed an integrity check."""


_UPDATE_CHUNK_BYTES = 256 * 1024
_WRONG_SIZE = "The update download doesn't match the file size on GitHub."
_WRONG_DIGEST = "Jarvis couldn't verify the update download. Its checksum doesn't match GitHub."


def _write_verified_chunks(
    chunks: Iterable[bytes], output: BinaryIO, release: ReleaseInfo, cancelled: Optional[Event] = None,
) -> Iterator[int]:
    """Copy and hash a stream, yielding the byte count after each write."""
    digest = hashlib.sha256()
    size = 0
    for chunk in chunks:
        if cancelled is not None and cancelled.is_set():
            return
        size += len(chunk)
        if size > release.asset_size:
            raise UpdateVerificationError(_WRONG_SIZE)
        output.write(chunk)
        digest.update(chunk)
        yield size
    if size != release.asset_size:
        raise UpdateVerificationError(_WRONG_SIZE)
    if digest.hexdigest() != release.asset_sha256:
        raise UpdateVerificationError(_WRONG_DIGEST)


class DownloadWorker(KeepAliveWorker):
    """Background worker for downloading updates."""

    def __init__(self, release: ReleaseInfo, dest_path: Path, signals: DownloadSignals):
        super().__init__()
        self.release = release
        self.dest_path = dest_path
        self.signals = signals
        self._cancelled = Event()

    def run(self):
        error = None
        verified = False
        created = False
        try:
            if message := self.release.verification_error():
                raise UpdateVerificationError(message)
            if not self._cancelled.is_set():
                with requests.get(self.release.download_url, stream=True, timeout=30) as response:
                    response.raise_for_status()
                    with self.dest_path.open("xb") as output:
                        created = True
                        chunks = response.iter_content(chunk_size=_UPDATE_CHUNK_BYTES)
                        for size in _write_verified_chunks(chunks, output, self.release, self._cancelled):
                            self.signals.progress.emit(size, self.release.asset_size)
                verified = True
        except UpdateVerificationError as exc:
            error = str(exc)
        except Exception:
            error = "Jarvis couldn't finish downloading the update. Please try again."

        cancelled = self._cancelled.is_set()
        if created and (cancelled or not verified):
            try:
                self.dest_path.unlink(missing_ok=True)
            except OSError:
                debug_log("Update download cleanup failed", "updater")
        if cancelled:
            debug_log("Update download cancelled", "updater")
        elif verified:
            debug_log("Update download verified", "updater")
            self.signals.completed.emit(str(self.dest_path))
        else:
            debug_log("Update download rejected", "updater")
            self.signals.error.emit(error)

    def cancel(self):
        self._cancelled.set()


class InstallWorker(KeepAliveWorker):
    """Recheck and prepare the installer off the GUI thread."""

    prepared = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, download_path: Path, release: ReleaseInfo):
        super().__init__()
        self.download_path = download_path
        self.release = release

    def run(self):
        try:
            if install_update(self.download_path, self.release):
                self.prepared.emit()
            else:
                self.failed.emit("Installation failed. Please try again or visit the GitHub release page.")
        except UpdateVerificationError as exc:
            self.failed.emit(str(exc))
        except Exception:
            debug_log("Update preparation failed", "updater")
            self.failed.emit("Jarvis couldn't prepare the update. Please try again.")


def get_app_path() -> Path:
    """Get the path to the current application."""
    if getattr(sys, "frozen", False):
        if sys.platform == "darwin":
            # Jarvis.app/Contents/MacOS/Jarvis -> Jarvis.app
            return Path(sys.executable).parent.parent.parent
        elif sys.platform == "win32":
            return Path(sys.executable)
        else:
            return Path(sys.executable).parent
    else:
        raise RuntimeError("Cannot update when running from source")


STARTUP_CHECK_KEY = "update_check_on_startup"


def startup_check_enabled() -> bool:
    """Whether the user turned on the start-up update check (off when unset or unreadable)."""
    try:
        from jarvis.config import read_config_file
        return read_config_file().get(STARTUP_CHECK_KEY) is True
    except Exception:
        debug_log("Update check could not read its setting", "updater")
        return False


def is_frozen() -> bool:
    """Check if running as a bundled/frozen application."""
    return getattr(sys, "frozen", False)


TRANSLOCATED_MESSAGE = (
    "Jarvis is running from a temporary read-only copy that macOS makes for apps "
    "opened outside the Applications folder, so it cannot be updated in place. "
    "Quit Jarvis, move Jarvis.app into Applications, open it from there, then update again."
)


def _is_translocated(app_path: Path) -> bool:
    """True when macOS App Translocation runs the bundle from a read-only copy."""
    return "/AppTranslocation/" in app_path.as_posix()


def running_translocated() -> bool:
    """True when this Mac bundle runs from a translocated read-only copy."""
    return sys.platform == "darwin" and is_frozen() and _is_translocated(get_app_path())


def update_install_blocker() -> Optional[str]:
    """A message saying why this install cannot update itself, or None."""
    if running_translocated():
        debug_log("Update blocked: app is translocated", "updater")
        return TRANSLOCATED_MESSAGE
    return None


def install_update_macos(archive: BinaryIO) -> bool:
    """Extract the verified bundle and launch the detached macOS installer."""
    import plistlib

    app_path = get_app_path()
    if _is_translocated(app_path):
        debug_log("macOS update refused: app is translocated", "updater")
        return False
    temp_dir = Path(tempfile.mkdtemp())
    current_pid = os.getpid()

    try:
        payload = (temp_dir / "payload").resolve()
        payload.mkdir()
        _extract_macos_bundle(archive, payload)

        new_app_path = payload / "Jarvis.app"

        if not new_app_path.is_dir() or new_app_path.is_symlink():
            raise FileNotFoundError("Jarvis.app not found in download")

        # Read the executable name from the new bundle's Info.plist rather
        # than hardcoding "Jarvis" — if the bundle ever renames its
        # CFBundleExecutable, the fallback relaunch still targets the right
        # binary.
        binary_name = "Jarvis"
        info_plist = new_app_path / "Contents" / "Info.plist"
        if info_plist.is_file():
            try:
                with info_plist.open("rb") as fp:
                    binary_name = plistlib.load(fp).get("CFBundleExecutable", binary_name)
            except Exception:
                debug_log("Could not read CFBundleExecutable", "updater")

        escaped_app = _escape_shell_path(app_path)
        escaped_backup = _escape_shell_path(app_path.with_suffix(app_path.suffix + ".backup"))
        escaped_new_app = _escape_shell_path(new_app_path)
        escaped_temp = _escape_shell_path(temp_dir)
        escaped_binary = _escape_shell_path(app_path / "Contents" / "MacOS" / binary_name)
        log_path = get_log_dir() / UPDATER_LOG_NAME
        escaped_log = _escape_shell_path(log_path)
        result_file = get_update_result_path()
        try:
            result_file.unlink(missing_ok=True)
        except OSError:
            pass
        escaped_result = _escape_shell_path(result_file)
        log_max = UPDATER_LOG_MAX_BYTES

        # The quarantine strip is essential for unsigned builds: without it,
        # Gatekeeper may re-prompt with "unidentified developer" on every
        # update. Keeping the previous bundle as .backup provides a one-step
        # rollback if the new version fails to launch.
        #
        # After the mv swap, LaunchServices still has the old bundle's inode
        # cached, so a bare `open` can silently no-op. `lsregister -f` forces
        # a re-scan, `open -n` forces a fresh instance, and if that still
        # fails we exec the bundle's inner binary directly. Script output is
        # appended to ~/Library/Logs/Jarvis/updater.log so future failures
        # leave a trace — the script runs detached with no terminal.
        script_path = temp_dir / "update.sh"
        script_content = f'''#!/bin/bash
LOG_FILE={escaped_log}
if [ -f "$LOG_FILE" ] && [ "$(wc -c < "$LOG_FILE" 2>/dev/null || echo 0)" -gt {log_max} ]; then
    : > "$LOG_FILE"
fi
exec >> "$LOG_FILE" 2>&1
echo "=== Jarvis update $(date) ==="
echo "Waiting for process {current_pid} to exit..."
while kill -0 {current_pid} 2>/dev/null; do
    sleep 1
done
echo "Process exited, applying update..."
rm -rf {escaped_backup}
if [ -e {escaped_app} ]; then
    if ! mv {escaped_app} {escaped_backup}; then
        echo "Update failed: could not move the current app aside; reopening it"
        printf '1\n' > {escaped_result} 2>/dev/null || true
        open -n {escaped_app}
        rm -rf {escaped_temp}
        exit 1
    fi
fi
if ! mv {escaped_new_app} {escaped_app}; then
    echo "Update failed: could not move the new app into place; restoring the previous version"
    printf '1\n' > {escaped_result} 2>/dev/null || true
    rm -rf {escaped_app}
    mv {escaped_backup} {escaped_app}
    open -n {escaped_app}
    rm -rf {escaped_temp}
    exit 1
fi
printf '0\n' > {escaped_result} 2>/dev/null || true
xattr -dr com.apple.quarantine {escaped_app} 2>/dev/null || true
LSREGISTER=/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister
if [ -x "$LSREGISTER" ]; then
    "$LSREGISTER" -f {escaped_app} || true
fi
echo "Relaunching..."
open -n {escaped_app}
open_rc=$?
if [ $open_rc -ne 0 ]; then
    echo "open failed (exit $open_rc), execing binary directly"
    nohup {escaped_binary} >> "$LOG_FILE" 2>&1 &
fi
rm -rf {escaped_temp}
'''
        script_path.write_text(script_content)
        script_path.chmod(0o755)

        subprocess.Popen([str(script_path)], start_new_session=True)

        return True

    except Exception:
        debug_log("macOS update preparation failed", "updater")
        shutil.rmtree(temp_dir, ignore_errors=True)
        return False


def install_update_windows(archive: BinaryIO) -> bool:
    """Install update on Windows.

    Strategy:
    1. Extract zip to temp location (contains Inno Setup installer as Jarvis.exe)
    2. Create batch script to:
       - Wait for current process to actually exit (by PID)
       - Run the installer silently (upgrades in place to Program Files)
       - Record the installer exit code for verification on next launch
       - Relaunch the executable and clean up temp directory
    3. Execute batch script and exit
    """
    temp_dir = Path(tempfile.mkdtemp())
    result_file = get_update_result_path()

    try:
        try:
            result_file.unlink(missing_ok=True)
        except OSError:
            pass

        payload = temp_dir / "payload"
        payload.mkdir()
        _extract_zip(archive, payload)

        new_exe_path = payload / "Jarvis.exe"

        if not new_exe_path.is_file():
            raise FileNotFoundError("Jarvis.exe not found in download")

        # find.exe is named in full because Git can put a different find first on PATH.
        # tasklist returns errorlevel 0 if process found, 1 if not found.
        # We use /SILENT (not /VERYSILENT) so Inno Setup shows its own progress
        # window during install. The installer's own [Run] launch step is
        # skipped under /SILENT (skipifsilent), so the script captures the exit
        # code and relaunches the exe itself.
        (temp_dir / "update.bat").write_text(WINDOWS_UPDATE_SCRIPT, encoding="ascii")

        subprocess.Popen(
            ["cmd", "/d", "/c", r".\update.bat"],
            cwd=temp_dir,
            env={
                **os.environ,
                "JARVIS_UPDATE_PID": str(os.getpid()),
                "JARVIS_UPDATE_SETUP": str(new_exe_path),
                "JARVIS_UPDATE_RESULT": str(result_file),
                "JARVIS_UPDATE_APP": str(get_app_path()),
                "JARVIS_UPDATE_DIR": str(temp_dir),
            },
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        return True

    except Exception:
        debug_log("Windows update preparation failed", "updater")
        # Clean up temp dir on failure
        shutil.rmtree(temp_dir, ignore_errors=True)
        return False


def install_update_linux(archive: BinaryIO) -> bool:
    """Install update on Linux.

    Strategy:
    1. Extract tar.gz to temp location
    2. Create shell script to:
       - Wait for current process to actually exit (by PID)
       - Replace directory
       - Launch new app
       - Clean up temp directory
    3. Execute script and exit
    """
    app_dir = get_app_path()
    temp_dir = Path(tempfile.mkdtemp())
    current_pid = os.getpid()

    try:
        payload = temp_dir / "payload"
        payload.mkdir()
        _extract_linux_bundle(archive, payload)

        new_app_dir = payload / "Jarvis"

        if not new_app_dir.is_dir() or new_app_dir.is_symlink():
            raise FileNotFoundError("Jarvis directory not found in download")

        # Escape paths using single quotes to prevent shell injection
        escaped_app_dir = _escape_shell_path(app_dir)
        escaped_backup = _escape_shell_path(app_dir.with_name(app_dir.name + ".backup"))
        escaped_new_app = _escape_shell_path(new_app_dir)
        escaped_temp = _escape_shell_path(temp_dir)
        escaped_jarvis = _escape_shell_path(app_dir / "Jarvis")
        result_file = get_update_result_path()
        try:
            result_file.unlink(missing_ok=True)
        except OSError:
            pass
        escaped_result = _escape_shell_path(result_file)

        script_path = temp_dir / "update.sh"
        # Keeping the previous directory as .backup gives the user a one-step
        # rollback if the new version fails to launch.
        script_content = f'''#!/bin/bash
echo "Updating Jarvis..."
echo "Waiting for process {current_pid} to exit..."
while kill -0 {current_pid} 2>/dev/null; do
    sleep 1
done
echo "Process exited, applying update..."
rm -rf {escaped_backup}
if [ -e {escaped_app_dir} ]; then
    if ! mv {escaped_app_dir} {escaped_backup}; then
        printf '1\n' > {escaped_result} 2>/dev/null || true
        {escaped_jarvis} &
        rm -rf {escaped_temp}
        exit 1
    fi
fi
if ! mv {escaped_new_app} {escaped_app_dir}; then
    printf '1\n' > {escaped_result} 2>/dev/null || true
    rm -rf {escaped_app_dir}
    mv {escaped_backup} {escaped_app_dir}
    {escaped_jarvis} &
    rm -rf {escaped_temp}
    exit 1
fi
printf '0\n' > {escaped_result} 2>/dev/null || true
{escaped_jarvis} &
rm -rf {escaped_temp}
'''
        script_path.write_text(script_content)
        script_path.chmod(0o755)

        subprocess.Popen([str(script_path)], start_new_session=True)

        return True

    except Exception:
        debug_log("Linux update preparation failed", "updater")
        shutil.rmtree(temp_dir, ignore_errors=True)
        return False


def install_update(download_path: Path, release: ReleaseInfo) -> bool:
    """Verify a private copy of the archive before preparing an installer."""
    # The extractor reads the verified open copy and never reopens the download by path.
    with tempfile.TemporaryFile(dir=download_path.parent) as archive:
        try:
            if message := release.verification_error():
                raise UpdateVerificationError(message)
            with download_path.open("rb") as source:
                chunks = iter(lambda: source.read(_UPDATE_CHUNK_BYTES), b"")
                for _ in _write_verified_chunks(chunks, archive, release):
                    pass
        except (OSError, UpdateVerificationError) as exc:
            debug_log("Update archive failed verification before installation", "updater")
            try:
                download_path.unlink(missing_ok=True)
            except OSError:
                debug_log("Update download cleanup failed", "updater")
            if isinstance(exc, UpdateVerificationError):
                raise
            raise UpdateVerificationError("Jarvis couldn't verify the saved update download.") from exc

        archive.seek(0)
        debug_log("Update archive verified before installation", "updater")
        save_pending_update(
            release.asset_id, release.version, extract_commit_from_release_notes(release.release_notes or ""),
        )
        launched = False
        try:
            if sys.platform == "darwin":
                launched = install_update_macos(archive)
            elif sys.platform == "win32":
                launched = install_update_windows(archive)
            else:
                launched = install_update_linux(archive)
            return launched
        finally:
            if not launched:
                clear_pending_update()
            debug_log("Update installer prepared" if launched else "Update installer failed", "updater")
