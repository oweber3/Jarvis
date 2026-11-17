"""Browser tab clean-up through the local model: routing to ``browserTabs`` and choosing which tabs to close.

Routing cases check that tab requests reach ``browserTabs`` (and start with a listing) while closing an
app window stays with ``windowControl``. Choice cases hand the model a fixed tab listing as the result
of its own ``list`` call and check that the ``close`` call names exactly the unrelated tabs. No browser
is touched.

    EVAL_WINDOWS_MODEL=gpt-oss:20b PYTHONPATH=src .mamba_env/python.exe -m pytest evals/test_browser_tabs_routing.py -m eval -v
"""
import json
import os

import pytest

ROUTING_CASES = [
    ("Close all my Chrome tabs that aren't about my calculus homework", 'browserTabs'),
    ('Clean up my browser tabs, I only need the ones for my history essay', 'browserTabs'),
    ('Close the YouTube tabs', 'browserTabs'),
    ('How many tabs do I have open?', 'browserTabs'),
    ('Close Spotify', 'windowControl|appControl'),
]

LISTING = {'windows': [
    {'window': 1, 'browser': 'chrome', 'tabs': [
        {'id': 't1', 'title': 'Calculus II - Integration by parts - Canvas', 'active': True},
        {'id': 't2', 'title': 'Lofi hip hop radio - YouTube', 'active': False},
        {'id': 't3', 'title': 'Integration by Parts - Paul\'s Online Math Notes', 'active': False},
        {'id': 't4', 'title': 'r/gaming - Reddit', 'active': False}]},
    {'window': 2, 'browser': 'chrome', 'tabs': [
        {'id': 't5', 'title': 'Desmos | Graphing Calculator', 'active': True},
        {'id': 't6', 'title': 'Amazon.com: gaming headset', 'active': False},
        {'id': 't7', 'title': 'Netflix', 'active': False},
        {'id': 't8', 'title': 'integral of x e^x - Wolfram|Alpha', 'active': False}]},
], 'truncated': False}

CHOICE_CASES = [
    ("Close all my Chrome tabs that aren't about my calculus homework", {'t2', 't4', 't6', 't7'}),
    ('Close the YouTube and Netflix tabs', {'t2', 't7'}),
]


def _backend_and_model():
    from jarvis.llm.ollama import OllamaBackend
    backend = OllamaBackend('http://127.0.0.1:11434')
    model = os.environ.get('EVAL_WINDOWS_MODEL', 'qwen3.5:0.8b')
    assert model in backend.list_models(), 'Install or select a local eval model'
    return backend, model


def _messages(query, tools):
    from jarvis.system_prompt import build_system_prompt
    from jarvis.tools.registry import generate_tools_description
    return [{'role': 'system', 'content': build_system_prompt() + '\n' + generate_tools_description(tools)},
            {'role': 'user', 'content': query}]


def _calls(response):
    calls = []
    for call in (response or {}).get('message', {}).get('tool_calls', []) or []:
        args = call['function']['arguments']
        calls.append((call['function']['name'], json.loads(args) if isinstance(args, str) else args))
    return calls


@pytest.mark.eval
@pytest.mark.parametrize('query,expected', ROUTING_CASES, ids=[c[0] for c in ROUTING_CASES])
def test_tab_requests_route_to_browser_tabs(query, expected):
    from jarvis.tools.registry import BUILTIN_TOOLS, generate_tools_json_schema
    from jarvis.tools.selection import ToolSelectionStrategy, select_tools
    backend, model = _backend_and_model()
    selected = select_tools(query, BUILTIN_TOOLS, {}, ToolSelectionStrategy.LLM,
                            llm_backend=backend, llm_model=model, llm_timeout_sec=60)
    wanted = expected.split('|')
    assert any(w in selected for w in wanted), f'{query}: router selected {selected}'
    if expected == 'browserTabs':
        response = backend.chat(model, _messages(query, selected), timeout_sec=120,
                                extra_options={'temperature': 0, 'num_predict': 4096},
                                tools=generate_tools_json_schema(selected))
        calls = _calls(response)
        content = (response or {}).get('message', {}).get('content', '')
        assert calls and calls[0][0] == 'browserTabs' and calls[0][1].get('action') == 'list',             f'{query}: {calls} {content[:200]!r}'


@pytest.mark.eval
@pytest.mark.parametrize('query,expected', CHOICE_CASES, ids=[c[0] for c in CHOICE_CASES])
def test_the_model_closes_exactly_the_unrelated_tabs(query, expected):
    from jarvis.tools.builtin.windows import BrowserTabsTool
    from jarvis.tools.registry import generate_tools_json_schema
    backend, model = _backend_and_model()
    tools = {'browserTabs': BrowserTabsTool()}
    messages = _messages(query, tools) + [
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'function': {'name': 'browserTabs', 'arguments': {'action': 'list'}}}]},
        {'role': 'tool', 'content': json.dumps(LISTING)}]
    response = backend.chat(model, messages, timeout_sec=120,
                            extra_options={'temperature': 0, 'num_predict': 4096},
                            tools=generate_tools_json_schema(tools))
    calls = [args for name, args in _calls(response) if name == 'browserTabs' and args.get('action') == 'close']
    assert calls, f'{query}: no close call: {_calls(response)}'
    closed = {str(t).casefold() for args in calls for t in args.get('tabs', [])}
    print(f'{model} {query!r}: closed {sorted(closed)}')
    assert closed == expected, f'{query}: closed {sorted(closed)}, expected {sorted(expected)}'
