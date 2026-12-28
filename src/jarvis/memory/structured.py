"""Complete JSON answers for the diary and the knowledge graph."""
from __future__ import annotations

import json
import time

import requests

from ..debug import debug_log
from ..llm.backend import ChatEnd, StreamError, TextDelta


class IncompleteAnswer(ValueError):
    """The provider stopped before completing the answer."""


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def decode_answer(text: str):
    """Require one whole JSON value, including on servers without grammars."""
    return json.loads(text, object_pairs_hook=_unique_keys)


def structured_answer(backend, model, system, prompt, *, schema, provider,
                      timeout_sec, max_tokens, thinking, on_token=None):
    """Use the completed stream for its finish metadata, even without a live view."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    options = {"temperature": 0.0, "max_tokens": max_tokens}
    if provider == "openai_compatible":
        grammar = {"response_format": {"type": "json_schema", "json_schema": {
            "name": "memory", "strict": True, "schema": schema}}}
    else:
        grammar = {"format": schema}
    deadline = time.monotonic() + timeout_sec
    for shape in (grammar, {}):
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        try:
            for event in backend.stream_chat(model, messages, timeout_sec=left, thinking=thinking,
                                             extra_options={**options, **shape}):
                if isinstance(event, TextDelta) and on_token:
                    on_token(event.text)
                if isinstance(event, ChatEnd):
                    data = event.response
                    choices = data.get("choices")
                    reason = choices[0].get("finish_reason") if choices else data.get("done_reason")
                    if reason not in (None, "stop", "eos", "end_turn") or data.get("done") is False:
                        raise IncompleteAnswer()
                    return data["message"]["content"]
            raise IncompleteAnswer()
        except requests.HTTPError as exc:
            if not shape or exc.response is None or exc.response.status_code not in (400, 422, 501):
                raise
            debug_log("Memory schema refused, requesting JSON within the remaining budget", "memory")
        except StreamError as exc:
            raise IncompleteAnswer() from exc
