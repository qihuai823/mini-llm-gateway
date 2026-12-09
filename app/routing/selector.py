from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Candidate:
    deployment_id: int
    priority: int
    weight: int


class NoCandidate(Exception):
    pass


def pick(candidates: Sequence[Candidate], rng: random.Random) -> Candidate:
    if not candidates:
        raise NoCandidate("no deployment available")

    best_priority = min(candidate.priority for candidate in candidates)
    group = [candidate for candidate in candidates if candidate.priority == best_priority]
    total_weight = sum(candidate.weight for candidate in group)

    roll = rng.uniform(0.0, total_weight)
    upto = 0.0
    for candidate in group:
        upto += candidate.weight
        if roll <= upto:
            return candidate
    return group[-1]
