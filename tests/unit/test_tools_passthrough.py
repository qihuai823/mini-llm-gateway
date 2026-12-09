"""An agent is only an agent if its tool calls survive the gateway.

These tests pin the pass-through, because dropping `tools` fails silently: the model just answers
without calling anything and nothing looks broken.
"""

from __future__ import annotations

from typing import Any

from app.providers.base import ChatRequest
from app.providers.deepseek import DeepSeekAdapter
from app.schemas.chat import to_chat_request

WEATHER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Return the weather for a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    },
}


def test_tools_reach_the_upstream_body() -> None:
    request = ChatRequest(
        alias="chat-fast",
        messages=({"role": "user", "content": "weather in Shanghai?"},),
        tools=(WEATHER_TOOL,),
        tool_choice="auto",
    )
    call = DeepSeekAdapter().prepare(
        base_url="https://api.deepseek.com",
        secret="test-key",  # noqa: S106  # placeholder, never leaves the test,
        upstream_model="deepseek-flash",
        request=request,
    )
    assert call.json_body["tools"] == [WEATHER_TOOL]
    assert call.json_body["tool_choice"] == "auto"


def test_no_tools_means_no_tools_key() -> None:
    request = ChatRequest(alias="chat-fast", messages=({"role": "user", "content": "hi"},))
    call = DeepSeekAdapter().prepare(
        base_url="https://api.deepseek.com",
        secret="test-key",  # noqa: S106  # placeholder, never leaves the test
        upstream_model="deepseek-flash",
        request=request,
    )
    assert "tools" not in call.json_body
    assert "tool_choice" not in call.json_body


def test_tool_messages_survive_the_schema() -> None:
    """Assistant tool_calls and tool results must not be stripped on the way in."""
    payload = {
        "model": "chat-fast",
        "messages": [
            {"role": "user", "content": "weather in Shanghai?"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city":"Shanghai"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "22C and sunny"},
        ],
        "tools": [WEATHER_TOOL],
    }

    from app.schemas.chat import parse_body

    body = parse_body(payload)
    request = to_chat_request(body)

    assert request.tools == (WEATHER_TOOL,)
    assistant = request.messages[1]
    assert assistant["tool_calls"][0]["function"]["name"] == "get_weather"
    tool_message = request.messages[2]
    assert tool_message["tool_call_id"] == "call_1"
