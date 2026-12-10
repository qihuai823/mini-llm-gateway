"""One command that answers "is this thing actually working".

Runs the paths a reviewer would try by hand: liveness, readiness, model listing, a mock chat
(no cost), and the metrics endpoint. `--live` adds one real upstream call.

    python scripts/smoke.py
    python scripts/smoke.py --live
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def load_key(explicit: str | None) -> str | None:
    if explicit:
        return explicit
    keys_file = ROOT / ".dev-keys.json"
    if keys_file.exists():
        try:
            keys = json.loads(keys_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
        return keys.get("platform-prod")
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--key", default=None)
    parser.add_argument("--model", default="chat-mock")
    parser.add_argument("--live", action="store_true", help="also send one real upstream request")
    args = parser.parse_args()

    key = load_key(args.key)
    if key is None:
        print("no key: run `python scripts/seed.py --force` first, or pass --key")
        return 1

    checks: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append((name, ok, detail))

    with httpx.Client(timeout=120) as client:
        try:
            health = client.get(f"{args.url}/health")
            record("health", health.status_code == 200, f"HTTP {health.status_code}")
        except httpx.HTTPError as exc:
            print(f"cannot reach {args.url}: {exc}")
            print("start the gateway first: python -m uvicorn app.main:app --port 8080")
            return 1

        ready = client.get(f"{args.url}/ready")
        body = ready.json() if ready.headers.get("content-type", "").startswith("application/json") else {}
        record(
            "ready",
            ready.status_code == 200,
            f"HTTP {ready.status_code} db={body.get('database')} redis={body.get('redis')}",
        )

        headers = {"Authorization": f"Bearer {key}"}
        models = client.get(f"{args.url}/v1/models", headers=headers)
        names = [item.get("id") for item in models.json().get("data", [])] if models.status_code == 200 else []
        record("models", models.status_code == 200, f"HTTP {models.status_code} {names}")

        chat = client.post(
            f"{args.url}/v1/chat/completions",
            headers=headers,
            json={"model": args.model, "messages": [{"role": "user", "content": "say hi"}], "max_tokens": 8},
        )
        request_id = chat.headers.get("x-mini-request-id", "")[:12]
        record("chat (mock)", chat.status_code == 200, f"HTTP {chat.status_code} request={request_id}")

        metrics = client.get(f"{args.url}/metrics")
        record(
            "metrics",
            metrics.status_code == 200 and "gateway_requests_total" in metrics.text,
            f"HTTP {metrics.status_code} business_metrics={'gateway_requests_total' in metrics.text}",
        )

        if args.live:
            live = client.post(
                f"{args.url}/v1/chat/completions",
                headers=headers,
                json={
                    "model": "chat-fast",
                    "messages": [{"role": "user", "content": "reply with the single word: ok"}],
                    "max_tokens": 16,
                },
            )
            usage = live.json().get("usage", {}) if live.status_code == 200 else {}
            record(
                "chat (real upstream)",
                live.status_code == 200,
                f"HTTP {live.status_code} tokens={usage.get('prompt_tokens')}/{usage.get('completion_tokens')}",
            )

    width = max(len(name) for name, _, _ in checks)
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  {detail}")

    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        print(f"\n{failed} failed")
        return 1
    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
