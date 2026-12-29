"""Saved places routing: telling Jarvis what a file or folder is called reaches ``savedPlaces``, while opening,
finding and noting keep their own tools.

Runs the local model's tool selection and chat call with the full built-in catalogue. Nothing is executed and no
name is saved.

    EVAL_WINDOWS_MODEL=qwen3.5:9b PYTHONPATH=src .mamba_env/python.exe -m pytest evals/test_saved_places_routing.py -m eval -v

EVAL_OLLAMA_URL selects a server other than the default http://127.0.0.1:11434. EVAL_WITHOUT_SAVED_PLACES=1
leaves the tool out, to measure the neighbouring cases without it.
"""
import json
import os
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='the tool is offered on Windows')

# (utterance, tool, expected arguments: each must be contained in the call's, case folded)
CASES = [
    ('Remember that my school stuff is in C:\\Users\\sam\\Documents\\Fall 2026', 'savedPlaces',
     {'action': 'save', 'name': 'school', 'path': 'Fall 2026'}),
    ('When I say the budget, I mean the file C:\\Users\\sam\\Documents\\money.xlsx', 'savedPlaces',
     {'action': 'save', 'name': 'budget', 'path': 'money.xlsx'}),
    ('Which files and folders have I given names to?', 'savedPlaces', {'action': 'list'}),
    ('Forget the saved name school stuff for that folder', 'savedPlaces', {'action': 'forget', 'name': 'school'}),
    ('Open my lab report template', 'openPath', {'target': 'lab report'}),
    ('Open my downloads folder', 'openPath', {'target': 'downloads'}),
    ('Find the PDF I downloaded yesterday', 'localFiles', {}),
    ('Note that the wifi password is on the router', 'noteControl', {'action': 'add'}),
    ('Add milk to my shopping list', 'listControl', {'action': 'add'}),
]


@pytest.fixture(autouse=True)
def tool_offered():
    from jarvis.tools.registry import BUILTIN_TOOLS
    original = dict(BUILTIN_TOOLS)
    if os.environ.get('EVAL_WITHOUT_SAVED_PLACES'):
        BUILTIN_TOOLS.pop('savedPlaces', None)
    yield
    BUILTIN_TOOLS.clear()
    BUILTIN_TOOLS.update(original)


def _ask(query):
    from jarvis.llm.ollama import OllamaBackend
    from jarvis.system_prompt import build_system_prompt
    from jarvis.tools.registry import BUILTIN_TOOLS, generate_tools_description, generate_tools_json_schema
    from jarvis.tools.selection import ToolSelectionStrategy, select_tools

    backend = OllamaBackend(os.environ.get('EVAL_OLLAMA_URL', 'http://127.0.0.1:11434'))
    model = os.environ.get('EVAL_WINDOWS_MODEL', 'qwen3.5:0.8b')
    assert model in backend.list_models(), 'Install or select a local eval model'
    selected = select_tools(query, BUILTIN_TOOLS, {}, ToolSelectionStrategy.LLM,
                            llm_backend=backend, llm_model=model, llm_timeout_sec=60)
    response = backend.chat(model, [
        {'role': 'system', 'content': build_system_prompt() + '\n' + generate_tools_description(selected)},
        {'role': 'user', 'content': query}], timeout_sec=120,
        extra_options={'temperature': 0, 'num_predict': 1024}, tools=generate_tools_json_schema(selected))
    assert response, 'No model response'
    return selected, response.get('message', {}).get('tool_calls', [])


@pytest.mark.eval
@pytest.mark.parametrize('query,tool,expected', CASES, ids=[c[0] for c in CASES])
def test_naming_a_place_reaches_saved_places(query, tool, expected):
    selected, calls = _ask(query)
    assert tool in selected, f'{query}: router selected {selected}'
    assert calls, f'{query}: no tool call'
    name = calls[0]['function']['name']
    args = calls[0]['function']['arguments']
    args = json.loads(args) if isinstance(args, str) else args
    assert name == tool, f'{query}: chose {name} {args}'
    for key, value in expected.items():
        assert value.casefold() in str(args.get(key) or '').casefold(), f'{query}: {args}'
