from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from starlette.requests import Request

from app.stream.sse import DONE_MARKER, SseParser


@dataclass(slots=True)
class StreamState:
    text: str = ""
    tool_text: str = ""
    usage: dict[str, Any] | None = None
    ttft_ms: int | None = None
    aborted: bool = False
    timed_out: bool = False
    events: int = 0
    finished: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def billable_text(self) -> str:
        """Text plus tool-call arguments: both are output the vendor will bill for."""
        return self.text + self.tool_text


def collect_payload(payload: str, state: StreamState, started: float) -> None:
    if payload == DONE_MARKER:
        state.finished = True
        return

    try:
        event = json.loads(payload)
    except json.JSONDecodeError:
        return
    if not isinstance(event, dict):
        return

    if isinstance(event.get("usage"), dict):
        state.usage = event["usage"]

    choices = event.get("choices")
    if not isinstance(choices, list) or not choices:
        return

    delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
    if not isinstance(delta, dict):
        return

    content = delta.get("content")
    tool_calls = delta.get("tool_calls")

    # TTFT means "first useful byte to the client", so a tool-call delta counts too. Recording it
    # only for text made every tool-only agent turn report a NULL first-response latency.
    if state.ttft_ms is None and (content or tool_calls):
        state.ttft_ms = int((time.perf_counter() - started) * 1000)

    if isinstance(content, str) and content:
        state.text += content

    # Tool arguments arrive in fragments and are billed as output; ignoring them made the fallback
    # estimate report zero output tokens when the vendor omitted usage (gap G5).
    if isinstance(tool_calls, list):
        for call in tool_calls:
            function = call.get("function") if isinstance(call, dict) else None
            arguments = function.get("arguments") if isinstance(function, dict) else None
            if isinstance(arguments, str):
                state.tool_text += arguments


async def relay(
    chunks: AsyncIterator[str],
    request: Request,
    started: float,
    state: StreamState,
    total_s: float = 0.0,
) -> AsyncIterator[bytes]:
    """Passes upstream text through unchanged while watching for usage, disconnects and deadlines."""
    parser = SseParser()
    try:
        async for text in chunks:
            if total_s and time.perf_counter() - started > total_s:
                # Without this, a slow-drip stream holds the connection and its budget ticket until
                # the ticket TTL expires (gap G1).
                state.timed_out = True
                state.aborted = True
                return
            if await request.is_disconnected():
                state.aborted = True
                return
            for payload in parser.feed(text):
                state.events += 1
                collect_payload(payload, state, started)
            yield text.encode("utf-8")
        for payload in parser.flush():
            state.events += 1
            collect_payload(payload, state, started)
    except (GeneratorExit, ConnectionError):
        state.aborted = True
        raise
