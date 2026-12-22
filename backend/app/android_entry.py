"""
Android entry points (called from Kotlin through Chaquopy).

Mirrors what native.py does on macOS, minus pywebview: the Kotlin side owns the
login WebView and hands us the Cookie header it collected.
"""
from __future__ import annotations

import os
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import platform_hooks  # noqa: E402,F401 — must be importable before server
import server  # noqa: E402
import account as _account  # noqa: E402

_httpd = None
# Kotlin may call start() from more than one thread (service onCreate + an
# activity retry); without the lock both could bind a server and resume the
# download queue twice.
_START_LOCK = threading.Lock()


def start(port: int = 8777) -> int:
    """Start the backend on 127.0.0.1 (daemon thread) and return the bound port.
    server.start_server also restores the saved session cookie, opens the tag
    DB and resumes unfinished downloads. Idempotent and thread-safe."""
    global _httpd
    with _START_LOCK:
        if _httpd is not None:
            return _httpd.server_address[1]
        httpd, bound = server.start_server(port)
        _httpd = httpd
        threading.Thread(target=httpd.serve_forever, name="bcd-http", daemon=True).start()
        return bound


def _cookie_map(cookie_header: str) -> dict:
    out = {}
    for part in (cookie_header or "").split(";"):
        name, sep, val = part.strip().partition("=")
        if sep and name:
            out[name] = val
    return out


def set_session(cookie_header: str) -> dict:
    """Validate a Cookie header from the Android login WebView, persist it and
    activate it. Returns the identity dict, or {"logged_in": False}."""
    cookie_header = (cookie_header or "").strip()
    if not cookie_header or not _account.has_session_cookie(_cookie_map(cookie_header)):
        return {"logged_in": False}
    identity = _account.fetch_identity(cookie_header)
    if not identity.get("logged_in"):
        return {"logged_in": False}
    _account.save_session(cookie_header, None, identity)
    server.BROWSER.cookie_header = cookie_header
    return identity


def logout() -> dict:
    _account.clear_session()
    server.BROWSER.cookie_header = ""
    return {"ok": True}


def account() -> dict:
    """The saved identity, or a logged-out stub."""
    s = _account.load_session()
    if s and s.get("identity"):
        return s["identity"]
    return {"logged_in": False}


def web_token() -> str:
    """The per-launch API secret for the app's WebView (see SECURITY-CONTRACT.md).
    Calling this switches the server to strict mode: GET / stops handing the
    cookie out, so the shell MUST then put it into the WebView itself, e.g.
    CookieManager.setCookie("http://127.0.0.1:<port>", web_cookie()) before the
    first loadUrl, and again after any removeAllCookies()."""
    return server.web_token(strict=True)


def web_cookie() -> str:
    """The cookie string to give CookieManager.setCookie (calls web_token())."""
    server.web_token(strict=True)
    return server.token_cookie()
