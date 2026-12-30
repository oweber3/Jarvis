"""
Process-wide serialisation of PortAudio stream lifecycle calls.

PortAudio explicitly documents opening and closing streams as NOT thread
safe (https://github.com/PortAudio/portaudio/wiki/Tips_Threading), and its
Windows host APIs abort the whole process on internal assertion failures.
Jarvis touches PortAudio from several independent threads — the voice
listener's run loop, the Windows mic-permission check thread, the dictation
engine's worker threads, the TTS playback thread, and the thinking-tune
player. Unserialised open/start/stop/close/abort calls across those threads
are the root cause of the Windows "Fatal Python error: Aborted" crash
family (#462, #401, #422).

Every stream lifecycle call (constructing an ``InputStream``/``OutputStream``
and calling ``start``/``stop``/``close``/``abort`` on it, plus blocking
``sd.play`` which opens a stream internally) must run inside
``portaudio_lock``, as must device queries (``sd.query_devices``) and
restarting PortAudio to refresh its device list (``sd._terminate`` then
``sd._initialize``, which closes every open stream and replaces the device
table). Every long-lived stream is recorded with ``stream_opened`` when it
opens and ``stream_closed`` when it closes, so a restart can wait until no
other stream is open. Do NOT hold the lock across playback waits or other
blocking work, and never acquire another lock while holding it — take it
innermost, around the direct sounddevice call only.

Accepted exceptions:
- The dictation beep holds the lock across its blocking ``sd.play`` —
  sub-200ms, and splitting play/wait would leave the internal stream's
  teardown unguarded.
- The Windows mic-permission probe opens its stream WITHOUT the lock: that
  open can hang indefinitely when Windows blocks mic access, and hanging
  while holding this lock would freeze every audio user in the process.
  A PortAudio restart waits until the probe's thread has finished.
"""

import threading
from concurrent.futures import Future

from ..debug import debug_log

# Re-entrant so a guarded close inside a guarded open-fallback path is safe.
portaudio_lock = threading.RLock()


_open_streams: dict = {}
_refresh_requests: dict[int, Future] = {}


def stream_opened(stream, *, listener=False) -> None:
    """Record a PortAudio stream as open until ``stream_closed``."""
    with portaudio_lock:
        _open_streams[id(stream)] = (stream, listener)


def stream_closed(stream) -> None:
    """Forget a stream recorded by ``stream_opened``; unknown streams are ignored."""
    with portaudio_lock:
        _open_streams.pop(id(stream), None)


def open_stream_count() -> int:
    """How many recorded streams are open in this process."""
    with portaudio_lock:
        return len(_open_streams)


def take_refresh_request(stream):
    """Only the listener thread may interrupt its own capture for a refresh."""
    if not _refresh_requests:
        return None
    with portaudio_lock:
        if len(_open_streams) == 1 and id(stream) in _open_streams:
            return _refresh_requests.pop(id(stream), None)
    return None


def refresh_audio_devices(sd, *, pause_listener=False) -> bool:
    """Refresh an idle PortAudio, or ask the listener to do it between frames.

    The player never waits with the device lock held. A busy listener can
    miss the deadline without a stale request interrupting a later recording.
    """
    with portaudio_lock:
        if not _open_streams:
            try:
                sd._terminate()
            except Exception as exc:
                debug_log(f"PortAudio stop failed ({type(exc).__name__})", "voice")
            try:
                sd._initialize()
            except Exception as exc:
                debug_log(f"Audio device refresh failed ({type(exc).__name__})", "voice")
                return False
            debug_log("audio device list refreshed", "voice")
            return True
        if not pause_listener or len(_open_streams) != 1:
            return False
        stream, listener = next(iter(_open_streams.values()))
        if not listener or _refresh_requests:
            return False
        request = _refresh_requests[id(stream)] = Future()
    try:
        return request.result(timeout=1.5)
    except TimeoutError:
        debug_log("audio device refresh timed out", "tts")
        return False
    finally:
        # A listener already servicing this request may still be inside a
        # native device call. Do not wait for it again after the deadline.
        if _refresh_requests.get(id(stream)) is request:
            with portaudio_lock:
                if _refresh_requests.get(id(stream)) is request:
                    del _refresh_requests[id(stream)]
