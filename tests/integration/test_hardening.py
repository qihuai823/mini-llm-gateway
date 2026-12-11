"""Default secrets must not survive into a deployment, and the workbench must be gateable."""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest

from app.config import DEFAULT_MASTER_KEY, Settings
from app.main import app, refuse_default_secrets
from app.web_gate import cookie_is_valid, issue_cookie

pytestmark = pytest.mark.asyncio


def test_startup_refuses_the_shipped_master_key() -> None:
    with pytest.raises(RuntimeError, match="default master key"):
        refuse_default_secrets(Settings(master_key=DEFAULT_MASTER_KEY, allow_insecure_defaults=False))


def test_startup_allows_an_explicit_opt_in() -> None:
    refuse_default_secrets(Settings(master_key=DEFAULT_MASTER_KEY, allow_insecure_defaults=True))


def test_startup_allows_a_real_key() -> None:
    refuse_default_secrets(Settings(master_key="a" * 40))


def test_a_short_ui_password_is_rejected() -> None:
    with pytest.raises(RuntimeError, match="UI_PASSWORD"):
        refuse_default_secrets(Settings(master_key="a" * 40, ui_password="short"))  # noqa: S106  # fixture


def test_cookie_round_trip_and_tampering() -> None:
    secret = "s" * 40
    token = issue_cookie(secret)
    assert cookie_is_valid(secret, token)
    assert not cookie_is_valid("other", token)
    assert not cookie_is_valid(secret, token[:-1] + ("0" if token[-1] != "0" else "1"))
    assert not cookie_is_valid(secret, issue_cookie(secret, now=0))  # expired
    assert not cookie_is_valid(secret, None)


@pytest.fixture
def gated_app() -> Iterator[httpx.ASGITransport]:
    original = app.state.settings
    app.state.settings = Settings(master_key="a" * 40, ui_password="correct-horse")  # noqa: S106
    yield httpx.ASGITransport(app=app, raise_app_exceptions=False)
    app.state.settings = original


async def test_workbench_redirects_to_login_when_gated(gated_app: httpx.ASGITransport) -> None:
    async with httpx.AsyncClient(transport=gated_app, base_url="http://gw") as client:
        response = await client.get("/ui/")
    assert response.status_code == 303
    assert response.headers["location"] == "/ui/login"


async def test_wrong_password_is_rejected(gated_app: httpx.ASGITransport) -> None:
    async with httpx.AsyncClient(transport=gated_app, base_url="http://gw") as client:
        response = await client.post("/ui/login", data={"password": "nope"})
    assert response.status_code == 401


async def test_correct_password_issues_a_cookie(gated_app: httpx.ASGITransport) -> None:
    async with httpx.AsyncClient(transport=gated_app, base_url="http://gw") as client:
        response = await client.post("/ui/login", data={"password": "correct-horse"}, follow_redirects=False)
        assert response.status_code == 303
        cookie = response.cookies.get("mini_gw_ui")
        assert cookie
        # The redirect target now serves the page because the cookie rides along.
        page = await client.get("/ui/", cookies={"mini_gw_ui": cookie})
    assert page.status_code == 200
    assert "Mini LLM Gateway" in page.text
