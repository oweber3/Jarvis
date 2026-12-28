"""Jarvis asks once which file or folder a name means and remembers the answer (memory/saved_places.spec.md)."""
import json
import os
import shutil
import sys

import pytest

from jarvis.memory import saved_places
from jarvis.tools.request_scope import note_outside_content, request_scope

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='the tools are offered on Windows')

NAME = 'lab report template'


@pytest.fixture
def cfg(mock_config, tmp_path):
    mock_config.db_path = str(tmp_path / 'jarvis.db')
    mock_config.windows_path_aliases = {}
    mock_config.dialogue_memory_timeout = 300.0
    saved_places.reset()
    yield mock_config
    saved_places.reset()


@pytest.fixture
def opened(monkeypatch):
    from jarvis.platform.windows import files
    launched = []
    monkeypatch.setattr(files, '_shell_open', launched.append)
    return launched


@pytest.fixture
def templates(tmp_path, monkeypatch):
    """Two files the index finds for the same words."""
    from jarvis.platform.windows import file_search
    from jarvis.platform.windows.file_search import FileMatch, Resolution
    found = []
    for folder in ('Chem', 'Physics'):
        path = tmp_path / folder / 'Lab Report Template.docx'
        path.parent.mkdir()
        path.write_text(folder)
        found.append(path)
    monkeypatch.setattr(file_search, 'find', lambda query: Resolution(
        candidates=[FileMatch(str(p), 'file', 1.0) for p in found if p.exists()]))
    return found


def call(cfg, tool, **args):
    from jarvis.tools.registry import run_tool_with_retries
    return run_tool_with_retries(db=None, cfg=cfg, tool_name=tool, tool_args=args, system_prompt='',
                                 original_prompt='', redacted_text='', max_retries=0, quiet=True)


def ask(cfg, tool, said='', **args):
    """One tool call in a user request of its own, in which the user said ``said``."""
    with request_scope(text=said):
        return call(cfg, tool, **args)


def places(cfg):
    return {p['name']: p for p in json.loads(ask(cfg, 'savedPlaces', action='list').reply_text)['places']}


# --- asking once -----------------------------------------------------------------------

def test_the_answer_to_which_one_is_remembered(cfg, templates, opened):
    assert not ask(cfg, 'openPath', target=NAME).success
    answer = ask(cfg, 'openPath', target=str(templates[0]))
    assert json.loads(answer.reply_text)['remembered_as'] == NAME

    again = ask(cfg, 'openPath', target='Lab  Report TEMPLATE')

    assert again.success and json.loads(again.reply_text)['source'] == 'saved'
    assert opened == [str(templates[0])] * 2


def test_a_choice_the_model_makes_without_asking_is_not_remembered(cfg, templates, opened):
    with request_scope():
        call(cfg, 'openPath', target=NAME)
        result = call(cfg, 'openPath', target=str(templates[0]))
    assert result.success and 'remembered_as' not in json.loads(result.reply_text)
    assert not ask(cfg, 'openPath', target=NAME).success


def test_a_correction_replaces_the_remembered_answer(cfg, templates, opened):
    ask(cfg, 'openPath', target=NAME)
    ask(cfg, 'openPath', target=str(templates[0]))
    ask(cfg, 'openPath', target=str(templates[1]))
    ask(cfg, 'openPath', target=NAME)
    assert opened[-1] == str(templates[1])


@pytest.mark.parametrize('reply', [f'{NAME} chem', 'Chem', f'Chem/{NAME}', f'the {NAME}'])
def test_the_name_with_one_more_word_of_the_path_is_an_answer(cfg, templates, opened, reply):
    """A model may answer with the name and the user's extra word instead of copying the path."""
    ask(cfg, 'openPath', target=NAME)
    result = ask(cfg, 'openPath', target=reply)
    if 'chem' in reply.casefold():
        assert opened == [str(templates[0])] and json.loads(result.reply_text)['remembered_as'] == NAME
    else:  # nothing in it tells the two apart, or it is a word of neither
        assert opened == [] and not result.success


@pytest.mark.parametrize('said', ['The one in the Chem folder', 'the chemistry one please', 'CHEM'])
@pytest.mark.parametrize('target', [NAME, None])
def test_the_users_own_words_answer_when_the_model_only_repeats_itself(cfg, templates, opened, said, target):
    """The model calls openPath with the same name again, or with the whole sentence as the name."""
    ask(cfg, 'openPath', said=f'open my {NAME}', target=NAME)
    result = ask(cfg, 'openPath', said=said, target=target or said)
    assert opened == [str(templates[0])] and json.loads(result.reply_text)['remembered_as'] == NAME


@pytest.mark.parametrize('said,target', [
    (f'open my {NAME}', NAME),                             # asked again: nothing in it chooses
    ('the chem or the physics one', NAME),                 # points at both
    ('the ch one', NAME),                                  # too short to mean Chem
    ('open my physics textbook', 'physics textbook'),      # another item that happens to share a word
])
def test_words_that_choose_nothing_leave_the_question_open(cfg, templates, opened, said, target):
    ask(cfg, 'openPath', said=f'open my {NAME}', target=NAME)
    assert not ask(cfg, 'openPath', said=said, target=target).success
    assert opened == [] and places(cfg) == {}


def test_the_question_says_how_to_answer_it(cfg, templates, opened):
    assert 'openPath' in json.loads(ask(cfg, 'openPath', target=NAME).reply_text)['next']


def test_opening_something_else_answers_nothing(cfg, templates, opened, tmp_path):
    other = tmp_path / 'other.txt'
    other.write_text('x')
    ask(cfg, 'openPath', target=NAME)
    ask(cfg, 'openPath', target=str(other))
    assert not ask(cfg, 'openPath', target=NAME).success


def test_an_old_question_is_not_answered_by_a_later_open(cfg, templates, opened, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(saved_places, '_clock', lambda: now[0])
    ask(cfg, 'openPath', target=NAME)
    now[0] += cfg.dialogue_memory_timeout + 1
    ask(cfg, 'openPath', target=str(templates[0]))
    assert not ask(cfg, 'openPath', target=NAME).success


def test_nothing_is_learned_after_outside_content(cfg, templates, opened):
    ask(cfg, 'openPath', target=NAME)
    with request_scope():
        note_outside_content()
        call(cfg, 'openPath', target=str(templates[0]))
        assert not call(cfg, 'savedPlaces', action='save', name='x', path=str(templates[0])).success
    assert places(cfg) == {}


def test_a_remembered_name_is_a_fast_command(cfg, templates, opened):
    from jarvis.fastpath.dispatcher import match_command
    assert match_command(f'Open my {NAME}', cfg, 'en') is None
    ask(cfg, 'savedPlaces', action='save', name=NAME, path=str(templates[0]))
    assert match_command(f'Open my {NAME}', cfg, 'en').args == {'target': NAME}


@pytest.mark.parametrize('mode', ['codex', 'claude'])
def test_a_cloud_mode_asks_once_too_without_long_term_memory(cfg, templates, opened, mode):
    """The answer is learned from the bridge's own tool calls, although savedPlaces is withheld from it."""
    from jarvis.bridge.broker import Broker, BrokerLimits
    from jarvis.bridge.execution import ToolCallRunner
    from jarvis.claude_bridge.service import claude_tool_snapshot
    from jarvis.codex_bridge.service import codex_tool_snapshot
    from jarvis.tools.confirmation import get_confirmation_store
    from jarvis.tools.registry import run_tool_with_retries
    setattr(cfg, f'{mode}_share_long_term_memory', False)
    snapshot = (codex_tool_snapshot if mode == 'codex' else claude_tool_snapshot)(cfg)
    assert 'openPath' in snapshot and 'savedPlaces' not in snapshot

    def turn(number, target):
        broker = Broker(limits=BrokerLimits())
        request = broker.submit_request('open it', [], 'voice', 'en', snapshot)
        assert broker.assign_thread(request.id, f'thread-{number}') and broker.assign_turn(request.id, f'turn-{number}')
        runner = ToolCallRunner(broker, get_confirmation_store(), run_tool_with_retries, cfg)
        envelope = {'request_id': request.id, 'tool_name': 'openPath', 'arguments': {'target': target}}
        with request_scope('voice'):
            return runner.execute(request.id, 'c1', envelope, f'thread-{number}', f'turn-{number}', None, 'en', True,
                                  'open it')[0]

    asked = turn(1, NAME)
    assert 'Chem' in json.dumps(asked) and 'Physics' in json.dumps(asked)
    turn(2, str(templates[0]))
    turn(3, NAME)
    assert opened == [str(templates[0])] * 2


# --- moved and deleted items -------------------------------------------------------------

def test_a_moved_and_renamed_file_is_followed(cfg, templates, opened, tmp_path):
    ask(cfg, 'savedPlaces', action='save', name=NAME, path=str(templates[0]))
    moved = tmp_path / 'Physics' / 'renamed.docx'
    os.rename(templates[0], moved)
    assert ask(cfg, 'openPath', target=NAME).success
    assert opened == [str(moved)]
    assert places(cfg)[NAME]['path'] == str(moved)


def test_a_file_rewritten_in_place_then_moved_is_followed(cfg, templates, opened, tmp_path):
    """Editors often save by replacing the file, which gives it a new identity at the same path."""
    ask(cfg, 'savedPlaces', action='save', name=NAME, path=str(templates[0]))
    fresh = tmp_path / 'fresh.tmp'
    fresh.write_text('edited')
    os.replace(fresh, templates[0])
    ask(cfg, 'openPath', target=NAME)
    moved = tmp_path / 'moved.docx'
    os.rename(templates[0], moved)
    ask(cfg, 'openPath', target=NAME)
    assert opened == [str(templates[0]), str(moved)]


def test_a_deleted_file_makes_jarvis_ask_again_and_learn_the_new_answer(cfg, templates, opened, tmp_path):
    ask(cfg, 'savedPlaces', action='save', name=NAME, path=str(templates[0]))
    templates[0].unlink()
    assert json.loads(ask(cfg, 'openPath', target=NAME).reply_text)['action'] == 'candidates'
    ask(cfg, 'openPath', target=str(templates[1]))
    assert ask(cfg, 'openPath', target=NAME).success
    assert opened == [str(templates[1])] * 2


# --- telling Jarvis --------------------------------------------------------------------

def test_save_list_and_forget(cfg, templates, tmp_path):
    saved = json.loads(ask(cfg, 'savedPlaces', action='save', name='School Stuff',
                           path=str(tmp_path / 'Chem')).reply_text)
    assert saved == {'action': 'saved', 'name': 'School Stuff', 'path': str(tmp_path / 'Chem'), 'kind': 'folder',
                     'replaced': False}
    assert set(places(cfg)) == {'School Stuff'}
    assert ask(cfg, 'savedPlaces', action='forget', name='school stuff').success
    assert places(cfg) == {}
    assert not ask(cfg, 'savedPlaces', action='forget', name='school stuff').success


def test_saving_without_a_path_uses_the_file_just_opened(cfg, templates, opened):
    assert not ask(cfg, 'savedPlaces', action='save', name='the budget').success
    ask(cfg, 'openPath', target=str(templates[1]))
    assert ask(cfg, 'savedPlaces', action='save', name='the budget').success
    assert places(cfg)['the budget']['path'] == str(templates[1])


@pytest.mark.parametrize('name', ['', '  ', 'Downloads', r'C:\x', 'a/b', 'x' * 200])
def test_unusable_names_are_refused(cfg, templates, name):
    assert not ask(cfg, 'savedPlaces', action='save', name=name, path=str(templates[0])).success


@pytest.mark.parametrize('path', [r'\\server\share\a.txt', '//server/share/a.txt', r'C:\missing\nowhere.txt'])
def test_unusable_paths_are_refused(cfg, path):
    assert not ask(cfg, 'savedPlaces', action='save', name='thing', path=path).success


def test_a_name_set_in_the_config_file_wins_and_is_not_overwritten(cfg, templates, opened):
    cfg.windows_path_aliases = {'Budget': str(templates[0])}
    assert not ask(cfg, 'savedPlaces', action='save', name='budget', path=str(templates[1])).success
    ask(cfg, 'openPath', target='budget')
    assert opened == [str(templates[0])]


def test_a_saved_folder_name_scopes_a_file_search(cfg, templates, tmp_path):
    (tmp_path / 'Chem' / 'syllabus.pdf').write_text('x')
    ask(cfg, 'savedPlaces', action='save', name='school stuff', path=str(tmp_path / 'Chem'))
    result = ask(cfg, 'localFiles', operation='find', name='syllabus', path='School stuff')
    assert [i['name'] for i in json.loads(result.reply_text)['items']] == ['syllabus.pdf']


# --- privacy ---------------------------------------------------------------------------

def test_nothing_is_created_until_something_is_saved(cfg, templates, opened):
    ask(cfg, 'openPath', target=NAME)
    assert places(cfg) == {}
    assert not os.path.exists(cfg.db_path)


def test_names_and_paths_stay_out_of_the_logs(cfg, templates, opened, monkeypatch, capsys):
    import jarvis.debug
    logged = []
    for module in list(sys.modules.values()):
        if getattr(module, '__name__', '').startswith('jarvis') and hasattr(module, 'debug_log'):
            monkeypatch.setattr(module, 'debug_log', lambda message, *a, **k: logged.append(str(message)))
    ask(cfg, 'openPath', target=NAME)
    ask(cfg, 'openPath', target=str(templates[0]))
    ask(cfg, 'savedPlaces', action='save', name='platypus', path=str(templates[1]))
    ask(cfg, 'savedPlaces', action='forget', name='platypus')
    text = ' '.join(logged).casefold()
    assert logged and not any(word in text for word in ('platypus', 'template', 'chem'))


@pytest.mark.parametrize('shared', [True, False])
def test_cloud_modes_get_the_saved_names_only_with_long_term_memory(cfg, shared):
    from jarvis.bridge.tools import build_tool_snapshot
    snapshot = build_tool_snapshot(cfg, share_long_term_memory=shared, share_lists_reminders=True)
    assert ('savedPlaces' in snapshot) is shared


def test_the_tool_follows_the_windows_tools_switch(cfg):
    from jarvis.tools import registry
    original = dict(registry.BUILTIN_TOOLS)
    try:
        cfg.windows_tools_enabled = False
        registry.configure_windows_tools(cfg, platform='win32', start_index=False)
        assert 'savedPlaces' not in registry.BUILTIN_TOOLS
        cfg.windows_tools_enabled = True
        registry.configure_windows_tools(cfg, platform='win32', start_index=False)
        assert 'savedPlaces' in registry.BUILTIN_TOOLS
    finally:
        registry.BUILTIN_TOOLS.clear()
        registry.BUILTIN_TOOLS.update(original)
