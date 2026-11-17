"""Browser tab listing and closing (browser_tabs.spec.md), with the tab strip faked."""
import contextlib

import pytest

from jarvis.platform.windows import browser_tabs as bt


class FakeStrip:
    """A browser tab strip per window: tabs keyed by runtime id, in order, one active."""

    def __init__(self, windows):
        # windows: {hwnd: [(runtime_id, title, active), ...]}
        self.windows = {h: [list(t) for t in tabs] for h, tabs in windows.items()}
        self.selected = []
        self.stuck = set()  # runtime ids whose page refuses to close
        self.no_button = set()

    def tabs(self, hwnd):
        if hwnd not in self.windows:
            raise bt.WindowGone()
        return [bt.Tab(rid, title, active) for rid, title, active in self.windows[hwnd]]

    def select(self, hwnd, runtime_id):
        for tab in self.windows[hwnd]:
            tab[2] = tab[0] == runtime_id
        self.selected.append(runtime_id)

    def close(self, hwnd, runtime_id):
        if hwnd not in self.windows:
            raise bt.WindowGone()
        if runtime_id in self.no_button:
            return False
        if runtime_id not in self.stuck:
            self.windows[hwnd] = [t for t in self.windows[hwnd] if t[0] != runtime_id]
            if not self.windows[hwnd]:
                del self.windows[hwnd]
        return True


@pytest.fixture
def strip(monkeypatch):
    fake = FakeStrip({
        11: [((1,), 'Calculus homework - Canvas', False), ((2,), 'YouTube', True), ((3,), 'Reddit', False)],
        22: [((4,), 'Desmos', True), ((5,), 'Netflix', False)],
    })

    @contextlib.contextmanager
    def open_strip():
        yield fake

    monkeypatch.setattr(bt, '_open_strip', open_strip)
    monkeypatch.setattr(bt, '_browser_windows', lambda: [(h, 'chrome') for h in list(fake.windows)])
    monkeypatch.setattr(bt, '_settle', lambda: None)
    bt.forget_listing()
    yield fake
    bt.forget_listing()


def _ids(listing):
    return {tab['title']: tab['id'] for window in listing['windows'] for tab in window['tabs']}


def test_lists_every_tab_of_every_browser_window_with_short_ids(strip):
    listing = bt.list_tabs()
    assert [w['window'] for w in listing['windows']] == [1, 2]
    assert [w['browser'] for w in listing['windows']] == ['chrome', 'chrome']
    first = listing['windows'][0]['tabs']
    assert [t['title'] for t in first] == ['Calculus homework - Canvas', 'YouTube', 'Reddit']
    assert [t['active'] for t in first] == [False, True, False]
    assert len(set(_ids(listing).values())) == 5 and all(i.startswith("t") for i in _ids(listing).values())
    assert listing['truncated'] is False


def test_windows_without_tabs_are_skipped(strip):
    strip.windows[33] = []
    listing = bt.list_tabs()
    assert len(listing['windows']) == 2


def test_long_titles_are_clipped_and_listing_is_capped(strip, monkeypatch):
    strip.windows[11][0][1] = 'x' * 500
    monkeypatch.setattr(bt, 'MAX_TABS', 3)
    listing = bt.list_tabs()
    titles = [t['title'] for w in listing['windows'] for t in w['tabs']]
    assert len(titles) == 3 and len(titles[0]) <= bt.TITLE_LIMIT
    assert listing['truncated'] is True


def test_closes_chosen_tabs_and_keeps_the_rest(strip):
    ids = _ids(bt.list_tabs())
    result = bt.close_tabs([ids['YouTube'], ids['Reddit'], ids['Netflix']])
    assert result['closed'] == 3 and result['failed'] == []
    remaining = {t[1] for tabs in strip.windows.values() for t in tabs}
    assert remaining == {'Calculus homework - Canvas', 'Desmos'}


def test_tab_found_by_identity_even_after_it_moved(strip):
    ids = _ids(bt.list_tabs())
    strip.windows[11].reverse()
    result = bt.close_tabs([ids['Reddit']])
    assert result['closed'] == 1
    assert 'Reddit' not in {t[1] for t in strip.windows[11]}


def test_the_users_active_tab_is_shown_again_after_closing_others(strip):
    ids = _ids(bt.list_tabs())
    strip.no_button.add((3,))  # Reddit is narrow: it must be selected before it can close

    def close(hwnd, runtime_id, original=strip.close):
        active = [t for t in strip.windows[hwnd] if t[2]]
        if runtime_id in strip.no_button and active and active[0][0] == runtime_id:
            strip.no_button.discard(runtime_id)
        return original(hwnd, runtime_id)

    strip.close = close
    result = bt.close_tabs([ids['Reddit']])
    assert result['closed'] == 1
    assert [t[1] for t in strip.windows[11] if t[2]] == ['YouTube']


def test_unknown_id_rejects_the_whole_call_before_anything_closes(strip):
    ids = _ids(bt.list_tabs())
    with pytest.raises(ValueError):
        bt.close_tabs([ids['YouTube'], 't0'])
    assert len(strip.windows[11]) == 3


def test_ids_expire(strip, monkeypatch):
    ids = _ids(bt.list_tabs())
    now = bt._now()
    monkeypatch.setattr(bt, '_now', lambda: now + bt.LISTING_TTL_SEC + 1)
    with pytest.raises(ValueError):
        bt.close_tabs([ids['YouTube']])


def test_closing_without_a_listing_is_refused(strip):
    with pytest.raises(ValueError):
        bt.close_tabs(['t1'])


def test_a_tab_that_is_gone_or_refuses_is_reported_not_substituted(strip):
    ids = _ids(bt.list_tabs())
    strip.windows[11] = [t for t in strip.windows[11] if t[1] != 'Reddit']
    strip.stuck.add((5,))
    result = bt.close_tabs([ids['Reddit'], ids['Netflix'], ids['YouTube']])
    reasons = {f['id']: f['reason'] for f in result['failed']}
    assert reasons == {ids['Reddit']: 'gone', ids['Netflix']: 'not_closed'}
    assert result['closed'] == 1 and result['closed_ids'] == [ids['YouTube']]
    assert 'Calculus homework - Canvas' in {t[1] for t in strip.windows[11]}


def test_a_closed_window_is_reported(strip):
    ids = _ids(bt.list_tabs())
    del strip.windows[22]
    result = bt.close_tabs([ids['Netflix']])
    assert result['failed'] == [{'id': ids['Netflix'], 'reason': 'window_closed'}]


def test_titles_for_ids_come_from_the_listing_without_touching_the_screen(strip, monkeypatch):
    ids = _ids(bt.list_tabs())
    monkeypatch.setattr(bt, '_open_strip', None)
    assert bt.titles_for([ids['Netflix'], ids['YouTube']]) == ['Netflix', 'YouTube']
    assert bt.titles_for(['t0']) is None


def test_closing_every_tab_of_a_window_counts_them_all(strip):
    ids = _ids(bt.list_tabs())
    result = bt.close_tabs([ids['Desmos'], ids['Netflix']])
    assert result['closed'] == 2 and result['failed'] == []
    assert 22 not in strip.windows


def test_ids_are_never_reused_so_an_old_id_cannot_name_another_tab(strip):
    first = bt.list_tabs()
    second = bt.list_tabs()
    old, new = set(_ids(first).values()), set(_ids(second).values())
    assert not old & new
    with pytest.raises(ValueError):
        bt.close_tabs([_ids(first)['YouTube']])
    assert len(strip.windows[11]) == 3


def test_one_tab_action_runs_at_a_time(strip, monkeypatch):
    monkeypatch.setattr(bt, '_BUSY_WAIT_SEC', 0.05)
    with bt._OPERATION:
        with pytest.raises(OSError):
            bt.list_tabs()
