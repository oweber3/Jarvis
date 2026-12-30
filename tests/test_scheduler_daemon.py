"""Announcements reach every output: spoken through the listener's reply path, shown in chat, remembered."""
import json

from jarvis import daemon


class FakeListener:
    def __init__(self):
        self.spoken = []

    def speak_announcement(self, text):
        self.spoken.append(text)


class FakeMemory:
    def __init__(self):
        self.messages = []

    def add_message(self, role, text, **kwargs):
        self.messages.append((role, text))


def _quiet_outputs(monkeypatch, memory):
    monkeypatch.setattr(daemon, "_global_voice_listener", None)
    monkeypatch.setattr(daemon, "_global_dialogue_memory", memory)
    monkeypatch.setattr(daemon, "_global_tts_engine", None)
    monkeypatch.setattr(daemon, "_stdin_ipc_enabled", lambda: False)


def test_a_private_announcement_stays_out_of_the_diary_and_the_console_log(monkeypatch, capsys):
    from jarvis.memory.conversation import DialogueMemory
    memory = DialogueMemory()
    _quiet_outputs(monkeypatch, memory)
    daemon.deliver_announcement("The dentist is at nine.", private_sources={"calendar"})
    [turn] = memory.messages_after(0)
    assert turn.content == "The dentist is at nine."
    assert turn.private and turn.private_sources == frozenset({"calendar"})  # the web chat stores it private
    assert memory.get_pending_chunks() == []
    out = capsys.readouterr().out
    assert "dentist" not in out and "🔒" in out


def test_a_private_announcement_reaches_a_cloud_mode_only_while_its_source_is_shared(monkeypatch):
    from jarvis.bridge.adapter import build_dialogue_context
    from jarvis.bridge.settings import BridgeSettings
    from jarvis.memory.conversation import DialogueMemory
    memory = DialogueMemory()
    _quiet_outputs(monkeypatch, memory)
    daemon.deliver_announcement("The dentist is at nine.", private_sources={"calendar"})
    daemon.deliver_announcement("Your pasta timer is done.")
    kept_local = build_dialogue_context(memory, BridgeSettings(shared_private_sources=frozenset({"email"})))
    assert [m["content"] for m in kept_local] == ["Your pasta timer is done."]
    shared = build_dialogue_context(memory, BridgeSettings(shared_private_sources=frozenset({"calendar"})))
    assert [m["content"] for m in shared] == ["The dentist is at nine.", "Your pasta timer is done."]


def test_reminder_content_is_only_sent_to_modes_allowed_to_read_it(monkeypatch, tmp_path):
    from jarvis.bridge.adapter import build_dialogue_context
    from jarvis.bridge.settings import BridgeSettings
    from jarvis.memory.conversation import DialogueMemory
    from scheduler_fakes import FakeClock, make_service

    memory = DialogueMemory()
    _quiet_outputs(monkeypatch, memory)
    clock = FakeClock(1800000000)
    service = make_service(tmp_path, clock, daemon.deliver_announcement)
    try:
        service.add_reminder(clock() - 180, "missed label", "en")
        service.add_reminder(clock() + 10, "due label", "en")
        service.start(thread=False)
        clock.advance(10)
        service.tick()
        assert len(build_dialogue_context(memory, BridgeSettings())) == 2
        assert build_dialogue_context(memory, BridgeSettings(share_lists_reminders=False)) == []
        assert memory.get_pending_chunks() == []
    finally:
        service.stop()


def test_an_ordinary_announcement_reaches_the_diary(monkeypatch):
    from jarvis.memory.conversation import DialogueMemory
    memory = DialogueMemory()
    _quiet_outputs(monkeypatch, memory)
    daemon.deliver_announcement("Your pasta timer is done.")
    assert memory.get_pending_chunks() == ["Assistant: Your pasta timer is done."]


def test_an_announcement_is_spoken_shown_in_chat_printed_and_remembered(monkeypatch, capsys, tmp_path):
    from fake_webchat_backend import FakeWebChatBackend
    from jarvis.memory.chat_store import ChatStore
    from jarvis.webchat.hub import ChatHub

    listener, backend = FakeListener(), FakeWebChatBackend()
    monkeypatch.setattr(daemon, "_global_voice_listener", listener)
    monkeypatch.setattr(daemon, "_global_dialogue_memory", backend.memory)
    store = ChatStore(str(tmp_path / "db.sqlite"))
    hub = ChatHub(backend, store)
    try:
        hub.sync()
        message = "Your pasta timer is done."
        daemon.deliver_announcement(message)
        hub.sync()
        assert listener.spoken == [message]
        assert [m.content for m in store.messages(store.get_active_chat_id())] == [message]
        assert backend.memory.all_messages()[-1]["content"] == message
        assert message in capsys.readouterr().out
    finally:
        hub.stop()
        store.close()


def test_without_a_listener_the_tts_engine_speaks_it(monkeypatch):
    spoken = []

    class FakeTts:
        enabled = True

        def speak(self, text, **kwargs):
            spoken.append(text)

    monkeypatch.setattr(daemon, "_global_voice_listener", None)
    monkeypatch.setattr(daemon, "_global_dialogue_memory", None)
    monkeypatch.setattr(daemon, "_global_tts_engine", FakeTts())
    monkeypatch.setattr(daemon, "_stdin_ipc_enabled", lambda: False)
    daemon.deliver_announcement("Your timer is done.")
    assert spoken == ["Your timer is done."]


def test_the_listener_speaks_announcements_through_its_reply_path():
    from jarvis.listening.listener import VoiceListener
    calls = []
    fake = type("L", (), {"_is_engaged": lambda self: False, "_unspoken_replies": lambda self: False,
                          "_speak_reply": lambda self, text: calls.append(text)})()
    VoiceListener.speak_announcement(fake, "Your timer is done.")
    assert calls == ["Your timer is done."]


def test_an_announcement_during_a_request_is_queued_without_ending_it():
    from jarvis.listening.listener import VoiceListener
    spoken, replies = [], []

    class Tts:
        enabled = True

        def speak(self, text, **kwargs):
            spoken.append(text)

    fake = type("L", (), {"_is_engaged": lambda self: True, "_pending_replies": (), "tts": Tts(),
                          "track_tts_start": lambda self, text: None,
                          "_note_session_speech": lambda self, flag, sources: None,
                          "_speak_reply": lambda self, text: replies.append(text)})()
    VoiceListener.speak_announcement(fake, "Your timer is done.")
    assert spoken == ["Your timer is done."] and replies == []


def test_an_announcement_starts_with_its_turn_line(monkeypatch, capsys):
    monkeypatch.setattr(daemon, "_global_voice_listener", None)
    monkeypatch.setattr(daemon, "_global_dialogue_memory", None)
    monkeypatch.setattr(daemon, "_global_tts_engine", None)
    monkeypatch.setattr(daemon, "_stdin_ipc_enabled", lambda: False)
    daemon.deliver_announcement("Reminder: call the dentist.")
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [f"{daemon.TURN_LINE_PREFIX}announcement", "⏰ Reminder: call the dentist."]
