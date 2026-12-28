"""Measure streaming latency for an inert Jarvis tool call on a Chat Completions API."""
from __future__ import annotations

import argparse
import ipaddress
import json
import statistics
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from jarvis.codex_bridge.service import execute_tool_spec
from jarvis.config import API_REASONING_EFFORTS
from jarvis.tools.builtin.time_tool import TimeTool
from jarvis.tools.schema_validation import validate_arguments

MAX_REQUESTS = 10
TIMEOUT_SEC = 30
MAX_STREAM_BYTES = 1024 * 1024
REQUEST_ID = "benchmark-time"
USAGE_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def completion_url(base_url: str) -> str:
    url = urlsplit(base_url)
    host = url.hostname
    if not host or url.username is not None or url.password is not None or url.query or url.fragment:
        raise ValueError("Enter a base URL with a host and without credentials, a query or a fragment.")
    if url.scheme == "http":
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if loopback:
            return base_url.rstrip("/") + "/chat/completions"
    if url.scheme != "https":
        raise ValueError("Remote API addresses must use HTTPS.")
    return base_url.rstrip("/") + "/chat/completions"


def request_body(model: str, tools: dict, reasoning_effort: str = "") -> dict:
    spec = execute_tool_spec(tools)
    name = spec["name"]
    return {
        "model": model,
        **({"reasoning_effort": reasoning_effort} if reasoning_effort else {}),
        "messages": [{"role": "user", "content": f"What time is it in Tokyo? Use the time tool with request_id {REQUEST_ID}."}],
        "stream": True,
        "stream_options": {"include_usage": True},
        "tools": [{"type": "function", "function": {
            "name": name, "description": spec["description"], "parameters": spec["inputSchema"],
        }}],
        "tool_choice": {"type": "function", "function": {"name": name}},
    }


def measure(opener, request: Request, tools: dict) -> dict:
    started = time.perf_counter()
    first_token = complete_tool = None
    calls: dict[int, tuple[list[str], list[str]]] = {}
    usage = {}
    remaining = MAX_STREAM_BYTES
    with opener.open(request, timeout=TIMEOUT_SEC) as response:
        while remaining > 0 and time.perf_counter() - started <= TIMEOUT_SEC:
            line = response.readline(remaining + 1)
            remaining -= len(line)
            if remaining < 0 or not line:
                break
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                break
            frame = json.loads(payload)
            elapsed = time.perf_counter() - started
            counts = frame.get("usage")
            if isinstance(counts, dict):
                usage = {key: counts[key] for key in USAGE_FIELDS
                         if type(counts.get(key)) is int and counts[key] >= 0}
            for choice in frame.get("choices", []):
                delta = choice.get("delta") or {}
                has_token = bool(delta.get("content") or delta.get("reasoning_content"))
                for call in delta.get("tool_calls") or []:
                    function = call.get("function") or {}
                    names, arguments = calls.setdefault(call["index"], ([], []))
                    names.append(function.get("name") or "")
                    arguments.append(function.get("arguments") or "")
                    has_token |= bool(names[-1] or arguments[-1])
                if first_token is None and has_token:
                    first_token = elapsed
                if choice.get("finish_reason") in ("stop", "tool_calls") and len(calls) == 1:
                    names, arguments = next(iter(calls.values()))
                    args = json.loads("".join(arguments))
                    if ("".join(names) == "jarvis_execute" and isinstance(args, dict)
                            and args.get("request_id") == REQUEST_ID
                            and args.get("tool_name") == "getTime"
                            and isinstance(args.get("arguments"), dict)
                            and args["arguments"].get("location")
                            and not validate_arguments(tools["getTime"]["inputSchema"], args["arguments"])):
                        complete_tool = elapsed
    if complete_tool is None or first_token is None:
        raise ValueError("incomplete tool call")
    return {"first_token_seconds": first_token, "complete_tool_seconds": complete_tool, "usage": usage}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="API base URL, including any /v1 prefix")
    parser.add_argument("--model", required=True, help="Model identifier at that API")
    parser.add_argument("--reasoning-effort", choices=API_REASONING_EFFORTS, default="",
                        help="Reasoning effort, omitted for the provider default")
    parser.add_argument("--key-file", required=True, type=Path, help="File containing only the API key")
    parser.add_argument("--requests", type=int, choices=range(1, MAX_REQUESTS + 1), default=3)
    args = parser.parse_args(argv)
    try:
        url = completion_url(args.base_url)
    except ValueError:
        parser.error("Use an HTTPS API base URL, or HTTP on loopback, without credentials, a query or a fragment.")
    try:
        with args.key_file.open("rb") as key_file:
            key = key_file.read(4097).strip().decode("ascii")
        if not key or len(key) > 4096 or any(not 33 <= ord(char) <= 126 for char in key):
            raise ValueError
    except (OSError, ValueError):
        print("❌ Could not read a valid API key from the key file.", file=sys.stderr)
        return 2

    tool = TimeTool()
    tools = {tool.name: {"description": tool.description, "inputSchema": tool.inputSchema}}
    body = json.dumps(request_body(args.model, tools, args.reasoning_effort)).encode("utf-8")
    request = Request(url, data=body, headers={"Authorization": f"Bearer {key}",
                                             "Content-Type": "application/json",
                                             "Accept": "text/event-stream"})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    samples = []
    for _ in range(args.requests):
        try:
            samples.append(measure(opener, request, tools))
        except (URLError, OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError):
            print(f"❌ Request {len(samples) + 1} failed or returned an incomplete tool call.", file=sys.stderr)
            return 1
    timings = {key: statistics.median(sample[key] for sample in samples)
               for key in ("first_token_seconds", "complete_tool_seconds")}
    print("⏱ " + json.dumps({"requests": len(samples), "reasoning_effort": args.reasoning_effort or "default",
                               "median": timings, "samples": samples}, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
