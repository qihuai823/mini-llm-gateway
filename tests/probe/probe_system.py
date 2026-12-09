from __future__ import annotations

import asyncio
import os
import uuid

import httpx
from sqlalchemy import text

from app.config import get_settings
from app.main import app
from app.store.db import get_sessionmaker

PROD = os.environ["PROD_KEY"]
OTHER = os.environ["OTHER_ORG_KEY"]
HEAD = {"Authorization": f"Bearer {PROD}"}


def body(model: str, stream: bool = False, **extra: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
    }
    payload.update(extra)
    return payload


async def ledger_rows(limit: int = 20) -> list[tuple[object, ...]]:
    sessionmaker = get_sessionmaker(get_settings())
    async with sessionmaker() as session:
        result = await session.execute(
            text(
                "select alias,status,attempts,http_status,error_code,estimated,incomplete,cost_micros"
                " from spend_logs order by id desc limit :n"
            ),
            {"n": limit},
        )
        return [tuple(row) for row in result.all()]


async def main() -> None:
    results: list[tuple[str, str, str]] = []

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://gw", timeout=30) as client:

            async def post(headers: dict[str, str], payload: dict[str, object]) -> httpx.Response:
                return await client.post("/v1/chat/completions", headers=headers, json=payload)

            r = await post(HEAD, body("chat-mock"))
            results.append(("happy path", str(r.status_code), "200"))

            same = uuid.uuid4().hex
            r1 = await post({**HEAD, "x-request-id": same}, body("chat-mock"))
            r2 = await post({**HEAD, "x-request-id": same}, body("chat-mock"))
            results.append(("duplicate x-request-id", f"{r1.status_code}/{r2.status_code}", "200/200"))

            r = await post({**HEAD, "x-request-id": "not-a-uuid"}, body("chat-mock"))
            results.append(("malformed x-request-id", str(r.status_code), "200"))

            big = {"model": "chat-mock", "messages": [{"role": "user", "content": "x" * 1_100_000}]}
            r = await post(HEAD, big)
            results.append(("1.1MB body", f"{r.status_code}", "413"))

            r = await post(HEAD, body("chat-mock", max_tokens=0))
            results.append(("max_tokens=0", f"{r.status_code}", "400"))

            r = await post(HEAD, body("does-not-exist"))
            results.append(("unknown model", f"{r.status_code} {_code(r)}", "404 model_not_found"))

            r = await post({"Authorization": f"Bearer {OTHER}"}, body("chat-mock"))
            results.append(("cross-org alias", f"{r.status_code} {_code(r)}", "404 model_not_found"))

            r = await post(HEAD, body("chat-broken"))
            results.append(("upstream 500", f"{r.status_code} {_code(r)}", "502"))

            r = await post(HEAD, body("chat-fail"))
            results.append(("upstream 429", f"{r.status_code} {_code(r)}", "429"))

            async with client.stream("POST", "/v1/chat/completions", headers=HEAD, json=body("chat-mock", True)) as s:
                chunks = [chunk async for chunk in s.aiter_bytes()]
            joined = b"".join(chunks)
            results.append(
                (
                    "stream",
                    f"{s.status_code} frames={joined.count(b'data:')} done={b'[DONE]' in joined}",
                    "200 + [DONE]",
                )
            )

            try:
                async with client.stream(
                    "POST", "/v1/chat/completions", headers=HEAD, json=body("chat-mock", True)
                ) as s:
                    async for _ in s.aiter_bytes():
                        break
            except Exception as exc:  # noqa: BLE001  # probe: any failure mode is informative
                results.append(("abandon stream", type(exc).__name__, "no exception"))
            else:
                results.append(("abandon stream", "closed early", "closed early"))

            codes = await asyncio.gather(*[post(HEAD, body("chat-mock")) for _ in range(20)])
            ok = sum(1 for c in codes if c.status_code == 200)
            results.append(("20 concurrent", f"{ok}/20", "20/20"))

    await asyncio.sleep(0.6)
    print("\n--- probe results ---")
    for name, got, expected in results:
        print(f"{name:26} got={got:34} want={expected}")

    print("\n--- ledger rows (newest first) ---")
    for row in await ledger_rows(16):
        print(row)


def _code(response: httpx.Response) -> str:
    try:
        return str(response.json()["error"]["code"])
    except Exception:  # noqa: BLE001  # probe: body shape is what we are checking
        return response.text[:40]


if __name__ == "__main__":
    asyncio.run(main())
