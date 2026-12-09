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
    usage: dict[str, Any] | None = None
    ttft_ms: int | None = None
    aborted: bool = False
    events: int = 0
    finished: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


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
    content = delta.get("content") if isinstance(delta, dict) else None
    if not isinstance(content, str) or not content:
        return

    if state.ttft_ms is None:
        state.ttft_ms = int((time.perf_counter() - started) * 1000)
    state.text += content


async def relay(
    chunks: AsyncIterator[str], request: Request, started: float, state: StreamState
) -> AsyncIterator[bytes]:
    """Passes upstream text through unchanged while watching for usage and client disconnects."""
    parser = SseParser()
    try:
        async for text in chunks:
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
