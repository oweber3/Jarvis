"""Exercise the installed Windows runtime without starting the assistant or opening devices."""

import faulthandler
import importlib
import json
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path


def _check_runtime() -> None:
    root = Path(sys._MEIPASS)
    manifest = json.loads((root / "bundle-check.json").read_text(encoding="utf-8"))
    for name, size in manifest["resources"].items():
        path = root / name
        if path.stat().st_size != size:
            raise ValueError(f"Incomplete bundled file: {name}")
        if path.suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))

    # Some optional imports are caught in the app. Require them here, including the
    # hand landmarker library which MediaPipe only loads when creating a detector.
    for name in [*manifest["modules"], "jarvis.daemon", "desktop_app.autopilot_overlay",
                 "desktop_app.autopilot_status", "desktop_app.setup_wizard", "sounddevice", "webrtcvad", "faster_whisper",
                 "cv2", "miniupnpc", "pypdfium2", "winrt.windows.media.ocr", "winrt.windows.media.control"]:
        print(f"📦 Loading {name}", flush=True)
        importlib.import_module(name)
    from mediapipe.tasks.python.core.mediapipe_c_bindings import load_raw_library
    load_raw_library()

    from jarvis.listening.speech_detector import BUNDLED
    BUNDLED.session(root / "faster_whisper" / "assets", download=False)

    from jarvis.tools.confirmation import get_locale_phrases
    if not get_locale_phrases("en"):
        raise ValueError("Missing English voice confirmations")


def run(log: Path) -> int:
    """Write the result explicitly, even when the Windows GUI executable has no console."""
    with log.open("x", encoding="utf-8", buffering=1) as output, redirect_stdout(output), redirect_stderr(output):
        enable_faults = not faulthandler.is_enabled()
        if enable_faults:
            faulthandler.enable(output)
        try:
            _check_runtime()
            from jarvis.output.voice_preview import render_preview

            print("🔊 Rendering a sentence with the default Piper voice", flush=True)
            preview = render_preview({"tts_engine": "piper"}, "Hello, this is Jarvis.")
            if preview.engine != "piper" or preview.sample_rate <= 0 or not preview.samples.any():
                raise RuntimeError("Piper produced no audible samples")
            print("✅ BUNDLE_CHECK_PASSED", flush=True)
            return 0
        except Exception:
            traceback.print_exc()
            return 1
        finally:
            if enable_faults:
                faulthandler.disable()
