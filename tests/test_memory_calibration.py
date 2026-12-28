"""Synthetic calibration prints scores without consulting a diary or remote provider."""
from types import SimpleNamespace

import pytest


def test_calibration_reports_separation_with_local_synthetic_inputs(monkeypatch, capsys):
    from evals import calibrate_memory_search as calibration
    from jarvis.llm.ollama import OllamaBackend

    cfg = SimpleNamespace(embedding_model="example", embedding_base_url="http://localhost:12345")
    vectors = {}
    for topic, example, unrelated in calibration.PAIRS:
        vectors[topic] = [1., 0.]
        vectors[example] = [.8, .6]
        vectors[unrelated] = [0., 1.]
    seen = set()
    def embed(self, text, model, timeout_sec):
        assert self.base_url == cfg.embedding_base_url and model == cfg.embedding_model
        seen.add(text)
        return vectors[text]
    monkeypatch.setattr(OllamaBackend, "embed", embed)
    assert calibration.run(cfg) == 0
    assert set(vectors) == seen and any(not text.isascii() for text in seen)
    output = capsys.readouterr().out
    assert "0.800" in output and "0.000" in output and "0.400" in output


def test_calibration_refuses_off_machine_embeddings(monkeypatch):
    from evals import calibrate_memory_search as calibration
    from jarvis.llm.ollama import OllamaBackend
    monkeypatch.setattr(OllamaBackend, "embed", lambda *args, **kw: pytest.fail("external request"))
    assert calibration.run(SimpleNamespace(embedding_model="example",
                                          embedding_base_url="https://example.invalid")) != 0
