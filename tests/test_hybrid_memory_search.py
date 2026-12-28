"""Hybrid diary retrieval uses relevance order, not incompatible score scales."""

import json
import subprocess
import sys
import textwrap

import pytest

from jarvis.memory.db import Database

pytestmark = pytest.mark.unit


@pytest.fixture
def diary(tmp_path):
    db = Database(str(tmp_path / 'diary.db'))
    yield db
    db.close()


def test_keyword_match_beats_equal_distance_nonmatch(diary):
    missing = diary.upsert_conversation_summary('2026-01-01', 'Ordinary daily notes')
    hit = diary.upsert_conversation_summary('2026-01-02', 'quasar quasar quasar')
    for day in range(3, 25):
        diary.upsert_conversation_summary(f'2026-01-{day:02}', 'Ordinary daily notes')
    for sid in (missing, hit):
        diary.upsert_summary_embedding(sid, [1., 0.], model="controlled")
    results = diary.search_hybrid('quasar', json.dumps([1., 0.]), model="controlled")
    assert results[0]['id'] == hit
    assert all(row['score'] > 0 for row in results)


def test_stronger_keyword_match_wins_with_equal_vectors(diary):
    weak = diary.upsert_conversation_summary('2026-01-01', 'quasar and many ordinary daily notes')
    strong = diary.upsert_conversation_summary('2026-01-02', 'quasar quasar quasar')
    for day in range(3, 25):
        diary.upsert_conversation_summary(f'2026-01-{day:02}', 'Ordinary daily notes')
    for sid in (weak, strong):
        diary.upsert_summary_embedding(sid, [1., 0.], model="controlled")
    assert diary.search_hybrid('quasar', '[1, 0]', model="controlled")[0]['id'] == strong


def test_keyword_only_candidate_and_semantic_only_candidate_are_retained(diary):
    keyword = diary.upsert_conversation_summary('2026-01-01', 'quasar')
    semantic = diary.upsert_conversation_summary('2026-01-02', 'distant star')
    diary.upsert_summary_embedding(semantic, [1., 0.], model="controlled")
    results = diary.search_hybrid('quasar', '[1, 0]', model="controlled")
    assert {row['id'] for row in results} == {keyword, semantic}
    assert len(diary.search_hybrid('quasar', '[1, 0]', top_k=1, model="controlled")) == 1


def test_no_embeddings_preserves_fts_order(diary):
    diary.upsert_conversation_summary('2026-01-01', 'quasar and ordinary daily notes')
    diary.upsert_conversation_summary('2026-01-02', 'quasar quasar quasar')
    lexical = diary.search_hybrid('quasar', None)
    hybrid = diary.search_hybrid('quasar', '[1, 0]', model="controlled")
    assert [r['id'] for r in hybrid] == [r['id'] for r in lexical]


def test_sqlite_vss_keyword_ranking(tmp_path):
    pytest.importorskip('sqlite_vss')
    # Isolate the extension's bundled Faiss from the Python Faiss shared library.
    result = subprocess.run([sys.executable, '-c', textwrap.dedent('''
        import json, sys, sqlite_vss
        from jarvis.memory.db import Database
        diary = Database(sys.argv[1])
        diary.conn.enable_load_extension(True)
        sqlite_vss.load(diary.conn)
        diary.is_vss_enabled = True
        diary._init_schema()
        missing = diary.upsert_conversation_summary('2026-01-01', 'Ordinary notes')
        hit = diary.upsert_conversation_summary('2026-01-02', 'quasar quasar quasar')
        for day in range(3, 25):
            diary.upsert_conversation_summary(f'2026-01-{day:02}', 'Ordinary notes')
        vector = [1.] + [0.] * 767
        for sid in (missing, hit):
            diary.upsert_summary_embedding(sid, vector, model="controlled")
        assert diary.search_hybrid('quasar', json.dumps(vector), model="controlled")[0]['id'] == hit
        diary.close()
    '''), str(tmp_path / 'vss.db')], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_explicit_or_is_an_operator_and_other_tokens_are_literal(diary):
    sid = diary.upsert_conversation_summary("2026-01-01", "python")
    diary.upsert_conversation_summary("2026-01-02", "or")
    assert [r["id"] for r in diary.search_hybrid("python OR cooking", None)] == [sid]
    assert diary.search_hybrid("OR", None)[0]["id"] != sid
