"""The listener gets its microphone back after the capture stream stops delivering audio.

A fake PortAudio stands in for the sound system: unplugging a device stops
its streams, plugging it back in gives it a new handle that only a refreshed
device list can see, and refreshing the list closes every open stream (as
``Pa_Terminate`` does), so the tests can tell when a refresh would cut off
Jarvis's own voice.
"""

from collections import deque
import queue
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from jarvis.listening.listener import VoiceListener
import jarvis.listening.listener as listener_module
from jarvis.utils import audio_lock

pytestmark = pytest.mark.unit

RATE = 16000
FRAME = RATE * 20 // 1000


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeStream:
    def __init__(self, audio, handle, callback):
        self.audio = audio
        self.handle = handle
        self.callback = callback
        self.active = False
        self.alive = True

    def start(self):
        if not self.alive:
            raise RuntimeError('Error starting stream: Unanticipated host error')
        self.active = True

    def stop(self):
        self.active = False

    def abort(self):
        self.active = False

    def close(self):
        self.active = False
        self.alive = False
        audio_lock.stream_closed(self)

    def deliver(self, level=0.1):
        """One block of audio, if the device is still delivering."""
        if self.alive and self.active and self.handle in self.audio.present:
            self.callback(np.full((FRAME, 1), level, dtype=np.float32), FRAME, None, None)
            return True
        return False


class FakePortAudio:
    """Devices are (name, generation) handles; the cached list changes only on refresh."""

    def __init__(self, names, default):
        self.present = [(name, 0) for name in names]
        self.listed = list(self.present)
        self.default = default
        self.streams = []
        self.refreshes = 0

    # -- the sounddevice surface the listener uses --
    def query_devices(self, device=None, kind=None):
        devices = [{'name': name, 'max_input_channels': 1, 'default_samplerate': RATE}
                   for name, _ in self.listed]
        if device is not None:
            return devices[device]
        if kind == 'input':
            return devices[self._default_index()]
        return devices

    def InputStream(self, samplerate, channels, dtype, blocksize, callback, device=None):
        index = self._default_index() if device is None else device
        handle = self.listed[index] if 0 <= index < len(self.listed) else None
        if handle is None or handle not in self.present:
            raise RuntimeError('Error opening InputStream: Device unavailable [PaErrorCode -9985]')
        stream = FakeStream(self, handle, callback)
        self.streams.append(stream)
        return stream

    def _terminate(self):
        for stream in self.streams:
            stream.close()

    def _initialize(self):
        self.refreshes += 1
        self.listed = list(self.present)

    # -- the hardware --
    def _default_index(self):
        names = [name for name, _ in self.listed]
        return names.index(self.default) if self.default in names else 0

    def unplug(self, name):
        self.present = [handle for handle in self.present if handle[0] != name]

    def plug(self, name):
        generation = max([g for n, g in self.listed if n == name] + [0]) + 1
        self.present.append((name, generation))

    def other_stream(self):
        """Another part of Jarvis (its voice, dictation) holding a stream open, as they record them."""
        stream = FakeStream(self, ('speaker', 0), lambda *args: None)
        self.present.append(('speaker', 0))
        stream.start()
        self.streams.append(stream)
        audio_lock.stream_opened(stream)
        return stream


class FakeTTS:
    enabled = True

    def __init__(self):
        self.speaking = False

    def is_speaking(self):
        return self.speaking


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(listener_module.time, 'monotonic', clock)
    return clock


@pytest.fixture
def audio(monkeypatch):
    audio = FakePortAudio(['Microphone (Webcam)', 'Microphone (USB Mic)'], default='Microphone (USB Mic)')
    monkeypatch.setattr(listener_module, 'sd', audio)
    yield audio
    for stream in audio.streams:
        stream.close()


def make_listener(audio, voice_device=None):
    obj = VoiceListener.__new__(VoiceListener)
    obj.cfg = SimpleNamespace(voice_min_energy=0.0045, voice_debug=False, voice_device=voice_device)
    obj.tts = FakeTTS()
    obj._samplerate = RATE
    obj._frame_ms = 20
    obj._stream_samplerate = RATE
    obj._frame_samples = FRAME
    obj._pending_audio = None
    obj._pre_roll = deque()
    obj._utterance_frames = []
    obj.is_speech_active = False
    obj._silence_frames = 0
    obj._wake_timestamp = None
    obj._recent_audio_energy = deque(maxlen=20)
    obj._vad_error_logged = False
    obj._vad = None
    obj._should_stop = False
    obj._dictation_is_active = False
    obj._dictation_generation = 0
    obj._callback_count = 0
    obj._audio_q = queue.Queue(maxsize=64)
    obj._reset_audio_health()
    obj._start_capture(listener_module.resolve_input_device(audio, voice_device))
    return obj


def run_for(obj, clock, seconds, *, delivering=True, level=0.1):
    """Run the listener loop's capture upkeep for ``seconds``, with audio arriving if the device delivers it."""
    heard = 0
    for _ in range(int(seconds * 5)):
        clock.advance(0.2)
        stream = obj._capture_stream
        if delivering and stream is not None and stream.deliver(level):
            heard += 1
        while not obj._audio_q.empty():
            for _frame in obj._audio_frames(obj._audio_q.get_nowait()):
                pass
        obj._check_audio_health()
        obj._recover_capture()
    return heard


def test_capture_that_stops_delivering_is_reopened_and_heard_again(audio, clock, capsys):
    obj = make_listener(audio)
    assert run_for(obj, clock, 6) > 0
    first = obj._capture_stream

    first.alive = False  # e.g. the PC slept and the stream died
    run_for(obj, clock, 12)

    assert obj._capture_stream is not first
    assert run_for(obj, clock, 6) > 0
    output = capsys.readouterr().out
    assert 'No microphone callbacks' in output
    assert 'arriving again' in output


def test_usb_mic_plugged_back_in_is_found_after_the_device_list_refreshes(audio, clock, capsys):
    audio.unplug('Microphone (Webcam)')  # the USB mic is the only microphone
    obj = make_listener(audio)
    run_for(obj, clock, 6)

    audio.unplug('Microphone (USB Mic)')
    run_for(obj, clock, 15)
    assert obj._capture_stream is None or not obj._capture_stream.deliver()

    audio.plug('Microphone (USB Mic)')
    run_for(obj, clock, 60)

    assert obj._capture_stream is not None and obj._capture_stream.handle[0] == 'Microphone (USB Mic)'
    assert run_for(obj, clock, 6) > 0
    assert 'arriving again' in capsys.readouterr().out


def test_named_mic_is_found_again_at_its_new_position(audio, clock):
    obj = make_listener(audio, voice_device='USB Mic')
    run_for(obj, clock, 6)

    audio.unplug('Microphone (USB Mic)')
    audio.unplug('Microphone (Webcam)')
    run_for(obj, clock, 10)
    audio.plug('Microphone (USB Mic)')  # comes back first, so its index changes
    audio.plug('Microphone (Webcam)')
    run_for(obj, clock, 60)

    assert obj._capture_stream.handle[0] == 'Microphone (USB Mic)'
    assert run_for(obj, clock, 6) > 0


def test_when_the_default_mic_goes_away_the_new_default_is_used(audio, clock):
    obj = make_listener(audio)
    run_for(obj, clock, 6)

    audio.unplug('Microphone (USB Mic)')  # Windows makes the webcam mic the default
    run_for(obj, clock, 60)

    assert obj._capture_stream.handle[0] == 'Microphone (Webcam)'
    assert run_for(obj, clock, 6) > 0


def test_device_list_is_not_refreshed_while_jarvis_is_speaking(audio, clock):
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    audio.unplug('Microphone (USB Mic)')
    audio.plug('Microphone (USB Mic)')

    voice = audio.other_stream()
    run_for(obj, clock, 60)
    assert voice.active, "refreshing the device list would have cut Jarvis off mid-sentence"

    voice.close()
    run_for(obj, clock, 60)
    assert run_for(obj, clock, 6) > 0


def test_device_list_is_not_refreshed_while_dictating(audio, clock):
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    audio.unplug('Microphone (USB Mic)')
    audio.plug('Microphone (USB Mic)')
    run_for(obj, clock, 6)  # the loss is noticed before dictation starts

    dictation = audio.other_stream()
    obj._dictation_active = True
    for _ in range(300):
        clock.advance(0.2)
        obj._recover_capture()
    assert dictation.active

    obj._dictation_active = False
    dictation.close()
    run_for(obj, clock, 60)
    assert run_for(obj, clock, 6) > 0


def test_mic_chosen_in_settings_by_number_stays_that_mic_after_a_refresh(audio, clock):
    # Settings stores the device number; unplugging the USB mic moves the webcam mic into its slot.
    audio.present = [('Microphone (USB Mic)', 0), ('Microphone (Webcam)', 0)]
    audio.listed = list(audio.present)
    obj = make_listener(audio, voice_device='0')
    run_for(obj, clock, 6)

    audio.unplug('Microphone (USB Mic)')
    run_for(obj, clock, 60)
    assert obj._capture_stream is None or obj._capture_stream.handle[0] != 'Microphone (Webcam)'

    audio.plug('Microphone (USB Mic)')
    run_for(obj, clock, 60)
    assert obj._capture_stream.handle[0] == 'Microphone (USB Mic)'
    assert run_for(obj, clock, 6) > 0


def test_device_list_is_not_refreshed_while_the_startup_mic_check_is_still_running(audio, clock):
    import threading
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    release = threading.Event()
    probe = threading.Thread(target=release.wait, daemon=True)  # a permission check stuck inside Windows
    probe.start()
    obj._mic_probe_thread = probe
    audio.unplug('Microphone (USB Mic)')
    audio.plug('Microphone (USB Mic)')

    run_for(obj, clock, 60)
    assert audio.refreshes == 0

    release.set()
    probe.join(1)
    run_for(obj, clock, 60)
    assert run_for(obj, clock, 6) > 0


def test_missing_mic_is_retried_with_growing_gaps_and_announced_once(audio, clock, capsys):
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    opens_before = len(audio.streams)

    audio.unplug('Microphone (USB Mic)')
    audio.unplug('Microphone (Webcam)')
    attempts = []
    original = audio.InputStream

    def counting_open(*args, **kwargs):
        attempts.append(clock())
        return original(*args, **kwargs)

    audio.InputStream = counting_open
    run_for(obj, clock, 300)

    gaps = [later - earlier for earlier, later in zip(attempts, attempts[1:])]
    assert len(attempts) >= 3
    assert gaps == sorted(gaps), "retries should not get more frequent"
    assert len(attempts) <= 300 / 20, "a missing mic should not be hammered every few seconds"
    assert capsys.readouterr().out.count('Reconnecting to the microphone') == 1
    assert len(audio.streams) == opens_before  # every attempt failed to open

    audio.plug('Microphone (USB Mic)')
    run_for(obj, clock, 60)
    assert run_for(obj, clock, 6) > 0


def test_desktop_hears_each_loss_once_and_only_recovers_on_audio(audio, clock, monkeypatch):
    events = []
    monkeypatch.setattr(listener_module, 'emit_desktop_event', events.append)
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    event = listener_module.DesktopEvent
    for outage in (1, 2):
        audio.present.clear()
        run_for(obj, clock, 180)
        audio.plug('Microphone (USB Mic)')
        run_for(obj, clock, 45, delivering=False)
        assert events == [event.MICROPHONE_UNAVAILABLE, event.LISTENER_READY] * (outage - 1) + [
            event.MICROPHONE_UNAVAILABLE]
        run_for(obj, clock, 60)
        assert events == [event.MICROPHONE_UNAVAILABLE, event.LISTENER_READY] * outage


def test_capture_keeps_retrying_after_a_long_outage(audio, clock):
    obj = make_listener(audio)
    audio.present.clear()
    run_for(obj, clock, 12)
    for _ in range(1030):
        clock.advance(obj._CAPTURE_RETRY_MAX_SECONDS)
        obj._recover_capture()
    audio.plug('Microphone (USB Mic)')
    clock.advance(obj._CAPTURE_RETRY_MAX_SECONDS)
    obj._recover_capture()
    assert run_for(obj, clock, 1) > 0


def test_silent_capture_is_reopened_once_not_repeatedly(audio, clock):
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    opened = len(audio.streams)

    run_for(obj, clock, 120, level=0.0)  # digital silence, e.g. a muted mic

    assert len(audio.streams) == opened + 1


def test_a_muted_microphone_is_not_reported_to_the_desktop_as_lost(audio, clock, monkeypatch):
    events = []
    monkeypatch.setattr(listener_module, 'emit_desktop_event', events.append)
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    run_for(obj, clock, 120, level=0.0)  # muted, or a noise filter passing digital silence between words
    run_for(obj, clock, 12)
    assert events == []


def test_a_silent_stream_whose_device_is_gone_is_reported(audio, clock, monkeypatch):
    events = []
    monkeypatch.setattr(listener_module, 'emit_desktop_event', events.append)
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    monkeypatch.setattr(obj, '_start_capture', lambda _: (_ for _ in ()).throw(OSError()))
    obj._audio_peak, obj._audio_started = 0.0, clock.now - 60
    clock.advance(5)
    obj._last_audio_callback = clock.now
    obj._check_audio_health()
    obj._recover_capture()
    assert events == [listener_module.DesktopEvent.MICROPHONE_UNAVAILABLE]


def test_speaker_refresh_keeps_speech_heard_around_it(audio, clock):
    obj = make_listener(audio)
    results = []
    obj._capture_stream.deliver()
    player = threading.Thread(target=lambda: results.append(
        audio_lock.refresh_audio_devices(listener_module.sd, pause_listener=True)))
    player.start()
    try:
        while not audio_lock._refresh_requests:
            time.sleep(.001)
        obj._recover_capture()
        assert audio.refreshes == 0 and obj._audio_q.qsize() == 1  # speech waiting to be read comes first
        obj._audio_q.get_nowait()
        start = obj._start_capture

        def start_with_speech(kwargs):
            start(kwargs)
            obj._capture_stream.deliver()

        obj._start_capture = start_with_speech
        obj._recover_capture()
    finally:
        player.join(3)
    assert results == [True]
    assert obj._audio_q.qsize() == 1


def test_loss_after_a_muted_spell_is_reported(audio, clock, monkeypatch):
    events = []
    monkeypatch.setattr(listener_module, 'emit_desktop_event', events.append)
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    run_for(obj, clock, 30, level=0.0)
    assert events == []
    run_for(obj, clock, 30, delivering=False)
    assert events == [listener_module.DesktopEvent.MICROPHONE_UNAVAILABLE]


def test_sound_from_a_closed_stream_is_not_a_recovery(audio, clock, monkeypatch):
    events = []
    monkeypatch.setattr(listener_module, 'emit_desktop_event', events.append)
    obj = make_listener(audio)
    run_for(obj, clock, 6)
    obj._audio_peak = 0.5
    monkeypatch.setattr(obj, '_start_capture', lambda _: (_ for _ in ()).throw(OSError()))
    obj._capture_lost = True
    obj._recover_capture()
    clock.advance(5)
    obj._last_audio_callback = clock.now - 1
    obj._check_audio_health()
    assert events == [listener_module.DesktopEvent.MICROPHONE_UNAVAILABLE]


def test_stopping_the_listener_closes_the_capture_stream(audio, clock):
    obj = make_listener(audio)
    stream = obj._capture_stream
    obj._close_capture()
    assert not stream.alive and obj._capture_stream is None


@pytest.mark.parametrize('mode', ['mic', 'no_mic', 'busy', 'still_missing', 'start_failed'])
def test_output_recovery_only_retries_before_playback_and_preserves_capture(audio, monkeypatch, mode):
    from tests.test_tts_utterance import Voice, make_tts
    from tests.test_tts_voice_outputs import ManualStream

    listener = make_listener(audio, voice_device='1') if mode == 'mic' else None
    other = audio.other_stream() if mode == 'busy' else None
    playback, restarts, attempts = [], [], []
    done = threading.Event()
    player = make_tts(Voice())
    monkeypatch.setattr(ManualStream, 'instances', [])

    def terminate():
        restarts.append([s for s in audio.streams if s.alive])
        original_stop()
        audio.present.reverse()  # the selected microphone changes index

    class Speaker(ManualStream):
        def start(self):
            super().start()
            self.play_block()
            if mode == 'start_failed':
                raise OSError()

    def open_output(**kwargs):
        attempts.append(audio.refreshes)
        if mode == 'still_missing' or (not audio.refreshes and mode != 'start_failed'):
            raise OSError()
        return Speaker(**kwargs)

    monkeypatch.setattr('sounddevice._terminate', terminate)
    monkeypatch.setattr('sounddevice._initialize', audio._initialize)
    monkeypatch.setattr('sounddevice.OutputStream', open_output)
    original_stop = audio._terminate
    monkeypatch.setattr(audio, '_terminate', terminate)

    def finish(outcome):
        playback.append(outcome)
        done.set()

    try:
        player.speak('One.', completion_callback=lambda: finish('done'), failure_callback=lambda _begun: finish('failed'))
        deadline = time.monotonic() + 3
        while not done.wait(.01) and time.monotonic() < deadline:
            if listener:
                listener._recover_capture()
            for stream in ManualStream.instances:
                if stream.active:
                    stream.play_all()
        assert done.is_set()
        recovered = mode in ('mic', 'no_mic')
        assert playback == ['done' if recovered else 'failed']
        retry = mode not in ('busy', 'start_failed')
        assert attempts == ([0, 1] if retry else [0])
        assert restarts == ([[]] if retry else [])
        if recovered or mode == 'start_failed':
            assert sum(np.count_nonzero(s.played) for s in ManualStream.instances) == 1024
        if listener:
            assert listener._capture_stream.handle[0] == 'Microphone (USB Mic)'
            assert listener._capture_stream.deliver()
        if other:
            assert other.active
    finally:
        player.stop()
        if listener:
            listener._close_capture()
