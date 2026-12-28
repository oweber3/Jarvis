"""The opt-in protocol probe uses fake children, real service loops and no desktop tools."""
import pytest

import claude_bridge_fakes as claude
import codex_bridge_fakes as codex
from jarvis.claude_bridge import cli
from jarvis.codex_bridge import lifecycle
from tests.test_bridge_streaming import claude as block, codex as item, delta, finish, start


@pytest.fixture
def providers(monkeypatch):
    from jarvis import config

    def script(model):
        model.execute("one", {})
        if hasattr(model, "server"):
            item(model, "item/started", item={"type": "private-type", "phase": "private-phase"})
            item(model, "private-method", text="private-prose")
        else:
            block(model, "content_block_start", index=0,
                  content_block={"type": "tool_use", "name": "private-name"})
        start(model)
        delta(model, '{"status":"completed","reply":"private-output."}')
        finish(model, "private-output.")

    server, factory = codex.FakeAppServer(script), claude.FakeClaude(script)
    monkeypatch.setattr(lifecycle, "build_client", lambda *a: server)
    monkeypatch.setattr(cli, "ClaudeSession", lambda exe, args, session_id, cwd: factory(session_id, args))
    monkeypatch.setattr(cli, "resolve_executable", lambda *a: "fake")
    monkeypatch.setattr(cli, "read_auth_status", lambda *a: claude.SIGNED_IN)
    monkeypatch.setattr(config, "_save_json", lambda *a: pytest.fail("unexpected configuration write"))
    monkeypatch.setattr("jarvis.debug.load_settings", lambda: pytest.fail("unexpected settings load"))
    return server, factory


@pytest.mark.parametrize("argv", [["codex"], ["--li", "claude"], ["--live", "codex", "claude", "codex", "claude"]])
def test_probe_requires_explicit_live_and_at_most_three_turns(providers, argv):
    from evals import probe_bridge_stream as probe

    with pytest.raises(SystemExit) as exc:
        probe.main(argv)
    assert exc.value.code != 0
    assert not providers[0].turns and not providers[1].sessions


def test_invalid_arguments_are_not_echoed(providers, capsys):
    from evals import probe_bridge_stream as probe

    with pytest.raises(SystemExit):
        probe.main(["--live", "private-argument"])
    assert "private-argument" not in capsys.readouterr().err


def test_probe_reports_only_event_shapes_and_times(providers, capsys):
    from evals import probe_bridge_stream as probe

    assert probe.main(["--live", "codex", "claude"]) == 0
    server, factory = providers
    codex_turn, = server.turns
    session, = factory.used()
    claude_turn, = session.turns
    for model in (codex_turn, claude_turn):
        assert model.results[0]["data"]["status"] == "refused"
        assert "context" not in model.request and "foreground_window" not in model.request
    out, err = capsys.readouterr()
    assert not err and "private-" not in out
    assert not any(secret in out for secret in [session.session_id, codex_turn.thread_id, codex_turn.turn_id,
                                               codex_turn.request_id, claude_turn.request_id, probe.QUESTION])
    assert out.index("item/started") < out.index("item/agentMessage/delta") < out.index("turn/completed")
    assert out.index("content_block_start") < out.index("input_json_delta") < out.index("message_stop")
    assert "final_answer" in out and "StructuredOutput" in out
    assert "ms" in out and out.count("deltas=yes") == 2
    assert not server.alive and not any(s.alive for s in factory.started)


def test_probe_reports_no_deltas_without_printing_the_answer(providers, capsys):
    from evals import probe_bridge_stream as probe

    providers[0].script = lambda model: finish(model, "private-output")
    assert probe.main(["--live", "codex"]) == 0
    out = capsys.readouterr().out
    assert "deltas=no" in out and "private-output" not in out
    assert not providers[1].sessions


def test_probe_does_not_print_transport_errors(providers, capsys, monkeypatch):
    from evals import probe_bridge_stream as probe

    def fail(*args):
        print("private-path")
        raise OSError("private-path")

    monkeypatch.setattr(lifecycle, "build_client", fail)
    assert probe.main(["--live", "codex"]) != 0
    out, err = capsys.readouterr()
    assert "private-path" not in out + err


def test_one_budget_covers_startup_and_the_turn(providers, monkeypatch):
    from evals import probe_bridge_stream as probe
    from jarvis.reply.cancellation import current_cancel

    def timed_out(*args):
        signal = current_cancel()
        if signal is not None:
            signal.set()
        return providers[0]

    monkeypatch.setattr(lifecycle, "build_client", timed_out)
    assert probe.main(["--live", "codex"]) != 0
    assert not providers[0].turns
