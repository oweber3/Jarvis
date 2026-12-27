"""Stop interrupts the actual HTTP request for both backends, including while reads are blocked."""
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from jarvis.llm import ToolsNotSupportedError
from jarvis.llm.errors import RequestCancelled
from jarvis.llm.ollama import OllamaBackend
from test_llm_streaming_contract import model


MESSAGES = [{"role": "user", "content": "hi"}]


def ask(model, cancel, **kwargs):
    return model.backend.chat_cancellable("m", MESSAGES, cancel, **kwargs)


def test_a_complete_answer_keeps_text_and_metadata(model):
    model.frames = [model.delta(content="Hel"), model.delta(content="lo"), model.finish()]
    reply = ask(model, threading.Event())
    assert reply["message"] == {"content": "Hello", "role": "assistant"}
    if model.ollama:
        assert reply["done"] is True and reply["done_reason"] == "stop"
    else:
        assert reply["choices"][0]["finish_reason"] == "stop"


def test_thinking_and_tool_calls_are_kept(model):
    field = "thinking" if model.ollama else "reasoning_content"
    call = {"function": {"name": "getWeather", "arguments": {"place": "Rome"}}}
    model.frames = [model.delta(**{field: "Let me "}), model.delta(**{field: "check."}),
                    model.delta(tool_calls=[call]), model.finish()]
    message = ask(model, threading.Event())["message"]
    assert message[field] == "Let me check."
    assert message["tool_calls"] == [call]


def test_it_sends_the_same_request_a_plain_call_does_apart_from_streaming(model):
    model.frames = [model.delta(content="ok"), model.finish()]
    tools = [{"type": "function", "function": {"name": "t", "parameters": {}}}]
    ask(model, threading.Event(), tools=tools, thinking=True, extra_options={"temperature": 0.2})
    _, sent = model.requests[0]
    assert sent["stream"] is True and sent["model"] == "m" and sent["tools"] == tools
    assert sent["messages"] == MESSAGES
    if model.ollama:
        assert sent["think"] is True and sent["options"]["temperature"] == 0.2
    else:
        assert sent["temperature"] == 0.2 and "think" not in sent


def test_a_model_that_rejects_tools_says_so(model):
    model.status = 400
    with pytest.raises(ToolsNotSupportedError):
        ask(model, threading.Event(), tools=[{"type": "function", "function": {"name": "t"}}])


def test_a_server_error_gives_no_answer(model):
    model.status = 500
    assert ask(model, threading.Event()) is None


@pytest.mark.parametrize("silent", [True, False])
def test_the_deadline_applies_even_while_text_keeps_arriving(model, silent):
    if silent:
        model.stall = "headers"
    else:
        model.frames = [model.delta(content="word")] * 100 + [model.finish()]
        model.gap = 0.02
    started = time.monotonic()
    assert ask(model, threading.Event(), timeout_sec=0.2) is None
    assert time.monotonic() - started < 1
    assert model.disconnected.wait(0.5)


def test_stop_while_text_keeps_arriving(model):
    model.frames = [model.delta(content="word")] * 100 + [model.finish()]
    model.gap = 0.02
    cancel = threading.Event()
    stream = model.stream(cancel=cancel)
    assert next(stream).text == "word"
    cancel.set()
    with pytest.raises(RequestCancelled):
        next(stream)
    assert model.disconnected.wait(0.5)


def test_the_stop_is_not_an_ordinary_error():
    assert not issubclass(RequestCancelled, Exception)


def request_answer(model, method, cancel):
    if method == "direct":
        return model.backend.direct("m", "system", "user", cancel=cancel)
    if method == "chat":
        return ask(model, cancel)
    return list(model.stream(cancel=cancel))


@pytest.mark.parametrize("method", ["chat", "stream", "direct"])
def test_pre_cancel_never_contacts_server(model, method):
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(RequestCancelled):
        request_answer(model, method, cancel)
    assert model.requests == []


@pytest.mark.parametrize("method", ["chat", "stream", "direct"])
@pytest.mark.parametrize("stall", ["headers", "body"])
def test_cancel_interrupts_server_and_caller_within_half_a_second(model, method, stall):
    model.stall = stall
    model.frames = [b'{"partial":'] if method == "direct" else [model.delta(content="hi"), b"{"]
    cancel = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        answer = pool.submit(request_answer, model, method, cancel)
        if not model.waiting.wait(1):
            answer.result(timeout=1)
            pytest.fail("server did not receive a request")
        deadline = time.monotonic() + 0.5
        cancel.set()
        assert model.disconnected.wait(0.5), "server is still generating"
        with pytest.raises(RequestCancelled):
            answer.result(timeout=deadline - time.monotonic())
        assert time.monotonic() <= deadline


def test_cancel_closes_even_a_paused_stream_and_discards_buffered_text(model):
    model.frames = [model.delta(content="first"), model.delta(content="second")]
    model.stall = "body"
    cancel = threading.Event()
    stream = model.stream(cancel=cancel)
    assert next(stream).text == "first"
    cancel.set()
    assert model.disconnected.wait(0.5)
    with pytest.raises(RequestCancelled):
        next(stream)
    assert list(stream) == []


def test_cancel_between_a_complete_tool_and_the_end_suppresses_the_end(model):
    model.frames = [model.delta(tool_calls=[{"function": {"name": "clock", "arguments": "{}"}}]), model.finish()]
    cancel = threading.Event()
    stream = model.stream(cancel=cancel)
    assert next(stream).call["function"]["name"] == "clock"
    cancel.set()
    with pytest.raises(RequestCancelled):
        next(stream)


def test_stopping_one_stream_leaves_a_second_request_on_the_same_backend_alone(model):
    model.frames = [model.delta(content="first"), model.delta(content="last"), model.finish()]
    first_cancel = threading.Event()
    first = model.stream(cancel=first_cancel)
    second = model.stream(cancel=threading.Event())
    assert next(first).text == next(second).text == "first"
    first_cancel.set()
    with pytest.raises(RequestCancelled):
        next(first)
    last, end = second
    assert last.text == "last" and end.response["message"]["content"] == "firstlast"


def test_closing_the_iterator_early_disconnects(model):
    model.frames = [model.delta(content="first")]
    model.stall = "body"
    stream = model.stream()
    assert next(stream).text == "first"
    stream.close()
    assert model.disconnected.wait(0.5)


def test_a_cancelled_iterator_can_be_closed_during_cleanup(model):
    model.frames = [model.delta(content="first")]
    model.stall = "body"
    cancel = threading.Event()
    stream = model.stream(cancel=cancel)
    assert next(stream).text == "first"
    cancel.set()
    stream.close()
    assert model.disconnected.wait(0.5)


def test_cancel_interrupts_a_stalled_tls_handshake(model):
    model.stall = "tls"
    backend = type(model.backend)(model.backend.base_url.replace("http://", "https://"))
    cancel = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        answer = pool.submit(backend.chat_cancellable, "m", MESSAGES, cancel, timeout_sec=1.5)
        assert model.waiting.wait(1)
        cancel.set()
        assert model.disconnected.wait(0.5)
        with pytest.raises(RequestCancelled):
            answer.result(timeout=0.5)


@pytest.mark.skipif(sys.platform != "win32", reason="Winsock retries a refused connection before reporting it")
def test_stop_during_a_pending_local_connection():
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        backend = OllamaBackend(f"http://127.0.0.1:{port.getsockname()[1]}")
        cancel = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            answer = pool.submit(backend.chat_cancellable, "m", MESSAGES, cancel, timeout_sec=1.5)
            time.sleep(0.1)
            cancel.set()
            with pytest.raises(RequestCancelled):
                answer.result(timeout=0.5)
