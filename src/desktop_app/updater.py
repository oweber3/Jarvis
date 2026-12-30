"""
Auto-update functionality for Jarvis Desktop App.

Checks GitHub Releases for new versions and handles the update process.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

import requests
from PyQt6.QtCore import QObject, pyqtSignal

from jarvis import get_version
from jarvis.debug import debug_log

from .paths import get_log_dir
from .qt_worker import KeepAliveWorker
from .repository import GITHUB_REPO

# Absolute path to macOS's ditto tool. Exposed as a module attribute so
# tests (which run on non-macOS CI runners without /usr/bin/ditto) can
# substitute a path that exists.
DITTO_PATH = "/usr/bin/ditto"
UPDATER_LOG_NAME = "updater.log"
# Truncate the updater log above this size before appending a new run. Each
# run writes ~10 lines, so 1 MiB keeps hundreds of update histories without
# unbounded growth.
UPDATER_LOG_MAX_BYTES = 1024 * 1024


def _extract_macos_bundle(zip_path: Path, dest_dir: Path) -> None:
    """Extract a macOS .app zip into ``dest_dir``.

    Uses ``ditto`` when available because PyInstaller's Qt/Qt WebEngine
    bundle contains symlinks (framework ``Versions/Current`` entries) that
    Python's ``zipfile`` silently flattens into regular files, producing a
    bundle macOS refuses to launch with "Jarvis.app can't be opened". Falls
    back to ``zipfile`` when ditto is absent so unit tests on non-macOS CI
    runners still exercise the rest of the installer.
    """
    if Path(DITTO_PATH).is_file():
        subprocess.run(
            [DITTO_PATH, "-x", "-k", str(zip_path), str(dest_dir)],
            check=True,
        )
        return
    import zipfile
    debug_log("ditto unavailable, falling back to zipfile (symlinks will not be preserved)", "updater")
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(dest_dir)


def _escape_applescript_path(path: Path) -> str:
    """Escape a path for use in AppleScript POSIX file strings.

    AppleScript POSIX file paths are enclosed in double quotes, so we need to
    escape backslashes and double quotes.
    """
    return str(path).replace("\\", "\\\\").replace('"', '\\"')


def _escape_batch_path(path: Path) -> str:
    """Escape a path for use in Windows batch scripts.

    Batch scripts handle paths in double quotes, but certain characters
    like % need to be escaped. For safety, we reject paths with problematic
    characters since they're unusual for app installation paths.
    """
    path_str = str(path)
    # Reject paths with characters that are hard to safely escape in batch
    dangerous_chars = ['%', '!', '^', '&', '<', '>', '|']
    for char in dangerous_chars:
        if char in path_str:
            raise ValueError(f"Path contains unsafe character for batch script: {char}")
    return path_str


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
    except Exception as e:
        debug_log(f"Failed to read update state: {e}", "updater")
    return None


def save_installed_asset_id(asset_id: int) -> None:
    """Save the asset ID after a verified update."""
    try:
        data = _read_update_state()
        data["last_installed_asset_id"] = asset_id
        _write_update_state(data)
        debug_log(f"Saved installed asset ID: {asset_id}", "updater")
    except Exception as e:
        debug_log(f"Failed to save update state: {e}", "updater")


def save_pending_update(
    asset_id: int,
    version: str,
    result_path: Optional[Path] = None,
) -> None:
    """Record an update attempt before the detached installer runs."""
    target_result = result_path if result_path is not None else get_update_result_path()
    try:
        target_result.unlink(missing_ok=True)
    except OSError as e:
        debug_log(f"Could not clear stale update result file: {e}", "updater")
    try:
        current_version, current_channel = get_version()
        data = _read_update_state()
        data["pending_update"] = {
            "asset_id": asset_id,
            "version": version,
            "previous_version": current_version,
            "channel": current_channel,
            "result_file": str(target_result),
        }
        _write_update_state(data)
        debug_log(f"Saved pending update: asset={asset_id} version={version}", "updater")
    except Exception as e:
        debug_log(f"Failed to save pending update: {e}", "updater")


def clear_pending_update() -> None:
    """Remove any pending update record without marking it installed."""
    try:
        data = _read_update_state()
        if data.pop("pending_update", None) is not None:
            _write_update_state(data)
            debug_log("Cleared pending update", "updater")
    except Exception as e:
        debug_log(f"Failed to clear pending update: {e}", "updater")


def _was_target_version_installed(
    pending: dict,
    current_version: str,
    current_channel: str,
) -> bool:
    """True when the running build matches or supersedes the pending update."""
    target_version = str(pending.get("version") or "")
    previous_version = str(pending.get("previous_version") or "")
    if current_channel == "stable":
        target_tuple = parse_version(target_version)
        return target_tuple != (0, 0, 0) and parse_version(current_version) >= target_tuple
    return bool(previous_version) and current_version != previous_version and current_version != "dev-local"


def _read_installer_exit_code(result_file_str: str) -> Optional[int]:
    if not result_file_str:
        return None
    result_file = Path(result_file_str)
    if not result_file.exists():
        return None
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
    except Exception as e:
        debug_log(f"Failed to read update state for reconciliation: {e}", "updater")
        return None

    pending = data.pop("pending_update", None)
    if not isinstance(pending, dict):
        return None

    exit_code = _read_installer_exit_code(str(pending.get("result_file") or ""))
    current_version, current_channel = get_version()
    installed = exit_code == 0 or _was_target_version_installed(
        pending, current_version, current_channel
    )

    if installed:
        asset_id = pending.get("asset_id")
        if asset_id is not None:
            data["last_installed_asset_id"] = asset_id
        debug_log(
            f"Pending update verified as installed (exit_code={exit_code}, version={current_version})",
            "updater",
        )
        try:
            _write_update_state(data)
        except Exception as e:
            debug_log(f"Failed to persist verified update state: {e}", "updater")
        return None

    try:
        _write_update_state(data)
    except Exception as e:
        debug_log(f"Failed to clear failed pending update state: {e}", "updater")

    target_label = str(pending.get("version") or "the latest version")
    debug_log(
        f"Pending update did not install (exit_code={exit_code}, stayed on {current_version})",
        "updater",
    )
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


def _extract_commit_from_release_notes(body: str) -> Optional[str]:
    """Extract the git commit a develop release was built from.

    The release workflow stamps ``**Commit**: <full sha>`` into the release
    body. Returns None when the body doesn't carry the stamp (e.g. releases
    published before the stamp was added).
    """
    match = re.search(r"\*\*Commit\*\*:\s*([0-9a-f]{40})", body)
    return match.group(1) if match else None


def _make_release_info(release: dict, asset: dict) -> ReleaseInfo:
    return ReleaseInfo(
        asset_id=asset["id"],
        tag_name=release["tag_name"],
        version=release["tag_name"].lstrip("v"),
        name=release.get("name", release["tag_name"]),
        prerelease=release.get("prerelease", False),
        html_url=release["html_url"],
        download_url=asset["browser_download_url"],
        asset_name=asset["name"],
        asset_size=asset["size"],
        release_notes=release.get("body", ""),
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
            release_commit = _extract_commit_from_release_notes(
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
        debug_log(f"Failed to check for updates: {e}", "updater")
        return UpdateStatus(
            update_available=False,
            current_version=current_version,
            current_channel=current_channel,
            latest_release=None,
            error=str(e),
        )


class DownloadSignals(QObject):
    """Signals for download progress updates."""

    progress = pyqtSignal(int, int)  # downloaded_bytes, total_bytes
    completed = pyqtSignal(str)  # path to downloaded file
    error = pyqtSignal(str)  # error message


class DownloadWorker(KeepAliveWorker):
    """Background worker for downloading updates."""

    def __init__(self, url: str, dest_path: Path, signals: DownloadSignals):
        super().__init__()
        self.url = url
        self.dest_path = dest_path
        self.signals = signals
        self._cancelled = False

    def run(self):
        try:
            response = requests.get(self.url, stream=True, timeout=30)
            response.raise_for_status()

            total_size = int(response.headers.get("content-length", 0))
            downloaded = 0

            with open(self.dest_path, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if self._cancelled:
                        return
                    f.write(chunk)
                    downloaded += len(chunk)
                    self.signals.progress.emit(downloaded, total_size)

            if self._cancelled:
                return
            self.signals.completed.emit(str(self.dest_path))

        except Exception as e:
            if not self._cancelled:
                self.signals.error.emit(str(e))

    def cancel(self):
        self._cancelled = True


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
    except Exception as exc:
        debug_log(f"update check: could not read its setting: {type(exc).__name__}", "updater")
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


def install_update_macos(download_path: Path) -> bool:
    """Install update on macOS.

    Strategy mirrors Linux: write a shell script that waits for the current
    process to exit, replaces the .app bundle with `rm -rf` + `mv`, relaunches
    via `open`, and cleans up temp. Using plain Unix file operations avoids
    the Finder/AppleScript automation prompts that were failing mid-install
    and leaving users with a trashed app and no replacement.
    """
    import plistlib

    app_path = get_app_path()
    if _is_translocated(app_path):
        debug_log("macOS update refused: app is translocated", "updater")
        return False
    temp_dir = Path(tempfile.mkdtemp())
    current_pid = os.getpid()

    try:
        _extract_macos_bundle(download_path, temp_dir)

        new_app_path = temp_dir / "Jarvis.app"

        if not new_app_path.exists():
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
            except Exception as e:
                debug_log(f"Could not read CFBundleExecutable, defaulting to {binary_name}: {e}", "updater")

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

    except Exception as e:
        debug_log(f"macOS update failed: {e}", "updater")
        shutil.rmtree(temp_dir, ignore_errors=True)
        return False


def install_update_windows(download_path: Path, result_path: Optional[Path] = None) -> bool:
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
    import zipfile

    temp_dir = Path(tempfile.mkdtemp())
    current_pid = os.getpid()
    installed_exe_path = get_app_path()
    result_file = result_path if result_path is not None else get_update_result_path()

    try:
        escaped_temp = _escape_batch_path(temp_dir)
        escaped_installed_exe = _escape_batch_path(installed_exe_path)
        try:
            result_file.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            escaped_result = _escape_batch_path(result_file)
            result_line = f'> "{escaped_result}" echo %INSTALL_RC%\n'
        except ValueError:
            debug_log("update result path contains unsafe batch characters; relying on version check", "updater")
            result_line = ""

        with zipfile.ZipFile(download_path, "r") as zf:
            zf.extractall(temp_dir)

        new_exe_path = temp_dir / "Jarvis.exe"

        if not new_exe_path.exists():
            raise FileNotFoundError("Jarvis.exe not found in download")

        escaped_new_exe = _escape_batch_path(new_exe_path)

        batch_script = temp_dir / "update.bat"
        # Wait for the current process to exit by checking if PID still exists.
        # find.exe is named in full because Git can put a different find first on PATH.
        # tasklist returns errorlevel 0 if process found, 1 if not found.
        # We use /SILENT (not /VERYSILENT) so Inno Setup shows its own progress
        # window during install. The installer's own [Run] launch step is
        # skipped under /SILENT (skipifsilent), so we capture the exit code
        # and relaunch the exe ourselves.
        batch_content = f'''@echo off
echo Updating Jarvis...
echo Waiting for process {current_pid} to exit...
:wait_loop
tasklist /fi "pid eq {current_pid}" 2>nul | "%SystemRoot%\\System32\\find.exe" "{current_pid}" >nul
if not errorlevel 1 (
    ping -n 2 127.0.0.1 >nul
    goto wait_loop
)
echo Process exited, running installer...
start "" /wait "{escaped_new_exe}" /SILENT /SUPPRESSMSGBOXES /NORESTART
set "INSTALL_RC=%errorlevel%"
{result_line}echo Launching updated Jarvis...
start "" "{escaped_installed_exe}"
rmdir /s /q "{escaped_temp}"
'''
        batch_script.write_text(batch_content)

        subprocess.Popen(
            ["cmd", "/c", str(batch_script)],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

        return True

    except Exception as e:
        debug_log(f"Windows update failed: {e}", "updater")
        # Clean up temp dir on failure
        shutil.rmtree(temp_dir, ignore_errors=True)
        return False


def install_update_linux(download_path: Path) -> bool:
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
    import tarfile

    app_dir = get_app_path()
    temp_dir = Path(tempfile.mkdtemp())
    current_pid = os.getpid()

    try:
        with tarfile.open(download_path, "r:gz") as tf:
            tf.extractall(temp_dir)

        new_app_dir = temp_dir / "Jarvis"

        if not new_app_dir.exists():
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

    except Exception as e:
        debug_log(f"Linux update failed: {e}", "updater")
        return False


def install_update(download_path: Path) -> bool:
    """Install update for current platform."""
    if sys.platform == "darwin":
        return install_update_macos(download_path)
    elif sys.platform == "win32":
        return install_update_windows(download_path)
    else:
        return install_update_linux(download_path)
