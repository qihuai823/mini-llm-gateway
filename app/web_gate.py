"""Optional password gate for the workbench.

`/ui` is a static mount with no notion of identity. When the gateway is reachable by anyone but the
operator, the page is a free view of the ledger. Setting `MINI_GW_UI_PASSWORD` turns the mount into
a cookie-gated one without touching the API surface.
"""

from __future__ import annotations

import hmac
import time
from hashlib import sha256
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

COOKIE_NAME = "mini_gw_ui"
SESSION_TTL_S = 8 * 3600
LOGIN_PATH = "/ui/login"

router = APIRouter()

LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>工作台登录</title>
<style>
 body{{margin:0;height:100vh;display:grid;place-items:center;background:#0e1116;color:#e6edf3;
      font:14px ui-sans-serif,-apple-system,"Segoe UI",sans-serif}}
 form{{background:#161b22;border:1px solid #232b36;border-radius:10px;padding:24px;width:280px}}
 h1{{font-size:15px;margin:0 0 14px}}
 input{{width:100%;box-sizing:border-box;background:#0b0f14;color:#e6edf3;border:1px solid #232b36;
        border-radius:8px;padding:9px 10px;font:inherit}}
 button{{margin-top:12px;width:100%;padding:10px;border:0;border-radius:8px;background:#4c9aff;
         color:#06101f;font-weight:600;cursor:pointer}}
 p{{color:#f85149;font-size:12px;margin:10px 0 0}}
</style></head>
<body><form method="post" action="{action}">
  <h1>Mini LLM Gateway · 工作台</h1>
  <input type="password" name="password" placeholder="工作台密码" autofocus />
  {error}
  <button type="submit">进入</button>
</form></body></html>
"""


def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), sha256).hexdigest()


def issue_cookie(secret: str, now: float | None = None) -> str:
    expiry = int((time.time() if now is None else now) + SESSION_TTL_S)
    payload = str(expiry)
    return f"{payload}.{_sign(secret, payload)}"


def cookie_is_valid(secret: str, token: str | None, now: float | None = None) -> bool:
    if not token or "." not in token:
        return False
    payload, signature = token.rsplit(".", 1)
    if not hmac.compare_digest(signature, _sign(secret, payload)):
        return False
    try:
        return int(payload) > (time.time() if now is None else now)
    except ValueError:
        return False


@router.get(LOGIN_PATH, response_class=HTMLResponse)
async def login_page(request: Request) -> Response:
    settings = request.app.state.settings
    if not settings.ui_password:
        return RedirectResponse("/ui/", status_code=303)
    if cookie_is_valid(settings.master_key, request.cookies.get(COOKIE_NAME)):
        return RedirectResponse("/ui/", status_code=303)
    return HTMLResponse(LOGIN_PAGE.format(action=LOGIN_PATH, error=""))


@router.post(LOGIN_PATH)
async def login_submit(request: Request) -> Response:
    settings = request.app.state.settings
    # Parsed by hand: adding python-multipart just for one form field is not worth a dependency.
    raw = (await request.body()).decode("utf-8", "replace")
    password = (parse_qs(raw).get("password") or [""])[0]
    if not settings.ui_password:
        return RedirectResponse("/ui/", status_code=303)
    if not hmac.compare_digest(password, settings.ui_password):
        return HTMLResponse(
            LOGIN_PAGE.format(action=LOGIN_PATH, error="<p>密码不正确</p>"),
            status_code=401,
        )
    response = RedirectResponse("/ui/", status_code=303)
    response.set_cookie(
        COOKIE_NAME,
        issue_cookie(settings.master_key),
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_S,
    )
    return response


class GuardedStatic(StaticFiles):
    """StaticFiles that requires a valid workbench cookie before serving anything."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("app"):
            await super().__call__(scope, receive, send)
            return

        settings = scope["app"].state.settings
        if not settings.ui_password:
            await super().__call__(scope, receive, send)
            return

        token = None
        for name, value in scope.get("headers", []):
            if name == b"cookie":
                for part in value.decode("latin-1").split(";"):
                    key, _, raw = part.strip().partition("=")
                    if key == COOKIE_NAME:
                        token = raw
        if cookie_is_valid(settings.master_key, token):
            await super().__call__(scope, receive, send)
            return

        response = RedirectResponse(LOGIN_PATH, status_code=303)
        await response(scope, receive, send)
