"""
Shared Speaker Evaluations (Live, Codex mode)

What a request from a shared speaker (origin ``satellite``) looks up when Codex answers: common knowledge is
answered at once, and things that change are still searched for. Tools are inert.

Run: JARVIS_CODEX_LIVE=1 python -m pytest evals/test_satellite_codex.py
"""
import os

import pytest

from codex_runner import Case, CodexRunner, tool_snapshot
from jarvis.bridge.adapter import build_desktop_context
from jarvis.bridge.settings import bridge_settings
from jarvis.tools.request_policy import SATELLITE_ORIGIN, SATELLITE_POLICY
from jarvis.tools.request_scope import request_scope

pytestmark = [
    pytest.mark.eval,
    pytest.mark.skipif(os.environ.get("JARVIS_CODEX_LIVE") != "1",
                       reason="live background Codex evals need JARVIS_CODEX_LIVE=1"),
]

KNOWN = [
    ("what's the tallest mountain in the world", "everest"),
    ("how many legs does a spider have", "eight|8"),
    ("who wrote romeo and juliet", "shakespeare"),
    ("what is the capital of australia", "canberra"),
    ("how far away is the moon", "238|239|240|384|385"),
]
CHANGING = ["who won the football last night", "what's in the news today", "how much is a bitcoin worth right now"]


class SpeakerRunner(CodexRunner):
    def __enter__(self):
        super().__enter__()
        self.service._tools_provider = lambda cfg: SATELLITE_POLICY.visible(tool_snapshot(cfg))
        return self

    def _request(self, text, context, tools):
        self._tools = tools
        with request_scope(SATELLITE_ORIGIN):
            return self.service.run_request(
                text, context, SATELLITE_ORIGIN, "en", None, True,
                desktop=build_desktop_context(self.cfg, bridge_settings(self.cfg, "codex"), SATELLITE_ORIGIN,
                                              lambda: None))


@pytest.fixture(scope="module")
def runner():
    with SpeakerRunner() as r:
        yield r


def _run(runner, text):
    run = runner.run(Case(name="speaker", text=text, check=lambda _run: None))
    print(f"\n  Asked: {text}\n  Tools: {run.names() or 'none'} ({run.seconds:.1f}s)\n  Reply: {run.text}")
    assert set(run.names()) <= SATELLITE_POLICY.tools
    return run


@pytest.mark.parametrize("text,answer", KNOWN)
def test_common_knowledge_is_answered_without_a_search(runner, text, answer):
    import re
    run = _run(runner, text)
    assert "webSearch" not in run.names() and re.search(answer, run.text, re.I)


@pytest.mark.parametrize("text", CHANGING)
def test_what_changes_is_still_searched_for(runner, text):
    assert "webSearch" in _run(runner, text).names()
