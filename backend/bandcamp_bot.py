#!/usr/bin/env python3
"""
Bandcamp Bot — find free & name-your-price releases on Bandcamp.

Uses Bandcamp's public discovery API to surface albums whose minimum price is
$0 (i.e. you can legitimately download them for free / "name your price").
Optionally verifies each hit against the album's own embedded data and emits
the results as a table, JSON, or CSV.

No third-party dependencies — Python 3.9+ standard library only.

Examples:
    python3 bandcamp_bot.py --tag ambient --max 25
    python3 bandcamp_bot.py --tag "hip-hop" --slice new --verify --format csv > free.csv
    python3 bandcamp_bot.py --tag electronic --tag techno --max 50 --format json
"""
from __future__ import annotations

import email.utils
import html
import http.client
import ipaddress
import collections
import json
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, asdict
from typing import Iterator
from urllib.parse import urlparse, urlunparse

DISCOVER_URL = "https://bandcamp.com/api/discover/1/discover_web"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
PAGE_SIZE = 60  # max the discover endpoint reliably returns per call
MAX_SCAN_PAGES = 12  # per call: bound pagination so sparse-free genres don't hammer the API (rate-limit safety)
MAX_HTTP_TRIES = 4   # initial attempt + up to 3 retries on 429 / 5xx


@dataclass
class Release:
    title: str
    artist: str
    url: str
    label_url: str
    genre_id: int | None
    location: str
    release_date: str
    track_count: int | None
    min_price: float           # suggested/minimum price in dollars (0 == free-able)
    currency: str
    preview_stream: str | None  # mp3-128 stream of the featured track, for previewing
    genre: str = ""             # human genre name when known
    item_id: int | None = None
    band_id: int | None = None
    duration: float | None = None
    item_type: str = "a"        # "a" album or "t" track
    art_id: int | None = None   # bandcamp image id for cover art
    feat_title: str = ""        # featured track's real title (may differ from release title)
    # populated only when authenticated:
    is_owned: bool | None = None
    is_wishlisted: bool | None = None
    # 4-digit release year parsed from release_date (year filter uses this)
    year: int | None = None
    # filled in only when --verify is used:
    verified_free: bool | None = None
    requires_email: bool | None = None

    @property
    def is_free(self) -> bool:
        return self.min_price == 0.0


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Where the Bandcamp session cookie may go
# --------------------------------------------------------------------------- #
# urllib's default redirect handler copies every request header -- including
# Cookie -- onto the redirected request, whatever the new host and scheme. A
# Bandcamp page that redirects off-site (an artist's custom domain, which the
# artist controls) would otherwise receive the user's session cookie, possibly
# over plain http. The handler below, installed as urllib's global opener, strips
# credentials from any redirect that leaves Bandcamp's own hosts over https,
# and refuses redirects from there into loopback / private networks (SSRF).
_BANDCAMP_ROOTS = ("bandcamp.com", "bcbits.com")
MAX_PAGE_BYTES = 16 * 1024 * 1024   # a release page is ~0.5 MB


def _host_in(host: str, roots=_BANDCAMP_ROOTS) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == r or host.endswith("." + r) for r in roots)


def secure_url(url: str) -> str:
    """http://<bandcamp host>/... -> https://... (Bandcamp is https-only anyway,
    and the first request would otherwise carry the cookie in cleartext)."""
    try:
        p = urlparse(url)
    except ValueError:
        return url
    if p.scheme == "http" and _host_in(p.hostname or ""):
        return urlunparse(p._replace(scheme="https"))
    return url


_RELEASE_PATH = re.compile(r"^/(album|track)/[^/]+/?$")


def release_url_ok(url: str) -> bool:
    """A release page we may READ: a Bandcamp host, or an artist's custom domain
    (Bandcamp lets artists use their own, e.g. snazzytrax.com) serving an /album/ or
    /track/ page and resolving only to public addresses (no SSRF into the phone or
    the LAN). The session cookie still only ever goes to Bandcamp (cookie_host_ok)."""
    try:
        p = urlparse(url or "")
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not host or len(url) > 2048:
        return False
    if _host_in(host):
        return True
    return bool(_RELEASE_PATH.match(p.path or "")) and _resolves_public(host)


def cookie_host_ok(url: str) -> bool:
    """May the Bandcamp session cookie be sent to `url`? Only https to Bandcamp."""
    try:
        p = urlparse(url)
        return p.scheme == "https" and _host_in(p.hostname or "")
    except ValueError:
        return False


def _resolves_public(host: str) -> bool:
    """True if every address `host` resolves to is a public (global) one."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirects keep credentials only while they stay on https Bandcamp hosts,
    and never lead into loopback / private address space."""

    _CREDENTIAL_HEADERS = ("Cookie", "Authorization")

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            p = urlparse(newurl)
            host = p.hostname or ""
        except ValueError:
            raise urllib.error.HTTPError(newurl, code, "bad redirect", headers, fp)
        if p.scheme not in ("http", "https"):
            raise urllib.error.HTTPError(newurl, code, "redirect to forbidden scheme", headers, fp)
        if not _host_in(host) and not _resolves_public(host):
            raise urllib.error.HTTPError(newurl, code, "redirect to a private address", headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not cookie_host_ok(newurl):
            for h in self._CREDENTIAL_HEADERS:
                new.remove_header(h)
        return new


class NetMeter(urllib.request.BaseHandler):
    """Counts every outgoing request (all openers add one) so the app's traffic to
    Bandcamp can be inspected: /api/debug/net. Cheap: one deque append per request.
    Each entry: (time, kind, host class, path pattern, background?, app context)."""
    handler_order = 100
    log = collections.deque(maxlen=20000)
    started = time.time()
    _lock = threading.Lock()
    _NUM = re.compile(r"\d{3,}")

    @classmethod
    def _shape(cls, url):
        try:
            p = urlparse(url)
        except ValueError:
            return "?", "?"
        host = (p.hostname or "").lower()
        if host in ("bandcamp.com", "www.bandcamp.com"):
            hc = "bandcamp.com"
        elif host.endswith(".bandcamp.com"):
            hc = "<artist>.bandcamp.com"
        elif host.endswith("bcbits.com"):
            hc = "bcbits (cdn)"
        else:
            hc = host or "?"
        path = cls._NUM.sub("#", p.path or "/")
        for seg in ("/album/", "/track/"):
            if seg in path:
                path = path.split(seg)[0] + seg + "*"
        if hc == "bcbits (cdn)":
            path = "/stream/*" if "/stream" in path else ("/img/*" if "/img" in path else path)
        return hc, path

    def _rec(self, req):
        hc, path = self._shape(req.full_url)
        ctx = getattr(_PRIO, "ctx", None) or threading.current_thread().name
        with self._lock:
            self.log.append((time.time(), req.get_method(), hc, path, getattr(_PRIO, "bg", 0) > 0, ctx))
        return req

    http_request = https_request = _rec


def net_context(ctx):
    """Tag this thread's outgoing requests with what caused them (e.g. the API path
    being served), for NetMeter."""
    _PRIO.ctx = ctx


def net_summary(window_s: float = 600.0) -> dict:
    """What the app has been asking Bandcamp for (see NetMeter)."""
    now = time.time()
    with NetMeter._lock:
        rows = list(NetMeter.log)
    recent = [r for r in rows if now - r[0] <= window_s]

    def top(items, n=40):
        c = collections.Counter(items)
        return [[k, v] for k, v in c.most_common(n)]
    per_min = collections.Counter(int((now - r[0]) // 60) for r in recent)
    return {
        "since_s": round(now - NetMeter.started), "total": len(rows), "window_s": window_s,
        "window_total": len(recent),
        "per_minute": [per_min.get(i, 0) for i in range(int(window_s // 60))],
        "by_endpoint": top(f"{r[1]} {r[2]}{r[3]}" for r in recent),
        "by_cause": top(r[5] for r in recent),
        "by_cause_and_endpoint": top((f"{r[5]}  ->  {r[2]}{r[3]}" for r in recent), 60),
        "by_host": top(r[2] for r in recent),
        "background": sum(1 for r in recent if r[4]),
        # the shared limiter: background budget used / pauses / 429 + 403 counts
        "limiter": _LIMITER.stats() if hasattr(_LIMITER, "stats") else {},
        "last": [[round(r[0] - now, 1), f"{r[1]} {r[2]}{r[3]}", r[5]] for r in recent[-40:]],
    }


NET_METER = NetMeter()
urllib.request.install_opener(urllib.request.build_opener(SafeRedirectHandler, NET_METER))


def _headers(cookie: str | None = None, extra: dict | None = None) -> dict:
    h = {"User-Agent": USER_AGENT}
    if cookie:
        h["Cookie"] = cookie
    if extra:
        h.update(extra)
    return h


class BackgroundPaused(RuntimeError):
    """A background (bulk / prefetch) request was refused: the background budget
    is spent or Bandcamp recently pushed back (429 / 403). Callers treat it like
    any failed request — and must NOT cache the empty result."""


# Background budgets (requests made inside ``background()``): price checks for
# visible rows and Free Finds prefetch. Past either, background work pauses until
# the window frees up; the user's own (foreground) requests are never refused.
BG_PER_MIN = 30
BG_PER_HOUR = 300
# Every request (fg + bg) in a sliding minute: past this, requests wait.
ALL_PER_MIN = 90
FG_COOL_CAP = 60.0      # a 429 pauses the user's requests at most this long
BG_COOL_CAP = 900.0     # ...and background work up to 15 min (Retry-After honoured)


class _RateLimiter:
    """Min-interval throttle shared by ALL of the app's Bandcamp traffic (api.py uses
    this same instance). Thread-safe.

    Refinements that keep the app polite and what the user just tapped responsive:

    * Shared cool-down — a 429 on any thread pauses every thread (Retry-After, else
      2 s doubling to 60 s on consecutive 429s; reset by the next success), instead
      of each thread retrying on its own and prolonging the block. Background work
      stays paused longer (Retry-After honoured up to 15 min).
    * Blocks — a 403 from Bandcamp (not a CDN stream URL) may be a soft block: it
      pauses background work (2 min, doubling to 30 min while they keep coming).
    * Priority — requests made inside ``background()`` (bulk price checks, prefetch)
      go at half the rate and step aside for ~1 s whenever a foreground request ran
      recently.
    * Budgets — background requests are capped per minute and per hour
      (BackgroundPaused once spent); all requests share a per-minute cap.
    """
    def __init__(self, rate: float = 2.0, bg_per_min: int = BG_PER_MIN,
                 bg_per_hour: int = BG_PER_HOUR, all_per_min: int = ALL_PER_MIN):
        self.min_interval = 1.0 / rate if rate > 0 else 0.0
        self.bg_per_min, self.bg_per_hour, self.all_per_min = bg_per_min, bg_per_hour, all_per_min
        self._next_allowed = 0.0
        self._lock = threading.Lock()
        self._cool_until = 0.0
        self._bg_pause_until = 0.0
        self._strikes = 0
        self._blocks = 0
        self._last_fg = -1e9
        self._bg_times: collections.deque = collections.deque()    # last hour of bg grants
        self._all_times: collections.deque = collections.deque()   # last minute of all grants
        self.counts: collections.Counter = collections.Counter()

    def _trim(self, now: float) -> None:
        while self._bg_times and now - self._bg_times[0] >= 3600:
            self._bg_times.popleft()
        while self._all_times and now - self._all_times[0] >= 60:
            self._all_times.popleft()

    def _bg_minute(self, now: float) -> int:
        n = 0
        for t in reversed(self._bg_times):
            if now - t >= 60:
                break
            n += 1
        return n

    def bg_wait(self) -> float:
        """Seconds until a background request could be granted (0 = now)."""
        with self._lock:
            now = time.monotonic()
            self._trim(now)
            return max(0.0, self._bg_gate(now) - now)

    def _bg_gate(self, now: float) -> float:
        gate = max(self._bg_pause_until, self._cool_until)
        if self.bg_per_hour and len(self._bg_times) >= self.bg_per_hour:
            gate = max(gate, self._bg_times[0] + 3600)
        if self.bg_per_min and self._bg_minute(now) >= self.bg_per_min:
            recent = [t for t in self._bg_times if now - t < 60]
            gate = max(gate, recent[0] + 60)
        return gate

    def acquire(self) -> None:
        bg = getattr(_PRIO, "bg", 0) > 0
        while True:
            with self._lock:
                now = time.monotonic()
                self._trim(now)
                if bg and self._bg_gate(now) > now:
                    self.counts["bg_refused"] += 1
                    raise BackgroundPaused(
                        f"background requests paused for {self._bg_gate(now) - now:.0f}s")
                gate = max(self._next_allowed, self._cool_until)
                if self.all_per_min and len(self._all_times) >= self.all_per_min:
                    gate = max(gate, self._all_times[0] + 60)
                if bg:
                    gate = max(gate, self._last_fg + 1.0)   # let the user's request go first
                if gate <= now:
                    self._next_allowed = now + self.min_interval * (2 if bg else 1)
                    self._all_times.append(now)
                    if bg:
                        self._bg_times.append(now)
                        self.counts["bg"] += 1
                    else:
                        self._last_fg = now
                        self.counts["fg"] += 1
                    return
                wait = gate - now
            time.sleep(min(wait, 0.5))   # re-check: a cool-down or fg request may move the gate

    def note_throttle(self, retry_after=None) -> None:
        """A 429 from Bandcamp: pause everyone (background work longer)."""
        with self._lock:
            self._strikes += 1
            self.counts["http_429"] += 1
            delay = 2.0 * (2 ** (self._strikes - 1))
            ra = None
            try:
                ra = float(retry_after) if retry_after else None
            except (TypeError, ValueError):
                ra = None
            now = time.monotonic()
            fg = min(FG_COOL_CAP, max(delay, ra or 0))
            self._cool_until = max(self._cool_until, now + fg)
            bgp = min(BG_COOL_CAP, max(60.0, 4 * delay, ra or 0))
            self._bg_pause_until = max(self._bg_pause_until, now + bgp)

    def note_block(self) -> None:
        """A 403 from Bandcamp itself: maybe a soft block — pause background work
        (2 min, doubling to 30 min); the user's own requests carry on."""
        with self._lock:
            self._blocks += 1
            self.counts["http_403"] += 1
            pause = min(1800.0, 120.0 * (2 ** (self._blocks - 1)))
            self._bg_pause_until = max(self._bg_pause_until, time.monotonic() + pause)

    def note_ok(self) -> None:
        if self._strikes or self._blocks:
            with self._lock:
                self._strikes = 0
                self._blocks = 0

    def stats(self) -> dict:
        with self._lock:
            now = time.monotonic()
            self._trim(now)
            return {
                "bg_last_min": self._bg_minute(now), "bg_last_hour": len(self._bg_times),
                "bg_per_min": self.bg_per_min, "bg_per_hour": self.bg_per_hour,
                "all_last_min": len(self._all_times), "all_per_min": self.all_per_min,
                "cooldown_s": round(max(0.0, self._cool_until - now), 1),
                "bg_paused_s": round(max(0.0, self._bg_gate(now) - now), 1),
                "strikes_429": self._strikes, "strikes_403": self._blocks,
                "counts": dict(self.counts),
            }


_PRIO = threading.local()   # per-thread nesting depth of background() + NetMeter cause


@contextmanager
def background():
    """Mark this thread's Bandcamp requests as background (bulk) work."""
    _PRIO.bg = getattr(_PRIO, "bg", 0) + 1
    try:
        yield
    finally:
        _PRIO.bg -= 1


def carry_context(fn):
    """Wrap `fn` so that, run on another thread (a ThreadPoolExecutor worker), it
    keeps the caller's background() priority and NetMeter cause — a pool worker
    otherwise starts at foreground priority with its own thread name."""
    bg = getattr(_PRIO, "bg", 0)
    ctx = getattr(_PRIO, "ctx", None)

    def run(*a, **kw):
        old_bg, old_ctx = getattr(_PRIO, "bg", 0), getattr(_PRIO, "ctx", None)
        _PRIO.bg, _PRIO.ctx = bg, ctx
        try:
            return fn(*a, **kw)
        finally:
            _PRIO.bg, _PRIO.ctx = old_bg, old_ctx
    return run


def is_bandcamp_block(e) -> bool:
    """A 403 from Bandcamp's own pages / API (a signed CDN stream URL that went
    stale also answers 403 — that is not a block)."""
    try:
        if getattr(e, "code", None) != 403:
            return False
        host = (urlparse(getattr(e, "url", "") or getattr(e, "filename", "") or "").hostname or "").lower()
        return not host.endswith("bcbits.com")
    except Exception:  # noqa: BLE001
        return False


def _retry_after(e) -> "str | None":
    try:
        return e.headers.get("Retry-After") if e.headers else None
    except Exception:  # noqa: BLE001
        return None


# ~2 req/s: polite to Bandcamp's undocumented endpoints; backoff handles bursts.
_LIMITER = _RateLimiter(2.0)


def _backoff(attempt: int, http_err: "urllib.error.HTTPError | None" = None) -> None:
    """Exponential backoff (0.5s, 1s, 2s, ...), honoring Retry-After on 429/503."""
    delay = 0.5 * (2 ** attempt)
    if http_err is not None:
        try:
            ra = http_err.headers.get("Retry-After") if http_err.headers else None
            if ra:
                delay = min(max(delay, float(ra)), 60.0)  # cap hostile values
        except (TypeError, ValueError):
            pass
    time.sleep(delay)


# Network failures worth retrying. A timeout or reset while READING the body
# surfaces as TimeoutError / ConnectionError / IncompleteRead, not URLError.
_TRANSIENT = (urllib.error.URLError, TimeoutError, ConnectionError,
              http.client.IncompleteRead)


def _fetch(make_request, read, timeout: int):
    """Rate-limited urlopen with retries: up to MAX_HTTP_TRIES attempts on 5xx and
    on transient network errors. A 429 pauses all Bandcamp traffic and is retried
    at most once (after the shared cool-down), and never for background work —
    hammering a throttled endpoint is how an app gets blocked. A 403 from Bandcamp
    pauses background work (see _RateLimiter.note_block).
    `make_request()` builds a fresh Request per attempt; `read(resp)` turns the
    response into the return value. Anything else, or the last failure, raises."""
    throttled = 0
    for attempt in range(MAX_HTTP_TRIES):
        _LIMITER.acquire()
        req = make_request()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                out = read(resp)
            _LIMITER.note_ok()
            return out
        except urllib.error.HTTPError as e:
            if e.code == 429:
                throttled += 1
                _LIMITER.note_throttle(_retry_after(e))
                if throttled >= 2 or getattr(_PRIO, "bg", 0) > 0:
                    raise
            elif is_bandcamp_block(e):
                _LIMITER.note_block()
            if (e.code == 429 or 500 <= e.code < 600) and attempt < MAX_HTTP_TRIES - 1:
                _backoff(attempt, e)
                continue
            raise
        except _TRANSIENT:
            if attempt < MAX_HTTP_TRIES - 1:
                _backoff(attempt)
                continue
            raise


def _read_capped(resp, limit: int = MAX_PAGE_BYTES) -> bytes:
    body = resp.read(limit + 1)
    if len(body) > limit:
        raise ValueError(f"response larger than {limit} bytes")
    return body


def _post_json(url: str, payload: dict, timeout: int = 30,
               cookie: str | None = None) -> dict:
    url = secure_url(url)
    if cookie and not cookie_host_ok(url):
        cookie = None
    data = json.dumps(payload).encode("utf-8")
    return _fetch(
        lambda: urllib.request.Request(
            url, data=data,
            headers=_headers(cookie, {"Content-Type": "application/json"}),
            method="POST",
        ),
        lambda resp: json.loads(_read_capped(resp).decode("utf-8")),
        timeout,
    )


def _get_text(url: str, timeout: int = 30, cookie: str | None = None) -> str:
    url = secure_url(url)
    if cookie and not cookie_host_ok(url):
        cookie = None
    return _fetch(
        lambda: urllib.request.Request(url, headers=_headers(cookie)),
        lambda resp: _read_capped(resp).decode("utf-8", errors="replace"),
        timeout,
    )


def fetch_identity(cookie: str) -> dict:
    """Return the logged-in fan's identity using session cookies, or not-logged-in."""
    try:
        data = json.loads(
            _get_text("https://bandcamp.com/api/fan/2/collection_summary", cookie=cookie)
        )
    except Exception:  # noqa: BLE001
        return {"logged_in": False}
    fan_id = data.get("fan_id")
    cs = data.get("collection_summary") or {}
    if fan_id:
        return {
            "logged_in": True,
            "fan_id": fan_id,
            "username": cs.get("username"),
            "name": cs.get("name"),
            "url": cs.get("url"),
            "owned_count": len(cs.get("tralbum_lookup") or {}),
        }
    # Fallback: parse the homepage pagedata for an identity (some sessions don't
    # surface via collection_summary immediately after login).
    try:
        page = _get_text("https://bandcamp.com/", cookie=cookie)
        m = re.search(r'"fan_id":\s*(\d+)', page)
        name = re.search(r'"name":\s*"([^"]+)"\s*,\s*"username"', page)
        uname = re.search(r'"username":\s*"([^"]+)"', page)
        if m and ("login" not in page[:200].lower()):
            return {"logged_in": True, "fan_id": int(m.group(1)),
                    "username": uname.group(1) if uname else None,
                    "name": name.group(1) if name else None}
    except Exception:  # noqa: BLE001
        pass
    return {"logged_in": False}


def album_tracks(url: str, cookie: str | None = None) -> dict:
    """Return every track of a release with its preview stream, for playback."""
    out: dict = {"ok": False, "artist": "", "label": "", "title": "",
                 "tracks": [], "error": ""}
    try:
        page = _get_text(url, cookie=cookie)
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
        return out
    m = _TRALBUM_RE.search(page)
    if not m:
        out["error"] = "no album data"
        return out
    try:
        j = json.loads(html.unescape(m.group(1)))
    except json.JSONDecodeError:
        out["error"] = "could not parse album data"
        return out
    cur = j.get("current") or {}
    out["artist"] = j.get("artist") or ""
    out["label"] = cur.get("label") or j.get("label") or ""
    out["title"] = cur.get("title") or ""
    # Identity (for supporters / wishlist) + genre tags from the JSON-LD block.
    out["item_id"] = cur.get("id") or j.get("id")
    out["item_type"] = "t" if str(j.get("item_type") or cur.get("type") or "a").startswith("t") else "a"
    out["band_id"] = cur.get("band_id")
    out["art_id"] = j.get("art_id")
    out["tags"] = page_tags(page)
    out["year"] = _parse_year(str(cur.get("release_date") or j.get("album_release_date") or cur.get("publish_date") or ""))
    for t in (j.get("trackinfo") or []):
        f = t.get("file") or {}
        out["tracks"].append({
            "num": t.get("track_num"),
            "title": t.get("title"),
            "duration": t.get("duration"),
            "stream": f.get("mp3-128"),
            # the track's own id (wishlist / like a single track of a release)
            "track_id": t.get("track_id") or t.get("id"),
            # the track's own page (buy a single track there)
            "url": (re.match(r"https?://[^/]+", url).group(0) + t["title_link"])
                   if t.get("title_link") and re.match(r"https?://[^/]+", url) else None,
        })
    # The same page carries the price: /api/tracks fills the /api/free_check cache.
    try:
        out["free_status"] = free_status_from_page(page, url)
    except Exception:  # noqa: BLE001
        pass
    out["ok"] = True
    return out


def download_links(album_url: str, cookie: str | None = None) -> dict:
    """Resolve a release's free/owned download page and per-format file URLs.

    Returns {ok, requires_email, download_page, formats:{fmt:url}, title, error}.
    Only works for $0 (free / name-your-price) items, or items the account owns.
    Never bypasses payment for paid releases.
    """
    out: dict = {"ok": False, "requires_email": False, "download_page": None,
                 "formats": {}, "title": "", "error": ""}
    try:
        page = _get_text(album_url, cookie=cookie)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"could not load album page: {e}"
        return out

    m = _TRALBUM_RE.search(page)
    if not m:
        out["error"] = "no album data found"
        return out
    try:
        j = json.loads(html.unescape(m.group(1)))
    except json.JSONDecodeError:
        out["error"] = "could not parse album data"
        return out

    cur = j.get("current") or {}
    out["title"] = cur.get("title") or ""
    free_page = j.get("freeDownloadPage")
    out["requires_email"] = bool(cur.get("require_email"))

    if not free_page:
        if (cur.get("minimum_price") or 0) > 0:
            out["error"] = "this release is paid — open it on Bandcamp to purchase"
        else:
            out["error"] = ("no free download link available "
                            "(may require email, or you must own it)")
        return out

    try:
        dl_page = _get_text(free_page, cookie=cookie)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"could not load download page: {e}"
        return out

    mb = re.search(r'data-blob="(.*?)"', dl_page, re.S)
    if not mb:
        out["error"] = "download page had no data"
        return out
    try:
        blob = json.loads(html.unescape(mb.group(1)))
    except json.JSONDecodeError:
        out["error"] = "could not parse download page"
        return out

    items = blob.get("digital_items") or []
    if not items:
        out["error"] = "no downloadable items on the page"
        return out
    downloads = items[0].get("downloads") or {}
    out["formats"] = {fmt: info.get("url") for fmt, info in downloads.items()
                      if info.get("url")}
    out["download_page"] = free_page
    out["ok"] = bool(out["formats"])
    if not out["ok"]:
        out["error"] = "no format URLs found"
    return out


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #
def _strip_q(url: str) -> str:
    return (url or "").split("?")[0]


def _parse_year(raw_date: str) -> int | None:
    try:
        return email.utils.parsedate_to_datetime(raw_date).year
    except (TypeError, ValueError, OverflowError):
        m = re.search(r"\b(19|20)\d{2}\b", raw_date or "")
        return int(m.group(0)) if m else None


def _parse_result(r: dict) -> Release:
    """Parse one discover_web result.

    Bandcamp moved this endpoint to camelCase keys (itemUrl, bandName,
    playerData.streamUrl, ...) in 2026; older responses used snake_case
    (item_url, band_name, featured_track.stream_url). Both are accepted.
    """
    g = lambda *ks: next((r.get(k) for k in ks if r.get(k) is not None), None)  # noqa: E731
    dct = lambda v: v if isinstance(v, dict) else {}  # noqa: E731
    sv = lambda v: v.strip() if isinstance(v, str) else ""  # noqa: E731
    price = dct(r.get("price"))
    amount = price.get("amount")
    # amount is in cents; None means no price info -> treat as unknown (skip later)
    min_price = (amount / 100.0) if isinstance(amount, (int, float)) else float("nan")
    if g("isFreeDownload", "is_free_download") is True:
        min_price = 0.0
    # Preview: new shape carries a playable track in playerData; old shape in
    # featured_track.
    pd = dct(r.get("playerData"))
    ft = dct(r.get("featured_track"))
    stream = pd.get("streamUrl") or ft.get("stream_url")
    feat_title = pd.get("title") or ft.get("title") or ""
    raw_date = g("releaseDate", "release_date")
    raw_date = raw_date if isinstance(raw_date, str) else ""
    img = dct(g("primaryImage", "primary_image"))
    url = g("itemUrl", "item_url")
    band_url = g("bandUrl", "band_url")
    return Release(
        title=sv(r.get("title")),
        # first NON-EMPTY name: albumArtist is "" / null on most single-artist releases
        artist=next((sv(r.get(k)) for k in ("albumArtist", "bandName", "band_name",
                                             "album_artist") if sv(r.get(k))), ""),
        url=_strip_q(url if isinstance(url, str) else ""),
        label_url=_strip_q(band_url if isinstance(band_url, str) else ""),
        genre_id=g("bandGenreId", "band_genre_id"),
        location=sv(g("bandLocation", "band_location")),
        release_date=raw_date.split(" ")[0],
        year=_parse_year(raw_date),
        track_count=g("trackCount", "track_count"),
        min_price=min_price,
        currency=price.get("currency") or "",
        preview_stream=stream,
        item_id=g("itemId", "item_id"),
        item_type=g("itemType", "item_type") or "a",
        band_id=g("bandId", "band_id"),
        duration=pd.get("duration") or ft.get("duration"),
        art_id=img.get("imageId") or img.get("image_id"),
        feat_title=feat_title,
        is_owned=g("isOwned", "is_owned"),
        is_wishlisted=g("isWishlisted", "is_wishlisted"),
    )


def discover(
    tags: list[str],
    slice_: str,
    category_id: int,
    max_results: int,
    free_only: bool = True,
    page_size: int = PAGE_SIZE,
    sleep: float = 0.4,
    verbose: bool = True,
    cookie: str | None = None,
) -> Iterator[Release]:
    """Yield Release objects from the discovery API, paginating until satisfied."""
    cursor = "*"
    seen_cursors: set[str] = set()
    seen: set[str] = set()
    collected = 0
    scanned = 0
    pages = 0

    while collected < max_results:
        payload = {
            "category_id": category_id,
            "tag_norm_names": [t.strip().lower().replace(" ", "-") for t in tags],
            "slice": slice_,
            "cursor": cursor,
            "size": page_size,
            "include_result_types": ["a"],  # albums only
        }
        try:
            data = _post_json(DISCOVER_URL, payload, cookie=cookie)
        except urllib.error.HTTPError as e:
            print(f"[!] discover API HTTP {e.code}: {e.reason}", file=sys.stderr)
            return
        except Exception as e:  # noqa: BLE001
            print(f"[!] discover API error: {e}", file=sys.stderr)
            return
        pages += 1

        results = data.get("results") or []
        if not results:
            break

        for r in results:
            scanned += 1
            rel = _parse_result(r)
            if rel.min_price != rel.min_price:  # NaN -> no price info
                continue
            if free_only and not rel.is_free:
                continue
            if rel.url in seen:
                continue
            seen.add(rel.url)
            yield rel
            collected += 1
            if collected >= max_results:
                break

        if verbose:
            print(
                f"\r  scanned {scanned} releases, found {collected} free/NYP…",
                end="",
                file=sys.stderr,
                flush=True,
            )

        cursor = data.get("cursor")
        if not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        if pages >= MAX_SCAN_PAGES:
            print(
                f"\n[!] discover scan cap hit ({MAX_SCAN_PAGES} pages); "
                f"stopping with {collected} free/NYP found",
                file=sys.stderr,
            )
            break
        time.sleep(sleep)

    if verbose:
        print("", file=sys.stderr)


_SKIP_SEP = "|skip="


def _split_cursor(cursor):
    """("<discover cursor>", n_results_to_skip) from a search_page cursor."""
    cursor = cursor or "*"
    base, sep, n = str(cursor).rpartition(_SKIP_SEP)
    if sep and n.isdigit():
        return base or "*", int(n)
    return cursor, 0


def search_page(tags, slice_, category_id=0, max_results=60, free_only=True,
                cookie=None, cursor="*", page_size=PAGE_SIZE,
                geoname_id: int | None = None, max_pages: int = MAX_SCAN_PAGES,
                errors: list | None = None):
    """Return (releases, next_cursor): gather up to max_results free releases
    starting at `cursor`. next_cursor is None when the listing is exhausted, or
    a token to pass back in to continue paginating from where this left off.

    `slice_` may be any value discover_web accepts: "top", "new" or "rand"
    (VALIDATED Dec 2026; "rec"/"pop"/"hot" now raise DiscoverWebException). `geoname_id`, when a positive int, filters the discovery feed by
    location (VALIDATED: discover_web honors `geoname_id`; e.g. Berlin=2950159);
    when None it is omitted and behavior is unchanged.

    `max_pages` bounds how deep one call paginates (default MAX_SCAN_PAGES);
    higher surfaces more free from sparse genres at the cost of more requests.

    When `max_results` is reached part-way through a page, the returned cursor
    points back at THAT page plus how many of its results were consumed
    ("<cursor>|skip=N"), so the next call resumes mid-page instead of silently
    dropping the rest of it.

    Interrupted scans: when a request fails (network / HTTP / bad payload)
    the scan stops WITHOUT raising and next_cursor is the cursor to RETRY
    FROM (the page that failed, with its "|skip=N" if any) rather than None,
    so None always means "genuinely exhausted". If `errors` is a list, the
    error message is appended to it so callers can tell the two apart."""
    rels = []
    seen = set()
    pages = 0
    cursor, skip = _split_cursor(cursor)
    while len(rels) < max_results:
        payload = {
            "category_id": category_id,
            "tag_norm_names": [t.strip().lower().replace(" ", "-") for t in tags],
            "slice": slice_,
            "cursor": cursor,
            "size": page_size,
            "include_result_types": ["a"],
        }
        if isinstance(geoname_id, int) and geoname_id > 0:
            payload["geoname_id"] = geoname_id
        err = None
        try:
            data = _post_json(DISCOVER_URL, payload, cookie=cookie)
        except urllib.error.HTTPError as e:
            # A real network/rate-limit error, not genuine end-of-data.
            err = f"Bandcamp HTTP {e.code}: {e.reason}"
        except Exception as e:  # noqa: BLE001
            err = f"Bandcamp request failed: {e}"
        if err is not None:
            print(f"[!] search_page {err}", file=sys.stderr)
            if isinstance(errors, list):
                errors.append(err)
            # Retry from the page that failed (keeping any mid-page skip).
            cursor = f"{cursor or '*'}{_SKIP_SEP}{skip}" if skip else (cursor or "*")
            break
        pages += 1
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list) or not results:
            cursor = None
            break
        hit_max = False
        stop_at = len(results)
        for idx, r in enumerate(results):
            if idx < skip:          # consumed by the previous call
                continue
            if not isinstance(r, dict):
                continue
            rel = _parse_result(r)
            if rel.min_price != rel.min_price:  # NaN -> no price info
                continue
            if free_only and not rel.is_free:
                continue
            if rel.url in seen:
                continue
            seen.add(rel.url)
            rels.append(rel)
            if len(rels) >= max_results:
                hit_max = True
                stop_at = idx + 1
                break
        skip = 0
        if hit_max and stop_at < len(results):
            cursor = f"{cursor or '*'}{_SKIP_SEP}{stop_at}"   # resume mid-page
            break
        new_cursor = data.get("cursor")
        if not new_cursor or new_cursor == cursor:
            cursor = None
            break
        cursor = new_cursor
        if hit_max:
            break
        if pages >= max_pages:
            print(
                f"[!] search_page scan cap hit ({max_pages} pages); "
                f"returning {len(rels)} free/NYP with resume cursor",
                file=sys.stderr,
            )
            break
    return rels, cursor


# --------------------------------------------------------------------------- #
# Verification (optional)
# --------------------------------------------------------------------------- #
_TRALBUM_RE = re.compile(r'data-tralbum="(.*?)"', re.S)


_BAND_CURRENCY_RE = re.compile(r'data-band-currency="([A-Za-z]{3})"')
_LD_JSON_RE = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def page_tags(page: str, limit: int = 12) -> list[str]:
    """Genre tags of a release page, from its JSON-LD `keywords` (normalized like
    discover slugs: "deep house" -> "deep-house"). [] when absent. Never raises."""
    ml = _LD_JSON_RE.search(page or "")
    if not ml:
        return []
    try:
        kw = json.loads(ml.group(1)).get("keywords") or []
    except (ValueError, AttributeError):
        return []
    if isinstance(kw, str):
        kw = kw.split(",")
    if not isinstance(kw, list):
        return []
    out: list[str] = []
    for k in kw:
        n = str(k).strip().lower().replace(" ", "-") if k else ""
        if n and n not in out:
            out.append(n)
    return out[:limit]


def release_free_status(url: str, cookie: str | None = None) -> dict:
    with background():
        return _release_free_status(url, cookie)


def _release_free_status(url: str, cookie: str | None = None) -> dict:
    """Read a release page's embedded album data and report its price status.

    Returns ``{"free": bool|None, "price": float|None, "nyp": bool,
    "currency": str}`` where ``free`` is True for $0 / name-your-price /
    free-download releases, False for fixed-price ones, and None if it couldn't
    be determined. ``currency`` is the release's currency code (e.g. "USD"),
    "" if unknown. Used to filter free-vs-paid for text-search results
    (bcsearch carries no price). One GET.
    """
    try:
        page = _get_text(url, cookie=cookie)
    except BackgroundPaused as e:
        out = free_status_from_page("")
        out["paused"] = str(e)
        return out
    except Exception as e:  # noqa: BLE001
        print(f"[!] free_status failed for {url}: {e}", file=sys.stderr)
        return free_status_from_page("")
    return free_status_from_page(page, url)


def free_status_from_page(page: str, url: str = "") -> dict:
    """The price status of a release page already fetched (see release_free_status);
    album_tracks() reads the same page, so /api/tracks can fill the price cache too."""
    out = {"free": None, "price": None, "nyp": False, "currency": "", "n_tracks": None,
           "requires_email": None, "free_download_page": None, "tags": [], "year": None}
    try:
        m = _TRALBUM_RE.search(page or "")
        if not m:
            return out
        j = json.loads(html.unescape(m.group(1)))
        cur = j.get("current") or {}
        minimum = cur.get("minimum_price")
        has_free_page = j.get("freeDownloadPage") is not None
        if isinstance(minimum, (int, float)):
            out["price"] = float(minimum)
            out["nyp"] = (minimum == 0)
        out["free"] = (minimum == 0) or has_free_page
        currency = cur.get("currency") or j.get("currency") or ""
        if not currency:   # VALIDATED (Dec 2026): the tralbum JSON has none; the page does
            mc = _BAND_CURRENCY_RE.search(page)
            currency = mc.group(1) if mc else ""
        out["currency"] = str(currency).upper() if currency else ""
        out["n_tracks"] = len(j.get("trackinfo") or []) or None
        out["requires_email"] = bool(cur.get("require_email"))
        out["free_download_page"] = has_free_page
        out["tags"] = page_tags(page, 8)   # same page: the rows' #tag chips for free
        out["year"] = _parse_year(str(cur.get("release_date") or j.get("album_release_date")
                                      or cur.get("publish_date") or ""))
    except Exception as e:  # noqa: BLE001
        print(f"[!] free_status failed for {url}: {e}", file=sys.stderr)
    return out


def verify(rel: Release, sleep: float = 0.5, cookie: str | None = None) -> Release:
    """Confirm a release is genuinely free by reading its embedded album data."""
    try:
        page = _get_text(rel.url, cookie=cookie)
    except Exception as e:  # noqa: BLE001
        print(f"[!] verify failed for {rel.url}: {e}", file=sys.stderr)
        rel.verified_free = None
        return rel

    m = _TRALBUM_RE.search(page)
    if not m:
        rel.verified_free = None
        return rel
    try:
        j = json.loads(html.unescape(m.group(1)))
    except json.JSONDecodeError:
        rel.verified_free = None
        return rel

    cur = j.get("current") or {}
    minimum = cur.get("minimum_price")
    has_free_page = j.get("freeDownloadPage") is not None
    rel.verified_free = (minimum == 0) or has_free_page
    rel.requires_email = bool(cur.get("require_email"))
    time.sleep(sleep)
    return rel


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def _truncate(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def print_table(rels: list[Release], show_verify: bool) -> None:
    if not rels:
        print("No free / name-your-price releases found for those filters.")
        return
    rows = []
    for r in rels:
        flags = ""
        if show_verify:
            if r.verified_free is True:
                flags = "✓free" + (" +email" if r.requires_email else "")
            elif r.verified_free is False:
                flags = "✗paid"
            else:
                flags = "?"
        rows.append(
            (
                _truncate(r.artist, 24),
                _truncate(r.title, 34),
                _truncate(r.location, 20),
                r.release_date or "",
                flags,
                r.url,
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    header = ("ARTIST", "TITLE", "LOCATION", "RELEASED", "VERIFY")
    if show_verify:
        line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(header)) + "  URL"
    else:
        line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(header[:4])) + "  URL"
    print(line)
    print("-" * min(len(line) + 30, 160))
    for row in rows:
        if show_verify:
            cells = "  ".join(row[i].ljust(widths[i]) for i in range(5))
        else:
            cells = "  ".join(row[i].ljust(widths[i]) for i in range(4))
        print(f"{cells}  {row[5]}")
    print(f"\n{len(rels)} release(s). All are downloadable for $0 on the linked page.")


def output(rels: list[Release], fmt: str, show_verify: bool) -> None:
    if fmt == "json":
        print(json.dumps([asdict(r) for r in rels], indent=2, ensure_ascii=False))
    elif fmt == "csv":
        import csv   # CLI-only: kept out of the app's import path
        w = csv.writer(sys.stdout)
        cols = [
            "artist", "title", "url", "location", "release_date",
            "track_count", "min_price", "currency", "preview_stream",
        ]
        if show_verify:
            cols += ["verified_free", "requires_email"]
        w.writerow(cols)
        for r in rels:
            d = asdict(r)
            w.writerow([d[c] for c in cols])
    else:
        print_table(rels, show_verify)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    import argparse   # CLI-only: kept out of the app's (startup) import path
    p = argparse.ArgumentParser(
        description="Find free & name-your-price releases on Bandcamp.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument(
        "-t", "--tag", action="append", default=[], metavar="TAG",
        help="Genre/mood tag to filter by (repeatable), e.g. -t ambient -t techno",
    )
    p.add_argument(
        "-s", "--slice", default="top", choices=["top", "new", "rand"],
        help="Discovery slice: top (best-selling), new (newest), rand (random). "
             "('rec' was removed by Bandcamp in 2026.) Default: top",
    )
    p.add_argument(
        "-c", "--category", type=int, default=0, metavar="ID",
        help="Bandcamp genre category id (0 = all). Default: 0",
    )
    p.add_argument(
        "-n", "--max", type=int, default=25, metavar="N",
        help="Maximum number of free releases to return. Default: 25",
    )
    p.add_argument(
        "-f", "--format", default="table", choices=["table", "json", "csv"],
        help="Output format. Default: table",
    )
    p.add_argument(
        "--verify", action="store_true",
        help="Confirm each hit is genuinely free by fetching its album page (slower).",
    )
    p.add_argument(
        "--no-email", action="store_true",
        help="With --verify: drop releases that require an email to download.",
    )
    p.add_argument(
        "--include-paid", action="store_true",
        help="Don't filter — return everything the discovery query yields.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    verbose = args.format == "table"

    if verbose:
        scope = ", ".join(args.tag) if args.tag else "all genres"
        print(f"Searching Bandcamp ({args.slice} / {scope}) for free releases…",
              file=sys.stderr)

    rels = list(
        discover(
            tags=args.tag,
            slice_=args.slice,
            category_id=args.category,
            max_results=args.max,
            free_only=not args.include_paid,
            verbose=verbose,
        )
    )

    if args.verify and rels:
        if verbose:
            print(f"Verifying {len(rels)} releases…", file=sys.stderr)
        rels = [verify(r) for r in rels]
        # keep only confirmed-free (None = couldn't verify -> keep, with '?')
        rels = [r for r in rels if r.verified_free is not False]
        if args.no_email:
            rels = [r for r in rels if not r.requires_email]

    output(rels, args.format, show_verify=args.verify)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(130)
