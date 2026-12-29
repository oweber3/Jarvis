"""A loopback Chat Completions server. No headers or credentials are recorded."""
from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

FAKE_KEY = "test-only-bearer-153971"


def frame(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def stream(*frames):
    usage = {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 7, "irrelevant": FAKE_KEY}}
    return b": keepalive\r\n" + b"".join(
        b"data: " + json.dumps(f, ensure_ascii=False).encode() + b"\r\n\r\n"
        for f in (*frames, usage)) + b"data: [DONE]\r\n\r\n"


class Model:
    def __init__(self, body):
        self.text = body["messages"][1]["content"]
        if isinstance(self.text, list):
            self.text = self.text[0]["text"]
        self.request = json.loads(self.text.removeprefix("Jarvis request "))
        self.request_id = self.request["request_id"]
        self.results = []
        self.calls = []
        self.finish = "tool_calls"
        self.answer_finish = "stop"
        self.answer("completed", "Done.")

    def answer(self, status, reply):
        self.content = json.dumps({"status": status, "reply": reply}, ensure_ascii=False)

    def execute(self, name, args, call_id=None):
        index = len(self.calls)
        arguments = json.dumps({"request_id": self.request_id, "tool_name": name, "arguments": args})
        self.calls.append({"index": index, "type": "function", "id": call_id or f"call-{index}",
                           "function": {"name": "jarvis_execute", "arguments": arguments}})

    def response(self):
        if self.calls and not self.results:
            parts = [[], []]
            for call in self.calls:
                fn = call["function"]
                parts[0].append({**call, "function": {"name": fn["name"][:3], "arguments": fn["arguments"][:7]}})
                parts[1].append({"index": call["index"], "function": {
                    "name": fn["name"][3:], "arguments": fn["arguments"][7:]}})
            return stream(frame({"tool_calls": parts[0]}), frame({"tool_calls": parts[1]}, self.finish))
        return stream(frame({"content": self.content[:5]}), frame({"content": self.content[5:]}, self.answer_finish))


class Provider(ThreadingHTTPServer):
    def __init__(self, script=lambda model: None, tls=None):
        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_port}/v1"
        if tls:
            self.socket = tls.wrap_socket(self.socket, server_side=True)
            self.url = self.url.replace("http:", "https:")
        self.script = script
        self.expected_key = FAKE_KEY
        self.bodies = []
        self.ports = []
        self.models = {}
        self.redirect_to = self.url + "/redirect"
        self.status = 200
        self.fault = None
        self.streaming = threading.Event()
        self.disconnected = threading.Event()
        self.thread = threading.Thread(target=self.serve_forever, args=(0.025,), daemon=True)
        self.thread.start()

    def cfg(self, **changes):
        return SimpleNamespace(**{"api_base_url": self.url, "api_model": "vendor/chat", "api_enabled": True,
                                  "api_timeout_sec": 4, **changes})

    def shutdown_request(self, request):
        super().shutdown_request(request)
        if self.fault != "stall":
            self.disconnected.set()

    def stop(self):
        self.shutdown()
        self.server_close()
        self.thread.join()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        server = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        server.bodies.append(body)
        server.ports.append(self.client_address[1])
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != "Bearer " + server.expected_key:
            self.send_error(401)
            return
        if server.fault == "before":
            self.close_connection = True
            return
        if server.status != 200:
            self.send_response(server.status)
            self.send_header("Location", server.redirect_to)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(FAKE_KEY.encode())
            return
        model = Model(body)
        if model.request_id in server.models:
            model = server.models[model.request_id]
            model.results = [{"data": json.loads(m["content"])} for m in body["messages"] if m["role"] == "tool"]
        else:
            server.models[model.request_id] = model
            server.script(model)
        payload = model.response()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        if server.fault in ("short", "idle_close"):
            self.close_connection = True
        if server.fault == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
        else:
            self.send_header("Content-Length", str(len(payload) + int(server.fault == "short")))
        self.end_headers()
        try:
            if server.fault in ("during", "stall") or (server.fault == "after_action" and model.results):
                self.wfile.write(payload[:-12])
                server.streaming.set()
                self.close_connection = True
                if server.fault == "stall":
                    self.connection.settimeout(5)
                    if self.connection.recv(1) == b"":
                        server.disconnected.set()
                return
            for pos in range(0, len(payload), 13):
                chunk = payload[pos:pos + 13]
                if server.fault == "chunked":
                    chunk = f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n"
                self.wfile.write(chunk)
            if server.fault == "chunked":
                self.wfile.write(b"0\r\n\r\n")
        except (ConnectionError, socket.timeout):
            self.close_connection = True
