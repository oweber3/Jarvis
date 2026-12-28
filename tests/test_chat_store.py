"""Web chat storage: projects, chats and messages in the Jarvis database file.

Behaviour only: what the owner sees when creating, grouping, renaming, moving and deleting chats.
See ``webchat/webchat.spec.md``.
"""
import sqlite3

import pytest

from jarvis.memory.chat_store import ANY_PROJECT, TITLE_MAX_CHARS, UNFILED, ChatStore


@pytest.fixture
def store(tmp_path):
    s = ChatStore(str(tmp_path / "jarvis.db"))
    yield s
    s.close()


def titles(chats):
    return [c.title for c in chats]


class TestProjects:
    def test_created_projects_are_listed_in_creation_order(self, store):
        store.create_project("Homework")
        store.create_project("Garden")
        assert [p.name for p in store.list_projects()] == ["Homework", "Garden"]

    def test_names_are_trimmed_and_must_not_be_empty(self, store):
        assert store.create_project("  Home  ").name == "Home"
        with pytest.raises(ValueError):
            store.create_project("   ")

    def test_rename(self, store):
        project = store.create_project("Old")
        assert store.rename_project(project.id, "New") is True
        assert store.list_projects()[0].name == "New"

    def test_renaming_or_deleting_an_unknown_project_reports_false(self, store):
        assert store.rename_project("nope", "x") is False
        assert store.delete_project("nope") is False

    def test_deleting_a_project_keeps_its_chats_as_unfiled(self, store):
        project = store.create_project("Work")
        chat = store.create_chat(project_id=project.id)
        assert store.delete_project(project.id) is True
        assert store.get_chat(chat.id).project_id is None
        assert store.list_projects() == []


class TestChats:
    def test_a_new_chat_is_unfiled_and_untitled(self, store):
        chat = store.create_chat()
        assert chat.project_id is None and chat.title == ""
        assert store.get_chat(chat.id) == chat

    def test_creating_a_chat_in_an_unknown_project_is_refused(self, store):
        with pytest.raises(ValueError):
            store.create_chat(project_id="nope")

    def test_lists_per_project_unfiled_and_all_newest_first(self, store):
        work = store.create_project("Work")
        first = store.create_chat(project_id=work.id, title="a")
        store.create_chat(title="b")
        third = store.create_chat(project_id=work.id, title="c")
        assert titles(store.list_chats(work.id)) == ["c", "a"]
        assert titles(store.list_chats(UNFILED)) == ["b"]
        assert sorted(titles(store.list_chats(ANY_PROJECT))) == ["a", "b", "c"]
        assert {first.id, third.id} == {c.id for c in store.list_chats(work.id)}

    def test_activity_moves_a_chat_to_the_top(self, store):
        old = store.create_chat(title="old")
        store.create_chat(title="newer")
        store.append_message(old.id, "user", "hello", ts=2_000_000_000.0)
        assert store.list_chats(ANY_PROJECT)[0].id == old.id

    def test_rename_and_move(self, store):
        project = store.create_project("Work")
        chat = store.create_chat()
        assert store.rename_chat(chat.id, "  Plans  ") is True
        assert store.move_chat(chat.id, project.id) is True
        moved = store.get_chat(chat.id)
        assert (moved.title, moved.project_id) == ("Plans", project.id)
        assert store.move_chat(chat.id, None) is True
        assert store.get_chat(chat.id).project_id is None

    def test_moving_into_an_unknown_project_changes_nothing(self, store):
        chat = store.create_chat()
        assert store.move_chat(chat.id, "nope") is False
        assert store.get_chat(chat.id).project_id is None

    def test_delete_removes_the_chat_and_its_messages(self, store, tmp_path):
        chat = store.create_chat()
        store.append_message(chat.id, "user", "secret plans", ts=1.0)
        assert store.delete_chat(chat.id) is True
        assert store.get_chat(chat.id) is None
        assert store.messages(chat.id) == []
        with sqlite3.connect(str(tmp_path / "jarvis.db")) as raw:
            assert raw.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0] == 0

    def test_remembers_the_mode_and_model_a_chat_last_used(self, store):
        chat = store.create_chat()
        store.set_last_model(chat.id, "claude", "")
        store.set_last_model(chat.id, "local", "gemma4:12b")
        found = store.get_chat(chat.id)
        assert (found.last_mode, found.last_model) == ("local", "gemma4:12b")


class TestMessages:
    def test_messages_come_back_in_order(self, store):
        chat = store.create_chat()
        store.append_message(chat.id, "user", "hi", ts=1.0)
        store.append_message(chat.id, "assistant", "hello", ts=2.0, source="voice")
        got = store.messages(chat.id)
        assert [(m.role, m.content, m.source) for m in got] == [
            ("user", "hi", "typed"), ("assistant", "hello", "voice")]

    def test_only_messages_after_an_id_can_be_asked_for(self, store):
        chat = store.create_chat()
        first = store.append_message(chat.id, "user", "one", ts=1.0)
        store.append_message(chat.id, "assistant", "two", ts=2.0)
        assert [m.content for m in store.messages(chat.id, after_id=first.id)] == ["two"]

    def test_last_messages_keeps_the_newest_in_order(self, store):
        chat = store.create_chat()
        for i in range(5):
            store.append_message(chat.id, "user", f"m{i}", ts=float(i))
        assert [m.content for m in store.last_messages(chat.id, 3)] == ["m2", "m3", "m4"]

    def test_private_turns_stay_marked_private(self, store):
        chat = store.create_chat()
        store.append_message(chat.id, "assistant", "you used Code for 2h", ts=1.0, private=True)
        store.append_message(chat.id, "user", "hi", ts=2.0)
        assert [m.private for m in store.messages(chat.id)] == [True, False]

    def test_unknown_roles_and_chats_are_refused(self, store):
        chat = store.create_chat()
        with pytest.raises(ValueError):
            store.append_message(chat.id, "system", "x", ts=1.0)
        with pytest.raises(ValueError):
            store.append_message("nope", "user", "x", ts=1.0)

    def test_the_first_user_message_titles_an_untitled_chat(self, store):
        chat = store.create_chat()
        store.append_message(chat.id, "user", "  What   is\nthe weather like today?  ", ts=1.0)
        store.append_message(chat.id, "user", "and tomorrow?", ts=2.0)
        assert store.get_chat(chat.id).title == "What is the weather like today?"

    def test_a_long_first_message_gives_a_bounded_title(self, store):
        chat = store.create_chat()
        store.append_message(chat.id, "user", "x" * 500, ts=1.0)
        assert len(store.get_chat(chat.id).title) <= TITLE_MAX_CHARS

    def test_an_owner_chosen_title_is_not_overwritten(self, store):
        chat = store.create_chat(title="Mine")
        store.append_message(chat.id, "user", "hello", ts=1.0)
        assert store.get_chat(chat.id).title == "Mine"

    def test_a_reply_alone_does_not_title_a_chat(self, store):
        chat = store.create_chat()
        store.append_message(chat.id, "assistant", "Good morning", ts=1.0)
        assert store.get_chat(chat.id).title == ""


class TestPages:
    """A long chat is read a page at a time: the newest messages first, then earlier ones, or the stretch
    around a message a search found."""

    @staticmethod
    def chat_of(store, count):
        chat = store.create_chat()
        ids = [store.append_message(chat.id, "user", f"m{i}", ts=float(i)).id for i in range(count)]
        return chat, ids

    def test_the_newest_page_comes_back_oldest_first_and_says_more_is_earlier(self, store):
        chat, _ = self.chat_of(store, 10)
        page = store.messages_page(chat.id, limit=4)
        assert [m.content for m in page.messages] == ["m6", "m7", "m8", "m9"]
        assert (page.has_earlier, page.has_later) == (True, False)

    def test_a_page_before_a_message_ends_just_before_it(self, store):
        chat, ids = self.chat_of(store, 10)
        page = store.messages_page(chat.id, limit=4, before=ids[6])
        assert [m.content for m in page.messages] == ["m2", "m3", "m4", "m5"]
        assert (page.has_earlier, page.has_later) == (True, True)

    def test_the_first_page_says_nothing_is_earlier(self, store):
        chat, ids = self.chat_of(store, 10)
        page = store.messages_page(chat.id, limit=4, before=ids[3])
        assert [m.content for m in page.messages] == ["m0", "m1", "m2"]
        assert page.has_earlier is False

    def test_a_page_around_a_message_holds_it_with_its_neighbours(self, store):
        chat, ids = self.chat_of(store, 20)
        page = store.messages_page(chat.id, limit=6, around=ids[10])
        assert [m.content for m in page.messages] == ["m7", "m8", "m9", "m10", "m11", "m12"]
        assert (page.has_earlier, page.has_later) == (True, True)

    def test_a_page_around_a_message_near_an_end_is_filled_from_the_other_side(self, store):
        chat, ids = self.chat_of(store, 20)
        newest = store.messages_page(chat.id, limit=6, around=ids[18])
        assert [m.content for m in newest.messages] == ["m14", "m15", "m16", "m17", "m18", "m19"]
        assert newest.has_later is False
        oldest = store.messages_page(chat.id, limit=6, around=ids[1])
        assert [m.content for m in oldest.messages] == ["m0", "m1", "m2", "m3", "m4", "m5"]
        assert oldest.has_earlier is False

    def test_a_short_chat_is_one_page(self, store):
        chat, _ = self.chat_of(store, 3)
        page = store.messages_page(chat.id, limit=50)
        assert [m.content for m in page.messages] == ["m0", "m1", "m2"]
        assert (page.has_earlier, page.has_later) == (False, False)

    def test_pages_never_mix_chats(self, store):
        chat, ids = self.chat_of(store, 5)
        other = store.create_chat()
        store.append_message(other.id, "user", "elsewhere", ts=99.0)
        page = store.messages_page(chat.id, limit=50, around=ids[2])
        assert "elsewhere" not in [m.content for m in page.messages]
        assert page.has_later is False


class TestTakingMessagesBack:
    def test_a_message_and_everything_after_it_can_be_removed(self, store):
        chat = store.create_chat()
        ids = [store.append_message(chat.id, "user", f"m{i}", ts=float(i)).id for i in range(5)]
        other = store.create_chat()
        store.append_message(other.id, "user", "elsewhere", ts=9.0)
        assert store.delete_messages_from(chat.id, ids[2]) == 3
        assert [m.content for m in store.messages(chat.id)] == ["m0", "m1"]
        assert [m.content for m in store.messages(other.id)] == ["elsewhere"]

    def test_new_messages_after_a_removal_are_newer_than_any_removed(self, store):
        chat = store.create_chat()
        removed = store.append_message(chat.id, "user", "gone", ts=1.0)
        store.delete_messages_from(chat.id, removed.id)
        assert store.append_message(chat.id, "user", "new", ts=2.0).id > removed.id

    def test_taking_back_the_first_message_takes_the_title_it_gave_the_chat(self, store):
        chat = store.create_chat()
        first = store.append_message(chat.id, "user", "Plan the trip to Lisbon", ts=1.0)
        store.append_message(chat.id, "assistant", "Sure.", ts=2.0)
        store.delete_messages_from(chat.id, first.id)
        assert store.get_chat(chat.id).title == ""
        store.append_message(chat.id, "user", "Plan the trip to Porto", ts=3.0)
        assert store.get_chat(chat.id).title == "Plan the trip to Porto"

    def test_a_title_the_owner_chose_stays(self, store):
        chat = store.create_chat()
        first = store.append_message(chat.id, "user", "Plan the trip to Lisbon", ts=1.0)
        store.rename_chat(chat.id, "Holidays")
        store.delete_messages_from(chat.id, first.id)
        assert store.get_chat(chat.id).title == "Holidays"

    def test_taking_back_later_messages_keeps_the_title(self, store):
        chat = store.create_chat()
        store.append_message(chat.id, "user", "Plan the trip to Lisbon", ts=1.0)
        second = store.append_message(chat.id, "user", "and the flights", ts=2.0)
        store.delete_messages_from(chat.id, second.id)
        assert store.get_chat(chat.id).title == "Plan the trip to Lisbon"

    def test_a_removal_that_cannot_be_saved_removes_nothing(self, store):
        chat = store.create_chat()
        ids = [store.append_message(chat.id, "user", f"m{i}", ts=float(i)).id for i in range(3)]
        real = store.conn

        class CommitFails:
            def __init__(self, conn):
                self._conn = conn

            def execute(self, *args):
                return self._conn.execute(*args)

            def commit(self):
                raise sqlite3.OperationalError("disk I/O error")

            def rollback(self):
                self._conn.rollback()

        store.conn = CommitFails(real)
        try:
            with pytest.raises(sqlite3.OperationalError):
                store.delete_messages_from(chat.id, ids[0])
        finally:
            store.conn = real
        assert [m.id for m in store.messages(chat.id)] == ids
        assert store.get_chat(chat.id).title == "m0"


class TestState:
    def test_the_open_chat_is_remembered_across_restarts(self, tmp_path):
        path = str(tmp_path / "jarvis.db")
        first = ChatStore(path)
        chat = first.create_chat()
        first.set_active_chat_id(chat.id)
        first.close()
        second = ChatStore(path)
        try:
            assert second.get_active_chat_id() == chat.id
            assert second.get_chat(chat.id) is not None
        finally:
            second.close()

    def test_a_deleted_chat_is_no_longer_the_open_one(self, store):
        chat = store.create_chat()
        store.set_active_chat_id(chat.id)
        store.delete_chat(chat.id)
        assert store.get_active_chat_id() is None

    def test_delete_all_clears_every_project_chat_and_message(self, store):
        project = store.create_project("Work")
        chat = store.create_chat(project_id=project.id)
        store.append_message(chat.id, "user", "hi", ts=1.0)
        store.set_active_chat_id(chat.id)
        store.delete_all()
        assert store.list_projects() == [] and store.list_chats(ANY_PROJECT) == []
        assert store.get_active_chat_id() is None


class TestSharedDatabaseFile:
    def test_works_beside_the_main_database_without_touching_its_tables(self, tmp_path):
        from jarvis.memory.db import Database
        path = str(tmp_path / "jarvis.db")
        db = Database(path, sqlite_vss_path=None)
        store = ChatStore(path)
        try:
            chat = store.create_chat(title="x")
            store.append_message(chat.id, "user", "hi", ts=1.0)
            assert db.get_all_conversation_summaries() == []
        finally:
            store.close()
            db.close()


class TestPinned:
    def test_chats_are_not_pinned_until_pinned(self, store):
        chat = store.create_chat()
        assert chat.pinned is False
        assert store.set_pinned(chat.id, True) is True
        assert store.get_chat(chat.id).pinned is True
        assert store.set_pinned(chat.id, False) is True
        assert store.get_chat(chat.id).pinned is False

    def test_pinning_an_unknown_chat_reports_false(self, store):
        assert store.set_pinned("nope", True) is False

    def test_pinning_does_not_change_when_the_chat_was_last_active(self, store):
        chat = store.create_chat()
        before = store.get_chat(chat.id).updated_at
        store.set_pinned(chat.id, True)
        assert store.get_chat(chat.id).updated_at == before

    def test_missing_chat_preferences_take_defaults_and_changes_survive_reopening(self, tmp_path):
        path = str(tmp_path / "old.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE chat_projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, position INTEGER NOT NULL,"
            " created_at REAL NOT NULL);"
            "CREATE TABLE chats (id TEXT PRIMARY KEY, project_id TEXT, title TEXT NOT NULL DEFAULT '',"
            " created_at REAL NOT NULL, updated_at REAL NOT NULL, last_mode TEXT NOT NULL DEFAULT '',"
            " last_model TEXT NOT NULL DEFAULT '');"
            "INSERT INTO chats(id, title, created_at, updated_at) VALUES ('old', 'Old chat', 1, 2);")
        conn.commit()
        conn.close()
        migrated = ChatStore(path)
        try:
            chat = migrated.get_chat("old")
            assert chat.title == "Old chat" and chat.pinned is False
            assert chat.voice_joins is True
            migrated.set_voice_joins("old", False)
            assert migrated.set_pinned("old", True) is True
        finally:
            migrated.close()
        reopened = ChatStore(path)  # a second start must not try to add the column again
        try:
            assert reopened.get_chat("old").pinned is True
            assert reopened.get_chat("old").voice_joins is False
        finally:
            reopened.close()


class TestSearch:
    def fill(self, store, title, *texts, ts=1.0):
        chat = store.create_chat(title=title)
        for i, text in enumerate(texts):
            store.append_message(chat.id, "user" if i % 2 == 0 else "assistant", text, ts=ts + i)
        return chat

    def test_finds_chats_by_message_text_ignoring_case(self, store):
        trains = self.fill(store, "Trips", "Which train goes to Leeds?", "The 9:15 train.")
        self.fill(store, "Food", "What is for dinner?")
        hits = store.search_messages("LEEDS")
        assert [h.chat_id for h in hits] == [trains.id]
        assert "Leeds" in hits[0].snippet

    def test_case_folding_is_not_limited_to_ascii(self, store):
        chat = self.fill(store, "Wetter", "Wie ist das Wetter in Düsseldorf?")
        assert [h.chat_id for h in store.search_messages("DÜSSELDORF")] == [chat.id]

    def test_one_hit_per_chat_pointing_at_its_newest_match(self, store):
        chat = self.fill(store, "Pets", "my cat is grey", "nice cat", "the cat sat")
        hits = store.search_messages("cat")
        assert len(hits) == 1
        assert hits[0].message_id == store.messages(chat.id)[-1].id

    def test_most_recently_active_chats_come_first(self, store):
        older = self.fill(store, "A", "needle here", ts=100.0)
        newer = self.fill(store, "B", "another needle", ts=200.0)
        assert [h.chat_id for h in store.search_messages("needle")] == [newer.id, older.id]

    def test_results_are_bounded(self, store):
        for i in range(8):
            self.fill(store, f"c{i}", "needle", ts=float(i))
        assert len(store.search_messages("needle", limit=3)) == 3

    def test_wildcards_and_quotes_in_the_query_are_plain_text(self, store):
        chat = self.fill(store, "Maths", "50% of 20 is 10", "it's 'fine'")
        self.fill(store, "Other", "500 things")
        assert [h.chat_id for h in store.search_messages("50%")] == [chat.id]
        assert store.search_messages("_") == []
        assert [h.chat_id for h in store.search_messages("it's 'fine'")] == [chat.id]
        assert store.search_messages("x'; DROP TABLE chats; --") == []
        assert store.get_chat(chat.id) is not None

    def test_a_blank_query_finds_nothing(self, store):
        self.fill(store, "A", "text")
        assert store.search_messages("   ") == []

    def test_a_long_snippet_is_trimmed_around_the_match(self, store):
        text = "word " * 200 + "needle" + " word" * 200
        self.fill(store, "Long", text)
        snippet = store.search_messages("needle")[0].snippet
        assert "needle" in snippet and len(snippet) < 200
        assert snippet.startswith("…") and snippet.endswith("…")

    def test_deleted_chats_are_not_found(self, store):
        chat = self.fill(store, "Gone", "needle")
        store.delete_chat(chat.id)
        assert store.search_messages("needle") == []


class TestAttachmentMarkers:
    """A message records that something was attached (kind and size), never what it was."""

    def test_a_message_remembers_the_kind_and_size_of_what_was_attached(self, store):
        chat = store.create_chat()
        store.append_message(chat.id, "user", "look", ts=1.0,
                             attachments=[{"kind": "image", "size": 2048}, {"kind": "text", "size": 12}])
        store.append_message(chat.id, "assistant", "ok", ts=2.0)
        first, second = store.messages(chat.id)
        assert first.attachments == ({"kind": "image", "size": 2048}, {"kind": "text", "size": 12})
        assert second.attachments == ()

    def test_only_kind_and_size_are_stored_whatever_else_is_passed(self, store, tmp_path):
        chat = store.create_chat()
        store.append_message(chat.id, "user", "look", ts=1.0,
                             attachments=[{"kind": "text", "size": 5, "text": "SECRETWORDS", "name": "C:/x.txt"}])
        store.close()
        assert b"SECRETWORDS" not in (tmp_path / "jarvis.db").read_bytes()
        assert b"x.txt" not in (tmp_path / "jarvis.db").read_bytes()

    def test_unknown_kinds_and_bad_sizes_are_refused(self, store):
        chat = store.create_chat()
        with pytest.raises(ValueError):
            store.append_message(chat.id, "user", "x", ts=1.0, attachments=[{"kind": "video", "size": 1}])
        with pytest.raises(ValueError):
            store.append_message(chat.id, "user", "x", ts=1.0, attachments=[{"kind": "image", "size": -1}])

    def test_a_database_from_before_attachments_gains_the_column_and_keeps_its_messages(self, tmp_path):
        path = str(tmp_path / "old.db")
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE chats (id TEXT PRIMARY KEY, project_id TEXT, title TEXT NOT NULL DEFAULT '',
              created_at REAL NOT NULL, updated_at REAL NOT NULL, last_mode TEXT NOT NULL DEFAULT '',
              last_model TEXT NOT NULL DEFAULT '');
            CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL,
              role TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL, source TEXT NOT NULL DEFAULT 'typed',
              private INTEGER NOT NULL DEFAULT 0);
            INSERT INTO chats(id, title, created_at, updated_at) VALUES ('abc', 't', 1, 1);
            INSERT INTO chat_messages(chat_id, role, content, ts) VALUES ('abc', 'user', 'old message', 1);
        """)
        old.commit()
        old.close()
        reopened = ChatStore(path)
        try:
            [message] = reopened.messages("abc")
            assert message.content == "old message" and message.attachments == ()
            reopened.append_message("abc", "user", "new", ts=2.0, attachments=[{"kind": "image", "size": 3}])
            assert reopened.messages("abc")[-1].attachments == ({"kind": "image", "size": 3},)
        finally:
            reopened.close()
