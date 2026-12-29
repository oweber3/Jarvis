import json
import os
import re
from pathlib import Path
import subprocess
import sys
import wave

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def run_piped(script, *args, cwd, extra_pythonpath=None):
    env = os.environ.copy()
    env.pop('PYTHONUTF8', None)
    env.pop('PYTHONIOENCODING', None)
    if extra_pythonpath is not None:
        env['PYTHONPATH'] = os.pathsep.join((str(extra_pythonpath), env.get('PYTHONPATH', '')))
    return subprocess.run(
        [sys.executable, '-X', 'utf8=0', str(ROOT / 'scripts' / script), *map(str, args)],
        cwd=cwd, env=env, capture_output=True, encoding='utf-8', timeout=20,
    )


def test_synthetic_turn_runs_in_isolation(tmp_path):
    result = run_piped(
        'benchmark_voice_turn.py', '--turns', 3, '--skip-judge', cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert '⏱️' in result.stdout
    for stage in ('speech end', 'transcript', 'reply start', 'first text', 'first audio'):
        assert f'{stage}: median' in result.stdout
    assert 'judge: absent' in result.stdout
    assert not list(tmp_path.iterdir())


def test_sentence_comparison_speaks_sooner_and_ends_no_later(tmp_path):
    result = run_piped('benchmark_voice_turn.py', '--turns', 3, '--sentence-delay-ms', 60, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert 'Simulated model' in result.stdout
    medians = {}
    for stage in ('first audio', 'last audio'):
        line = next(line for line in result.stdout.splitlines() if stage in line)
        medians[stage] = [float(value) for value in re.findall(r'median ([\d.]+)', line)]
    whole, streamed = medians['first audio']
    assert streamed < whole - 60
    whole, streamed = medians['last audio']
    assert streamed < whole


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


def test_voice_reports_only_the_error_type(tmp_path):
    trace = tmp_path / 'private filename'
    trace.write_text('private transcript', encoding='utf-8')
    result = run_piped('benchmark_voice_turn.py', '--trace', trace, cwd=tmp_path)
    assert result.returncode == 1
    assert 'JSONDecodeError' in result.stderr
    assert 'private' not in result.stderr


@pytest.fixture
def corpus(tmp_path):
    for name in ('a.wav', 'b.wav'):
        with wave.open(str(tmp_path / name), 'wb') as audio:
            audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            audio.writeframes(bytes(320))
    refs = tmp_path / 'refs.json'
    refs.write_text(json.dumps({'a.wav': ['a different phrase', 'PRÍVATE, SAMPLE!'],
                                'b.wav': 'another phrase'}), encoding='utf-8')
    model = tmp_path / 'model'
    model.mkdir()
    (model / 'model.bin').touch()
    (model / 'tokenizer.json').touch()
    return [str(tmp_path), str(refs), '--model', str(model)]


def test_transcription_totals_and_explicit_transcripts(corpus, monkeypatch, capsys):
    import benchmark_transcription as benchmark

    monkeypatch.setattr(benchmark, 'load_model', lambda *_: lambda _: 'pri\u0301vate sample')
    args = corpus
    assert benchmark.main(args) == 0
    report = capsys.readouterr().out
    assert '1/2' in report and '50.00%' in report and 'median' in report and 'p90' in report
    assert 'pri\u0301vate sample' not in report and 'a.wav' not in report
    assert benchmark.main([*args, '--show-transcripts']) == 0
    assert 'pri\u0301vate sample' in capsys.readouterr().out


def test_transcription_piped_settings_and_warmup(tmp_path, corpus):
    hints = tmp_path / 'private hints.txt'
    hints.write_text('private-hint\nother-hint\n', encoding='utf-8')
    (tmp_path / 'faster_whisper.py').write_text('''
from pathlib import Path
from types import SimpleNamespace

class WhisperModel:
    def __init__(self, directory, *, device, compute_type, local_files_only):
        assert device == 'cpu' and compute_type == 'int8' and local_files_only
        self.clips = iter(['a.wav', 'a.wav', 'b.wav'])

    def transcribe(self, audio, **options):
        assert options == dict(language='fr', beam_size=3, hotwords='private-hint other-hint',
                               without_timestamps=False, condition_on_previous_text=True, vad_filter=False)
        assert Path(audio).name == next(self.clips)
        return iter([SimpleNamespace(text='Un essai')]), None
''', encoding='utf-8')
    result = run_piped('benchmark_transcription.py', *corpus, '--language', 'fr', '--beam-size', 3,
                       '--hint-words-file', hints, '--with-timestamps', '--previous-context',
                       cwd=tmp_path, extra_pythonpath=tmp_path)
    assert result.returncode == 0, result.stderr
    assert '🎙️' in result.stdout and 'language fr' in result.stdout and 'beam size 3' in result.stdout
    assert 'hint words 2' in result.stdout and 'warm-up' in result.stdout
    assert 'private' not in result.stdout and 'Un essai' not in result.stdout


def test_transcription_reports_only_the_model_error_type(corpus, monkeypatch, capsys):
    import benchmark_transcription as benchmark

    def fail(*_):
        raise RuntimeError('private model filename')

    monkeypatch.setattr(benchmark, 'load_model', fail)
    with pytest.raises(SystemExit):
        benchmark.main(corpus)
    error = capsys.readouterr().err
    assert 'RuntimeError' in error and 'private' not in error


def test_normalisation_preserves_apostrophes_and_uses_word_boundaries():
    from benchmark_transcription import normalise_words

    assert normalise_words('«L’ÉTÉ» — ＣＡＦÉ!') == ["l'été", 'café']
    assert normalise_words("'word' a—b can't 42") == ['word', 'a', 'b', "can't", '42']


def test_transcription_rejects_recordings_in_the_checkout(tmp_path, capsys):
    import benchmark_transcription as benchmark

    with pytest.raises(SystemExit) as exit_info:
        benchmark.main([str(ROOT / 'tests'), str(tmp_path / 'missing.json'), '--model', str(tmp_path)])
    assert exit_info.value.code == 2
    assert 'outside the repository' in capsys.readouterr().err


def test_voice_benchmark_measures_overlap_by_route(tmp_path):
    result = run_piped("benchmark_voice_turn.py", "--turns", 2, "--judge-delay-ms", 100, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "local" in result.stdout and "cloud off" in result.stdout and "cloud on" in result.stdout
    import re
    assert re.search(r"local .*?early calls 0/2", result.stdout)
    assert re.search(r"cloud off .*?early calls 0/2", result.stdout)
    assert re.search(r"cloud on .*?early calls 2/2", result.stdout)
    penalty = re.search(r"serial server.*?judge delay ([.\d]+) ms", result.stdout)
    assert penalty and float(penalty.group(1)) > 50
    gain = re.search(r"cloud on.*?start gain ([-.\d]+) ms", result.stdout)
    assert gain and float(gain.group(1)) > 50
    assert not list(tmp_path.iterdir())
