from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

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

DEEPSEEK_PRICES = {
    # Placeholder rates. The live /models endpoint reports deepseek-flash and deepseek-v4-pro;
    # prices must be filled from the vendor pricing page before any cost number is trusted.
    "deepseek-flash": {
        "input_micros_per_1m": 2_000_000,
        "cached_micros_per_1m": 500_000,
        "output_micros_per_1m": 3_000_000,
        "reasoning_micros_per_1m": 3_000_000,
    },
    "deepseek-v4-pro": {
        "input_micros_per_1m": 4_000_000,
        "cached_micros_per_1m": 1_000_000,
        "output_micros_per_1m": 16_000_000,
        "reasoning_micros_per_1m": 16_000_000,
    },
}


def next_utc_midnight(now: datetime | None = None) -> datetime:
    current = now or datetime.now(UTC)
    return (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


async def main(force: bool = False) -> None:
    settings = get_settings()
    provider_env = {**read_dotenv(), **os.environ}
    sessionmaker = db.get_sessionmaker(settings)

    async with sessionmaker() as session:
        existing = (await session.execute(select(Organization.id))).first()
        if existing is not None and not force:
            print("database already seeded, pass --force to reset")
            return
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
        ]
        session.add_all(credentials)
        await session.flush()
        primary, backup, mock_cred, ollama_cred = credentials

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
                    currency="CNY",
                    input_micros_per_1m=price["input_micros_per_1m"],
                    cached_micros_per_1m=price["cached_micros_per_1m"],
                    output_micros_per_1m=price["output_micros_per_1m"],
                    reasoning_micros_per_1m=price["reasoning_micros_per_1m"],
                    effective_from=datetime.now(UTC),
                )
            )

        session.add(
            PriceVersion(
                provider="mock",
                upstream_model="ok",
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
    print("prices are placeholders, verify against vendor docs before trusting any number")
    for name, token in issued:
        print(f"  {name}: {token}")


if __name__ == "__main__":
    import sys

    asyncio.run(main(force="--force" in sys.argv))
