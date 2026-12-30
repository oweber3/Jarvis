import threading

import pytest

from jarvis.platform.windows import pointer_input as p


class Desktop:
    position = (0, 0)
    limit = None

    def __init__(self):
        self.events = []
        self.stop = threading.Event()

    def bounds(self, x, y):
        if not (-1200 <= x < 1920 and -100 <= y < 1080 and (x >= 0 or y < 900)):
            raise ValueError
        return -1200, -100, 3120, 1180

    def send(self, events):
        accepted = events[:self.limit]
        self.limit = None
        for item in accepted:
            event = item.union.ki if item.type else item.union.mi
            assert event.dwExtraInfo == p.INPUT_MARK != 0
            self.events.append(event)
        self.stop.set()
        return len(accepted)

    def cursor(self):
        return self.position

    def correct(self, x, y):
        self.position = x, y


@pytest.fixture
def desktop(monkeypatch):
    fake = Desktop()
    monkeypatch.setattr(p, '_backend', fake)
    return fake


def test_virtual_pixels_and_gap(desktop):
    p.click(-600, 200, 'right', 2)
    move, *buttons = desktop.events
    assert move.dwFlags & 0xc001 == 0xc001
    assert move.dx * 3120 // 65536 == 600
    assert move.dy * 1180 // 65536 == 300
    assert desktop.position == (-600, 200)
    assert [e.dwFlags for e in buttons] == [8, 16, 8, 16]
    with pytest.raises(ValueError):
        p.drag(0, 0, -500, 970)
    assert desktop.position == (-600, 200)


@pytest.mark.parametrize("operation", [p.click, p.scroll])
def test_taking_over_during_movement_cancels_the_click_or_wheel(desktop, operation):
    operation(50, 70, stop=desktop.stop, **({"notches_down": 2} if operation is p.scroll else {}))
    assert len(desktop.events) == 1 and desktop.position == (0, 0)


@pytest.mark.parametrize("operation", ["typing", "chord"])
def test_stop_during_key_preparation_prevents_sending_the_group(desktop, monkeypatch, operation):
    encode = p._key

    def interrupted(*args, **kwargs):
        desktop.stop.set()
        return encode(*args, **kwargs)

    monkeypatch.setattr(p, "_key", interrupted)
    if operation == "typing":
        assert p.type_text("abc", desktop.stop) == 0
    else:
        p.press("ctrl+a", stop=desktop.stop)
    assert not desktop.events


def test_partial_chord_releases_in_reverse(desktop):
    desktop.limit = 2
    with pytest.raises(p.InputBlocked):
        p.press('ctrl+shift+t')
    p.release_all()
    a, b, c, d = desktop.events
    assert (a.wVk, b.wVk) == (d.wVk, c.wVk)
    assert [e.dwFlags & 2 for e in desktop.events] == [0, 0, 2, 2]


def test_drag_releases_after_blocked_move(desktop):
    send = desktop.send

    def block_after_down(events):
        result = send(events)
        if result and desktop.events[-1].dwFlags == 2:
            desktop.limit = 0
        return result

    desktop.send = block_after_down
    with pytest.raises(p.InputBlocked):
        p.drag(1, 2, 100, 100)
    assert desktop.events[-1].dwFlags == 4


def test_unicode_chunk_and_controls(desktop):
    assert p.type_text('\x00😀\n\t\x7fx', desktop.stop, chunk=3) == 3
    assert [(e.wVk, e.wScan) for e in desktop.events[::2]] == [
        (0, 0xd83d), (0, 0xde00), (13, 0), (9, 0)]
    assert all(e.dwFlags & 2 for e in desktop.events[1::2])


def test_scroll_directions(desktop):
    p.scroll(0, 0, 2, 1)
    assert [(e.dwFlags, e.mouseData & 0xffffffff) for e in desktop.events[1:]] == [
        (0x800, (-240) & 0xffffffff), (0x1000, 120)]


def test_takeover_filter():
    for message, flags, mark, key in [(513, 0, p.INPUT_MARK, 0), (513, 1, 0, 0),
                                      (256, 16, 0, 65), (256, 0, 0, 27)]:
        assert not p._physical(message, flags, mark, key)
    for msg in (256, 513, 522, 526):
        assert p._physical(msg, 0, 0, 0)
    motion = p._Motion()
    assert not motion.moved(0, 0, 0)
    assert not motion.moved(5, 0, 0.05)
    assert not motion.moved(0, 0, 0.1)
    assert not motion.moved(6, 0, 0.4)
    assert not motion.moved(0, 0, 0.42)
    assert motion.moved(5, 0, 0.44)


def test_hook_failure(desktop):
    def fail(*args):
        raise OSError
    desktop.watch = fail
    watcher = p.InputWatcher(lambda: None)
    assert not watcher.start()
    assert not watcher.alive
    watcher.stop()


def test_watcher_resets_motion_after_injected_jump(desktop):
    notified = threading.Event()
    finished = threading.Event()
    click = threading.Event()
    stopped = threading.Event()

    def watch(events, ready):
        ready(stopped.set)
        events.put((5, (0, 0, 0)))
        events.put(False)  # An injected move breaks the physical movement trail.
        events.put((5, (800, 0, 0.05)))
        events.put((5, (804, 0, 0.1)))
        click.wait(1)
        events.put((5, None))
        stopped.wait(2)
        finished.set()

    desktop.watch = watch
    watcher = p.InputWatcher(lambda hwnd: notified.set() if hwnd == 5 else None)
    try:
        assert watcher.start() and watcher.alive
        assert not notified.wait(0.05)
        click.set()
        assert notified.wait(1)
    finally:
        watcher.stop()
    assert finished.is_set() and not watcher.alive


@pytest.mark.parametrize("operation", ["click", "drag", "scroll"])
@pytest.mark.parametrize("takeover", [True, False])
def test_control_returns_the_pointer_unless_the_user_moves_it(desktop, operation, takeover):
    from jarvis.autopilot.control import Hands

    send = desktop.send

    def dispatch(events):
        sent = send(events)
        if takeover and events[-1].union.mi.dwFlags in (4, 2048):
            desktop.position = (75, 105)
        return sent

    desktop.send = dispatch
    desktop.position = (125, 220)
    hands = Hands()
    if operation == "click":
        hands.click(50, 70, "left", 1, None)
    elif operation == "drag":
        hands.drag((50, 70), (120, 120), None)
    else:
        hands.scroll(50, 70, 2, None)
    assert desktop.position == ((75, 105) if takeover else (125, 220))
