#!/usr/bin/env python3
"""
Bandcamp session manager for the Digger app.

Captures the session the user creates in the embedded login window, turns the
browser cookies into a plain Cookie header (the app's auth identity, exactly as
``server.Browser.cookie_header`` is used elsewhere), and persists it so the app
stays logged in across launches.

The session lives in a single 0600-permission file next to the app's other
state — ``<SUPPORT_DIR>/session.json`` — never in digger.db and never in git.

  On Android the file content is sealed with an Android Keystore key
  (platform_hooks.seal_json); a plaintext file from an older version is
  re-written sealed on first read. On macOS it is still a plain 0600 file.

Standard library only (json, os, re, urllib).
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

# Same SUPPORT_DIR as the backend (via platform_hooks, NOT `from server import` —
# server imports this module, and importing server first made that cycle fail
# silently on Android, leaving the server with no account module → "signed out").
import platform_hooks
from platform_hooks import support_dir as _support_dir
SUPPORT_DIR = _support_dir()
import bandcamp_bot as bot

# The session file: cookie header + best-effort crumb + cached identity.
SESSION_PATH = os.path.join(SUPPORT_DIR, "session.json")
_cache = None          # (file signature, JSON) of the last unsealed session
_migrated = False      # a plaintext session.json was re-written sealed (Android)

# Bandcamp's logged-in auth signal. NOTE: "session" is set for ANONYMOUS
# visitors too, so it can't prove a live login — only the httpOnly "identity"
# cookie is set once the fan is actually signed in. Keying off "identity" alone
# stops the login poll from firing while the user is still typing.
_AUTH_COOKIE_NAMES = ("identity",)

# Bandcamp serves all images (album art AND fan photos) from this CDN host.
# Fan/profile photos use the bare numeric image id (NO "a" prefix that album
# art uses), e.g.  https://f4.bcbits.com/img/<image_id>_<spec>.jpg  — "_42" is
# a commonly-served avatar size. NEEDS LIVE VALIDATION: the exact size spec
# suffix and whether the id needs a prefix can vary by account/era.
_IMG_HOST = "https://f4.bcbits.com/img/"
_AVATAR_SPEC = "_42"  # ~140px square; other common specs: _50, _100, _9


def _fan_avatar_url(image_id) -> str | None:
    """Build a fan avatar URL from a numeric photo/image id, or None.

    Format used:  https://f4.bcbits.com/img/<image_id>_42.jpg
    (Fan photos use the bare id; album art uses an "a" prefix — see app.js.)
    NEEDS LIVE VALIDATION (host/spec suffix).
    """
    if image_id in (None, "", 0, "0"):
        return None
    try:
        iid = int(str(image_id).strip())
    except (TypeError, ValueError):
        return None
    if iid <= 0:
        return None
    return f"{_IMG_HOST}{iid}{_AVATAR_SPEC}.jpg"


def cookie_header_from_cookies(cookies) -> str:
    """Build a ``"name=value; name2=value2"`` Cookie header from pywebview's
    ``window.get_cookies()`` return value.

    That value is normally a ``list[http.cookies.SimpleCookie]`` where each
    SimpleCookie may carry one or more morsels, but we stay deliberately
    defensive: a lone SimpleCookie, a list of them, a plain dict, or bare
    Morsels are all accepted. Empty values are skipped.
    """
    pairs: list[str] = []
    seen: set[str] = set()

    def add(name, value) -> None:
        name = str(name).strip()
        # A Morsel stringifies to its value; coerce and drop empties.
        value = "" if value is None else str(value)
        if name and value and name not in seen:
            seen.add(name)
            pairs.append(f"{name}={value}")

    def consume(obj) -> None:
        # A SimpleCookie (or any Mapping of name -> Morsel) maps names to morsels;
        # a Morsel exposes .key/.value. Fall back to treating it as a plain pair.
        if obj is None:
            return
        if hasattr(obj, "key") and hasattr(obj, "value"):  # bare Morsel
            # (checked before .items(): a Morsel is itself a dict of its own
            # attributes, so it would wrongly match the mapping branch below.)
            add(obj.key, obj.value)
        elif hasattr(obj, "items"):  # SimpleCookie / dict-like
            for name, morsel in obj.items():
                add(name, getattr(morsel, "value", morsel))
        elif isinstance(obj, (list, tuple)):  # list of any of the above
            for item in obj:
                consume(item)

    consume(cookies)
    return "; ".join(pairs)


def has_session_cookie(cookies) -> bool:
    """True if a non-empty ``identity`` cookie (the logged-in signal) is present.

    Reuses cookie_header_from_cookies' parsing so the same defensive handling of
    SimpleCookie / list / dict / Morsel inputs applies here too.
    """
    header = cookie_header_from_cookies(cookies)
    for part in header.split(";"):
        name, _, value = part.strip().partition("=")
        if name in _AUTH_COOKIE_NAMES and value:
            return True
    return False


def fetch_identity(cookie: str) -> dict:
    """Return the logged-in fan's identity for ``cookie``.

    Delegates to bandcamp_bot.fetch_identity (the existing, dependable
    collection_summary-based lookup), then BEST-EFFORT enriches the result with
    an ``image_url`` (the fan's avatar) when one can be determined. Returns at
    least ``{"logged_in": bool, "fan_id":..., "username":..., "name":...,
    "url":..., "image_url": str|None}``.

    Avatar resolution (all best-effort; never raises, never drops existing
    fields):
      1. collection_summary's blob may carry a fan photo/image id.
      2. Otherwise scrape the fan's profile page (identity ``url``, else the
         homepage pagedata) for a fan ``image_id`` / ``photo`` id.
    The id is turned into a URL via _fan_avatar_url (see its docstring for the
    URL format, which NEEDS LIVE VALIDATION). If nothing is found, image_url is
    set to None.
    """
    ident = bot.fetch_identity(cookie)
    if not isinstance(ident, dict):
        return {"logged_in": False, "image_url": None}
    if not ident.get("logged_in"):
        ident.setdefault("image_url", None)
        return ident

    image_url = None

    # (1) Try collection_summary — it sometimes carries a photo/image id for the
    #     fan inside collection_summary{} (keys vary; try several).
    try:
        cs_raw = bot._get_text(
            "https://bandcamp.com/api/fan/2/collection_summary", cookie=cookie
        )
        cs = json.loads(cs_raw)
        summary = cs.get("collection_summary") or {}
        image_id = (summary.get("image_id") or summary.get("photo")
                    or cs.get("image_id") or cs.get("photo"))
        image_url = _fan_avatar_url(image_id)
    except Exception:  # noqa: BLE001 — best effort
        pass

    # (2) Scrape the fan's profile page for the avatar image. Live shape: the
    #     avatar is served as a direct, ZERO-PADDED bcbits image URL on the page
    #     (e.g. https://f4.bcbits.com/img/0034455312_41.jpg) — NOT a "photo":NNN
    #     pagedata field — and it is the first real bcbits image on the page.
    #     Grab that URL verbatim (preserves the zero-padded id + valid size spec).
    if not image_url:
        page_url = ident.get("url") or "https://bandcamp.com/"
        if not _is_bandcamp(page_url):          # the request carries the session cookie
            page_url = "https://bandcamp.com/"
        try:
            page = bot._get_text(page_url, cookie=cookie)
            for m in re.finditer(r'https://f4\.bcbits\.com/img/[\w\-]+_\d+\.(?:jpg|png)',
                                 page):
                u = m.group(0)
                if "blank" not in u:
                    image_url = u
                    break
        except Exception:  # noqa: BLE001 — best effort
            pass

    ident["image_url"] = image_url
    return ident


def _is_bandcamp(url: str) -> bool:
    import urllib.parse
    try:
        p = urllib.parse.urlparse(str(url))
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    # https only: the session cookie must never travel in cleartext (Python's
    # sockets don't go through Android's network security config).
    return p.scheme == "https" and (host == "bandcamp.com"
                                    or host.endswith(".bandcamp.com"))


def fetch_crumbs(cookie: str, fan_url: str | None = None) -> dict:
    """The per-action anti-CSRF crumb map for this session.

    VALIDATED (Dec 2026): the fan's own page carries
    ``<meta id="js-crumbs-data" data-crumbs="{...}">`` mapping action names
    (``collect_item_cb``, ``uncollect_item_cb``, ``fan_follow_band_cb``, ...)
    to short-lived crumbs. Fetch it fresh right before a write. Returns {} on
    any failure; never raises.
    """
    import html as _html
    for url in (fan_url, "https://bandcamp.com/"):
        if not url or not _is_bandcamp(url):
            continue                   # never send the session cookie off Bandcamp
        try:
            page = bot._get_text(url, cookie=cookie)
        except Exception:  # noqa: BLE001 — best effort
            continue
        m = re.search(r'data-crumbs="(.*?)"', page or "", re.S)
        if m:
            try:
                data = json.loads(_html.unescape(m.group(1)))
                if isinstance(data, dict):
                    return data
            except ValueError:
                pass
    return {}


def _post_cb(action: str, fields: dict, cookie: str, crumb: str | None,
             referer: str | None = None) -> dict:
    """POST a form to bandcamp.com/<action> (a *_cb endpoint). Bandcamp answers
    a stale crumb with {"error": "invalid_crumb", "crumb": "<fresh>"}; retry
    once with the fresh one."""
    import urllib.parse
    body: dict = {}
    for _ in range(2):
        data = urllib.parse.urlencode({**fields, "crumb": crumb or ""}).encode("utf-8")
        req = urllib.request.Request(
            f"https://bandcamp.com/{action}", data=data, method="POST",
            headers={"User-Agent": bot.USER_AGENT, "Cookie": cookie,
                     "Content-Type": "application/x-www-form-urlencoded",
                     "X-Requested-With": "XMLHttpRequest",
                     # VALIDATED (Dec 2026): without a same-site Origin/Referer
                     # Bandcamp rejects *_cb writes with a bare {"error": true}.
                     "Origin": "https://bandcamp.com",
                     "Referer": referer or "https://bandcamp.com/"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{action} failed: {e}"}
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            return {"ok": False, "error": "unexpected response (not JSON)"}
        if isinstance(body, dict) and body.get("error") == "invalid_crumb" and body.get("crumb"):
            crumb = body["crumb"]
            continue
        break
    # An explicit {"ok": false} / {"success": false} is a refusal even without
    # an "error" key (it used to fall through to the "no error -> ok" branch).
    if isinstance(body, dict) and (body.get("ok") is True or body.get("success") is True
                                   or (body and not body.get("error")
                                       and body.get("ok") is not False
                                       and body.get("success") is not False)):
        return {"ok": True}
    err = (body.get("error_message") or body.get("error")) if isinstance(body, dict) else None
    if err is True:
        err = "Bandcamp rejected the request"
    return {"ok": False, "error": str(err or "write not acknowledged")}


def wishlist_toggle(action: str, cookie: str, fan_id, item_id, item_type,
                    band_id, fan_url: str | None = None) -> dict:
    """Add ("add") or remove ("remove") a release on the fan's Bandcamp
    wishlist via collect_item_cb / uncollect_item_cb. Never raises."""
    act = (action or "").strip().lower()
    if act not in ("add", "remove"):
        return {"ok": False, "error": f"unknown action {action!r}"}
    if not cookie:
        return {"ok": False, "error": "not signed in"}
    if not fan_id or not item_id or not band_id:
        return {"ok": False, "error": "missing fan_id, item_id or band_id"}
    cb = "collect_item_cb" if act == "add" else "uncollect_item_cb"
    crumb = fetch_crumbs(cookie, fan_url).get(cb)
    it = "track" if str(item_type).lower().startswith("t") else "album"
    res = _post_cb(cb, {"fan_id": fan_id, "item_id": item_id, "item_type": it,
                        "band_id": band_id}, cookie, crumb, referer=fan_url)
    if res.get("ok"):
        res["wishlisted"] = (act == "add")
    return res


def save_session(cookie_header: str, crumb: str | None, identity: dict) -> None:
    """Persist the session to SESSION_PATH with 0600 permissions.

    Writes ``{"cookie":..., "crumb":..., "identity":...}``; creates SUPPORT_DIR
    if needed. Uses os.open with mode 0o600 so the file is owner-only from the
    moment it exists (no readable window before a chmod).
    """
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    payload = {"cookie": cookie_header, "crumb": crumb, "identity": identity}
    data = platform_hooks.seal_json(payload).encode("utf-8")
    # Write to a sibling temp file with the SAME owner-only 0600 bits, then
    # atomically rename into place: a crash mid-write leaves the old (or no)
    # session.json intact rather than a truncated, corrupt one.
    tmp_path = SESSION_PATH + ".tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        view = memoryview(data)
        while view:                    # os.write may write only part of the buffer
            n = os.write(fd, view)
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    # If the temp file pre-existed with looser bits, O_CREAT won't tighten them;
    # make sure it ends up 0600 before it becomes the live session file.
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, SESSION_PATH)


def load_session() -> dict | None:
    """Read SESSION_PATH and return its dict, or None if missing/corrupt."""
    global _cache
    try:
        with open(SESSION_PATH, encoding="utf-8") as f:
            st = os.fstat(f.fileno())
            sig = (st.st_ino, st.st_size, st.st_mtime_ns)
            if _cache is not None and _cache[0] == sig:
                return json.loads(_cache[1])      # sealed file unchanged: skip the Keystore
            data = json.load(f)
    except (OSError, ValueError):
        return None
    data, was_sealed = platform_hooks.unseal_json(data)
    if not isinstance(data, dict):
        return None
    _cache = (sig, json.dumps(data)) if was_sealed else None
    global _migrated
    if (not was_sealed and data.get("cookie") and platform_hooks.sealing_available()
            and not _migrated):
        _migrated = True     # once per process, even if sealing turns out to fail
        try:   # migrate a plaintext session written by an older version
            save_session(data.get("cookie"), data.get("crumb"), data.get("identity") or {})
        except OSError:
            pass
    return data


def clear_session() -> None:
    """Delete SESSION_PATH; do nothing if it's already absent."""
    try:
        os.unlink(SESSION_PATH)
    except OSError:
        pass


def follow_band(action: str, cookie: str, fan_id, band_id,
                referer: str | None = None) -> dict:
    """Follow ("follow") or unfollow ("unfollow") an artist/label on Bandcamp.

    VALIDATED (Dec 2026) from Bandcamp's own follow button: POST
    /fan_follow_band_cb with fan_id, band_id, action=follow|unfollow and the
    fan_follow_band_cb crumb; it answers {"ok": true, "is_following": bool}.
    Never raises."""
    act = (action or "").strip().lower()
    if act not in ("follow", "unfollow"):
        return {"ok": False, "error": f"unknown action {action!r}"}
    if not cookie:
        return {"ok": False, "error": "not signed in"}
    if not fan_id or not band_id:
        return {"ok": False, "error": "missing fan_id or band_id"}
    cb = "fan_follow_band_cb"
    crumb = fetch_crumbs(cookie, referer).get(cb)
    res = _post_cb(cb, {"fan_id": fan_id, "band_id": band_id, "action": act},
                   cookie, crumb, referer=referer)
    if res.get("ok"):
        res["following"] = (act == "follow")
    return res
