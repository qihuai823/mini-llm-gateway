"""Declare model capability caps from vendor documentation.

Only numbers a vendor page states explicitly are written here.

* DeepSeek — "MAX OUTPUT: MAXIMUM: 384K", thinking mode on by default. The page gives one total
  output figure and no separate reasoning budget, so reasoning is bounded by the same number.
* Qwen — "最大输出长度 131072 / 最大输出长度（思考模式下）131072 / 最大思维链长度 262144".
  The reasoning chain has its own declared ceiling, so it is declared separately.
* Ollama qwen2.5:3b — "can generate up to 8K tokens", no thinking mode, so no reasoning budget.

Visible output and reasoning are declared separately and summed by the reservation. That can
over-estimate when the vendor caps the total rather than each part; over-estimating is the safe
direction for a bound, under-estimating is not.

Verified 2026-12-12 against:
  https://api-docs.deepseek.com/quick_start/pricing
  https://help.aliyun.com/zh/model-studio/qwen3-8-flash
  https://ollama.com/library/qwen2.5:3b
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

import asyncpg

DSN = "postgresql://mini:mini@localhost:5432/mini_gw"
VERIFIED_AT = datetime(2026, 12, 12, tzinfo=UTC)

DEEPSEEK_MAX = 384 * 1024  # "384K" counted as 384 * 1024 to stay conservative.
QWEN_MAX_OUTPUT = 131_072
QWEN_MAX_REASONING = 262_144


@dataclass(frozen=True)
class Declaration:
    provider: str
    upstream_model: str
    max_output_tokens: int
    max_reasoning_tokens: int
    source_url: str


# An earlier revision of this script renamed `qwen3.8-flash` to `qwen-flash` before checking the
# Chinese documentation. The model id is `qwen3.8-flash`; these pairs undo that rename.
RENAMES = (("qwen-flash", "qwen3.8-flash"),)

DECLARATIONS = (
    Declaration(
        "deepseek",
        "deepseek-flash",
        DEEPSEEK_MAX,
        DEEPSEEK_MAX,
        "https://api-docs.deepseek.com/quick_start/pricing",
    ),
    Declaration(
        "deepseek",
        "deepseek-v4-pro",
        DEEPSEEK_MAX,
        DEEPSEEK_MAX,
        "https://api-docs.deepseek.com/quick_start/pricing",
    ),
    Declaration(
        "qwen",
        "qwen3.8-flash",
        QWEN_MAX_OUTPUT,
        QWEN_MAX_REASONING,
        "https://help.aliyun.com/zh/model-studio/qwen3-8-flash",
    ),
    Declaration(
        "dashscope",
        "qwen3.8-flash",
        QWEN_MAX_OUTPUT,
        QWEN_MAX_REASONING,
        "https://help.aliyun.com/zh/model-studio/qwen3-8-flash",
    ),
    Declaration(
        "ollama",
        "qwen2.5:3b",
        8192,
        0,  # Qwen2.5 has no thinking mode: there is no reasoning budget to declare.
        "https://ollama.com/library/qwen2.5:3b",
    ),
)


async def main() -> None:
    conn = await asyncpg.connect(DSN)
    try:
        for old, new in RENAMES:
            prices = await conn.execute(
                "update price_versions set upstream_model = $1 where upstream_model = $2", new, old
            )
            deployments = await conn.execute(
                "update deployments set upstream_model = $1 where upstream_model = $2", new, old
            )
            print(f"rename {old} -> {new}: prices {prices}, deployments {deployments}")

        for item in DECLARATIONS:
            updated = await conn.execute(
                "update price_versions set max_output_tokens = $1, max_reasoning_tokens = $2,"
                " source_url = $3, verified_at = $4 where provider = $5 and upstream_model = $6",
                item.max_output_tokens,
                item.max_reasoning_tokens,
                item.source_url,
                VERIFIED_AT,
                item.provider,
                item.upstream_model,
            )
            print(f"declare {item.provider:10} {item.upstream_model:16} -> {updated}")

        print("\ncurrent declarations:")
        rows = await conn.fetch(
            "select provider, upstream_model, max_output_tokens, max_reasoning_tokens, source_url"
            " from price_versions where max_output_tokens is not null order by provider, upstream_model"
        )
        for row in rows:
            print(
                f"  {row['provider']:10} {row['upstream_model']:16}"
                f" out={row['max_output_tokens']:7} reasoning={row['max_reasoning_tokens']:7}"
                f"  {row['source_url']}"
            )
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
