"""A corrupt timeouts column must fall back to defaults, not 500 the endpoint."""

from __future__ import annotations

import pytest

from app.config import get_settings
from app.services.chat import timeouts_for


def test_malformed_timeouts_falls_back_to_defaults() -> None:
    settings = get_settings()
    # A double-encoded JSONB value arrives as a str; treating it as a mapping raised AttributeError.
    for bogus in ("{}", '"{...}"', 42, None, []):
        result = timeouts_for(bogus, settings)
        assert result.ttfb_s == settings.ttfb_timeout_ms / 1000
        assert result.total_s == settings.total_timeout_ms / 1000


def test_valid_timeouts_are_still_honoured() -> None:
    settings = get_settings()
    result = timeouts_for({"ttfb_ms": 2000, "total_ms": 20000}, settings)

    assert result.ttfb_s == pytest.approx(2.0)
    assert result.total_s == pytest.approx(20.0)
