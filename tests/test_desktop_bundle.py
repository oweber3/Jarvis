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


class _Collected(Exception):
    """Raised where PyInstaller would start its analysis, carrying what the build file collected."""


def _analysis(*_args, datas, **_kwargs):
    raise _Collected(datas)


@pytest.fixture
def collect(monkeypatch, tmp_path):
    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_data_files = hooks.collect_submodules = hooks.copy_metadata = lambda *_a, **_k: []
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
    datas, package = collect(with_data=True)
    assert (str(package / "espeak-ng-data"), "piper/espeak-ng-data") in datas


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


def test_bundle_keeps_silero_in_its_own_package(collect, tmp_path):
    datas, _ = collect(with_data=True)
    assert (str(tmp_path / "assets/silero_vad.onnx"), "faster_whisper/assets") in datas


def test_build_refuses_to_omit_silero(collect):
    with pytest.raises(SystemExit, match="Silero"):
        collect(with_data=True, with_detector=False)
