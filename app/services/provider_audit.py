"""Startup audit of the provider labels stored on credentials.

A provider name is free text on the credential row, and it ends up in every ledger row. Two names
for the same vendor silently split usage analytics in half, which is exactly what happened once
(`dashscope` vs `qwen` on the same base URL). This audit cannot prevent that, but it makes it loud.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from app.providers.registry import has_dedicated_adapter


@dataclass(frozen=True, slots=True)
class ProviderWarning:
    kind: str
    detail: str


@dataclass(frozen=True, slots=True)
class CredentialLabel:
    provider: str
    base_url: str


def audit(labels: Sequence[CredentialLabel]) -> list[ProviderWarning]:
    """Pure function over the labels, so it can be tested without a database."""
    warnings: list[ProviderWarning] = []

    for provider in sorted({label.provider for label in labels}):
        if not has_dedicated_adapter(provider):
            warnings.append(
                ProviderWarning(
                    kind="generic_adapter",
                    detail=(
                        f"provider {provider!r} has no dedicated adapter; it is served by the generic "
                        "OpenAI-compatible one. Make sure the name is intentional."
                    ),
                )
            )

    by_base_url: dict[str, set[str]] = defaultdict(set)
    for label in labels:
        if label.base_url:
            by_base_url[label.base_url.rstrip("/")].add(label.provider)

    for base_url, providers in sorted(by_base_url.items()):
        if len(providers) > 1:
            warnings.append(
                ProviderWarning(
                    kind="shared_base_url",
                    detail=(
                        f"providers {sorted(providers)} share the base URL {base_url!r}. If they are the "
                        "same vendor under two labels, usage will be split across both."
                    ),
                )
            )

    return warnings
