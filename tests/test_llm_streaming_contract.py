"""Both model protocols over loopback, including the server's view of a stopped request."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from jarvis.llm import OllamaBackend, OpenAICompatibleBackend, ToolsNotSupportedError
from jarvis.llm import backend as events


def encoded(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


class LocalModel:
    def __init__(self, ollama):
        self.ollama = ollama
        self.requests = []
        self.frames = []
        self.status = 200
        self.gap = 0
        self.chunked = False
        self.content_type = "application/x-ndjson" if ollama else "text/event-stream"
        self.stall = None
        self.waiting = threading.Event()
        self.disconnected = threading.Event()
        model = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def handle(self):
                if model.stall == "tls":
                    self.connection.recv(16384)  # Read the TLS ClientHello and leave the handshake pending.
                    return self.wait_for_disconnect()
                super().handle()

            def wait_for_disconnect(self):
                model.waiting.set()
                self.connection.settimeout(3)
                if not self.connection.recv(1):
                    model.disconnected.set()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append((self.path, body))
                try:
                    if model.stall == "headers":
                        return self.wait_for_disconnect()
                    if model.stall == "drop":
                        return
                    self.send_response(model.status)
                    self.send_header("Content-Type", model.content_type if body.get("stream") else "application/json")
                    if model.chunked:
                        self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for part in model.frames:
                        if model.chunked:
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
                        else:
                            self.wfile.write(part)
                        if model.gap:
                            time.sleep(model.gap)
                    if model.stall == "body":
                        self.wait_for_disconnect()
                    elif model.chunked:
                        self.wfile.write(b"0\r\n\r\n")
                except ConnectionError:
                    model.disconnected.set()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = False
        url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.backend = OllamaBackend(url) if ollama else OpenAICompatibleBackend(url + "/v1")

    def delta(self, **fields):
        if self.ollama:
            return encoded({"message": fields, "done": False}) + b"\n"
        return b"data: " + encoded({"choices": [{"index": 0, "delta": fields}]}) + b"\r\n\r\n"

    def finish(self):
        if self.ollama:
            return encoded({"done": True, "done_reason": "stop", "eval_count": 7}) + b"\n"
        return (b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                b'data: {"choices":[],"usage":{"completion_tokens":7}}\n\ndata: [DONE]\n\n')

    def stream(self, **kwargs):
        return self.backend.stream_chat("m", [{"role": "user", "content": "hi"}], **kwargs)


@pytest.fixture(params=[True, False], ids=["ollama", "openai"])
def model(request):
    fake = LocalModel(request.param)
    thread = threading.Thread(target=fake.httpd.serve_forever)
    thread.start()
    try:
        yield fake
    finally:
        fake.httpd.shutdown()
        fake.httpd.server_close()
        thread.join()


def test_text_includes_split_utf8_and_excludes_reasoning(model):
    model.chunked = True
    field = "thinking" if model.ollama else "reasoning_content"
    part = model.delta(content="☕!")
    split = part.index("☕".encode()) + 1
    model.frames = [
        b"\n" if model.ollama else b": ping\r\n\r\n",
        model.delta(role="assistant", **{field: "think "}),
        model.delta(**{field: "first"}),
        model.delta(content="Tea "), part[:split], part[split:], model.finish(),
    ]
    first, second, end = model.stream()
    assert first == events.TextDelta("Tea ")
    assert second == events.TextDelta("☕!")
    assert isinstance(end, events.ChatEnd)
    assert end.response["message"] == {"role": "assistant", field: "think first", "content": first.text + second.text}
    if model.ollama:
        assert end.response["eval_count"] == 7
    else:
        assert end.response["usage"]["completion_tokens"] == 7
        assert end.response["choices"][0]["finish_reason"] == "stop"


def test_interleaved_tool_fragments_are_validated_and_emitted_in_index_order(model):
    model.frames = [
        model.delta(tool_calls=[
            {"index": 0, "id": "a", "type": "function", "function": {"name": "wea", "arguments": '{"city":"'}},
            {"index": 1, "id": "b", "type": "function", "function": {"name": "clock", "arguments": "{"}},
        ]),
        model.delta(tool_calls=[{"index": 1, "function": {"arguments": "}"}}]),
        model.delta(tool_calls=[{"index": 0, "function": {"name": "ther", "arguments": '東京"}'}}]),
        model.finish(),
    ]
    first, second, end = model.stream()
    assert first == events.ToolCall({"type": "function", "id": "a",
                                    "function": {"name": "weather", "arguments": {"city": "東京"}}})
    assert second == events.ToolCall({"type": "function", "id": "b",
                                     "function": {"name": "clock", "arguments": {}}})
    assert end.response["message"]["tool_calls"] == [first.call, second.call]
    assert end.response["message"]["content"] == ""


def test_empty_completion_is_a_successful_end(model):
    model.frames = [model.delta(content=""), model.finish()]
    end, = model.stream()
    assert isinstance(end, events.ChatEnd)
    assert end.response["message"]["content"] == ""


@pytest.mark.parametrize("failure", ["truncated", "json", "utf8", "tool", "error"])
def test_incomplete_or_damaged_answer_never_releases_calls_or_an_end(model, failure):
    prefix = b"" if model.ollama else b"data: "
    model.frames = [model.delta(content="start")]
    if failure != "truncated":
        model.frames.extend([{
            "json": prefix + b'{broken}\n\n',
            "utf8": model.delta(content="bad").replace(b"bad", b"\xff"),
            "tool": model.delta(tool_calls=[{"function": {"name": "ok", "arguments": "{}"}},
                                            {"function": {"name": "bad", "arguments": '{"a":'}}]),
            "error": prefix + b'{"error":"private server detail"}\n\n',
        }[failure], model.finish()])
    stream = model.stream()
    assert next(stream) == events.TextDelta("start")
    with pytest.raises(events.StreamError) as caught:
        next(stream)
    assert "private" not in str(caught.value)


def test_timeout_during_a_partial_line_disconnects_instead_of_completing(model):
    model.frames = [model.delta(content="hi"), b"{"]
    model.stall = "body"
    stream = model.stream(timeout_sec=0.2)
    assert next(stream) == events.TextDelta("hi")
    with pytest.raises(requests.Timeout):
        next(stream)
    assert model.disconnected.wait(0.5)


def test_dropped_connection_is_distinct_from_an_empty_answer(model):
    model.stall = "drop"
    with pytest.raises(requests.ConnectionError):
        list(model.stream())
    with pytest.raises(requests.ConnectionError):
        model.backend.chat_cancellable("m", [], threading.Event())


def test_tools_rejected_by_the_server(model):
    model.status = 400
    with pytest.raises(ToolsNotSupportedError):
        list(model.stream(tools=[{"type": "function", "function": {"name": "clock"}}]))


def test_direct_with_a_stop_signal_keeps_the_single_response_wire_format(model):
    msg = {"role": "assistant", "content": " answer "}
    model.frames = [encoded({"message": msg} if model.ollama else {"choices": [{"message": msg}]})]
    answer = model.backend.direct("m", "system", "user", temperature=0.2, max_tokens=42, cancel=threading.Event())
    assert answer == " answer "
    path, sent = model.requests[0]
    assert path == ("/api/chat" if model.ollama else "/v1/chat/completions")
    assert sent["stream"] is False
    options = sent["options"] if model.ollama else sent
    assert options["temperature"] == 0.2
    assert options["num_predict" if model.ollama else "max_tokens"] == 42


@pytest.mark.parametrize("stall,expected", [("body", requests.Timeout), ("drop", requests.ConnectionError)])
def test_cancellable_direct_distinguishes_timeout_and_disconnect_from_empty_text(model, stall, expected):
    model.stall = stall
    with pytest.raises(expected):
        model.backend.direct("m", "system", "user", timeout_sec=0.2, cancel=threading.Event())


def test_cancellable_chat_returns_complete_calls_and_preserves_the_callers_messages(model):
    call = {"id": "a", "type": "function", "function": {"name": "clock", "arguments": {}}}
    messages = [{"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "content": "noon", "tool_call_id": "a", "tool_failed": False}]
    tools = [{"type": "function", "function": {"name": "clock", "parameters": {}}}]
    model.frames = [model.delta(tool_calls=[call]), model.finish()]
    result = model.backend.chat_cancellable("m", messages, threading.Event(),
                                            tools=tools, extra_options={"max_tokens": 31})
    assert call["function"]["arguments"] == {}
    assert result["message"]["tool_calls"] == [call]
    path, body = model.requests[0]
    assert path == ("/api/chat" if model.ollama else "/v1/chat/completions")
    assert body["stream"] is True and body["tools"] == tools
    assert "tool_failed" not in body["messages"][1]
    args = body["messages"][0]["tool_calls"][0]["function"]["arguments"]
    assert args == ({} if model.ollama else "{}")
    assert (body["options"]["num_predict"] if model.ollama else body["max_tokens"]) == 31


def test_repeated_unindexed_native_calls_are_distinct(model):
    first = {"function": {"name": "one", "arguments": {}}}
    second = {"function": {"name": "two", "arguments": {"x": 3}}}
    model.frames = [model.delta(tool_calls=[first]), model.delta(tool_calls=[second]), model.finish()]
    one, two, end = model.stream()
    assert [one.call, two.call] == end.response["message"]["tool_calls"] == [first, second]


def test_native_arguments_can_arrive_after_the_name(model):
    model.frames = [
        model.delta(tool_calls=[{"function": {"name": "weather"}}]),
        model.delta(tool_calls=[{"function": {"arguments": {"place": "Rome"}}}]),
        model.finish(),
    ]
    call, end = model.stream()
    assert call.call == {"function": {"name": "weather", "arguments": {"place": "Rome"}}}
    assert end.response["message"]["tool_calls"] == [call.call]


def test_cancellable_chat_keeps_an_answer_from_a_server_returning_one_json_object(model):
    model.content_type = "application/json"
    msg = {"role": "assistant", "content": "one answer"}
    model.frames = [encoded({"message": msg, "done": True} if model.ollama else {"choices": [{"message": msg}]})]
    result = model.backend.chat_cancellable("m", [], threading.Event())
    assert result["message"] == msg


@pytest.mark.parametrize("fields", [
    {"content": ["invalid"]},
    {"role": "user", "content": "private input"},
    {"tool_calls": [{"function": {"name": "bad", "arguments": "[]"}}]},
    {"tool_calls": [{"function": {"name": "bad", "arguments": '{"n":NaN}'}}]},
])
def test_malformed_message_cannot_produce_a_text_piece_or_tool(model, fields):
    model.frames = [model.delta(**fields), model.finish()]
    with pytest.raises(events.StreamError):
        next(model.stream())


def test_a_tool_consumer_cannot_change_the_validated_end_result(model):
    call = {"function": {"name": "weather", "arguments": {"city": "Paris"}}}
    model.frames = [model.delta(tool_calls=[call]), model.finish()]
    stream = model.stream()
    next(stream).call["function"]["arguments"].clear()
    assert next(stream).response["message"]["tool_calls"] == [call]
