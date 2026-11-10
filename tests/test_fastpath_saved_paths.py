"""Opening a file or folder by a name the user saved (windows_path_aliases) is a deterministic fast command
that falls through when unsure."""
import pytest

TOOLS = {'getTime', 'appControl', 'windowControl', 'workspaceControl', 'openPath'}


def saved(*names):
    from jarvis.fastpath.matcher import FastTarget
    return tuple(FastTarget((name,), name, '', name) for name in names)


SAVED = saved('fluids textbook', 'fluids solutions', 'user manual')


def route(text, saved_paths=SAVED, tools=TOOLS, language='en', **targets):
    from jarvis.fastpath.matcher import match
    return match(text, language, saved_paths=saved_paths, available_tools=tools, **targets)


@pytest.mark.parametrize('text,name', [
    ('Open my fluids textbook', 'fluids textbook'),
    ('open the fluids textbook', 'fluids textbook'),
    ('Open fluids textbook', 'fluids textbook'),
    ('Please open my Fluids Textbook.', 'fluids textbook'),
    ('open my fluids solutions', 'fluids solutions'),
    ('Open the user manual', 'user manual'),
])
def test_a_saved_name_opens_that_item(text, name):
    result = route(text)
    assert result is not None, text
    assert (result.tool_name, result.args) == ('openPath', {'target': name})
    assert result.reply_template.format(**result.slots) == f'Opening your {name}.'


@pytest.mark.parametrize('text', [
    'Open my fluids textbook and go to chapter 9',
    'Open my fluids textbook on the left side',
    'Open my thermo textbook',  # not saved
    'Open my fluids',  # part of a name is not the name
    'Delete my fluids textbook',
    'Do not open my fluids textbook',
    'What is in my fluids textbook?',
])
def test_uncertain_requests_fall_through(text):
    assert route(text) is None, text


def test_unavailable_tool_unsupported_language_or_no_saved_names_fall_through():
    assert route('Open my fluids textbook', tools={'getTime'}) is None
    assert route('Open my fluids textbook', language='fr') is None
    assert route('Open my fluids textbook', saved_paths=()) is None


def test_a_name_that_is_also_an_application_falls_through():
    from jarvis.fastpath.matcher import FastTarget
    apps = (FastTarget(('user manual',), 'User Manual', 'manual', 'User Manual'),)
    assert route('Open user manual', targets=apps) is None


def test_saved_names_do_not_change_application_or_folder_commands():
    from jarvis.fastpath.matcher import FastTarget
    apps = (FastTarget(('chrome',), 'Google Chrome', 'chrome', 'Chrome'),)
    assert route('Open Chrome', targets=apps).tool_name == 'appControl'
    assert route('Open my downloads').args == {'target': 'Downloads'}


@pytest.fixture
def path_aliases(mock_config, tmp_path):
    book = tmp_path / 'Fox and McDonald’s Fluid Mechanics.pdf'
    book.write_bytes(b'%PDF-1.4')
    mock_config.windows_path_aliases = {'Fluids Textbook': str(book), 'fluids book': str(book)}
    return book


def test_the_dispatcher_offers_the_saved_names_from_config(mock_config, path_aliases):
    from jarvis.fastpath.dispatcher import match_command
    result = match_command('Open my fluids textbook', mock_config, 'en')
    assert result is not None and (result.tool_name, result.args) == ('openPath', {'target': 'Fluids Textbook'})
    assert match_command('open my fluids book', mock_config, 'en').args == {'target': 'fluids book'}
    assert match_command('Open my thermo textbook', mock_config, 'en') is None


def test_the_dispatcher_ignores_saved_names_when_windows_tools_are_disabled(mock_config, path_aliases):
    from jarvis.fastpath.dispatcher import match_command
    mock_config.windows_tools_enabled = False
    assert match_command('Open my fluids textbook', mock_config, 'en') is None


def test_the_fast_route_opens_the_saved_file(mock_config, path_aliases, monkeypatch):
    """The matched call goes through the real tool, which opens the saved file and never searches."""
    from jarvis.fastpath.dispatcher import dispatch, match_command
    from jarvis.platform.windows import file_search, files
    opened = []
    monkeypatch.setattr(files, '_shell_open', opened.append)
    monkeypatch.setattr(file_search, 'find', lambda *a, **k: pytest.fail('a saved name is never searched'))

    reply = dispatch(match_command('Open my fluids textbook', mock_config, 'en'), None, mock_config,
                     'Open my fluids textbook', 'en', quiet=True)

    assert opened == [str(path_aliases.resolve())]
    assert reply == 'Opening your Fluids Textbook.'


def test_the_saved_name_never_reaches_the_debug_log(mock_config, path_aliases, monkeypatch):
    from jarvis.fastpath import dispatcher
    from jarvis.platform.windows import files
    logged = []
    monkeypatch.setattr(files, '_shell_open', lambda target: None)
    monkeypatch.setattr(dispatcher, 'debug_log', lambda message, *a, **k: logged.append(message))

    dispatcher.dispatch(dispatcher.match_command('Open my fluids textbook', mock_config, 'en'), None, mock_config,
                        'Open my fluids textbook', 'en', quiet=True)

    assert any('FAST_ROUTE' in line for line in logged)
    assert not any('fluids' in line.casefold() or 'fox' in line.casefold() for line in logged)
