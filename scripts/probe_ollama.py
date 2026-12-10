"""Probe a local Ollama server through its OpenAI-compatible surface.

Same rules as `probe_deepseek.py`: hit the upstream directly, never through the gateway, and keep
the raw responses as fixtures so the claims in `docs/OLLAMA_VERIFIED.md` can be re-checked.

    python scripts/probe_ollama.py [--model qwen2.5:3b]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "docs" / "fixtures" / "ollama"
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


def safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


async def v0_version(client: httpx.AsyncClient, native_root: str) -> dict[str, Any]:
    response = await client.get(f"{native_root}/api/version")
    body = safe_json(response)
    save("v0_version", {"status": response.status_code, "body": body})
    version = body.get("version") if isinstance(body, dict) else None
    return {"status": response.status_code, "version": version}


async def v1_models(client: httpx.AsyncClient, base: str) -> dict[str, Any]:
    """The OpenAI surface must list tags, otherwise the gateway cannot tell what is installed."""
    response = await client.get(f"{base}/models")
    body = safe_json(response)
    save("v1_models", {"status": response.status_code, "body": body})
    names = [item.get("id") for item in body.get("data", [])] if isinstance(body, dict) else []
    return {"status": response.status_code, "models": names}


async def v2_nonstream_usage(client: httpx.AsyncClient, base: str, model: str) -> dict[str, Any]:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with exactly one word: ping"}],
        "max_tokens": 16,
        "stream": False,
    }
    started = time.perf_counter()
    response = await client.post(f"{base}/chat/completions", json=body)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    payload = safe_json(response)
    save("v2_nonstream", {"status": response.status_code, "body": payload, "elapsed_ms": elapsed_ms})

    usage = payload.get("usage") if isinstance(payload, dict) else None
    keys = sorted(usage) if isinstance(usage, dict) else []
    return {"status": response.status_code, "usage_keys": keys, "elapsed_ms": elapsed_ms}


async def _stream(client: httpx.AsyncClient, base: str, model: str, *, include_usage: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "Count from one to five."}],
        "max_tokens": 48,
        "stream": True,
    }
    if include_usage:
        body["stream_options"] = {"include_usage": True}

    events: list[Any] = []
    usage: Any = None
    first_delta_ms: int | None = None
    started = time.perf_counter()

    async with client.stream("POST", f"{base}/chat/completions", json=body) as response:
        if response.status_code != 200:
            raw = await response.aread()
            return {"status": response.status_code, "body": raw.decode("utf-8", "replace")}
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
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
            choices = event.get("choices")
            if first_delta_ms is None and isinstance(choices, list) and choices:
                delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                if isinstance(delta, dict) and delta.get("content"):
                    first_delta_ms = int((time.perf_counter() - started) * 1000)

    total_ms = int((time.perf_counter() - started) * 1000)
    return {
        "status": 200,
        "events": len(events),
        "usage": usage,
        "usage_keys": sorted(usage) if isinstance(usage, dict) else [],
        "ttft_ms": first_delta_ms,
        "total_ms": total_ms,
    }


async def v3_stream_opt_in(client: httpx.AsyncClient, base: str, model: str) -> dict[str, Any]:
    result = await _stream(client, base, model, include_usage=True)
    save("v3_stream_opt_in", result)
    return result


async def v4_stream_no_options(client: httpx.AsyncClient, base: str, model: str) -> dict[str, Any]:
    result = await _stream(client, base, model, include_usage=False)
    save("v4_stream_default", result)
    return result


async def v5_error_shape(client: httpx.AsyncClient, base: str) -> dict[str, Any]:
    body = {"model": "definitely-not-installed:0b", "messages": [{"role": "user", "content": "hi"}]}
    response = await client.post(f"{base}/chat/completions", json=body)
    payload = safe_json(response)
    save("v5_error", {"status": response.status_code, "body": payload})
    error = payload.get("error") if isinstance(payload, dict) else None
    shape = "openai" if isinstance(error, dict) and "message" in error else "unknown"
    return {"status": response.status_code, "shape": shape}


async def v6_extra_parameters(client: httpx.AsyncClient, base: str, model: str) -> dict[str, Any]:
    """The adapter forwards the whole ChatRequest surface; make sure none of it is rejected."""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 8,
        "temperature": 0.2,
        "top_p": 0.9,
        "stop": ["\n\n"],
        "stream": False,
    }
    response = await client.post(f"{base}/chat/completions", json=body)
    save("v6_extra_parameters", {"status": response.status_code, "body": safe_json(response)})
    return {"status": response.status_code}


def tokens_per_second(result: dict[str, Any]) -> float | None:
    usage = result.get("usage")
    total_ms = result.get("total_ms")
    if not isinstance(usage, dict) or not isinstance(total_ms, int) or total_ms <= 0:
        return None
    completion = usage.get("completion_tokens")
    if not isinstance(completion, int) or completion <= 0:
        return None
    return round(completion / (total_ms / 1000), 2)


def render_doc(base: str, model: str, checks: list[dict[str, Any]], reachable: bool) -> str:
    """The doc is generated from the run, so it cannot drift away from what the server did."""
    lines = [
        "# Ollama 行为实测",
        "",
        "> 本文件由 `scripts/probe_ollama.py` 生成，内容来自一次真实运行，不是手写的声明。",
        "> 原始响应保存在 `docs/fixtures/ollama/`。",
        "",
        f"- 上游地址：`{base}`",
        f"- 模型：`{model}`",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
    ]

    if not reachable:
        lines += [
            "## 结论：上游不可达，本文件未生成任何已验证结论",
            "",
            "本地没有运行 Ollama，因此下面的行为全部是**未验证**状态。",
            "装好之后重跑 `python scripts/probe_ollama.py` 会覆盖本文件。",
            "",
            "```",
            "ollama serve",
            "ollama pull qwen2.5:3b",
            "python scripts/probe_ollama.py",
            "```",
        ]
        return "\n".join(lines) + "\n"

    lines += ["## 结果", "", "| # | 项 | 结论 |", "| --- | --- | --- |"]
    for check in checks:
        lines.append(f"| {check['id']} | {check['name']} | {check['verdict']} |")

    lines += ["", "## 对网关的影响", ""]
    for check in checks:
        if check.get("impact"):
            lines.append(f"- **{check['id']}** {check['impact']}")
    lines += [
        "",
        "## 已知限制",
        "",
        "- 本地模型没有真实账单，价格表里的单价是**配额单位**而不是钱（见 `scripts/seed.py`）。",
        "- 单机推理的吞吐取决于本机硬件，与托管厂商的并发模型不同。",
        "",
    ]
    return "\n".join(lines)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=None)
    args = parser.parse_args()

    env = {**load_env(), **os.environ}
    base = env.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")
    model = args.model or env.get("OLLAMA_MODEL", "qwen2.5:3b")
    native_root = base.rstrip("/").removesuffix("/v1")

    print(f"base   : {base}")
    print(f"model  : {model}")
    print()

    checks: list[dict[str, Any]] = []
    reachable = True

    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=3.0)) as client:
        try:
            await client.get(f"{native_root}/api/version")
        except httpx.HTTPError as exc:
            reachable = False
            print(f"cannot reach {native_root}: {type(exc).__name__}")
        else:
            version = await v0_version(client, native_root)
            print(f"V0  /api/version           status={version['status']} version={version['version']}")
            checks.append(
                {
                    "id": "V0",
                    "name": "/api/version",
                    "verdict": f"HTTP {version['status']}，版本 `{version['version']}`",
                    "impact": "无，仅用于确认探针打的是同一个运行时。",
                }
            )

            models = await v1_models(client, base)
            print(f"V1  /v1/models             status={models['status']} models={models['models']}")
            checks.append(
                {
                    "id": "V1",
                    "name": "OpenAI 兼容的模型列表",
                    "verdict": f"HTTP {models['status']}，已安装：{models['models']}",
                    "impact": "网关据此知道这个上游能提供哪些 tag。",
                }
            )

            nonstream = await v2_nonstream_usage(client, base, model)
            print(f"V2  non-stream usage       status={nonstream['status']} keys={nonstream['usage_keys']}")
            nonstream_verdict = (
                f"HTTP {nonstream['status']}，字段：{nonstream['usage_keys']}，耗时 {nonstream['elapsed_ms']} ms"
            )
            checks.append(
                {
                    "id": "V2",
                    "name": "非流式 usage 字段",
                    "verdict": nonstream_verdict,
                    "impact": "决定 `OllamaAdapter.normalize_usage` 能拿到什么，缓存与推理字段缺失时记 0 而不是瞎猜。",
                }
            )

            opt_in = await v3_stream_opt_in(client, base, model)
            print(
                f"V3  stream +stream_options status={opt_in['status']} events={opt_in['events']} "
                f"usage_keys={opt_in['usage_keys']} ttft_ms={opt_in['ttft_ms']} "
                f"tok/s={tokens_per_second(opt_in)}"
            )
            checks.append(
                {
                    "id": "V3",
                    "name": "流式 + `stream_options.include_usage`",
                    "verdict": (
                        f"HTTP {opt_in['status']}，{opt_in['events']} 个事件，usage 字段 {opt_in['usage_keys']}，"
                        f"首字 {opt_in['ttft_ms']} ms"
                    ),
                    "impact": "若这里拿不到 usage，流式计费会退化成估算并标记 `estimated=true`。",
                }
            )

            default = await v4_stream_no_options(client, base, model)
            print(
                f"V4  stream default         status={default['status']} events={default['events']} "
                f"usage_keys={default['usage_keys']} ttft_ms={default['ttft_ms']}"
            )
            default_verdict = (
                f"HTTP {default['status']}，{default['events']} 个事件，usage 字段 {default['usage_keys']}"
            )
            checks.append(
                {
                    "id": "V4",
                    "name": "流式（不传 stream_options）",
                    "verdict": default_verdict,
                    "impact": "网关总是注入 `include_usage`，这一条用来确认注入前后行为差异。",
                }
            )

            error = await v5_error_shape(client, base)
            print(f"V5  unknown model          status={error['status']} error_shape={error['shape']}")
            checks.append(
                {
                    "id": "V5",
                    "name": "未知模型的错误形态",
                    "verdict": f"HTTP {error['status']}，结构 `{error['shape']}`",
                    "impact": "决定错误映射表要不要为本地上游加覆盖项。",
                }
            )

            extra = await v6_extra_parameters(client, base, model)
            print(f"V6  sampling parameters    status={extra['status']}")
            checks.append(
                {
                    "id": "V6",
                    "name": "采样参数透传",
                    "verdict": f"HTTP {extra['status']}",
                    "impact": "网关会原样转发 temperature / top_p / stop，本地上游不能拒收。",
                }
            )

    doc = render_doc(base, model, checks, reachable)
    target = ROOT / "docs" / "OLLAMA_VERIFIED.md"
    target.write_text(doc, encoding="utf-8")

    print()
    if reachable:
        print(f"fixtures written to {FIXTURES}")
    print(f"report written to {target}")


if __name__ == "__main__":
    asyncio.run(main())
