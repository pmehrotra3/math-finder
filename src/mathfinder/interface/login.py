"""A password in front of the whole site, for when it is reachable from the internet.

Math Finder runs Lean on the code it is given and uses your Claude account, so a public copy
must not be usable by strangers. Set MATHFINDER_PASSWORD and every page, API call and
WebSocket needs a login first; without it (running on your own computer) nothing changes.

Logging in sets a cookie holding a keyed hash of the password. It is checked on every request,
so changing the password logs everyone out.
"""

import asyncio
import hashlib
import hmac
import os
from urllib.parse import parse_qs

from fastapi import Request, WebSocket
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

COOKIE = "mathfinder_login"
DAYS = 30
OPEN_PATHS = {"/login"}  # what you can see before logging in


def password() -> str:
    return os.environ.get("MATHFINDER_PASSWORD", "")


def token() -> str:
    """What the login cookie holds: proof that you knew the password, without the password."""
    return hmac.new(password().encode(), b"mathfinder login", hashlib.sha256).hexdigest()


def logged_in(cookies: dict) -> bool:
    return not password() or hmac.compare_digest(cookies.get(COOKIE, ""), token())


async def require_login(request: Request, call_next) -> Response:
    """Middleware: let a request through only if the site has no password or you logged in."""
    if request.url.path in OPEN_PATHS or logged_in(request.cookies):
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "log in first"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


def websocket_allowed(websocket: WebSocket) -> bool:
    return logged_in(websocket.cookies)


async def login_page(request: Request) -> Response:
    """GET shows the form; POST checks the password and sets the cookie."""
    if request.method == "GET":
        return HTMLResponse(PAGE.replace("{error}", ""))
    form = parse_qs((await request.body()).decode())
    given = form.get("password", [""])[0]
    if password() and hmac.compare_digest(given, password()):
        response = RedirectResponse("/", status_code=303)
        secure = request.headers.get("x-forwarded-proto") == "https" or "https" in request.headers.get("cf-visitor", "")
        response.set_cookie(COOKIE, token(), max_age=DAYS * 24 * 3600, httponly=True, samesite="lax", secure=secure)
        return response
    await asyncio.sleep(1)  # slow down guessing
    return HTMLResponse(PAGE.replace("{error}", '<p class="error">That password is not right.</p>'), status_code=401)


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Math Finder</title>
<style>
  :root { --bg: #f6f6f3; --surface: #fff; --ink: #18181b; --muted: #6b6b73; --line: #e4e4df;
    --accent: #5b5bd6; --bad: #c62a2f; }
  @media (prefers-color-scheme: dark) { :root { --bg: #0d0e12; --surface: #15171c; --ink: #ececf1;
    --muted: #9a9ca8; --line: #262a32; --accent: #8b8cf8; --bad: #ff7b7f; } }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg);
    color: var(--ink); font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif;
    padding: 16px; box-sizing: border-box; }
  form { width: min(360px, 100%); background: var(--surface); border: 1px solid var(--line);
    border-radius: 16px; padding: 28px; display: flex; flex-direction: column; gap: 12px; }
  h1 { margin: 0; font-size: 20px; }
  p { margin: 0; color: var(--muted); font-size: 14px; }
  input { padding: 11px 13px; border-radius: 10px; border: 1px solid var(--line); background: var(--bg);
    color: var(--ink); font: inherit; }
  button { padding: 10px; border: 0; border-radius: 10px; background: var(--accent); color: #fff;
    font: 600 15px inherit; cursor: pointer; }
  .error { color: var(--bad); }
</style></head>
<body><form method="post" action="/login">
  <h1>Math Finder</h1><p>This copy is private. Enter the password to continue.</p>{error}
  <input type="password" name="password" autocomplete="current-password" autofocus aria-label="Password">
  <button>Log in</button>
</form></body></html>"""
