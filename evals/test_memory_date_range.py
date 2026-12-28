"""
Memory extractor: relative days resolve to the owner's local calendar days (live).

The diary files each conversation under its local day, so "yesterday" has to become the local
date shown in the live context, including late in the evening when the UTC date has already moved on.

Run: EVAL_FAST_MODEL=qwen3.5:4b EVAL_JUDGE_MODEL=qwen3.5:4b pytest evals/test_memory_date_range.py -v
"""

import pytest

from conftest import requires_judge_llm
from helpers import eval_fast_model, make_eval_llm_config

EVENING = "Current local time: Wednesday, 2026-03-11 21:40 EDT. Location: Boston, United States"
MORNING = "Current local time: Wednesday, 2026-03-11 08:15 JST. Location: Osaka, Japan"


@pytest.mark.eval
@requires_judge_llm
@pytest.mark.parametrize("hint", [EVENING, MORNING], ids=["evening-west", "morning-east"])
@pytest.mark.parametrize("query, first, last", [
    ("what did I eat yesterday?", "2026-03-10", "2026-03-10"),
    ("what did we talk about today?", "2026-03-11", "2026-03-11"),
    ("¿de qué hablamos ayer?", "2026-03-10", "2026-03-10"),
])
def test_relative_day_is_the_local_day(hint, query, first, last):
    from jarvis.reply.enrichment import extract_search_params_for_memory

    params = extract_search_params_for_memory(
        query, make_eval_llm_config(), eval_fast_model(), timeout_sec=60.0, context_hint=hint)

    assert (params.get("from", "")[:10], params.get("to", "")[:10]) == (first, last), params


@pytest.mark.eval
@requires_judge_llm
@pytest.mark.parametrize("query", [
    "what did we discuss about the warhammer project?",
    "recommend a restaurant I'd enjoy",
    "what is my sister's name?",
])
def test_no_dates_without_a_time_in_the_request(query):
    from jarvis.reply.enrichment import extract_search_params_for_memory

    params = extract_search_params_for_memory(
        query, make_eval_llm_config(), eval_fast_model(), timeout_sec=60.0, context_hint=EVENING)

    assert params.get("keywords")
    assert not params.get("from") and not params.get("to"), params
