"""The start-up card says how far Jarvis has got and then leaves. See ``desktop_app.spec.md``."""
import pytest

from desktop_app import startup_card
from desktop_app.startup_card import StartupCard
from jarvis.desktop_events import DesktopEvent


@pytest.fixture
def now():
    return [100.0]


@pytest.fixture
def card(qapp, now):
    card = StartupCard(lambda: now[0], still=True)
    card.show()
    yield card
    card.close()


def pass_time(card, now, seconds, step=0.1):
    for _ in range(round(seconds / step)):
        now[0] += step
        card.tick()


def test_it_follows_a_start_from_the_microphone_to_ready_and_leaves(card, now):
    assert card.stage == "starting" and card.isVisible()
    card.on_event(DesktopEvent.LISTENER_HEARING)
    assert card.stage == "hearing"
    pass_time(card, now, 2)
    card.on_event(DesktopEvent.LISTENER_READY)
    assert card.stage == "ready"
    pass_time(card, now, startup_card.READY_SEC - 0.3)
    assert card.isVisible()
    pass_time(card, now, 1)
    assert not card.isVisible()


def test_the_bar_moves_forward_and_is_full_only_when_ready(card, now):
    seen = [card.progress]
    for event in (None, DesktopEvent.LISTENER_HEARING):
        if event:
            card.on_event(event)
        for _ in range(100):
            pass_time(card, now, 0.5, 0.5)
            seen.append(card.progress)
    assert seen == sorted(seen) and seen[-1] < 1
    card.on_event(DesktopEvent.LISTENER_READY)
    card.tick()
    assert card.progress == 1


def test_it_names_the_wake_word_in_use(card):
    from jarvis.config import update_config_values
    update_config_values({"wake_word": "friday"})
    card.on_event(DesktopEvent.LISTENER_HEARING)
    assert "Friday" in card.detail


@pytest.mark.parametrize("event", [
    DesktopEvent.MICROPHONE_UNAVAILABLE, DesktopEvent.SPEECH_UNAVAILABLE, DesktopEvent.LISTENER_EXITED])
def test_a_failure_is_shown_long_enough_to_read(card, now, event):
    card.on_event(DesktopEvent.LISTENER_HEARING)
    card.on_event(event)
    assert card.stage == "problem"
    pass_time(card, now, startup_card.READY_SEC + 1)
    assert card.isVisible()
    pass_time(card, now, startup_card.PROBLEM_SEC)
    assert not card.isVisible()


@pytest.mark.parametrize("hearing", [False, True])
def test_a_slow_start_says_that_it_is_still_going(card, now, hearing):
    if hearing:
        card.on_event(DesktopEvent.LISTENER_HEARING)
    before = card.title
    pass_time(card, now, startup_card.SLOW_SEC - 1)
    assert card.title == before
    pass_time(card, now, 2)
    assert card.title != before and card.isVisible()


def test_a_click_dismisses_it_for_good(card, qapp):
    from PyQt6.QtCore import Qt
    from PyQt6.QtTest import QTest
    QTest.mouseClick(card, Qt.MouseButton.LeftButton)
    assert not card.isVisible()
    card.setVisible(True)
    card.on_event(DesktopEvent.LISTENER_READY)
    assert not card.isVisible()


def test_it_never_takes_the_focus(card):
    from PyQt6.QtCore import Qt
    assert card.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus
    assert card.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)


def test_it_sits_above_the_taskbar_and_moves_out_of_the_orbs_way(card, qapp):
    from PyQt6.QtCore import QRect
    area = qapp.primaryScreen().availableGeometry()
    assert area.contains(card.geometry())
    orb = QRect(card.geometry())
    card.keep_clear_of(orb)
    assert not card.geometry().intersects(orb) and area.contains(card.geometry())


def test_checks_say_what_they_are_doing_only_until_jarvis_hears(card):
    card.set_status("Checking your LLM server")
    assert card.detail == "Checking your LLM server"
    card.on_event(DesktopEvent.LISTENER_HEARING)
    card.set_status("Verifying required models")
    assert "models" not in card.detail


class TestTheOrbWaits:
    def test_until_the_card_says_that_jarvis_hears(self, card, qapp):
        shown = []
        card.when_hearing(lambda: shown.append(card.stage), within_ms=60_000)
        qapp.processEvents()
        assert shown == []
        card.on_event(DesktopEvent.LISTENER_HEARING)
        qapp.processEvents()
        assert shown == ["hearing"]

    def test_but_not_for_long_and_only_once(self, card, qapp):
        from PyQt6.QtTest import QTest
        shown = []
        card.when_hearing(lambda: shown.append(1), within_ms=10)
        QTest.qWait(60)
        card.on_event(DesktopEvent.LISTENER_HEARING)
        qapp.processEvents()
        assert shown == [1]

    @pytest.mark.parametrize("end", ["close", "problem"])
    def test_and_still_comes_when_the_card_ends_early(self, card, qapp, end):
        shown = []
        card.when_hearing(lambda: shown.append(1), within_ms=60_000)
        card.close() if end == "close" else card.on_event(DesktopEvent.MICROPHONE_UNAVAILABLE)
        qapp.processEvents()
        assert shown == [1]


def test_milestones_reached_before_the_tray_exists_are_shown(card):
    milestones = []
    card.follow(milestones)
    card.tick()
    assert card.stage == "starting"
    milestones.append(DesktopEvent.LISTENER_HEARING)
    card.tick()
    assert card.stage == "hearing"


def test_a_dismissed_card_does_nothing_when_jarvis_starts_again(card, qapp):
    card.mousePressEvent(None)
    card.restart()
    assert not card.isVisible() and not card._timer.isActive()


def test_a_start_after_setup_is_shown_from_the_beginning(card, now):
    card.on_event(DesktopEvent.LISTENER_READY)
    pass_time(card, now, startup_card.READY_SEC + 1)
    card.restart()
    assert card.stage == "starting" and card.isVisible()
