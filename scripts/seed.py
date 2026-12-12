from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select

from app.auth.virtual_key import generate_key
from app.config import get_settings, read_dotenv
from app.crypto import encrypt
from app.store import db
from app.store.models import (
    ApiKey,
    Budget,
    Deployment,
    ModelAccess,
    ModelAlias,
    Organization,
    PriceVersion,
    ProviderCredential,
    SpendLog,
    Team,
)

"""USD per 1M tokens, taken from
https://api-docs.deepseek.com/quick_start/pricing on 2026-12-10.

The vendor halves its rates off-peak, so the columns hold the OFF-PEAK numbers and the peak window
doubles them. Peak hours are 01:00-04:00 and 06:00-10:00 UTC, Monday to Friday.
"""

PEAK_WINDOWS = [[60, 240], [360, 600]]

DEEPSEEK_PRICES = {
    "deepseek-flash": {
        "input_micros_per_1m": 150_000,  # $0.15
        "cached_micros_per_1m": 3_000,  # $0.003
        "output_micros_per_1m": 600_000,  # $0.60
        "reasoning_micros_per_1m": None,  # thinking tokens are billed as output
        # https://api-docs.deepseek.com/quick_start/pricing — "MAX OUTPUT: MAXIMUM: 384K".
        # Thinking mode is on by default with no separate reasoning figure, so reasoning is bounded
        # by the same number. Verified 2026-12-12.
        "max_output_tokens": 384 * 1024,
        "max_reasoning_tokens": 384 * 1024,
    },
    "deepseek-v4-pro": {
        "input_micros_per_1m": 660_000,  # $0.66
        "cached_micros_per_1m": 22_000,  # $0.022
        "output_micros_per_1m": 1_980_000,  # $1.98
        "reasoning_micros_per_1m": None,
        "max_output_tokens": 384 * 1024,
        "max_reasoning_tokens": 384 * 1024,
    },
}

"""CNY per 1M tokens, taken from
https://help.aliyun.com/zh/model-studio/qwen3-8-flash on 2026-12-10 (华北2 北京, 原价).

Qwen has no peak/off-peak split, so the multiplier stays unset. Note the currency is CNY while
DeepSeek's rows are USD: `spend_logs.currency` keeps them apart per row, but any total that sums
`cost_micros` across vendors is mixing units. See docs/PRICING.md.
"""

QWEN_PRICES = {
    "qwen3.8-flash": {
        "input_micros_per_1m": 800_000,  # 0.8 元
        "cached_micros_per_1m": 100_000,  # 0.1 元, cache hit
        "output_micros_per_1m": 2_700_000,  # 2.7 元
        "reasoning_micros_per_1m": None,  # thinking tokens are billed as output
        # https://help.aliyun.com/zh/model-studio/qwen3-8-flash — 最大输出 131072,
        # 最大思维链长度 262144. Verified 2026-12-12.
        "max_output_tokens": 131_072,
        "max_reasoning_tokens": 262_144,
    },
}


def next_utc_midnight(now: datetime | None = None) -> datetime:
    current = now or datetime.now(UTC)
    return (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


async def main(force: bool = False) -> list[tuple[str, str]]:
    settings = get_settings()
    provider_env = {**read_dotenv(), **os.environ}
    sessionmaker = db.get_sessionmaker(settings)

    async with sessionmaker() as session:
        existing = (await session.execute(select(Organization.id))).first()
        if existing is not None and not force:
            print("database already seeded, pass --force to reset")
            return []
        if force:
            print("--force wipes spend_logs too")
            tables = (
                SpendLog,
                Budget,
                ModelAccess,
                Deployment,
                ProviderCredential,
                ModelAlias,
                PriceVersion,
                ApiKey,
                Team,
                Organization,
            )
            for model in tables:
                await session.execute(delete(model))

        org = Organization(name="acme")
        session.add(org)
        await session.flush()

        platform = Team(org_id=org.id, name="platform")
        research = Team(org_id=org.id, name="research")
        session.add_all([platform, research])
        await session.flush()

        aliases = [
            ModelAlias(org_id=org.id, alias="chat-fast", description="cheap general model"),
            ModelAlias(org_id=org.id, alias="chat-think", description="reasoning model"),
            ModelAlias(org_id=org.id, alias="chat-local", description="local model served by Ollama"),
            ModelAlias(org_id=org.id, alias="chat-mock", description="mock upstream for tests"),
            ModelAlias(org_id=org.id, alias="chat-fail", description="mock upstream that always rate limits"),
            ModelAlias(org_id=org.id, alias="chat-broken", description="mock upstream that always 500s"),
        ]
        session.add_all(aliases)
        await session.flush()
        by_alias = {alias.alias: alias for alias in aliases}

        primary_key = provider_env.get("DEEPSEEK_API_KEY_PRIMARY", "placeholder-not-a-real-key")
        backup_key = provider_env.get("DEEPSEEK_API_KEY_SECONDARY") or provider_env.get(
            "DEEPSEEK_API_KEY_BACKUP", "placeholder-not-a-real-key"
        )
        deepseek_url = provider_env.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
        ollama_url = provider_env.get("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        ollama_model = provider_env.get("OLLAMA_MODEL", "qwen2.5:3b")
        qwen_key = provider_env.get("QWEN_API_KEY", "placeholder-not-a-real-key")

        credentials = [
            ProviderCredential(
                org_id=org.id,
                provider="deepseek",
                name="deepseek-primary",
                base_url=deepseek_url,
                secret_cipher=encrypt(settings, primary_key),
                secret_hint=primary_key[-4:],
            ),
            ProviderCredential(
                org_id=org.id,
                provider="deepseek",
                name="deepseek-backup",
                base_url=deepseek_url,
                secret_cipher=encrypt(settings, backup_key),
                secret_hint=backup_key[-4:],
            ),
            ProviderCredential(
                org_id=org.id,
                provider="mock",
                name="mock-local",
                base_url="mock://upstream",
                secret_cipher=b"",
                secret_hint="none",  # noqa: S106  # last-four hint, not a credential
            ),
            ProviderCredential(
                org_id=org.id,
                provider="ollama",
                name="ollama-local",
                base_url=ollama_url,
                secret_cipher=b"",
                secret_hint="none",  # noqa: S106  # a loopback server takes no credential
            ),
            ProviderCredential(
                org_id=org.id,
                provider="qwen",
                name="qwen-primary",
                base_url=provider_env.get("QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
                secret_cipher=encrypt(settings, qwen_key),
                secret_hint=qwen_key[-4:],
            ),
        ]
        session.add_all(credentials)
        await session.flush()
        primary, backup, mock_cred, ollama_cred, qwen_cred = credentials

        deployments = [
            Deployment(
                alias_id=by_alias["chat-fast"].id,
                credential_id=primary.id,
                upstream_model="deepseek-flash",
                tier="standard",
                priority=1,
                weight=1,
            ),
            Deployment(
                alias_id=by_alias["chat-fast"].id,
                credential_id=backup.id,
                upstream_model="deepseek-flash",
                tier="standard",
                priority=2,
                weight=1,
            ),
            # Third in line, and the only one from a different vendor: this is what makes
            # "cross-vendor failover" a real code path instead of a mock-only claim.
            Deployment(
                alias_id=by_alias["chat-fast"].id,
                credential_id=qwen_cred.id,
                upstream_model="qwen3.8-flash",
                tier="standard",
                priority=3,
                weight=1,
            ),
            Deployment(
                alias_id=by_alias["chat-think"].id,
                credential_id=primary.id,
                upstream_model="deepseek-v4-pro",
                tier="reasoning",
                priority=1,
                weight=1,
            ),
            Deployment(
                alias_id=by_alias["chat-mock"].id,
                credential_id=mock_cred.id,
                upstream_model="ok",
                tier="test",
                priority=1,
                weight=1,
            ),
            Deployment(
                alias_id=by_alias["chat-mock"].id,
                credential_id=mock_cred.id,
                upstream_model="rate-limit",
                tier="test",
                priority=2,
                weight=1,
            ),
            Deployment(
                alias_id=by_alias["chat-fail"].id,
                credential_id=mock_cred.id,
                upstream_model="rate-limit",
                tier="test",
                priority=1,
                weight=1,
            ),
            Deployment(
                alias_id=by_alias["chat-broken"].id,
                credential_id=mock_cred.id,
                upstream_model="server-error",
                tier="test",
                priority=1,
                weight=1,
            ),
            Deployment(
                alias_id=by_alias["chat-local"].id,
                credential_id=ollama_cred.id,
                upstream_model=ollama_model,
                tier="local",
                priority=1,
                weight=1,
                # Ollama serialises inference for a given model, so the gateway must not hand it
                # more concurrent requests than it can actually run. The slot cap stays at 1.
                max_concurrency=1,
                # A cold start loads the weights before the first token; the default 30s TTFB
                # would trip the breaker on the first request after the model was evicted.
                timeouts={"ttfb_ms": 180_000, "total_ms": 600_000},
            ),
        ]
        session.add_all(deployments)

        session.add_all(
            [
                ModelAccess(team_id=platform.id, alias_id=by_alias["chat-fast"].id),
                ModelAccess(team_id=platform.id, alias_id=by_alias["chat-mock"].id),
                ModelAccess(team_id=platform.id, alias_id=by_alias["chat-fail"].id),
                ModelAccess(team_id=platform.id, alias_id=by_alias["chat-broken"].id),
                ModelAccess(team_id=platform.id, alias_id=by_alias["chat-local"].id),
                ModelAccess(team_id=research.id, alias_id=by_alias["chat-fast"].id),
                ModelAccess(team_id=research.id, alias_id=by_alias["chat-think"].id),
                ModelAccess(team_id=research.id, alias_id=by_alias["chat-mock"].id),
                ModelAccess(team_id=research.id, alias_id=by_alias["chat-local"].id),
            ]
        )

        for model_name, price in DEEPSEEK_PRICES.items():
            session.add(
                PriceVersion(
                    provider="deepseek",
                    upstream_model=model_name,
                    version=1,
                    currency="USD",
                    input_micros_per_1m=price["input_micros_per_1m"],
                    cached_micros_per_1m=price["cached_micros_per_1m"],
                    output_micros_per_1m=price["output_micros_per_1m"],
                    reasoning_micros_per_1m=price["reasoning_micros_per_1m"],
                    max_output_tokens=price["max_output_tokens"],
                    max_reasoning_tokens=price["max_reasoning_tokens"],
                    source_url="https://api-docs.deepseek.com/quick_start/pricing",
                    verified_at=datetime(2026, 12, 12, tzinfo=UTC),
                    peak_multiplier_bp=20_000,
                    peak_windows=PEAK_WINDOWS,
                    peak_weekdays_only=True,
                    effective_from=datetime.now(UTC),
                )
            )

        for model_name, price in QWEN_PRICES.items():
            session.add(
                PriceVersion(
                    provider="qwen",
                    upstream_model=model_name,
                    version=1,
                    currency="CNY",
                    input_micros_per_1m=price["input_micros_per_1m"],
                    cached_micros_per_1m=price["cached_micros_per_1m"],
                    output_micros_per_1m=price["output_micros_per_1m"],
                    reasoning_micros_per_1m=price["reasoning_micros_per_1m"],
                    max_output_tokens=price["max_output_tokens"],
                    max_reasoning_tokens=price["max_reasoning_tokens"],
                    source_url="https://help.aliyun.com/zh/model-studio/qwen3-8-flash",
                    verified_at=datetime(2026, 12, 12, tzinfo=UTC),
                    effective_from=datetime.now(UTC),
                )
            )

        # Every mock behaviour needs a price row: an unpriced model is rejected once budget
        # enforcement is on, and the fault-injection aliases (chat-broken / chat-fail) are demos.
        for mock_model in ("ok", "server-error", "rate-limit", "no-usage", "slow"):
            session.add(
                PriceVersion(
                    provider="mock",
                    upstream_model=mock_model,
                    version=1,
                    currency="CNY",
                    input_micros_per_1m=2_000_000,
                    cached_micros_per_1m=500_000,
                    output_micros_per_1m=3_000_000,
                    reasoning_micros_per_1m=None,
                    effective_from=datetime.now(UTC),
                )
            )

        session.add(
            PriceVersion(
                provider="ollama",
                upstream_model=ollama_model,
                version=1,
                currency="CNY",
                # A quota unit, not money: local inference has no marginal cost. It must not be
                # zero, though, because estimate_micros returns 0 for a zero-priced deployment
                # and acquisition then skips budget reservation altogether.
                input_micros_per_1m=100_000,
                cached_micros_per_1m=25_000,
                output_micros_per_1m=150_000,
                reasoning_micros_per_1m=None,
                effective_from=datetime.now(UTC),
            )
        )

        session.add(
            Budget(
                scope_type="team",
                scope_id=platform.id,
                period="daily",
                limit_micros=10_000_000,
                soft_limit_micros=8_000_000,
                action="block",
                reset_at=next_utc_midnight(),
            )
        )

        issued: list[tuple[str, str]] = []
        for team, name in ((platform, "platform-prod"), (platform, "platform-ci"), (research, "research-dev")):
            token, digest, prefix = generate_key()
            session.add(ApiKey(team_id=team.id, name=name, key_prefix=prefix, key_hash=digest))
            issued.append((name, token))

        globex = Organization(name="globex")
        session.add(globex)
        await session.flush()
        globex_team = Team(org_id=globex.id, name="external")
        session.add(globex_team)
        await session.flush()
        token, digest, prefix = generate_key()
        session.add(ApiKey(team_id=globex_team.id, name="globex-main", key_prefix=prefix, key_hash=digest))
        issued.append(("globex-main", token))

        await session.commit()

    print("seed complete")
    print("prices are USD from docs/PRICING.md; re-check the vendor page before trusting them")
    for name, token in issued:
        print(f"  {name}: {token}")
    return issued


if __name__ == "__main__":
    import sys

    issued_keys = asyncio.run(main(force="--force" in sys.argv))
    keys_file = Path(__file__).resolve().parent.parent / ".dev-keys.json"
    keys_file.write_text(json.dumps(dict(issued_keys), indent=2), encoding="utf-8")
    print(f"keys also written to {keys_file.name} for scripts/smoke.py (gitignored)")
