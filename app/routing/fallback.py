from __future__ import annotations

import random
from collections.abc import Sequence

from app.store.repos import DeploymentRow


def order_candidates(rows: Sequence[DeploymentRow], rng: random.Random) -> list[DeploymentRow]:
    """Best first, same tier only. A cheaper tier never absorbs traffic from a stronger one."""
    if not rows:
        return []

    primary_tier = rows[0].tier
    same_tier = [row for row in rows if row.tier == primary_tier]

    by_priority: dict[int, list[DeploymentRow]] = {}
    for row in same_tier:
        by_priority.setdefault(row.priority, []).append(row)

    ordered: list[DeploymentRow] = []
    for priority in sorted(by_priority):
        ordered.extend(weighted_shuffle(by_priority[priority], rng))
    return ordered


def weighted_shuffle(group: list[DeploymentRow], rng: random.Random) -> list[DeploymentRow]:
    pool = list(group)
    shuffled: list[DeploymentRow] = []
    while pool:
        total = sum(row.weight for row in pool)
        roll = rng.uniform(0.0, total)
        running = 0.0
        for row in pool:
            running += row.weight
            if roll <= running:
                shuffled.append(row)
                pool.remove(row)
                break
        else:
            shuffled.append(pool.pop())
    return shuffled
