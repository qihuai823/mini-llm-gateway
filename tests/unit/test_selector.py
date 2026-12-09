from __future__ import annotations

import random

import pytest

from app.routing.selector import Candidate, NoCandidate, pick


def test_single_candidate_is_returned() -> None:
    only = Candidate(1, priority=1, weight=1)
    assert pick([only], random.Random(0)) is only


def test_lowest_priority_number_wins_over_weights() -> None:
    preferred = Candidate(1, priority=1, weight=1)
    fallback = Candidate(2, priority=2, weight=1000)
    rng = random.Random(0)
    picks = {pick([preferred, fallback], rng).deployment_id for _ in range(200)}
    assert picks == {1}


def test_weights_are_respected_within_a_priority_group() -> None:
    heavy = Candidate(1, priority=1, weight=3)
    light = Candidate(2, priority=1, weight=1)
    rng = random.Random(42)
    counts = {1: 0, 2: 0}
    for _ in range(4000):
        counts[pick([heavy, light], rng).deployment_id] += 1
    share = counts[1] / 4000
    assert 0.72 < share < 0.78


def test_empty_candidate_list_raises() -> None:
    with pytest.raises(NoCandidate):
        pick([], random.Random(0))
