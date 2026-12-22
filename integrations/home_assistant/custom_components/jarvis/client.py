"""Talking to the Jarvis voice link. Knows nothing of Home Assistant, so it can be tested without it.

Nothing said, heard or answered, and no token, is ever put in an exception or a log."""
from __future__ import annotations

from collections.abc import AsyncIterable
from typing import Any

import aiohttp

RATE = 16000
MAX_AUDIO_BYTES = 120 * RATE * 2
QUICK_TIMEOUT = 10
TRANSCRIBE_TIMEOUT = 40
# Jarvis waits up to 8 s for a turn and gives up on a reply after 60 s: this outlasts both, so its reason arrives.
CONVERSE_TIMEOUT = 75
SPEAK_TIMEOUT = 40

_REASONS = {
    "busy": "Jarvis is busy with another request. Try again in a moment.",
    "timeout": "Jarvis took too long to answer.",
    "no_reply": "Jarvis had no answer. Check Jarvis on the computer.",
    "unavailable": "Jarvis is still starting.",
    "too_long": "That was too long for Jarvis.",
    "stt_disabled": "Jarvis cannot listen because dictation is off in its settings.",
    "stt_unavailable": "Jarvis has no speech model running.",
    "stt_not_ready": "Jarvis is still loading its speech model.",
    "stt_failed": "Jarvis could not transcribe that.",
    "tts_unavailable": "Jarvis has no voice installed on the computer.",
    "forbidden": "Jarvis only answers over your home network or Tailscale, by the computer's own address.",
}


class JarvisError(Exception):
    """Jarvis answered with an error. ``str()`` is fit to be read aloud."""

    def __init__(self, reason: str) -> None:
        super().__init__(_REASONS.get(reason, "Jarvis could not do that."))
        self.reason = reason


class JarvisUnreachable(JarvisError):
    """No answer from the computer."""

    def __init__(self) -> None:
        Exception.__init__(self, "I can't reach Jarvis. Check that the computer is on, Jarvis is running and "
                                 "Tailscale is connected.")
        self.reason = "unreachable"


class JarvisUnpaired(JarvisError):
    """Jarvis does not know this Home Assistant (any more)."""

    def __init__(self) -> None:
        Exception.__init__(self, "Jarvis no longer recognises this Home Assistant. Pair it again.")
        self.reason = "unpaired"


class JarvisBadCode(JarvisError):
    """The pairing code is wrong, used or older than its few minutes."""

    def __init__(self) -> None:
        Exception.__init__(self, "That pairing code is wrong or has expired.")
        self.reason = "bad_code"


def clean_host(text: str) -> str:
    """The bare address in what somebody typed or pasted (``http://100.64.0.7:8771/`` gives ``100.64.0.7``)."""
    text = text.strip().split("://", 1)[-1].split("/", 1)[0]
    if text.startswith("["):
        return text[1:].split("]", 1)[0]
    return text.split(":", 1)[0] if text.count(":") == 1 else text


async def read_pcm(stream: AsyncIterable[bytes]) -> bytes:
    """The samples of ``stream`` without a WAV header, at most two minutes of them."""
    audio = bytearray()
    async for chunk in stream:
        audio += chunk
        if len(audio) > MAX_AUDIO_BYTES + 4096:
            break
    data = bytes(audio)
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        start = data.find(b"data", 12)
        data = data[start + 8:] if start >= 0 else b""
    data = data[:MAX_AUDIO_BYTES]
    return data[:len(data) - len(data) % 2]


class JarvisClient:
    """One Jarvis, by address, port and (once paired) token."""

    def __init__(self, session: aiohttp.ClientSession, host: str, port: int, token: str = "") -> None:
        self._session = session
        host = clean_host(host)
        self._base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        self._token = token

    async def _call(self, method: str, path: str, timeout: float, *, json: Any = None, data: bytes | None = None):
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        if data is not None:
            headers["Content-Type"] = "application/octet-stream"
        try:
            async with self._session.request(
                method, self._base + path, json=json, data=data, headers=headers, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout, connect=QUICK_TIMEOUT),
            ) as response:
                if response.status == 200:
                    if response.content_type == "audio/wav":
                        return await response.read()
                    return await response.json()
                try:
                    reason = str((await response.json()).get("error"))
                except (aiohttp.ClientError, ValueError, AttributeError):
                    reason = "unexpected"
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
            raise JarvisUnreachable from None
        if reason == "unpaired":
            raise JarvisUnpaired
        if reason == "bad_code":
            raise JarvisBadCode
        raise JarvisError(reason)

    async def pair(self, code: str, name: str) -> dict[str, str]:
        """Trade a pairing code for ``{"token", "device_id"}``."""
        code = "".join(ch for ch in code if ch.isdigit())
        return await self._call("POST", "/api/pair", QUICK_TIMEOUT, json={"code": code, "name": name})

    async def status(self) -> dict[str, Any]:
        """Whether Jarvis is ready to listen, and its voices."""
        return await self._call("GET", "/api/status", QUICK_TIMEOUT)

    async def transcribe(self, pcm: bytes) -> str:
        """The words in 16 kHz mono 16-bit samples; empty when nothing was said."""
        return (await self._call("POST", "/api/transcribe", TRANSCRIBE_TIMEOUT, data=pcm))["text"]

    async def converse(self, text: str, conversation_id: str | None) -> str:
        """Jarvis's reply to ``text``."""
        body = {"text": text, "conversation_id": conversation_id or ""}
        return (await self._call("POST", "/api/converse", CONVERSE_TIMEOUT, json=body))["reply"]

    async def speak(self, text: str, voice: str | None = None) -> bytes:
        """``text`` as a WAV, in ``voice`` or the one chosen in Jarvis."""
        return await self._call("POST", "/api/speak", SPEAK_TIMEOUT, json={"text": text, "voice": voice or ""})

    async def unpair(self) -> None:
        await self._call("POST", "/api/unpair", QUICK_TIMEOUT, json={})
