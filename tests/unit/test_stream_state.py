"""Fixes for gaps G1 (stream deadline), G5 (tool-call billing) and G9 (TTFT for tool turns)."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator

import pytest

from app.stream.relay import StreamState, collect_payload, relay
from app.usage.estimate import estimate_tokens


class FakeRequest:
    def __init__(self, disconnected: bool = False) -> None:
        self._disconnected = disconnected

    async def is_disconnected(self) -> bool:
        return self._disconnected


def tool_delta(arguments: str) -> str:
    event = {
        "choices": [
            {
                "delta": {
                    "tool_calls": [
                        {"index": 0, "id": "call_1", "function": {"name": "get_weather", "arguments": arguments}}
                    ]
                },
                "finish_reason": None,
            }
        ]
    }
    import json

    return json.dumps(event)


def test_tool_call_arguments_are_billable_text() -> None:
    state = StreamState()

    collect_payload(tool_delta('{"city":'), state, time.perf_counter())
    collect_payload(tool_delta('"Shanghai"}'), state, time.perf_counter())

    # Without this, a vendor that omits usage produced an output estimate of zero (gap G5).
    assert state.tool_text == '{"city":"Shanghai"}'
    assert state.text == ""
    assert estimate_tokens(state.billable_text) > 0


def test_ttft_is_recorded_for_a_tool_only_turn() -> None:
    state = StreamState()
    started = time.perf_counter() - 0.05

    collect_payload(tool_delta("{}"), state, started)

    # A tool-only first delta is still a first byte; recording TTFT only for text made these NULL.
    assert state.ttft_ms is not None
    assert state.ttft_ms >= 40


async def chunks(count: int) -> AsyncIterator[str]:
    for index in range(count):
        yield f'data: {{"choices":[{{"delta":{{"content":"{index}"}}}}]}}\n\n'


async def test_relay_stops_when_the_total_deadline_passed() -> None:
    state = StreamState()
    # Pretend the request started 10 seconds ago with a 1 second budget: the first chunk must stop it.
    started = time.perf_counter() - 10

    produced = [chunk async for chunk in relay(chunks(5), FakeRequest(), started, state, total_s=1.0)]

    assert produced == []
    assert state.timed_out is True
    assert state.aborted is True


async def test_relay_keeps_going_within_the_deadline() -> None:
    state = StreamState()
    produced = [chunk async for chunk in relay(chunks(3), FakeRequest(), time.perf_counter(), state, total_s=30.0)]

    assert len(produced) == 3
    assert state.timed_out is False
    assert state.text == "012"


async def test_client_disconnect_stops_the_relay() -> None:
    state = StreamState()
    produced = [chunk async for chunk in relay(chunks(5), FakeRequest(disconnected=True), time.perf_counter(), state)]

    assert produced == []
    assert state.aborted is True
    assert state.timed_out is False


@pytest.mark.parametrize("payload", ["not json", "[]", '{"choices":[]}'])
def test_malformed_frames_do_not_raise(payload: str) -> None:
    state = StreamState()
    collect_payload(payload, state, time.perf_counter())
    assert state.usage is None
    assert state.events == 0
