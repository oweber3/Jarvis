import threading
import time
from types import SimpleNamespace

import pytest

from jarvis.platform.windows import control_actions as c


class Node:
    CachedBoundingRectangle = SimpleNamespace(left=-10, top=10, right=50, bottom=80)

    def __init__(self, kind, name, parent=None):
        self.props = {30003: kind, 30005: name, 30010: True, 30019: False, 30020: 42 if not parent else 0}
        self.parent = parent
        self.patterns = {}
        self.children = []
        if parent:
            parent.children.append(self)

    def GetCachedChildren(self):
        return SimpleNamespace(Length=len(self.children), GetElement=self.children.__getitem__)

    def GetCachedPropertyValueEx(self, prop, ignore_default):
        return self.props[prop]

    def GetCachedPropertyValue(self, prop):
        return self.props[prop]


@pytest.fixture
def target(monkeypatch):
    node = Node(50000, 'Save', Node(50030, 'Page', Node(50032, 'Window')))
    client = SimpleNamespace(
        m=SimpleNamespace(TreeScope_Subtree=7, tagPOINT=lambda x, y: (x, y)),
        uia=SimpleNamespace(CreateCacheRequest=lambda: SimpleNamespace(AddProperty=lambda p: None),
                            ControlViewCondition=True,
                            ElementFromHandleBuildCache=lambda hwnd, cache: node.parent.parent,
                            ElementFromPointBuildCache=lambda point, cache: node,
                            GetFocusedElementBuildCache=lambda cache: node),
        walker=SimpleNamespace(GetParentElementBuildCache=lambda el, cache: el.parent),
        pattern=lambda el, name: el.patterns.get(name))
    monkeypatch.setattr(c.uia, '_with_uia', lambda fn, *args: fn(client, *args))
    monkeypatch.setattr(c, '_window', lambda hwnd: (hwnd, 55, 'editor', False))
    return node


def test_hit_and_focus(target):
    hit = c.hit_test(1, 2)
    assert hit == c.focused()
    assert hit.hwnd == 42
    assert hit.find('button', 'Save').rect == (-10, 10, 50, 80)
    assert hit.chain[0].in_document and not hit.chain[-1].in_document


@pytest.mark.parametrize('password', [None, True])
def test_password_refusal(target, password):
    target.props[30019] = password
    assert c.focused().chain[0].name == ''
    with pytest.raises(ValueError):
        c.act(1, 2, c.hit_test(1, 2), 'button', 'Save', 'click')


def test_elevated(target, monkeypatch):
    monkeypatch.setattr(c, '_window', lambda hwnd: (hwnd, 55, '', True))
    with pytest.raises(ValueError):
        c.act(1, 2, c.hit_test(1, 2), 'button', 'Save', 'click')


def test_changed_and_unsupported(target):
    assert c.act(1, 2, c.hit_test(1, 2), 'button', 'Exit', 'click') == 'changed'
    assert c.act(1, 2, c.hit_test(1, 2), 'button', 'Save', 'click') == 'unsupported'


def test_the_pattern_must_belong_to_the_window_that_was_judged(target, monkeypatch):
    from jarvis.autopilot.control import Act, Changed, Executor, Hands
    from jarvis.autopilot.observer import Observation
    hands = Hands()
    monkeypatch.setattr(hands, "own_processes", lambda: set())
    executor = Executor(SimpleNamespace(autopilot_input_enabled=False), hands)
    invoked = []
    target.patterns['invoke'] = SimpleNamespace(Invoke=lambda: invoked.append(True))
    action = Act("click", (1, 2))
    seen = Observation(42, "Editor", (-100, 0, 100, 100), ())
    judged = executor.judge(action, seen)
    assert judged.tier == "SAFE"
    dispatch = hands.act

    def dialog_opens(*args, **kwargs):
        target.parent.parent.props[30020] = 43
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(hands, "act", dialog_opens)
    with pytest.raises(Changed):
        executor.perform(action, seen, judged, threading.Event())
    assert not invoked


def test_patterns(target):
    results = []
    target.props[30003] = 50019
    target.patterns.update(selectionitem=SimpleNamespace(Select=lambda: results.append('selected')),
                           invoke=SimpleNamespace(Invoke=lambda: results.append('invoked')),
                           value=SimpleNamespace(CurrentIsReadOnly=False, SetValue=results.append))
    target.parent.patterns['scroll'] = SimpleNamespace(Scroll=lambda h, v: results.append((h, v)))
    for action in ('click', 'set_text', 'scroll_down'):
        assert c.act(1, 2, c.hit_test(1, 2), 'tabitem', 'Save', action, 'abc') == 'done'
    assert results == ['selected', 'abc', (2, 3)]
    target.patterns['value'].CurrentIsReadOnly = True
    assert c.act(1, 2, c.hit_test(1, 2), 'tabitem', 'Save', 'set_text', 'x') == 'unsupported'


@pytest.mark.parametrize("name,ident,original,clear,expected", [
    ("", "searchBox", "", False, ["suffix"]),
    ("Name", "", "Ada", False, []),
    ("Name", "", "Ada", True, ["suffix"]),
])
def test_control_resolves_the_listed_field_and_preserves_existing_text(
        target, monkeypatch, name, ident, original, clear, expected):
    from jarvis.autopilot.control import Act, CannotAct, Executor, Hands
    from jarvis.autopilot.observer import Observation, Target
    from jarvis.platform.windows.visible_controls import Node as VisibleNode, flatten
    window, field = (-100, 0, 100, 100), (-10, 10, 50, 80)
    target.props.update({30003: 50004, 30005: name, 30011: ident})
    writes = []
    target.patterns["value"] = SimpleNamespace(CurrentIsReadOnly=False, CurrentValue=original, SetValue=writes.append)
    listed, = flatten(VisibleNode("window", "Editor", window, children=[
        VisibleNode("edit", name, field, automation_id=ident)]), window).controls
    chosen = Target("e1", listed.kind, listed.name, listed.rect)
    seen = Observation(42, "Editor", window, (chosen,))
    hands = Hands()
    monkeypatch.setattr(hands, "own_processes", lambda: set())
    executor = Executor(SimpleNamespace(autopilot_input_enabled=False), hands)
    action = Act("type", (20, 45), chosen, "suffix", clear=clear)
    judged = executor.judge(action, seen)
    if expected:
        executor.perform(action, seen, judged, threading.Event())
    else:
        with pytest.raises(CannotAct):
            executor.perform(action, seen, judged, threading.Event())
    assert writes == expected


def test_a_stop_during_the_lookup_means_nothing_is_done(target):
    done, stop = [], threading.Event()
    target.patterns['invoke'] = SimpleNamespace(Invoke=lambda: done.append(1))
    stop.set()
    assert c.act(1, 2, c.hit_test(1, 2), 'button', 'Save', 'click', stop=stop) == 'stopped' and not done
    assert c.hit_test(1, 2).complete


def test_modal_invoke(target):
    closed = threading.Event()
    target.patterns['invoke'] = SimpleNamespace(Invoke=lambda: closed.wait(3))
    start = time.monotonic()
    try:
        with pytest.raises(c.ActionOutcomeUnknown):
            c.act(1, 2, c.hit_test(1, 2), 'button', 'Save', 'click')
        assert 0.35 <= time.monotonic() - start < 1.5
    finally:
        closed.set()


def test_deep_control_uses_point_window(target, monkeypatch):
    leaf = target
    for _ in range(c._MAX_PARENTS + 1):
        leaf.parent = Node(50033, 'Pane', leaf.parent)
        leaf = leaf.parent
    monkeypatch.setattr(c, '_native_window', lambda point: 77)
    hit = c.hit_test(1, 2)
    assert hit.hwnd == 77 and len(hit.chain) == c._MAX_PARENTS and not hit.complete


def test_default_false_does_not_allow_missing_password_property(target):
    target.GetCachedPropertyValueEx = lambda prop, ignore_default: None
    assert c.focused().chain[0].password


@pytest.mark.parametrize('change', ['none', 'moved', 'duplicate', 'password', 'different window', 'unsupported'])
def test_listed_control_is_rechecked_by_window_without_using_the_pointer(target, monkeypatch, change):
    from jarvis.autopilot.control import Act, Changed, CannotAct, Executor, Hands
    from jarvis.autopilot.observer import Observation, Target
    hands = Hands()
    monkeypatch.setattr(hands, 'own_processes', lambda: set())
    monkeypatch.setattr(hands, 'hit', lambda *args: pytest.fail('Do not inspect an overlapping window'))
    invoked = []
    if change != 'unsupported':
        target.patterns['invoke'] = SimpleNamespace(Invoke=lambda: invoked.append(True))
    entry = Target('e1', 'button', 'Save', (-10, 10, 50, 80))
    action = Act('click', (20, 45), entry)
    seen = Observation(42, 'Editor', (-100, 0, 100, 100), (entry,))
    executor = Executor(SimpleNamespace(autopilot_input_enabled=False), hands)
    judged = executor.judge(action, seen)
    if change == 'none':
        executor.perform(action, seen, judged, threading.Event())
        assert invoked == [True]
        return
    if change == 'duplicate':
        Node(50000, 'Save', target.parent)
    if change == 'moved':
        target.CachedBoundingRectangle = SimpleNamespace(left=10, top=10, right=50, bottom=80)
    if change == 'password':
        target.parent.props[30019] = True
    if change == 'different window':
        target.parent.parent.props[30020] = 44
    with pytest.raises(CannotAct if change == 'unsupported' else Changed):
        executor.perform(action, seen, judged, threading.Event())
    assert not invoked
