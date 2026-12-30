"""Update downloads and archive handling without GitHub or a real installer."""

import hashlib
import io
import tarfile
import threading
import time
import zipfile
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest

from desktop_app import updater
from desktop_app.update_dialog import UpdateProgressDialog

pytestmark = pytest.mark.unit

PAYLOAD = b"release contents"
RELEASE_URL = "https://example.invalid/releases/v2"


def release_for(content, **asset_fields):
    release = {"tag_name": "v2", "html_url": RELEASE_URL}
    asset = {
        "id": 42,
        "name": "update.zip",
        "browser_download_url": "https://example.invalid/update.zip",
        "size": len(content),
        "digest": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    asset.update(asset_fields)
    if asset["digest"] is None:
        del asset["digest"]
    return updater._make_release_info(release, asset)


class FakeResponse:
    def __init__(self, chunks):
        self.chunks = chunks
        self.headers = {"content-length": str(len(PAYLOAD))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield from self.chunks


def wait_until(qapp, condition):
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert condition()


@pytest.mark.parametrize("body, expected_size, error", [
    (PAYLOAD, len(PAYLOAD), None),
    (b"R" + PAYLOAD[1:], len(PAYLOAD), "verify"),
    (PAYLOAD[:-1], len(PAYLOAD), "size"),
    (PAYLOAD, len(PAYLOAD) - 1, "size"),
])
def test_download_checks_github_size_and_digest(tmp_path, monkeypatch, body, expected_size, error):
    release = release_for(PAYLOAD, size=expected_size)
    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: FakeResponse([body[:4], body[4:]]))
    dest = tmp_path / "update.zip"
    signals = updater.DownloadSignals()
    errors, completed = [], []
    signals.error.connect(errors.append)
    signals.completed.connect(completed.append)

    updater.DownloadWorker(release, dest, signals).run()

    if error:
        assert not completed
        assert error in errors[0].lower()
        assert not dest.exists()
    else:
        assert not errors
        assert completed == [str(dest)]
        assert dest.read_bytes() == PAYLOAD


@pytest.mark.parametrize("digest", [None, "sha512:" + "a" * 64, "sha256:" + "g" * 64, "sha256:abcd"])
def test_unverifiable_release_offers_release_page(qapp, monkeypatch, digest):
    requested, opened = [], []
    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: requested.append(a) or FakeResponse([]))
    monkeypatch.setattr("desktop_app.update_dialog.webbrowser.open", opened.append)
    dialog = UpdateProgressDialog(release_for(PAYLOAD, digest=digest))

    dialog.start_download()
    wait_until(qapp, lambda: dialog.title_label.text() == "Update Failed")

    assert "verify" in dialog.status_label.text().lower()
    assert not requested
    dialog.release_page_btn.click()
    assert opened == [RELEASE_URL]


@pytest.mark.parametrize("change_at", [None, "before verification", "after verification"])
def test_installer_uses_only_the_rechecked_download(qapp, tmp_path, monkeypatch, change_at):
    main_thread = threading.get_ident()
    installed = []
    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: FakeResponse([PAYLOAD]))
    monkeypatch.setattr(updater, "_get_update_state_path", lambda: tmp_path / "update_state.json")

    def fake_installer(archive):
        if change_at == "after verification":
            dialog.download_path.write_bytes(b"R" + PAYLOAD[1:])
        installed.append((threading.get_ident(), archive.read()))
        return True

    for system in ("windows", "macos", "linux"):
        monkeypatch.setattr(updater, f"install_update_{system}", fake_installer)

    def save_session():
        if change_at == "before verification":
            dialog.download_path.write_bytes(b"R" + PAYLOAD[1:])

    dialog = UpdateProgressDialog(release_for(PAYLOAD), save_session)
    dialog.start_download()

    wait_until(qapp, lambda: dialog.title_label.text() in {"Update Failed", "Starting Installer"})
    assert not dialog.download_path.exists()
    if change_at == "before verification":
        assert dialog.title_label.text() == "Update Failed"
        assert "verify" in dialog.status_label.text().lower()
        assert installed == []
        assert not (tmp_path / "update_state.json").exists()
    else:
        assert dialog.title_label.text() == "Starting Installer"
        [(worker_thread, data)] = installed
        assert worker_thread != main_thread
        assert data == PAYLOAD


def test_escape_cancels_a_stalled_download(qapp, monkeypatch):
    stalled, resume = threading.Event(), threading.Event()
    verified = []

    def chunks():
        yield PAYLOAD[:4]
        stalled.set()
        if resume.wait(5):
            yield PAYLOAD[4:]

    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: FakeResponse(chunks()))
    dialog = UpdateProgressDialog(release_for(PAYLOAD))
    dialog.download_signals.completed.connect(verified.append)
    dialog.show()
    dialog.start_download()
    try:
        assert stalled.wait(5)
        folder = dialog.download_path.parent
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        assert not dialog.isVisible()
    finally:
        resume.set()

    wait_until(qapp, lambda: not folder.exists())
    assert not verified


@pytest.mark.parametrize("platform, extension", [("win32", ".zip"), ("darwin", ".zip"), ("linux", ".tar.gz")])
def test_unsafe_archive_is_refused_before_launch(tmp_path, monkeypatch, platform, extension):
    archive_path = tmp_path / f"update{extension}"
    if extension == ".zip":
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("Jarvis.exe", b"mock installer")
            archive.writestr("Jarvis.app/Contents/test", b"bundle file")
            archive.writestr("../outside.txt", b"outside the archive folder")
    else:
        with tarfile.open(archive_path, "w:gz") as archive:
            for name in ("Jarvis/Jarvis", "../outside.txt"):
                entry = tarfile.TarInfo(name)
                entry.size = 1
                archive.addfile(entry, io.BytesIO(b"x"))
    extract_dir = tmp_path / "extract"
    extract_dir.mkdir()
    launches = []
    monkeypatch.setattr(updater, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(updater.tempfile, "mkdtemp", lambda: str(extract_dir))
    monkeypatch.setattr(updater, "get_app_path", lambda: tmp_path / "installed")
    monkeypatch.setattr(updater, "_get_update_state_path", lambda: tmp_path / "update_state.json")
    monkeypatch.setattr(updater.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *a, **kw: launches.append(a))

    assert updater.install_update(archive_path, release_for(archive_path.read_bytes())) is False
    assert not (tmp_path / "outside.txt").exists()
    assert not launches
