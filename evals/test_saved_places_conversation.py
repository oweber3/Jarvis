"""Asking once, end to end: a name that matches two files is asked about, the user's own words pick one, and the
name then opens it with no question.

Runs the reply engine with a live local model, a fake file index and files in a temporary folder. The full
catalogue is offered, but every tool other than the two under test fails without acting, so nothing on the PC
is opened, changed or read.

    EVAL_WINDOWS_MODEL=gpt-oss:20b PYTHONPATH=src .mamba_env/python.exe -m pytest evals/test_saved_places_conversation.py -m eval -v

EVAL_OLLAMA_URL selects a server other than the default http://127.0.0.1:11434.
"""
import dataclasses
import os
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='openPath is offered on Windows')

ANSWERS = ['The one in the Chem folder', 'The chemistry one please', 'the first one']


@pytest.fixture
def cfg(tmp_path):
    from jarvis.config import load_settings
    from jarvis.memory import saved_places
    model = os.environ.get('EVAL_WINDOWS_MODEL', 'qwen3.5:4b')
    url = os.environ.get('EVAL_OLLAMA_URL', 'http://127.0.0.1:11434')
    given = {'db_path': str(tmp_path / 'jarvis.db'), 'windows_path_aliases': {}, 'windows_tools_enabled': True,
             'reply_mode': 'local', 'mcps': {}, 'ollama_base_url': url, 'llm_base_url': url, 'llm_provider': 'ollama',
             'ollama_chat_model': model, 'llm_chat_model': model, 'tool_model': model, 'fast_model': model,
             'location_enabled': False}
    settings = load_settings()
    fields = {f.name for f in dataclasses.fields(settings)}
    saved_places.reset()
    yield dataclasses.replace(settings, **{k: v for k, v in given.items() if k in fields})
    saved_places.reset()


@pytest.mark.eval
@pytest.mark.parametrize('answer', ANSWERS)
def test_the_answer_is_understood_and_remembered(cfg, tmp_path, monkeypatch, answer):
    from jarvis.memory import saved_places
    from jarvis.memory.conversation import DialogueMemory
    from jarvis.memory.db import Database
    from jarvis.platform.windows import file_search, files
    from jarvis.platform.windows.file_search import FileMatch, Resolution
    from jarvis.reply.engine import run_reply_engine
    from jarvis.tools.registry import BUILTIN_TOOLS
    from jarvis.tools.types import ToolExecutionResult
    for name, tool in BUILTIN_TOOLS.items():
        if name not in ('openPath', 'savedPlaces', 'stop'):
            monkeypatch.setattr(tool, 'run', lambda args, context: ToolExecutionResult(
                success=False, reply_text=None, error_message='Not available right now.'), raising=False)
    chem, physics = (tmp_path / folder / 'Lab Report Template.docx' for folder in ('Chem', 'Physics'))
    for path in (chem, physics):
        path.parent.mkdir()
        path.write_text('x')
    monkeypatch.setattr(file_search, 'find', lambda query: Resolution(
        candidates=[FileMatch(str(chem), 'file', 2.0), FileMatch(str(physics), 'file', 1.0)]))
    opened = []
    monkeypatch.setattr(files, '_shell_open', opened.append)
    db = Database(cfg.db_path, sqlite_vss_path=None)
    dialogue = DialogueMemory(inactivity_timeout=300, max_interactions=20)
    try:
        def say(text):
            reply = run_reply_engine(db, cfg, None, text, dialogue, language='en', quiet=True)
            print(f'\nUSER: {text}\nJARVIS: {reply}\nopened so far: {len(opened)}')
            return reply

        say('Open my lab report template')
        assert opened == [], 'opened something without asking'
        say(answer)
        assert opened == [str(chem)]
        assert saved_places.places(cfg.db_path)[0]['path'] == str(chem)
        say('Open my lab report template')
        assert opened == [str(chem)] * 2
    finally:
        db.close()
