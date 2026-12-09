from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "docs" / "fixtures" / "deepseek"
ENV_FILE = ROOT / ".env"


def load_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_FILE.exists():
        return values
    for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        values[key.strip()] = value.strip()
    return values


def save(name: str, payload: Any) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    (FIXTURES / f"{name}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def chat_body(model: str, messages: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"model": model, "messages": messages}
    payload.update(extra)
    return payload


LONG_PREFIX = "这是一段用于触发前缀缓存的固定文本，内容必须足够长才会命中缓存。" * 60


async def v0_models(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    response = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
    body = _safe_json(response)
    save("v0_models", {"status": response.status_code, "body": body})
    names = [item.get("id") for item in body.get("data", [])] if isinstance(body, dict) else []
    return {"status": response.status_code, "models": names}


async def v1_stream_usage(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    body = chat_body(
        "deepseek-chat",
        [{"role": "user", "content": "say hi"}],
        stream=True,
        stream_options={"include_usage": True},
        max_tokens=8,
    )
    events: list[dict[str, Any]] = []
    started = time.perf_counter()
    first_delta_ms: int | None = None
    async with client.stream("POST", f"{base}/chat/completions", headers=_auth(key), json=body) as response:
        if response.status_code != 200:
            raw = await response.aread()
            save("v1_stream_usage_error", {"status": response.status_code, "body": raw.decode("utf-8", "replace")})
            return {"status": response.status_code, "supported": False}
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                continue
            events.append(event)
            if first_delta_ms is None and event.get("choices"):
                first_delta_ms = int((time.perf_counter() - started) * 1000)

    usage_events = [event for event in events if isinstance(event.get("usage"), dict)]
    save(
        "v1_stream_usage",
        {
            "status": response.status_code,
            "event_count": len(events),
            "usage_event_count": len(usage_events),
            "usage_event_index": [index for index, event in enumerate(events) if isinstance(event.get("usage"), dict)],
            "last_event": events[-1] if events else None,
            "ttfb_ms": first_delta_ms,
        },
    )
    return {
        "status": response.status_code,
        "events": len(events),
        "usage_returned": bool(usage_events),
        "usage_is_last": bool(events) and isinstance(events[-1].get("usage"), dict),
        "ttfb_ms": first_delta_ms,
        "usage": usage_events[-1]["usage"] if usage_events else None,
    }


async def v2_cache_fields(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    messages = [
        {"role": "system", "content": LONG_PREFIX},
        {"role": "user", "content": "回答一个字：好"},
    ]
    first = await client.post(
        f"{base}/chat/completions", headers=_auth(key), json=chat_body("deepseek-chat", messages, max_tokens=4)
    )
    await asyncio.sleep(2)
    second = await client.post(
        f"{base}/chat/completions", headers=_auth(key), json=chat_body("deepseek-chat", messages, max_tokens=4)
    )
    first_body, second_body = _safe_json(first), _safe_json(second)
    save("v2_cache_fields", {"first": first_body.get("usage"), "second": second_body.get("usage")})
    usage = second_body.get("usage", {}) if isinstance(second_body, dict) else {}
    prompt = usage.get("prompt_tokens", 0)
    hit = usage.get("prompt_cache_hit_tokens", 0)
    miss = usage.get("prompt_cache_miss_tokens", 0)
    return {
        "prompt_tokens": prompt,
        "cache_hit": hit,
        "cache_miss": miss,
        "hit_is_subset_of_prompt": hit <= prompt,
        "hit_plus_miss_equals_prompt": (hit + miss) == prompt if miss else None,
        "usage_keys": sorted(usage),
    }


async def v3_reasoning_usage(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    body = chat_body(
        "deepseek-reasoner",
        [{"role": "user", "content": "1+1 等于几？只回答数字"}],
        max_tokens=64,
    )
    response = await client.post(f"{base}/chat/completions", headers=_auth(key), json=body)
    payload = _safe_json(response)
    save("v3_reasoning_usage", payload)
    usage = payload.get("usage", {}) if isinstance(payload, dict) else {}
    details = usage.get("completion_tokens_details") or {}
    completion = usage.get("completion_tokens", 0)
    reasoning = details.get("reasoning_tokens", 0)
    message = ((payload.get("choices") or [{}])[0].get("message") or {}) if isinstance(payload, dict) else {}
    return {
        "status": response.status_code,
        "completion_tokens": completion,
        "reasoning_tokens": reasoning,
        "reasoning_is_subset_of_completion": reasoning <= completion,
        "has_reasoning_content_field": "reasoning_content" in message,
        "usage_keys": sorted(usage),
    }


async def v4_reasoning_stream(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    body = chat_body(
        "deepseek-reasoner",
        [{"role": "user", "content": "2+2 等于几？只回答数字"}],
        stream=True,
        stream_options={"include_usage": True},
        max_tokens=64,
    )
    delta_keys: list[str] = []
    reasoning_chars = 0
    content_chars = 0
    async with client.stream("POST", f"{base}/chat/completions", headers=_auth(key), json=body) as response:
        if response.status_code != 200:
            raw = await response.aread()
            save("v4_reasoning_stream_error", {"status": response.status_code, "body": raw.decode("utf-8", "replace")})
            return {"status": response.status_code}
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                continue
            try:
                event = json.loads(payload)
            except json.JSONDecodeError:
                continue
            for choice in event.get("choices") or []:
                delta = choice.get("delta") or {}
                for field in delta:
                    if field not in delta_keys:
                        delta_keys.append(field)
                reasoning_chars += len(delta.get("reasoning_content") or "")
                content_chars += len(delta.get("content") or "")
    save(
        "v4_reasoning_stream",
        {"delta_keys": delta_keys, "reasoning_chars": reasoning_chars, "content_chars": content_chars},
    )
    return {
        "status": response.status_code,
        "delta_fields": delta_keys,
        "has_reasoning_content": "reasoning_content" in delta_keys,
        "reasoning_chars": reasoning_chars,
        "content_chars": content_chars,
    }


async def v5_errors(client: httpx.AsyncClient, base: str) -> dict[str, Any]:
    bad_key = await client.post(
        f"{base}/chat/completions",
        headers=_auth("sk-invalid-key-for-probe"),
        json=chat_body("deepseek-chat", [{"role": "user", "content": "hi"}]),
    )
    bad_model = await client.post(
        f"{base}/chat/completions",
        headers=_auth(os.environ["PROBE_KEY"]),
        json=chat_body("no-such-model", [{"role": "user", "content": "hi"}]),
    )
    bad_body = await client.post(
        f"{base}/chat/completions",
        headers=_auth(os.environ["PROBE_KEY"]),
        json={"model": "deepseek-chat"},
    )
    result = {
        "bad_key": {"status": bad_key.status_code, "body": _safe_json(bad_key)},
        "bad_model": {"status": bad_model.status_code, "body": _safe_json(bad_model)},
        "bad_body": {"status": bad_body.status_code, "body": _safe_json(bad_body)},
    }
    save("v5_errors", result)
    return {
        "bad_key_status": bad_key.status_code,
        "bad_key_code": _error_code(result["bad_key"]["body"]),
        "bad_model_status": bad_model.status_code,
        "bad_model_code": _error_code(result["bad_model"]["body"]),
        "bad_body_status": bad_body.status_code,
        "bad_body_code": _error_code(result["bad_body"]["body"]),
        "retry_after_header": bad_key.headers.get("retry-after"),
    }


async def v6_balance(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    response = await client.get(f"{base}/user/balance", headers=_auth(key))
    body = _safe_json(response)
    save("v6_balance", {"status": response.status_code, "body": body})
    return {"status": response.status_code, "body": body}


async def v7_cancel_billing(client: httpx.AsyncClient, base: str, key: str) -> dict[str, Any]:
    before = await client.get(f"{base}/user/balance", headers=_auth(key))
    before_body = _safe_json(before)

    body = chat_body(
        "deepseek-chat",
        [{"role": "user", "content": "写一段 500 字的技术说明"}],
        stream=True,
        max_tokens=500,
    )
    async with client.stream("POST", f"{base}/chat/completions", headers=_auth(key), json=body) as response:
        if response.status_code != 200:
            raw = await response.aread()
            save("v7_cancel_error", {"status": response.status_code, "body": raw.decode("utf-8", "replace")})
            return {"status": response.status_code}
        received = 0
        async for _line in response.aiter_lines():
            received += 1
            if received > 12:
                break

    await asyncio.sleep(5)
    after = await client.get(f"{base}/user/balance", headers=_auth(key))
    after_body = _safe_json(after)
    save("v7_cancel_billing", {"before": before_body, "after": after_body, "chunks_received": received})
    return {
        "chunks_before_cancel": received,
        "before": _balance_of(before_body),
        "after": _balance_of(after_body),
        "changed": _balance_of(before_body) != _balance_of(after_body),
    }


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except Exception:  # noqa: BLE001  # probe: fall back to text when a provider returns non-JSON
        return {"_text": response.text[:500]}


def _error_code(body: Any) -> str | None:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            return error.get("code") or error.get("type")
    return None


def _balance_of(body: Any) -> str | None:
    if isinstance(body, dict):
        infos = body.get("balance_infos")
        if isinstance(infos, list) and infos:
            return str(infos[0].get("total_balance"))
    return None


async def main() -> None:
    config = load_env()
    key = config.get("DEEPSEEK_API_KEY_PRIMARY", "")
    base = config.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/")
    if not key:
        raise SystemExit("DEEPSEEK_API_KEY_PRIMARY is missing from .env")
    os.environ["PROBE_KEY"] = key

    results: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=90) as client:
        for name, coroutine in (
            ("v0_models", v0_models(client, base, key)),
            ("v1_stream_usage", v1_stream_usage(client, base, key)),
            ("v2_cache_fields", v2_cache_fields(client, base, key)),
            ("v3_reasoning_usage", v3_reasoning_usage(client, base, key)),
            ("v4_reasoning_stream", v4_reasoning_stream(client, base, key)),
            ("v5_errors", v5_errors(client, base)),
            ("v6_balance", v6_balance(client, base, key)),
            ("v7_cancel_billing", v7_cancel_billing(client, base, key)),
        ):
            try:
                results[name] = await coroutine
            except Exception as exc:  # noqa: BLE001  # probe: one failed probe must not stop the rest
                results[name] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
            print(f"[done] {name}")

    save("summary", results)
    print("\n=== summary ===")
    print(json.dumps(results, ensure_ascii=False, indent=2)[:4000])


if __name__ == "__main__":
    asyncio.run(main())
