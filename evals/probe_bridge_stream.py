"""Opt-in CLI event probe. Example after approval: python evals/probe_bridge_stream.py --live codex claude

Each provider named receives one synthetic question. Repeat a name for another turn, up to three
turns in total. Use the built-in model defaults, no personal context and an empty tool snapshot.
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
import time
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

QUESTION = "In two short sentences, explain why the Moon has phases. Answer directly without a lookup."
# Provider strings are untrusted. Only protocol vocabulary may reach the console.
_LABELS = frozenset("""
    item/started item/completed item/agentMessage/delta item/tool/call turn/started turn/completed
    userMessage agentMessage reasoning dynamicToolCall commentary partial_answer final_answer
    stream_event assistant user system result message_start message_delta message_stop
    content_block_start content_block_delta content_block_stop tool_use tool_result text thinking
    input_json_delta text_delta thinking_delta signature_delta StructuredOutput mcp__jarvis__jarvis_execute
    stream_gap closed error control_request control_response
""".split())


class Trace:
    """Observe events where the query thread polls them, keeping only safe labels and elapsed time."""

    def __init__(self):
        self.start = time.monotonic()
        self.rows = []
        self.deltas = False

    def watch(self, client):
        poll = client.poll_event

        def observed(timeout_sec):
            event = poll(timeout_sec)
            if event:
                self.record(event)
            return event

        client.poll_event = observed
        return client

    def record(self, event):
        kind = event.get("method") or event.get("type") or event.get("kind")
        frame = event.get("message") or {}
        partial = frame.get("event") or {}
        delta = (partial.get("delta") or {}).get("type")
        self.deltas |= kind == "item/agentMessage/delta" or delta in ("input_json_delta", "text_delta")
        block = (event.get("params") or {}).get("item") or partial.get("content_block") or {}
        blocks = (frame.get("message") or {}).get("content") if kind == "assistant" else None
        for part in blocks if isinstance(blocks, list) and blocks else [block]:
            labels = (kind, partial.get("type"), part.get("type"), part.get("phase"), part.get("name"), delta)
            shape = " ".join(label if label in _LABELS else "other" for label in labels if isinstance(label, str))
            self.rows.append(f"  🔹 {len(self.rows) + 1:03} +{(time.monotonic() - self.start) * 1000:.0f} ms {shape}")


def _refuse(*args, **kwargs):
    raise RuntimeError("probe has no tools")


def _request(mode, directory, trace, timeout):
    from jarvis import config

    cfg = SimpleNamespace(**config.get_default_config())
    setattr(cfg, f"{mode}_timeout_sec", timeout)
    options = dict(executor=_refuse, tools_provider=lambda _: {})
    if mode == "codex":
        from jarvis.codex_bridge import lifecycle, service

        client = trace.watch(lifecycle.build_client(cfg, directory))
        bridge = service.BridgeService(cfg, client, runtime_dir=directory, **options)
    else:
        from jarvis.claude_bridge import cli, service

        executable = cli.resolve_executable(cfg.claude_executable) or cfg.claude_executable

        def sessions(sid, args):
            return trace.watch(cli.ClaudeSession(executable, args, session_id=sid, cwd=directory))

        bridge = service.ClaudeBridgeService(cfg, sessions, auth_reader=lambda: cli.read_auth_status(executable),
                                             **options)

    # Do not cache preflight results in Settings or open a spare for a future request.
    with patch.object(service, "save_reported_models", lambda *_: None), \
            patch.object(bridge, "_prestart", lambda: None), closing(bridge):
        return bridge.run_request(QUESTION, [], "chat", "en", None, True).kind == "reply"


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "⚠️ The probe requires --live and one to three provider names (codex or claude).\n")


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", required=True, help="Send the synthetic request")
    parser.add_argument("providers", choices=("codex", "claude"), nargs="+")
    args = parser.parse_args(argv)
    if len(args.providers) > 3:
        parser.error("Too many requests")

    from jarvis.reply.cancellation import RequestCancelled, cancel_scope

    deadline = time.monotonic() + 50  # leave time for the owned processes to close
    success = True
    for index, mode in enumerate(args.providers):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 1
        trace = Trace()
        timeout = remaining / (len(args.providers) - index)
        cancel = threading.Event()
        timer = threading.Timer(timeout, cancel.set)
        timer.start()
        try:
            # Debug logging ordinarily reads the owner's settings. Silence all transport output.
            with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink), \
                    patch("jarvis.debug._is_debug_enabled", return_value=False), cancel_scope(cancel), \
                    tempfile.TemporaryDirectory(prefix="jarvis-probe-") as directory:
                success &= _request(mode, Path(directory), trace, timeout)
        except (Exception, RequestCancelled):
            success = False  # an exception may quote provider content or paths
        finally:
            timer.cancel()
        print(f"🔎 {mode} deltas={'yes' if trace.deltas else 'no'}")
        for row in trace.rows:
            print(row)
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
