"""Only simulated controls, providers and clipboards."""
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest


class Range:
    def __init__(self, text):
        self.text = text

    def GetText(self, limit):
        return self.text[:limit]

    def GetAttributeValue(self, key):
        return False


@pytest.fixture
def editor(monkeypatch):
    from jarvis.platform.windows import selection as win
    target = win.Target(10, 20, 30, (0, 5))
    element = SimpleNamespace(CurrentNativeWindowHandle=30, CurrentIsPassword=False, CurrentIsEnabled=True, CurrentProcessId=20,
                              CurrentHasKeyboardFocus=True, GetRuntimeId=lambda: (4, 2),
                              GetCurrentPropertyValueEx=lambda *_: False)
    state = SimpleNamespace(element=element, target=target, text="hello", password=False,
                            elevated=False, copies=[], count=1, readonly=False)
    client = SimpleNamespace(uia=SimpleNamespace(GetFocusedElement=lambda: element),
                             m=SimpleNamespace(UIA_IsReadOnlyAttributeId=1, UIA_IsPasswordPropertyId=2))

    def ranges(*args):
        assert not (state.password or state.elevated or element.CurrentIsPassword)
        return SimpleNamespace(Length=state.count, GetElement=lambda i: Range(state.text))

    def copy(*args):
        state.copies.append(True)
        return "fallback"

    monkeypatch.setattr(win, "_focus", lambda: state.target)
    monkeypatch.setattr(win, "_remaining_capacity", lambda target: 10000)
    monkeypatch.setattr(win, "_word_range", lambda *_: None)
    monkeypatch.setattr(win, "_native_flags", lambda hwnd: (state.password, state.readonly))
    monkeypatch.setattr(win, "_ranges", ranges)
    monkeypatch.setattr(win, "_copy", copy)
    monkeypatch.setattr(win.uia, "_with_uia", lambda fn, *args: fn(client, *args))
    monkeypatch.setattr(win.uia, "_process_elevated", lambda *a, **kw: state.elevated)
    monkeypatch.setattr(win.uia, "_own_pids", lambda: set())
    state.capture = lambda: win.capture(state.target)
    state.client = client
    return state


def test_uia_is_preferred_to_copy_and_read_only_still_has_text(editor):
    assert editor.capture().text == "hello"
    editor.readonly = True
    assert "read-only" in editor.capture().reason.lower()
    assert not editor.copies


@pytest.mark.parametrize("case, reason", [
    ("password", "password"), ("uia", "password"), ("elevated", "administrator"),
    ("none", "select"), ("multi", "one"), ("blank", "select"), ("long", "long"),
])
def test_unavailable_selections_never_trigger_a_copy(editor, case, reason):
    from jarvis.platform.windows import selection as win
    if case == "uia":
        editor.element.CurrentIsPassword = True
    elif case in {"password", "elevated"}:
        setattr(editor, case, True)
    elif case in {"none", "multi"}:
        editor.count = 0 if case == "none" else 2
    else:
        editor.text = " " if case == "blank" else "x" * (win.MAX_UNITS + 1)
    with pytest.raises(win.SelectionError, match="(?i)" + reason):
        editor.capture()
    assert not editor.copies


def test_missing_pattern_uses_verified_copy(editor, monkeypatch):
    from jarvis.platform.windows import selection as win
    monkeypatch.setattr(win, "_ranges", lambda *_: None)
    assert editor.capture().text == "fallback"


def test_a_short_field_never_silently_truncates_the_edit(editor, monkeypatch):
    from jarvis.platform.windows import selection as win
    monkeypatch.setattr(win, "_remaining_capacity", lambda target: 3)
    monkeypatch.setattr(win, "_replace_native", lambda *a: pytest.fail("would truncate the edit"))
    assert not win.replace(editor.capture(), "four")


def test_word_replaces_only_the_checked_range_and_detects_moving_to_identical_text(editor, monkeypatch):
    from jarvis.platform.windows import selection as win
    editor.target = replace(editor.target, offsets=None)
    word = SimpleNamespace(Text="hello", Start=40, End=45, StoryType=1)
    monkeypatch.setattr(win, "_word_range", lambda *_: word)
    captured = editor.capture()
    word.Start, word.End = 70, 75
    assert not win.replace(captured, "bye") and word.Text == "hello"
    word.Start, word.End = 40, 45
    assert win.replace(captured, "bye") and word.Text == "bye"


def test_browser_whole_field_only_and_no_partial_set_value(editor):
    from jarvis.platform.windows import selection as win
    editor.target = replace(editor.target, offsets=None)
    editor.element.CurrentControlType = 50004
    values = []
    value = SimpleNamespace(CurrentIsReadOnly=False, CurrentValue="hello", SetValue=values.append)
    pattern = SimpleNamespace(DocumentRange=SimpleNamespace(Compare=lambda selection: True))
    editor.client.pattern = lambda element, name: value if name == "value" else pattern
    captured = editor.capture()
    assert not captured.reason
    pattern.DocumentRange.Compare = lambda selection: False
    assert editor.capture().reason
    assert not win.replace(captured, "bye") and not values
    pattern.DocumentRange.Compare = lambda selection: True
    assert win.replace(captured, "bye") and values == ["bye"]


def test_an_unstable_copy_does_not_replace_user_data_from_the_same_editor():
    from jarvis.platform.windows import selection as win
    clip = Clipboard()
    def copy():
        clip.write(30, b"selection")
        generation = clip.sequence
        clip.write(30, b"newer")
        return generation
    with pytest.raises(win.SelectionError):
        win.copy_preserving_clipboard(clip, 30, copy)
    assert clip.value == {13: b"newer"}


def test_new_copy_between_snapshot_and_wm_copy_is_left_alone():
    from jarvis.platform.windows import selection as win
    clip = Clipboard()

    def changed():
        clip.write(30, b"newer")
        return True

    with pytest.raises(win.SelectionError):
        win.copy_preserving_clipboard(clip, 30, lambda: pytest.fail("would overwrite"), valid=changed)
    assert clip.value == {13: b"newer"}


class Clipboard:
    def __init__(self):
        self.value = {13: b"original", 8: b"picture", 50000: b"rich text"}
        self.owner = 1
        self.sequence = 10

    @contextmanager
    def opened(self):
        yield self

    def snapshot(self):
        return self.value.copy()

    def restore(self, snapshot):
        self.value = snapshot

    def read(self):
        return self.value[13].decode()

    def write(self, owner, value):
        self.value = {13: value}
        self.owner = owner
        self.sequence += 1


@pytest.mark.parametrize("case", ["ok", "failed", "timeout", "other", "unchanged"])
def test_clipboard_restoration_never_overwrites_a_new_copy(case):
    from jarvis.platform.windows import selection as win
    clip = Clipboard()
    before = clip.snapshot()

    def copy():
        if case == "unchanged":
            return
        clip.write(30, b"selection")
        if case == "failed":
            clip.value = {}
        if case == "timeout":
            raise TimeoutError
        if case == "other":
            clip.write(99, b"keep this")

    try:
        assert win.copy_preserving_clipboard(clip, 30, copy) == "selection"
        assert case == "ok"
    except (win.SelectionError, KeyError, TimeoutError):
        assert case != "ok"
    assert clip.value == ({13: b"keep this"} if case == "other" else before)


def test_different_native_control_in_the_same_process_cannot_supply_the_text(editor):
    from jarvis.platform.windows import selection as win
    editor.element.CurrentNativeWindowHandle = editor.target.focus + 1
    with pytest.raises(win.SelectionError):
        editor.capture()
    assert not editor.copies


def test_unavailable_password_property_fails_closed(editor):
    from jarvis.platform.windows import selection as win
    editor.element.CurrentIsPassword = None
    with pytest.raises(win.SelectionError):
        editor.capture()


def test_clipboard_snapshot_must_have_a_verifiable_sequence():
    from jarvis.platform.windows import selection as win
    clip = Clipboard()
    clip.sequence = 0
    with pytest.raises(win.SelectionError):
        win.copy_preserving_clipboard(clip, 30, lambda: pytest.fail("unsafe copy"))


def test_input_during_selection_capture_never_reaches_the_model(editor, monkeypatch):
    from jarvis.platform.windows import selection as win
    def ranges(*args):
        editor.target = replace(editor.target, input_tick=123)
        return SimpleNamespace(Length=1, GetElement=lambda _: Range("other"))
    monkeypatch.setattr(win, "_ranges", ranges)
    with pytest.raises(win.SelectionError):
        editor.capture()


def test_a_masked_or_unverifiable_field_is_not_read_even_if_password_defaults_to_false(editor):
    from jarvis.platform.windows import selection as win
    editor.target = replace(editor.target, offsets=None)
    editor.element.GetCurrentPropertyValueEx = lambda *_: object()
    with pytest.raises(win.SelectionError):
        editor.capture()


def test_native_message_timeout_after_dispatch_is_uncertain(monkeypatch):
    from jarvis.platform.windows import selection as win
    from jarvis.platform.windows._bounded import ActionOutcomeUnknown
    def timeout(*args):
        raise win.SelectionError("Timeout")
    monkeypatch.setattr(win, "_send", timeout)
    with pytest.raises(ActionOutcomeUnknown):
        win._replace_native(win.Target(10, 20, 30, (0, 3)), "new")


def test_input_while_rechecking_the_editor_prevents_a_native_write(editor, monkeypatch):
    from jarvis.platform.windows import selection as win
    captured = editor.capture()
    editor.target = replace(editor.target, input_tick=40)  # the click on Accept
    writes = []
    def changed(*args):
        editor.target = replace(editor.target, input_tick=41)
        return SimpleNamespace(Length=1, GetElement=lambda _: Range(editor.text))
    monkeypatch.setattr(win, "_ranges", changed)
    monkeypatch.setattr(win, "_replace_native", lambda _, text: writes.append(text))
    assert not win.replace(captured, "bye") and not writes


def test_foreground_after_clicking_accept_can_still_replace_the_verified_range(editor, monkeypatch):
    from jarvis.platform.windows import selection as win
    captured = editor.capture()
    editor.target = replace(editor.target, input_tick=40)
    writes = []
    monkeypatch.setattr(win, "_replace_native", lambda _, text: writes.append(text))
    assert win.replace(captured, "bye") and writes == ["bye"]
