import json
import os
from pathlib import Path
import subprocess
import sys
import wave

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def test_synthetic_turn_runs_in_isolation(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / 'scripts/benchmark_voice_turn.py'), '--turns', '3', '--skip-judge'],
        cwd=tmp_path, env={**os.environ, 'PYTHONUTF8': '1'}, capture_output=True,
        encoding='utf-8', timeout=20, check=True,
    )
    for stage in ('speech end', 'transcript', 'reply start', 'first text', 'first audio'):
        assert f'{stage}: median' in result.stdout
    assert 'judge: absent' in result.stdout
    assert not list(tmp_path.iterdir())


def test_trace_report_counts_missing_stages_and_uses_nearest_rank(tmp_path, capsys):
    from benchmark_voice_turn import main

    trace = tmp_path / 'turns.jsonl'
    records = [{'turn_id': str(index), 'stage': 'transcript', 'elapsed_ms': index}
               for index in range(1, 11)]
    records.append({'turn_id': '1', 'stage': 'first audio', 'elapsed_ms': 12})
    trace.write_text(''.join(json.dumps(record) + '\n' for record in records), encoding='utf-8')
    assert main(['--trace', str(trace)]) == 0
    report = capsys.readouterr().out
    assert 'transcript: median 5.500 ms, p90 9.000 ms (10/10)' in report
    assert 'first audio: median 12.000 ms, p90 12.000 ms (1/10)' in report
    assert 'first text: absent' in report


def test_transcription_totals_and_explicit_transcripts(tmp_path, monkeypatch, capsys):
    import benchmark_transcription as benchmark

    for name in ('a.wav', 'b.wav'):
        with wave.open(str(tmp_path / name), 'wb') as audio:
            audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            audio.writeframes(bytes(320))
    refs = tmp_path / 'refs.json'
    refs.write_text(json.dumps({'a.wav': 'private sample', 'b.wav': 'another phrase'}))
    model = tmp_path / 'model'
    model.mkdir()
    monkeypatch.setattr(benchmark, 'load_model', lambda *_: lambda _: 'private sample')
    args = [str(tmp_path), str(refs), '--model', str(model)]
    assert benchmark.main(args) == 0
    report = capsys.readouterr().out
    assert '1/2' in report and '50.00%' in report and 'median' in report and 'p90' in report
    assert 'private sample' not in report and 'a.wav' not in report
    assert benchmark.main([*args, '--show-transcripts']) == 0
    assert 'private sample' in capsys.readouterr().out


def test_transcription_rejects_recordings_in_the_checkout(tmp_path, capsys):
    import benchmark_transcription as benchmark

    with pytest.raises(SystemExit) as exit_info:
        benchmark.main([str(ROOT / 'tests'), str(tmp_path / 'missing.json'), '--model', str(tmp_path)])
    assert exit_info.value.code == 2
    assert 'outside the repository' in capsys.readouterr().err
