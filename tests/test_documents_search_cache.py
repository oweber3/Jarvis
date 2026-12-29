"""Document search keeps its vectors in memory between searches without ever answering from stale ones."""
import numpy as np
import pytest

from jarvis.documents.store import DocumentStore


@pytest.fixture
def store(tmp_path):
    made = DocumentStore(str(tmp_path / 'index.db'))
    made.set_model('m')
    made.replace_file('a.txt', 1, 1, [(None, 'alpha', [1.0, 0.0]), (None, 'between', [1.0, 1.0])])
    made.replace_file('b.txt', 1, 1, [(None, 'beta', [0.0, 1.0])])
    yield made
    made.close()


def texts(store, vector, limit=5):
    return [hit.text for hit in store.search(vector, limit)]


def vector_reads(store):
    seen = []
    store.conn.set_trace_callback(lambda sql: seen.append(sql) if 'vector' in sql.casefold() else None)
    return seen


def test_a_repeated_search_reads_no_vectors_from_disk(store):
    first = texts(store, [1.0, 0.1])
    reads = vector_reads(store)
    assert texts(store, [1.0, 0.1]) == first and reads == []


def test_added_changed_and_removed_files_show_at_once(store):
    texts(store, [1.0, 0.0])
    store.replace_file('c.txt', 1, 1, [(None, 'gamma', [1.0, 0.01])])
    assert 'gamma' in texts(store, [1.0, 0.0])
    store.replace_file('a.txt', 2, 1, [(None, 'rewritten', [1.0, 0.0])])
    assert 'alpha' not in texts(store, [1.0, 0.0]) and 'rewritten' in texts(store, [1.0, 0.0])
    store.remove_file('c.txt')
    assert 'gamma' not in texts(store, [1.0, 0.0])


@pytest.mark.parametrize('action', ['delete_all', 'clear_passages'])
def test_a_deletion_by_another_connection_shows_at_once(store, tmp_path, action):
    assert texts(store, [1.0, 0.0])
    other = DocumentStore(str(tmp_path / 'index.db'))
    getattr(other, action)()
    other.close()
    assert texts(store, [1.0, 0.0]) == []


def test_unrelated_writes_to_the_shared_database_keep_the_vectors_loaded(store, tmp_path):
    import sqlite3
    texts(store, [1.0, 0.0])
    other = sqlite3.connect(str(tmp_path / 'index.db'))
    other.execute('CREATE TABLE diary(x)')
    other.commit()
    other.close()
    reads = vector_reads(store)
    texts(store, [1.0, 0.0])
    assert reads == []


def test_the_vectors_are_released_once_unused_and_loaded_again(store):
    before = texts(store, [1.0, 0.0])
    assert store.release_vectors(idle_sec=3600) is False
    assert store.release_vectors(idle_sec=0) is True
    assert store.release_vectors(idle_sec=0) is False
    assert texts(store, [1.0, 0.0]) == before


def test_vectors_of_another_length_are_ignored(store):
    store.replace_file('old.txt', 1, 1, [(None, 'old model', [1.0, 0.0, 0.0])])
    assert 'old model' not in texts(store, [1.0, 0.0])
    assert texts(store, [1.0, 0.0, 0.0]) == ['old model']


def test_one_long_file_cannot_hide_all_other_matches(store):
    store.replace_file('long.txt', 1, 1, [(None, 'first', [1.0, 0.0])] * 40)
    hits = store.search([1.0, 0.0], limit=5)
    assert sorted(h.path for h in hits) == ['a.txt', 'a.txt', 'b.txt', 'long.txt', 'long.txt']


def test_the_ranking_is_exact(tmp_path):
    rng = np.random.default_rng(1)
    vectors = rng.standard_normal((400, 16)).astype(np.float32)
    big = DocumentStore(str(tmp_path / 'big.db'))
    big.set_model('m')
    for index in range(0, 400, 2):
        big.replace_file(f'{index}', 1, 1, [(None, str(index), vectors[index]), (None, str(index + 1), vectors[index + 1])])
    query = rng.standard_normal(16).astype(np.float32)
    scores = (vectors @ query) / (np.linalg.norm(vectors, axis=1) * np.linalg.norm(query))
    expected = [str(i) for i in np.argsort(-scores)[:6]]
    assert texts(big, query, 6) == expected and texts(big, query, 6) == expected
    big.close()
