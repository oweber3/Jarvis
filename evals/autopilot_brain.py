"""The model an Autopilot eval runs on: ``EVAL_AUTOPILOT``, as ``provider:model:effort``.

Examples: ``local:qwen3.5:9b`` (the default; ``EVAL_OLLAMA_URL`` selects another server), ``claude:sonnet:low``,
``codex:gpt-6.1-terra:low`` and ``codex:gpt-6.1-terra:low:fast``. Codex and Claude use the signed-in allowance.
"""
import os
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from jarvis.autopilot import brains


def _make(chosen):
    provider, _, rest = chosen.partition(":")
    if provider == "local":
        from jarvis.llm.ollama import OllamaBackend
        backend = OllamaBackend(os.environ.get("EVAL_OLLAMA_URL", "http://127.0.0.1:11434"))
        if rest not in backend.list_models():
            pytest.skip(f"{rest} is not installed")
        return brains.ChatBrain(backend, rest, structured=True)
    fast = rest.endswith(":fast")
    model, _, effort = rest.removesuffix(":fast").partition(":")
    brain = {"codex": brains.CodexBrain, "claude": brains.ClaudeBrain}[provider](SimpleNamespace(**{
        f"autopilot_{provider}_model": model, f"autopilot_{provider}_effort": effort, "autopilot_codex_fast": fast,
        f"{provider}_executable": provider}))
    brain.check()
    return brain


@contextmanager
def timed_brain(system):
    """The brain, ready for ``system``. Prints how long its answers took."""
    chosen = os.environ.get("EVAL_AUTOPILOT", "local:qwen3.5:9b")
    brain, times = _make(chosen), []
    real = brain.ask

    def ask(*args, **kwargs):
        began = time.perf_counter()
        try:
            return real(*args, **kwargs)
        finally:
            times.append(time.perf_counter() - began)
    brain.ask = ask
    brain.prepare(system)
    try:
        yield brain
    finally:
        brain.close()
        if times:
            ordered = sorted(times)
            print(f"\n⏱️ {chosen}: median {ordered[len(ordered) // 2]:.2f} s, slowest {ordered[-1]:.2f} s over "
                  f"{len(ordered)} answers")
