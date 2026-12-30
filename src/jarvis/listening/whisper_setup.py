"""What loading faster-whisper needs: its files, its CUDA libraries and its thread count.

Kept apart from the listener so the model can start loading before the listener is imported
(``jarvis.head_start``).
"""
from __future__ import annotations

import functools
import os
import sys
import threading
from typing import Optional

from ..debug import debug_log


def whisper_threads() -> int:
    """Leave logical siblings available for capture, speech detection and synthesis."""
    import psutil

    logical = os.cpu_count() or 4
    return min(8, logical, psutil.cpu_count(logical=False) or logical)


def _setup_nvidia_dll_path() -> None:
    """Add NVIDIA CUDA DLL directories to PATH on Windows.

    The pip packages nvidia-cublas-cu12 and nvidia-cudnn-cu12 install DLLs
    under site-packages/nvidia/*/bin/ which isn't on PATH by default.
    PyInstaller bundles place them in {app}/cuda/. This function finds
    both locations and prepends them to PATH so ctypes.CDLL can find them.
    """
    import os

    dirs_to_add = []

    # 1. Check for NVIDIA pip packages in site-packages
    try:
        import nvidia.cublas  # type: ignore[import-untyped]
        for pkg_path in nvidia.cublas.__path__:
            bin_dir = os.path.join(pkg_path, "bin")
            if os.path.isdir(bin_dir):
                dirs_to_add.append(bin_dir)
    except (ImportError, AttributeError):
        pass

    try:
        import nvidia.cudnn  # type: ignore[import-untyped]
        for pkg_path in nvidia.cudnn.__path__:
            bin_dir = os.path.join(pkg_path, "bin")
            if os.path.isdir(bin_dir):
                dirs_to_add.append(bin_dir)
    except (ImportError, AttributeError):
        pass

    # 2. Check for CUDA DLLs in app directory (installed by install_cuda.ps1)
    # For frozen apps: check next to the executable (not _MEIPASS, since
    # CUDA libs are downloaded post-install, not bundled in the archive)
    if getattr(sys, "frozen", False):
        app_dir = os.path.dirname(sys.executable)
    else:
        app_dir = None

    if app_dir:
        cuda_dir = os.path.join(app_dir, "cuda")
        if os.path.isdir(cuda_dir):
            dirs_to_add.append(cuda_dir)

    # 3. Register DLL directories (must happen before ctypes.CDLL probes)
    # Use both os.add_dll_directory (for ctypes.CDLL) and PATH (for
    # subprocess/child processes). On Windows, PATH changes after process
    # start don't affect ctypes.CDLL search — add_dll_directory is needed.
    if dirs_to_add:
        current_path = os.environ.get("PATH", "")
        new_entries = os.pathsep.join(dirs_to_add)
        os.environ["PATH"] = new_entries + os.pathsep + current_path
        for d in dirs_to_add:
            try:
                os.add_dll_directory(d)
            except (OSError, AttributeError):
                pass
            debug_log(f"added NVIDIA DLL path: {d}", "voice")


_probe_lock = threading.Lock()


@functools.lru_cache(maxsize=None)
def _probe_cuda_available() -> tuple[bool, list[str]]:
    """Probe cuBLAS + cuDNN availability once per process and cache the result.

    The version ranges intentionally span more than the currently pinned
    versions in `installer/windows/install_cuda.ps1` (`cublas64_12.dll`,
    `cudnn_ops64_9.dll`) so a future installer bump doesn't silently fall
    back to CPU until this probe is updated too. A bump outside the
    existing range still requires widening these ranges — the relationship
    is by convention, not enforced.

    Cached because DLLs don't appear or disappear while the process is
    running, and the scan does up to 18 `LoadLibrary` calls on a miss.
    """
    _setup_nvidia_dll_path()

    missing_libs: list[str] = []
    cublas_found = False
    cudnn_found = False
    try:
        import ctypes

        for ver in range(20, 10, -1):
            try:
                ctypes.CDLL(f"cublas64_{ver}.dll")
                cublas_found = True
                debug_log(f"cuBLAS found (cublas64_{ver}.dll)", "voice")
                break
            except OSError:
                continue
        if not cublas_found:
            missing_libs.append("cuBLAS")

        for ver in range(15, 7, -1):
            try:
                ctypes.CDLL(f"cudnn_ops64_{ver}.dll")
                cudnn_found = True
                debug_log(f"cuDNN found (cudnn_ops64_{ver}.dll)", "voice")
                break
            except OSError:
                continue
        if not cudnn_found:
            missing_libs.append("cuDNN")
    except Exception as e:
        debug_log(f"CUDA library probe failed: {e}", "voice")

    return cublas_found and cudnn_found, missing_libs


def _probe_windows_cuda_libraries(device: str) -> tuple[str, list[str]]:
    """Return the device to use and any missing CUDA lib names.

    Short-circuits on non-Windows or non-CUDA device strings. Otherwise
    delegates to the cached `_probe_cuda_available()` so the expensive DLL
    scan only runs once per process lifetime.
    """
    if sys.platform != "win32" or device not in ("auto", "cuda"):
        return device, []

    with _probe_lock:  # the head start and the listener may ask at the same time
        available, missing_libs = _probe_cuda_available()
    if not available:
        return "cpu", missing_libs
    return device, []


def _faster_whisper_source(model_name: str, *, local_only: bool = False) -> str:
    """Resolve Turbo to the same local snapshot on every load, including retries."""
    if model_name != "large-v3-turbo":
        return model_name

    from huggingface_hub import snapshot_download
    from huggingface_hub.utils import LocalEntryNotFoundError

    debug_log("preparing pinned Whisper Turbo snapshot", "voice")
    snapshot = dict(
        repo_id="deepdml/faster-whisper-large-v3-turbo-ct2",
        revision="4df90f75321148c3a29a9e2351b7ddf8f5b115a8",
        allow_patterns=["config.json", "model.bin", "preprocessor_config.json",
                        "tokenizer.json", "vocabulary.json"],
    )
    # The Hub can return a partially downloaded directory in local-only mode.
    try:
        cached = snapshot_download(**snapshot, local_files_only=True)
    except LocalEntryNotFoundError:
        pass
    else:
        if all(os.path.isfile(os.path.join(cached, name)) for name in snapshot["allow_patterns"]):
            return cached
    if local_only:
        raise FileNotFoundError("Whisper snapshot incomplete")
    return snapshot_download(**snapshot)


def local_whisper_files(model_name: str) -> Optional[str]:
    """The folder of a model that is complete on this PC, or None when anything would have to be downloaded."""
    if os.path.isdir(model_name):
        return model_name
    try:
        if model_name == "large-v3-turbo":
            return _faster_whisper_source(model_name, local_only=True)
        from faster_whisper.utils import download_model
        folder = download_model(model_name, local_files_only=True)
    except Exception as exc:
        debug_log(f"no complete local copy of the speech model ({type(exc).__name__})", "voice")
        return None
    complete = all(os.path.isfile(os.path.join(folder, name)) for name in ("config.json", "model.bin", "tokenizer.json"))
    return folder if complete else None


def warm_up(model, *, cpu_mode: bool = False) -> None:
    """Transcribe a second of faint noise, so the first real utterance does not pay the cold-decode cost.

    Noise rather than silence: silence trips faster-whisper's no-speech short-circuit and the decoder never
    runs. The parameters mirror real transcription, so beam search, language detection and the timestamp
    path are all exercised.
    """
    import numpy as np

    noise = np.random.default_rng(0).standard_normal(16000).astype(np.float32) * 0.01
    try:
        segments, _ = model.transcribe(noise, language=None, vad_filter=False,
                                       condition_on_previous_text=not cpu_mode, without_timestamps=cpu_mode)
    except TypeError:
        segments, _ = model.transcribe(noise, language=None)
    for _ in segments:
        pass
