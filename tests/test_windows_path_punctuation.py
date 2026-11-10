"""A retyped path whose quotes, apostrophes or dashes differ only in form still opens the one item it names."""
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows file opening')


@pytest.fixture
def files():
    from jarvis.platform.windows import files as module
    return module


def test_straight_apostrophe_opens_the_file_saved_with_a_curly_one(tmp_path, files, monkeypatch):
    folder = tmp_path / 'Spring 2026'
    folder.mkdir()
    book = folder / 'Fox and McDonald’s Fluid Mechanics -- Anna’s Archive.pdf'
    book.write_bytes(b'%PDF-1.4')
    opened = []
    monkeypatch.setattr(files, '_shell_open', opened.append)

    result = files.open_path(str(folder / "Fox and McDonald's Fluid Mechanics -- Anna's Archive.pdf"))

    assert opened == [str(book.resolve())]
    assert result['target'] == str(book.resolve())


def test_curly_quotes_and_dashes_in_the_request_match_plain_ones_on_disk(tmp_path, files):
    folder = tmp_path / 'Notes - Draft'
    folder.mkdir()
    note = folder / "Owner's “guide”.txt"
    note.write_text('x', encoding='utf-8')

    path, kind, _source = files.resolve_path(str(tmp_path / 'Notes – Draft' / 'Owner’s ”guide“.txt'))

    assert path == note.resolve()
    assert kind == 'file'


def test_two_items_that_differ_only_in_punctuation_are_never_guessed(tmp_path, files):
    (tmp_path / "Owner's guide.txt").write_text('a', encoding='utf-8')
    (tmp_path / 'Owner’s guide.txt').write_text('b', encoding='utf-8')

    with pytest.raises(FileNotFoundError):
        files.resolve_path(str(tmp_path / 'Owner‛s guide.txt'))


def test_a_name_that_differs_in_letters_is_still_not_found(tmp_path, files):
    (tmp_path / 'Owner’s guide.txt').write_text('a', encoding='utf-8')

    with pytest.raises(FileNotFoundError):
        files.resolve_path(str(tmp_path / "Owners' guides.txt"))


@pytest.mark.parametrize('on_disk,asked', [
    ('report².pdf', 'report2.pdf'),
    ('Straße notes.txt', 'strasse notes.txt'),
    ('ﬁnal plan.txt', 'final plan.txt'),
    ('ｍemo.txt', 'memo.txt'),
])
def test_letters_and_digits_are_never_folded(tmp_path, files, on_disk, asked):
    (tmp_path / on_disk).write_text('a', encoding='utf-8')

    with pytest.raises(FileNotFoundError):
        files.resolve_path(str(tmp_path / asked))


def test_an_executable_reached_through_punctuation_folding_is_still_refused(tmp_path, files):
    (tmp_path / 'Bob’s tool.exe').write_bytes(b'MZ')

    with pytest.raises(ValueError):
        files.resolve_path(str(tmp_path / "Bob's tool.exe"))
