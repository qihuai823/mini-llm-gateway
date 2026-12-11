"""Add a vendor key to a running gateway without touching code.

This is the LiteLLM-shaped workflow: paste a base URL and a key, and the vendor becomes callable
because it speaks the OpenAI protocol.

    python scripts/add_provider.py \
        --provider moonshot --base-url https://api.moonshot.cn/v1 --api-key sk-xxx \
        --alias chat-fast --upstream-model moonshot-v1-8k --priority 4

Only a provider that needs different auth, a different protocol, or different usage/error shapes
needs a dedicated adapter in app/providers/.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime

from sqlalchemy import select

from app.config import get_settings
from app.crypto import encrypt
from app.providers.registry import has_dedicated_adapter
from app.security import UnsafeURLError, validate_base_url
from app.store import db
from app.store.models import Deployment, ModelAccess, ModelAlias, PriceVersion, ProviderCredential, Team


async def find_alias_async(session, alias: str) -> ModelAlias | None:
    result = await session.execute(select(ModelAlias).where(ModelAlias.alias == alias))
    return result.scalars().first()


async def main(args: argparse.Namespace) -> int:
    settings = get_settings()
    try:
        # A base_url is an SSRF surface: without this check an admin typo can point the gateway at an
        # internal service. Loopback needs MINI_GW_ALLOW_LOOPBACK_UPSTREAM=1.
        validate_base_url(args.base_url, allow_loopback=settings.allow_loopback_upstream)
    except UnsafeURLError as exc:
        print(f"refusing base_url {args.base_url!r}: {exc}")
        return 2

    async with db.get_sessionmaker(settings)() as session:
        org_id = (
            await session.execute(
                select(ProviderCredential.org_id).where(ProviderCredential.provider == "deepseek").limit(1)
            )
        ).scalar_one_or_none()
        if org_id is None:
            print("no seed data found; run `python scripts/seed.py --force` first")
            return 1

        credential = ProviderCredential(
            org_id=org_id,
            provider=args.provider,
            name=args.name or f"{args.provider}-added",
            base_url=args.base_url,
            secret_cipher=encrypt(settings, args.api_key),
            secret_hint=args.api_key[-4:],
        )
        session.add(credential)
        await session.flush()

        print(f"credential #{credential.id}: provider={args.provider} base_url={args.base_url}")

        if args.alias:
            alias = await find_alias_async(session, args.alias)
            if alias is None and args.create_alias:
                alias = ModelAlias(
                    org_id=org_id, alias=args.alias, description=f"added via add_provider ({args.provider})"
                )
                session.add(alias)
                await session.flush()
                team_ids = (await session.execute(select(Team.id).where(Team.org_id == org_id))).scalars().all()
                session.add_all(ModelAccess(team_id=team_id, alias_id=alias.id) for team_id in team_ids)
                print(f"alias {args.alias!r} created and granted to {len(team_ids)} team(s)")

            if alias is None:
                print(f"alias {args.alias!r} does not exist; pass --create-alias or created the credential only")
            else:
                session.add(
                    Deployment(
                        alias_id=alias.id,
                        credential_id=credential.id,
                        upstream_model=args.upstream_model,
                        tier=args.tier,
                        priority=args.priority,
                        weight=1,
                    )
                )
                print(
                    f"deployment: alias={args.alias} upstream_model={args.upstream_model} "
                    f"tier={args.tier} priority={args.priority}"
                )

                if args.price_input is not None and args.price_output is not None:
                    session.add(
                        PriceVersion(
                            provider=args.provider,
                            upstream_model=args.upstream_model,
                            version=1,
                            currency=args.currency,
                            input_micros_per_1m=args.price_input,
                            cached_micros_per_1m=args.price_cached or args.price_input,
                            output_micros_per_1m=args.price_output,
                            reasoning_micros_per_1m=None,
                            effective_from=datetime.now(UTC),
                        )
                    )
                    print(f"price: {args.currency} {args.price_input} in / {args.price_output} out per 1M")
                else:
                    print("warning: no price given, so this deployment will bill 0 (see docs/PRICING.md)")

        await session.commit()

    if not has_dedicated_adapter(args.provider):
        print(f"provider {args.provider!r} has no dedicated adapter; the generic OpenAI-compatible one handles it")
    print("done")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", required=True, help="vendor name, e.g. moonshot")
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--name", default=None, help="credential label, defaults to <provider>-added")
    parser.add_argument("--alias", default=None, help="attach a deployment to this alias")
    parser.add_argument("--create-alias", action="store_true", help="create the alias if it does not exist")
    parser.add_argument("--upstream-model", default=None)
    parser.add_argument("--tier", default="standard")
    parser.add_argument("--priority", type=int, default=5)
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--price-input", type=int, default=None, help="micros per 1M input tokens")
    parser.add_argument("--price-cached", type=int, default=None)
    parser.add_argument("--price-output", type=int, default=None)
    parsed = parser.parse_args()
    if parsed.alias and not parsed.upstream_model:
        parser.error("--alias requires --upstream-model")
    sys.exit(asyncio.run(main(parsed)))
