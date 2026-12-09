from __future__ import annotations

import random

from app.routing.fallback import order_candidates, weighted_shuffle
from app.store.repos import DeploymentRow


def row(deployment_id: int, *, priority: int = 1, weight: int = 1, tier: str = "standard") -> DeploymentRow:
    return DeploymentRow(
        deployment_id=deployment_id,
        priority=priority,
        weight=weight,
        tier=tier,
        provider="mock",
        upstream_model="ok",
        base_url="mock://upstream",
        secret_cipher=b"",
        timeouts={},
        max_concurrency=10,
    )


def test_candidates_are_ordered_by_priority() -> None:
    rows = [row(1, priority=1), row(2, priority=2), row(3, priority=3)]
    ordered = order_candidates(rows, random.Random(0))
    assert [item.deployment_id for item in ordered] == [1, 2, 3]


def test_only_the_primary_tier_is_used_for_failover() -> None:
    rows = [row(1, priority=1, tier="reasoning"), row(2, priority=2, tier="standard")]
    ordered = order_candidates(rows, random.Random(0))
    assert [item.deployment_id for item in ordered] == [1]


def test_same_priority_group_is_reshuffled_by_weight() -> None:
    rows = [row(1, weight=1), row(2, weight=1), row(3, weight=1)]
    rng = random.Random(7)
    first_choices = {order_candidates(rows, rng)[0].deployment_id for _ in range(60)}
    assert len(first_choices) > 1


def test_every_candidate_appears_exactly_once() -> None:
    rows = [row(1), row(2, priority=2), row(3, priority=2, weight=3)]
    ordered = order_candidates(rows, random.Random(3))
    assert sorted(item.deployment_id for item in ordered) == [1, 2, 3]


def test_weighted_shuffle_keeps_all_items() -> None:
    group = [row(1, weight=5), row(2, weight=1), row(3)]
    shuffled = weighted_shuffle(group, random.Random(11))
    assert sorted(item.deployment_id for item in shuffled) == [1, 2, 3]
