"""A home turn stays out of the diary but its reply is shown in the console log; other private sources stay hidden."""
import pytest

from jarvis import daemon
from jarvis.memory import activity_log as al
from jarvis.memory.conversation import DialogueMemory
from jarvis.reply import engine
from jarvis.tools.confirmation import withheld_text

REPLY = "Bedroom light dimmed to 30 percent."


@pytest.fixture(autouse=True)
def clean_flag():
    al.consume_turn_private()
    yield
    al.consume_turn_private()


@pytest.fixture
def memory():
    return DialogueMemory(inactivity_timeout=300.0)


@pytest.mark.unit
class TestHomeReplyInConsole:
    def test_a_home_reply_is_printed(self, memory, capsys):
        al.mark_turn_private("homeControl")
        engine._deliver_reply(REPLY, "dim my bedroom light", None, None, memory, False)
        assert REPLY in capsys.readouterr().out

    def test_a_home_turn_still_stays_out_of_the_diary(self, memory):
        al.mark_turn_private("homeControl")
        engine._deliver_reply(REPLY, "dim my bedroom light", None, None, memory, True)
        assert memory.get_pending_chunks() == []
        assert memory.get_recent_messages()[-1]["content"] == REPLY

    def test_a_home_turn_that_also_read_email_is_withheld(self, memory, capsys):
        al.mark_turn_private("homeControl", "email")
        engine._deliver_reply(REPLY, "dim the light and read my mail", None, None, memory, False)
        assert REPLY not in capsys.readouterr().out

    def test_a_confirmed_home_result_is_shown(self):
        assert withheld_text(REPLY, frozenset({"homeControl"})) == REPLY
        assert withheld_text(REPLY, frozenset({"calendar"})) != REPLY

    def test_a_home_announcement_is_shown(self, capsys, monkeypatch):
        monkeypatch.setattr(daemon, "_global_dialogue_memory", None)
        daemon.deliver_announcement(REPLY, private_sources={"homeControl"})
        assert REPLY in capsys.readouterr().out
