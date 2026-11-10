"""A path a model copies from a redacted tool result (a long code in a file name shown as a redaction
placeholder) still reaches the one real item it names, and only that item."""
import sys

import pytest

from jarvis.utils.redact import redact

CODE = 'f47b7c548c9e381b100e4b5da364dc40'
BOOK = f'Fox and McDonald’s Fluid Mechanics -- Wiley -- {CODE} -- Anna’s Archive.pdf'


def as_the_model_sees_it(path) -> str:
    shown = redact(str(path))
    assert CODE not in shown, 'the code must stay hidden from the model'
    return shown


@pytest.fixture
def book(tmp_path):
    folder = tmp_path / 'Textbooks'
    folder.mkdir()
    path = folder / BOOK
    path.write_bytes(b'%PDF-1.4')
    return path


def test_the_shared_matcher_finds_the_item_behind_a_redacted_code(book):
    from jarvis.platform.path_match import existing_variant
    assert existing_variant(as_the_model_sees_it(book)) == book


def test_a_redacted_code_with_retyped_apostrophes_still_matches(book):
    from jarvis.platform.path_match import existing_variant
    retyped = as_the_model_sees_it(book).replace('’', "'")
    assert existing_variant(retyped) == book


def test_two_items_that_differ_only_in_the_hidden_code_are_never_guessed(book):
    from jarvis.platform.path_match import existing_variant
    (book.parent / BOOK.replace(CODE, 'a' * 32)).write_bytes(b'%PDF-1.4')
    assert existing_variant(as_the_model_sees_it(book)) is None


def test_a_placeholder_never_matches_text_redaction_would_have_left_alone(book):
    from jarvis.platform.path_match import existing_variant
    (book.parent / 'notes -- short -- x.pdf').write_bytes(b'x')
    assert existing_variant(str(book.parent / 'notes -- [REDACTED_HEX] -- x.pdf')) is None


def test_the_rest_of_the_name_must_still_match(book):
    from jarvis.platform.path_match import existing_variant
    wrong = as_the_model_sees_it(book).replace('Fluid', 'Solid')
    assert existing_variant(wrong) is None


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows file opening')
def test_open_path_opens_the_real_file(book, monkeypatch):
    from jarvis.platform.windows import files
    opened = []
    monkeypatch.setattr(files, '_shell_open', opened.append)
    files.open_path(as_the_model_sees_it(book))
    assert opened == [str(book.resolve())]


def test_local_files_reads_the_real_file(book, monkeypatch):
    from jarvis.tools.builtin import local_files
    monkeypatch.setattr(local_files, '_home', lambda: book.parent.parent.resolve())
    assert local_files.resolve_path(as_the_model_sees_it(book)) == book.resolve()


def test_local_files_leaves_a_new_destination_as_written(book):
    from jarvis.tools.builtin import local_files
    new = book.parent / 'Copy of notes.pdf'
    assert local_files.resolve_path(str(new)) == new.resolve()
