"""browserTabs tool: registration, validation, safety tiers, redaction and phone refusal, OS layer faked."""
import json
from dataclasses import replace

import pytest

from jarvis.platform.windows import browser_tabs as bt
from jarvis.tools.confirmation import SafetyTier, evaluate_safety, get_confirmation_store

TITLES = {'t1': 'Calculus homework - Canvas', 't2': 'YouTube', 't3': 'Mail - person@example.com',
          't4': 'Desmos', 't5': 'Netflix'}


class FakeTabs:
    def __init__(self, monkeypatch):
        self.closed = []
        monkeypatch.setattr(bt, 'list_tabs', self.list_tabs)
        monkeypatch.setattr(bt, 'close_tabs', self.close_tabs)
        monkeypatch.setattr(bt, 'titles_for', lambda ids: [TITLES[i] for i in ids] if all(i in TITLES for i in ids) else None)

    def list_tabs(self):
        return {'windows': [{'window': 1, 'browser': 'chrome', 'tabs': [
            {'id': i, 'title': t, 'active': i == 't1'} for i, t in TITLES.items()]}], 'truncated': False}

    def close_tabs(self, ids):
        unknown = [i for i in ids if i not in TITLES]
        if unknown:
            raise ValueError('List the tabs again.')
        self.closed.extend(ids)
        return {'closed': len(ids), 'closed_ids': list(ids), 'failed': []}


@pytest.fixture
def cfg():
    from jarvis.config import load_settings
    return load_settings()


@pytest.fixture
def registry(cfg):
    from jarvis.tools import registry as reg
    original = dict(reg.BUILTIN_TOOLS)
    reg.configure_windows_tools(cfg, platform='win32', start_index=False)
    get_confirmation_store().cancel_pending()
    yield reg
    get_confirmation_store().cancel_pending()
    reg.BUILTIN_TOOLS.clear()
    reg.BUILTIN_TOOLS.update(original)


def _run(registry, cfg, args):
    return registry.run_tool_with_retries(None, cfg, 'browserTabs', args, '', '', '', language='en')


def test_registered_with_the_windows_tools(registry, cfg):
    assert 'browserTabs' in registry.BUILTIN_TOOLS
    registry.configure_windows_tools(replace(cfg, windows_tools_enabled=False), platform='win32')
    assert 'browserTabs' not in registry.BUILTIN_TOOLS


def test_description_routes_within_120_characters(registry):
    head = registry.BUILTIN_TOOLS['browserTabs'].description[:120].casefold()
    assert 'tab' in head and 'close' in head and 'browser' in head


def test_list_returns_redacted_tabs(registry, cfg, monkeypatch):
    FakeTabs(monkeypatch)
    result = _run(registry, cfg, {'action': 'list'})
    assert result.success, result.error_message
    data = json.loads(result.reply_text)
    assert [t['id'] for t in data['windows'][0]['tabs']] == list(TITLES)
    assert 'person@example.com' not in result.reply_text


def test_closing_one_tab_runs_without_confirmation(registry, cfg, monkeypatch):
    fake = FakeTabs(monkeypatch)
    result = _run(registry, cfg, {'action': 'close', 'tabs': ['t2']})
    assert result.success, result.error_message
    assert fake.closed == ['t2']
    assert json.loads(result.reply_text)['closed'] == 1


def test_closing_several_tabs_asks_first_and_names_them(registry, cfg, monkeypatch):
    fake = FakeTabs(monkeypatch)
    result = _run(registry, cfg, {'action': 'close', 'tabs': ['t2', 't5']})
    assert fake.closed == []
    assert not result.success
    assert 'YouTube' in result.reply_text and 'Netflix' in result.reply_text and '2' in result.reply_text
    assert get_confirmation_store().has_pending_voice()


def test_read_back_is_bounded_and_counts_the_rest(cfg, monkeypatch):
    from jarvis.tools.builtin.windows import BrowserTabsTool
    many = {f't{i}': f'Tab number {i}' for i in range(1, 21)}
    monkeypatch.setattr(bt, 'titles_for', lambda ids: [many[i] for i in ids])
    request = evaluate_safety('browserTabs', {'action': 'close', 'tabs': list(many)}, cfg, tool=BrowserTabsTool())
    assert request.tier == SafetyTier.CONFIRM_VOICE
    assert 'Tab number 8' in request.read_back and 'Tab number 9"' not in request.read_back
    assert '12 more' in request.read_back and '20' in request.read_back
    assert 'Tab number' not in request.action


def test_list_and_unknown_ids_are_safe_and_run_refuses_unknown_ids(registry, cfg, monkeypatch):
    from jarvis.tools.builtin.windows import BrowserTabsTool
    fake = FakeTabs(monkeypatch)
    tool = BrowserTabsTool()
    assert evaluate_safety('browserTabs', {'action': 'list'}, cfg, tool=tool).tier == SafetyTier.SAFE
    result = _run(registry, cfg, {'action': 'close', 'tabs': ['t1', 't0']})
    assert not result.success and fake.closed == []


@pytest.mark.parametrize('args', [
    {'action': 'close'}, {'action': 'close', 'tabs': []}, {'action': 'close', 'tabs': 't1'},
    {'action': 'close', 'tabs': [3]}, {'action': 'open'}, {'action': 'list', 'extra': 1},
])
def test_invalid_arguments_fail_without_touching_tabs(registry, cfg, monkeypatch, args):
    fake = FakeTabs(monkeypatch)
    result = _run(registry, cfg, args)
    assert not result.success and fake.closed == []


def test_phone_requests_are_refused(registry, cfg, monkeypatch):
    from jarvis.tools import request_scope
    fake = FakeTabs(monkeypatch)
    monkeypatch.setattr('jarvis.tools.builtin.windows.browser_tabs.from_phone', lambda: True)
    result = _run(registry, cfg, {'action': 'close', 'tabs': ['t2']})
    assert not result.success and fake.closed == []


def test_step_note_counts_closed_tabs_without_titles(cfg, monkeypatch):
    from jarvis.tools.builtin.windows import BrowserTabsTool
    from jarvis.tools.types import ToolExecutionResult
    result = ToolExecutionResult(success=True, reply_text=json.dumps({'closed': 3, 'closed_ids': [], 'failed': []}))
    note = BrowserTabsTool().step_note({'action': 'close', 'tabs': ['t1', 't2', 't3']}, result)
    assert note is not None and '3' in str(note) and 'YouTube' not in str(note)


def test_offered_to_codex_and_claude_without_any_sharing_switch(registry, cfg):
    from jarvis.bridge.tools import build_tool_snapshot
    snapshot = build_tool_snapshot(cfg, share_long_term_memory=False, share_lists_reminders=False)
    assert 'browserTabs' in snapshot
    assert snapshot['browserTabs']['inputSchema']['properties']['action']['enum'] == ['list', 'close']


@pytest.mark.parametrize('title', ['Disk partition guide', 'How to restart your router', 'Uninstall Steam games',
                                   'kill process tutorial'])
def test_page_titles_never_steer_the_safety_rules(registry, cfg, monkeypatch, title):
    fake = FakeTabs(monkeypatch)
    monkeypatch.setitem(TITLES, 't2', title)
    request = evaluate_safety('browserTabs', {'action': 'close', 'tabs': ['t2', 't5']}, cfg,
                              tool=registry.BUILTIN_TOOLS['browserTabs'])
    assert request.tier == SafetyTier.CONFIRM_VOICE
    result = _run(registry, cfg, {'action': 'close', 'tabs': ['t2', 't5']})
    assert title in result.reply_text and fake.closed == []


def test_nothing_is_read_back_for_a_phone_request(cfg, monkeypatch):
    from jarvis.tools.builtin.windows import BrowserTabsTool
    FakeTabs(monkeypatch)
    monkeypatch.setattr('jarvis.tools.builtin.windows.browser_tabs.from_phone', lambda: True)
    request = evaluate_safety('browserTabs', {'action': 'close', 'tabs': ['t2', 't5']}, cfg, tool=BrowserTabsTool())
    assert request.tier == SafetyTier.SAFE and 'YouTube' not in request.action
