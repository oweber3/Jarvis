"""Complete JSON answers for the diary and the knowledge graph."""
from __future__ import annotations

import json
import re
import time

import requests

from ..debug import debug_log
from ..llm.backend import ChatEnd, StreamError
from ..llm.ollama import REASONING_ALLOWANCE_TOKENS


class IncompleteAnswer(ValueError):
    """The provider stopped before completing the answer."""


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def decode_answer(text: str):
    """Ignore prose and Markdown outside a single complete object or array.

    Decode from the first structural delimiter to the last. Searching for
    a parseable substring could promote a nested fragment of a cut-off reply.
    """
    opening = re.search(r"[\[\]{}]", text)
    if not opening:
        raise ValueError("Missing memory JSON")
    end = max(text.rfind(char) for char in "[]{}")
    return json.loads(text[opening.start():end + 1], object_pairs_hook=_unique_keys)


def structured_answer(backend, model, system, prompt, *, schema, provider,
                      timeout_sec, max_tokens, thinking):
    """Negotiate a grammar and allow one larger completion within one deadline."""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    if provider == "openai_compatible":
        grammar = {"response_format": {"type": "json_schema", "json_schema": {
            "name": "memory", "strict": True, "schema": schema}}}
    else:
        grammar = {"format": schema}
    deadline = time.monotonic() + timeout_sec
    cap = max_tokens
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return None
        try:
            events = backend.stream_chat(model, messages, timeout_sec=left, thinking=thinking,
                                         extra_options={"temperature": 0.0, "max_tokens": cap, **grammar})
            for event in events:
                if not isinstance(event, ChatEnd):
                    continue
                data = event.response
                choices = data.get("choices")
                reason = choices[0].get("finish_reason") if choices else data.get("done_reason")
                if reason not in (None, "stop", "eos", "end_turn", "length", "max_tokens"):
                    return None
                content = data["message"]["content"]
                if reason in ("length", "max_tokens") or data.get("done") is False or not content:
                    raise IncompleteAnswer()
                return content
            raise IncompleteAnswer()
        except requests.HTTPError as exc:
            if not grammar or exc.response is None or exc.response.status_code not in (400, 422, 501):
                raise
            grammar = {}
            debug_log("Memory schema refused, requesting JSON within the remaining budget", "memory")
        except (StreamError, IncompleteAnswer) as exc:
            if cap != max_tokens:
                raise IncompleteAnswer() from exc
            # Both num_predict and compatible servers' max_tokens can include hidden reasoning.
            cap += REASONING_ALLOWANCE_TOKENS
            debug_log("Retrying incomplete memory answer with reasoning allowance", "memory")
