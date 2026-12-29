"""The desktop build carries the pronunciation data Piper needs, or it is not built at all.

Without ``espeak-ng-data`` Piper's native code ends the whole process at the first spoken sentence. The build
file is run here with PyInstaller's own steps stubbed, so no bundle is made. See ``output/tts.spec.md``.
"""
import re
import sys
import types
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]


def test_setup_leaves_downloads_and_unrelated_files_in_the_install_folder_alone():
    script = (ROOT / "installer/windows/jarvis_setup.iss").read_text(encoding="utf-8")
    assert "{srcexe}" not in script
    section = script.split("[UninstallDelete]")[1].split("[Code]")[0]
    for line in section.splitlines():
        if line.startswith("Type:"):
            assert line.startswith(('Type: files; Name: "{app}\\cuda\\', 'Type: dirifempty;'))
            assert "*" not in line


class _Collected(Exception):
    """Raised where PyInstaller would start its analysis, carrying what the build file collected."""


def _analysis(*_args, **kwargs):
    raise _Collected(kwargs)


@pytest.fixture
def collect(monkeypatch, tmp_path):
    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_data_files = hooks.collect_submodules = hooks.copy_metadata = lambda *_a, **_k: []
    hooks.collect_dynamic_libs = lambda package: [(f"{package}/tasks/c/libmediapipe.dll", f"{package}/tasks/c")]
    monkeypatch.setitem(sys.modules, "PyInstaller", types.ModuleType("PyInstaller"))
    monkeypatch.setitem(sys.modules, "PyInstaller.utils", types.ModuleType("PyInstaller.utils"))
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", hooks)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.chdir(ROOT)

    def run(with_data, with_detector=True):
        def data_files(name, includes=None):
            asset = "assets/silero_vad.onnx"
            if name == "faster_whisper" and with_detector and (not includes or asset in includes):
                return [(str(tmp_path / asset), "faster_whisper/assets")]
            return []
        hooks.collect_data_files = data_files
        package = tmp_path / "piper"
        package.mkdir()
        if with_data:
            (package / "espeak-ng-data").mkdir()
            (package / "espeak-ng-data" / "phontab").write_bytes(b"x")
        piper = types.ModuleType("piper")
        piper.__file__ = str(package / "__init__.py")
        monkeypatch.setitem(sys.modules, "piper", piper)
        spec = ROOT / "jarvis_desktop.spec"
        with pytest.raises(_Collected) as collected:
            exec(compile(spec.read_text(encoding="utf-8"), str(spec), "exec"), {"Analysis": _analysis})
        return collected.value.args[0], package

    return run


def test_the_bundle_carries_the_pronunciation_data_beside_piper(collect):
    options, package = collect(with_data=True)
    assert (str(package / "espeak-ng-data"), "piper/espeak-ng-data") in options["datas"]


def test_confirmation_phrases_reach_the_matcher_in_the_bundle(collect, monkeypatch, tmp_path):
    from jarvis.tools import confirmation

    options, _ = collect(with_data=True)
    folder = tmp_path / "jarvis/tools/phrases"
    folder.mkdir(parents=True)
    for source, target in options["datas"]:
        if target == "jarvis/tools/phrases":
            for path in Path(source).parent.glob(Path(source).name):
                (folder / path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr(confirmation, "_PHRASE_DIR", folder)
    monkeypatch.setattr(confirmation, "_PHRASE_CACHE", {})
    assert confirmation.match_voice_response("yes") == confirmation.VoiceResponseStatus.AFFIRMATIVE
    assert confirmation.match_voice_response("no") == confirmation.VoiceResponseStatus.NEGATIVE


def test_the_bundle_supplies_both_native_hand_tracking_dependencies(collect):
    options, _ = collect(with_data=True)
    assert "cv2" not in options["excludes"]
    assert "mediapipe.tasks.c" in options["hiddenimports"]
    assert ("mediapipe/tasks/c/libmediapipe.dll", "mediapipe/tasks/c") in options["binaries"]


def test_bundle_check_requires_a_real_sentence_and_writes_success_only_afterwards(tmp_path, monkeypatch):
    import numpy as np
    from desktop_app import bundle_check
    from jarvis.output import voice_preview

    monkeypatch.setattr(bundle_check, "_check_runtime", lambda: None)
    samples = np.zeros(1000, dtype=np.int16)

    def render(values, text):
        assert text.strip() and values["tts_engine"] == "piper"
        return voice_preview.PreviewResult(samples, 22050, "piper", None)

    monkeypatch.setattr(voice_preview, "render_preview", render)
    log = tmp_path / "check.log"
    assert bundle_check.run(log) == 1
    assert "BUNDLE_CHECK_PASSED" not in log.read_text(encoding="utf-8")
    samples[100] = 200
    log = tmp_path / "second.log"
    assert bundle_check.run(log) == 0
    assert "BUNDLE_CHECK_PASSED" in log.read_text(encoding="utf-8")


def test_missing_runtime_file_fails_before_voice_download(tmp_path, monkeypatch):
    from desktop_app import bundle_check

    def missing():
        raise FileNotFoundError("missing runtime data")

    monkeypatch.setattr(bundle_check, "_check_runtime", missing)
    log = tmp_path / "check.log"
    assert bundle_check.run(log) == 1
    report = log.read_text(encoding="utf-8")
    assert "missing runtime data" in report
    assert "BUNDLE_CHECK_PASSED" not in report


def test_the_build_stops_when_the_pronunciation_data_is_missing(collect):
    with pytest.raises(SystemExit, match="espeak-ng-data"):
        collect(with_data=False)


def test_the_build_stops_when_piper_is_missing(collect, monkeypatch):
    real = monkeypatch.setitem

    def missing(mapping, name, value):
        real(mapping, name, None if name == "piper" else value)

    monkeypatch.setattr(monkeypatch, "setitem", missing)
    with pytest.raises(SystemExit, match="[Pp]iper"):
        collect(with_data=True)


def test_installs_stay_on_piper_releases_that_keep_their_data_in_the_piper_package():
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    piper = Requirement(next(line for line in lines if re.match(r"piper-tts\b", line)))
    assert piper.specifier.contains("1.8.0")
    assert not piper.specifier.contains("1.9.0")


def test_windows_installs_avoid_the_upnp_wheel_without_its_native_library():
    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    packages = [Requirement(line) for line in lines if line.startswith("miniupnpc")]
    windows = [pkg for pkg in packages if not pkg.marker or pkg.marker.evaluate({"sys_platform": "win32"})]
    assert len(windows) == 1
    assert not windows[0].specifier.contains("2.2.8")


def test_bundle_keeps_silero_in_its_own_package(collect, tmp_path):
    options, _ = collect(with_data=True)
    assert (str(tmp_path / "assets/silero_vad.onnx"), "faster_whisper/assets") in options["datas"]


def test_build_refuses_to_omit_silero(collect):
    with pytest.raises(SystemExit, match="Silero"):
        collect(with_data=True, with_detector=False)
