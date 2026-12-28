"""The messages between an Autopilot session and its overlay."""
import pytest

from jarvis.autopilot import protocol as p

MARK = {"shape": "circle", "rect": [-1920, 10, -1800, 60], "label": "Mute"}


@pytest.mark.parametrize("event", [
    {"type": "open", "session": 1, "level": "guide"},
    {"type": "phase", "session": 1, "phase": "looking"},
    {"type": "marks", "session": 1, "marks": [MARK]},
    {"type": "marks", "session": 1, "marks": []},
    {"type": "close", "session": 1},
])
def test_events_survive_the_pipe(event):
    line = p.encode_event(event)
    assert "\n" not in line
    assert p.parse_event(line) == event


@pytest.mark.parametrize("request_", [
    {"type": "shown", "session": 2}, {"type": "failed", "session": 2}, {"type": "stop"}, {"type": "toggle"}])
def test_requests_survive_the_pipe(request_):
    assert p.parse_request(p.encode_request(request_)) == request_


@pytest.mark.parametrize("bad", [
    None, [], {"type": "open"}, {"type": "open", "session": True, "level": "guide"},
    {"type": "open", "session": 1, "level": "control"}, {"type": "phase", "session": 1, "phase": "dancing"},
    {"type": "marks", "session": 1, "marks": [{**MARK, "rect": [5, 5, 5, 9]}]},
    {"type": "marks", "session": 1, "marks": [{**MARK, "rect": [0, 0, "9", 9]}]},
    {"type": "marks", "session": 1, "marks": [{**MARK, "shape": "skull"}]},
])
def test_malformed_events_are_refused(bad):
    assert p.valid_event(bad) is None


def test_labels_and_the_number_of_marks_are_bounded():
    event = p.valid_event({"type": "marks", "session": 1,
                           "marks": [{**MARK, "label": "x" * 999}] * (p.MAX_MARKS + 4)})
    assert len(event["marks"]) == p.MAX_MARKS
    assert all(len(m["label"]) == p.MAX_LABEL_CHARS for m in event["marks"])


def test_a_line_that_is_not_json_is_refused():
    assert p.parse_event(p.EVENT_PREFIX + "{oops") is None
    assert p.parse_request(p.REQUEST_PREFIX + "{oops") is None
