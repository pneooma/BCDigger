#!/usr/bin/env python3
"""
Local backend for the Bandcamp Digger Mac app.

Serves the web UI and a JSON API over Bandcamp's internal endpoints:
discovery (stations / search / free finds), My Feed (new releases from the
artists you follow), For You (collaborative-filtering recommendations), the
supporter explorer (who bought a release, their crates, supporter radio), and
your own collection / wishlist. The signed-in session cookie (captured by the
embedded login window in native.py) is the app's identity.

Paid releases are never bypassed: downloads and purchases open on Bandcamp.
Standard library only.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import unicodedata
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from collections import OrderedDict
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
import urllib.request
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import platform_hooks  # noqa: E402 — OS-specific calls (macOS defaults / Android overrides)
import bandcamp_bot as bot  # noqa: E402
import bccart  # noqa: E402 — C8: buy an in-app cart on Bandcamp
try:
    import account  # noqa: E402 — persisted login session (cookie/identity)
except Exception:  # noqa: BLE001 — degrade gracefully if not yet present
    account = None
try:
    import api  # noqa: E402 — bandcamp JSON API (collection/wishlist/search)
except Exception:  # noqa: BLE001 — degrade gracefully if not yet present
    api = None
try:
    import feed  # noqa: E402 — collaborative-filtering recommendation builder
except Exception:  # noqa: BLE001 — degrade gracefully if not yet present
    feed = None
try:
    import store  # noqa: E402 — local SQLite track tags
except Exception:  # noqa: BLE001 — degrade gracefully if not yet present
    store = None
try:
    import dig  # noqa: E402 — My Feed (new releases) + supporter explorer
except Exception:  # noqa: BLE001
    dig = None
try:
    import freefinds  # noqa: E402 — free / NYP dance discovery (co-tag fan-out)
except Exception:  # noqa: BLE001
    freefinds = None
try:
    import downloader  # noqa: E402 — automatic free / $0 name-your-price downloads
except Exception:  # noqa: BLE001
    downloader = None
try:
    import netcache  # noqa: E402 — persistent cache of Bandcamp answers
except Exception:  # noqa: BLE001
    netcache = None

# When frozen by PyInstaller, bundled data lives under sys._MEIPASS (web/ is
# added there); otherwise it sits next to this source file.
if getattr(sys, "frozen", False):
    WEB_DIR = os.path.join(getattr(sys, "_MEIPASS", HERE), "web")
else:
    WEB_DIR = os.path.join(HERE, "web")
SUPPORT_DIR = platform_hooks.support_dir()
CONFIG_PATH = os.path.join(SUPPORT_DIR, "config.json")


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# Guards the read-modify-write of the on-disk config and the shared STATE it
# mirrors, so concurrent handler threads can't clobber each other's writes.
# Reentrant so a handler may hold it across a mutate+_persist critical section
# (and _persist itself re-acquires it) without deadlocking.
_STATE_LOCK = threading.RLock()


def save_config(cfg: dict) -> None:
    os.makedirs(SUPPORT_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


# The port the local HTTP server actually bound to (set in start_server). Used
# by the cross-origin guard to recognize the app's own same-origin requests.
_SERVER_PORT: int | None = None

# Hostnames the local server answers to. Anything else in the Host header is
# refused (DNS-rebinding protection: evil.example resolving to 127.0.0.1).
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
# --------------------------------------------------------------------------- #
# Per-launch API secret (see SECURITY-CONTRACT.md)
# --------------------------------------------------------------------------- #
# 127.0.0.1:<port> is reachable by every app on the phone and every page in the
# phone's browser, so the Origin / Host checks alone can't tell the app's own
# WebView from another local app (which sends no Origin at all). Every /api/
# request must therefore carry this random, per-launch secret: as the HttpOnly
# SameSite=Strict cookie TOKEN_COOKIE (what the WebView sends automatically) or
# as the TOKEN_HEADER header (native callers).
#
# How the WebView gets it:
#  * strict mode (Android shell sets it itself): the shell reads web_token() /
#    token_cookie() through Chaquopy and puts the cookie into the WebView's
#    CookieManager (or loads /?k=<token>, which sets the cookie and redirects).
#    GET / never hands the cookie out, so other apps can't obtain it.
#  * legacy mode (default; desktop and older Android shells): GET / sets the
#    cookie for a same-origin / direct navigation. That stops browser pages
#    (CSRF, DNS rebinding) but not another local app, which can GET / itself.
API_TOKEN = secrets.token_urlsafe(32)
TOKEN_COOKIE = "bcd_k"
TOKEN_HEADER = "X-BCD-Token"
_TOKEN_STRICT = os.environ.get("BCD_TOKEN_STRICT", "") == "1"
# Served to the user's external browser (desktop cart fallback), which never has
# the app's cookie; guarded by its own unguessable one-time-ish token instead.
_TOKEN_EXEMPT = frozenset({"/api/cart/bandcamp/page"})


def web_token(strict: bool = True) -> str:
    """The per-launch API secret, for the native shell to hand to its WebView.
    `strict=True` (the default) also stops GET / from issuing the cookie: call
    it only from a shell that injects the cookie itself (see token_cookie())."""
    global _TOKEN_STRICT
    if strict:
        _TOKEN_STRICT = True
    return API_TOKEN


def token_cookie() -> str:
    """The cookie string for CookieManager.setCookie("http://127.0.0.1:<port>", ...)
    (or a Set-Cookie header value)."""
    return f"{TOKEN_COOKIE}={API_TOKEN}; Path=/; HttpOnly; SameSite=Strict"


def _token_matches(candidate) -> bool:
    if not isinstance(candidate, str) or not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8", "replace"),
                               API_TOKEN.encode("ascii"))


def _cookie_value(header: str, name: str) -> list:
    """Every value of cookie `name` in a Cookie header (a stale cookie from an
    earlier launch may sit next to the current one)."""
    out = []
    for part in (header or "").split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k.strip() == name:
            out.append(v.strip().strip('"'))
    return out


# Upper bound on a POST body (JSON from the UI is a few KB at most).
MAX_BODY = 2 * 1024 * 1024
# Upper bound on a proxied audio preview (mp3-128 previews are a few MB).
MAX_PROXY_BYTES = 64 * 1024 * 1024
# Upper bound on any URL / free-text query parameter we pass on.
MAX_URL_LEN = 2048
MAX_TEXT_LEN = 256


def _log(msg: str) -> None:
    """Best-effort diagnostic line on stderr (never raises)."""
    try:
        sys.stderr.write("[server] %s\n" % msg)
    except (OSError, ValueError):
        pass


def _host_allowed(url: str) -> bool:
    """True if `url` is http(s) and its host is Bandcamp/bcbits (the only hosts
    we'll ever fetch server-side with the session cookie). Rejects look-alikes
    like evilbandcamp.com by requiring an exact match or a dotted suffix."""
    if not url or len(url) > MAX_URL_LEN:
        return False
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not host:
        return False
    return (host == "bandcamp.com" or host.endswith(".bandcamp.com")
            or host == "bcbits.com" or host.endswith(".bcbits.com"))


class _BandcampOnlyRedirect(bot.SafeRedirectHandler):
    """Follow redirects only to Bandcamp/bcbits hosts, so an upstream (or open)
    redirect can't turn the stream proxy into an SSRF into the local network.
    (The base class drops the session cookie on any non-https hop.)"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _host_allowed(newurl):
            raise urllib.error.HTTPError(newurl, code,
                                         "redirect to forbidden host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_PROXY_OPENER = urllib.request.build_opener(_BandcampOnlyRedirect, bot.NET_METER)


def _like_track_id(v) -> str | None:
    """A Bandcamp track id from a like body (int or digit string), else None."""
    s = str(v).strip() if isinstance(v, (int, str)) and not isinstance(v, bool) else ""
    return s if s.isdigit() and len(s) <= 20 else None


def _like_key(c) -> tuple:
    """Identity of a Liked entry. Track likes are keyed by the track id (or, when
    it couldn't be resolved, release URL + normalized title); release likes —
    including every entry stored before `kind` existed — by the release URL."""
    if not isinstance(c, dict):
        return ("?", id(c))
    url = c.get("url") or ""
    if c.get("kind") == "track":
        tid = _like_track_id(c.get("track_id"))
        if tid:
            return ("t", tid)
        return ("tt", url, " ".join(str(c.get("title") or "").lower().split()))
    return ("r", url)


def _qstr(q: dict, name: str, default: str = "", maxlen: int = MAX_TEXT_LEN) -> str:
    """First value of query param `name`, stripped and length-capped."""
    v = q.get(name, [default])
    return ((v[0] if v else default) or "").strip()[:maxlen]


def _bstr(v) -> str:
    """A JSON body field as a stripped string; non-strings (numbers, lists,
    objects sent by a buggy/hostile client) become "" instead of crashing
    `.strip()` with a 500."""
    return v.strip() if isinstance(v, str) else ""


def _bdict(v) -> dict:
    """A JSON body field as a dict ({} for anything else)."""
    return v if isinstance(v, dict) else {}


def _qint(q: dict, name: str, default: int, lo: int, hi: int) -> int:
    """Query param `name` as an int clamped to [lo, hi]; default on garbage."""
    try:
        n = int(_qstr(q, name, str(default), 32) or default)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


class Session:
    """In-memory auth state: the signed-in Cookie header (set at startup from
    the saved session and by native.Api.login), plus the Chrome binary (only
    used to open links in the user's own Chrome when it is the default)."""
    CHROME_PATHS = platform_hooks._CHROME_PATHS

    def __init__(self):
        self.binary = next((p for p in self.CHROME_PATHS if os.path.exists(p)), None)
        self.cookie_header: str = ""


def _norm_excl(items) -> list:
    """Normalize exclusion entries to {kind, match, label}; migrate old strings."""
    out = []
    for it in items or []:
        if isinstance(it, str):
            out.append({"kind": "artist", "match": it, "label": it})
        elif isinstance(it, dict) and it.get("match"):
            out.append({"kind": it.get("kind", "artist"), "match": it["match"],
                        "label": it.get("label") or it["match"]})
    return out


def open_external(url: str) -> None:
    """Open a URL in the user's real browser (platform-specific; see platform_hooks)."""
    platform_hooks.open_url(url)


BROWSER = Session()   # name kept: native.py sets BROWSER.cookie_header
# Download manager (free / NYP auto-downloads). Paid releases are refused there
# and opened on Bandcamp by the UI instead.
DL = (downloader.Downloader(load_config, lambda k, v: _persist(k, v),
                            lambda: BROWSER.cookie_header or None)
      if downloader is not None else None)
def _load_carts(cfg: dict) -> list:
    """The in-app carts (contract C7): [{id, name, items, created}], never empty.
    Migrates the old single "cart" list into the cart {"id": "default", "name": "Cart"}."""
    out, seen = [], set()
    for c in cfg.get("carts") or []:
        if not isinstance(c, dict) or not c.get("id") or str(c["id"]) in seen:
            continue
        seen.add(str(c["id"]))
        out.append({"id": str(c["id"]), "name": str(c.get("name") or "Cart")[:80],
                    "items": [it for it in (c.get("items") or []) if isinstance(it, dict)],
                    "created": int(c.get("created") or 0)})
    if not out:
        out = [{"id": "default", "name": "Cart",
                "items": [it for it in (cfg.get("cart") or []) if isinstance(it, dict)],
                "created": int(time.time())}]
    return out


_cfg = load_config()
STATE = {
    "exclusions": _norm_excl(_cfg.get("exclusions")),  # releases or artists, never shown
    "collection": _cfg.get("collection") or [],        # locally "liked" releases
    "playlists": _cfg.get("playlists") or [],           # user playlists of tracks
    "stations": _cfg.get("stations") or [],   # user-defined filter stations
    "follows": _cfg.get("follows") or [],     # followed artists (auto-added on download)
    "folders": _cfg.get("follow_folders") or [],
    "carts": _load_carts(_cfg),   # in-app carts of releases / tracks to buy (C7)
    "fav_fans": _cfg.get("fav_fans") or [],  # favourite supporters (fan feed)
}


def _norm_name(s: str) -> str:
    """Loose name key for matching typed label names to Bandcamp bands:
    accents folded, case-folded, punctuation and spacing dropped."""
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    return re.sub(r"[^0-9a-z\u0370-\u03ff\u0400-\u04ff\u0600-\u06ff\u3040-\u9fff]+", "", s)


_LABEL_WORDS = re.compile(r"\b(records?|recordings|rec|music|musik|label|collective|kollektiv)\b", re.I)


def _match_band(name: str, cookie: str | None) -> dict:
    """Best Bandcamp artist/label for a typed name: exact (after normalizing),
    close (equal without words like Records/Music), or a weak top hit."""
    cands = []
    try:
        for r in api.search_results(name, types="b", cookie=cookie) or []:
            if r.get("kind") != "b" or not r.get("band_id"):
                continue
            cands.append({"band_id": r["band_id"], "artist": r.get("name") or "",
                          "artistUrl": r.get("url") or "",
                          "image": api.image_url(r.get("art_id"), 42) if r.get("art_id") else None})
            if len(cands) >= 6:
                break
    except Exception as e:  # noqa: BLE001 — network: report as not found
        return {"name": name, "match": None, "confidence": "error", "candidates": [], "error": str(e)}
    want, loose = _norm_name(name), _norm_name(_LABEL_WORDS.sub(" ", name))
    best, conf = None, "none"
    for c in cands:
        n = _norm_name(c["artist"])
        if n == want:
            best, conf = c, "exact"
            break
    if best and sum(1 for c in cands if _norm_name(c["artist"]) == want) > 1:
        conf = "ambiguous"                      # several pages with this exact name
    if not best:
        for c in cands:
            if loose and _norm_name(_LABEL_WORDS.sub(" ", c["artist"])) == loose:
                best, conf = c, "close"
                break
    if not best and cands:
        best, conf = cands[0], "weak"
    return {"name": name, "match": best, "confidence": conf, "candidates": cands}


def _follow_key(f: dict) -> str:
    """Identity for a followed artist: its Bandcamp URL, else its name."""
    return ((f.get("artistUrl") or f.get("artist") or "")).strip().lower()


# id -> absolute path of a downloaded file (served by /api/local_file). One
# entry per distinct file looked up, so it is an LRU capped at _LOCAL_FILES_MAX
# (~200 B/entry). The cap is generous on purpose: the UI caches ids for the
# session, so an evicted id would 404 (falling back to nothing) until reload.
_LOCAL_FILES: "OrderedDict[str, str]" = OrderedDict()
_LOCAL_FILES_MAX = 4096
_LOCAL_FILES_LOCK = threading.Lock()


def _persist(key: str, value) -> None:
    with _STATE_LOCK:
        cfg = load_config()
        cfg[key] = value
        save_config(cfg)


# Smart-feed recommendation cache: "<fan_id>:<int(exclude)>" -> {"ts": <epoch>, "data": <result>}.
# A build makes ~40 Bandcamp API calls (~15s), so we serve it from here for 6h.
_FEED_CACHE: dict = {}
_FEED_TTL = 6 * 3600
# Keys (variant ids) currently being rebuilt by a background pre-warm thread,
# so we never start two builds for the same key at once.
_FEED_BUILDING: set = set()
# Short-lived caches for the discovery views (key -> {"ts", "ttl", "data"}).
# Keys include per-URL entries (free_check, release lookups), so the dict is
# pruned of expired entries and capped to stay bounded in a long session.
_CACHE: dict = {}
_CACHE_MAX = 2000
_FEED_CACHE_MAX = 24
_CACHE_LOCK = threading.Lock()


def _prune_cache(cache: dict, cap: int, default_ttl: float) -> None:
    """Drop expired entries, then the oldest ones beyond `cap`. Entries are
    {"ts", "data"[, "ttl"]}. Caller holds _CACHE_LOCK."""
    now = time.time()
    for k in [k for k, v in cache.items()
              if now - v.get("ts", 0) >= v.get("ttl", default_ttl)]:
        cache.pop(k, None)
    if len(cache) > cap:
        for k in sorted(cache, key=lambda k: cache[k].get("ts", 0))[:len(cache) - cap]:
            cache.pop(k, None)


_FLIGHTS: dict = {}           # cache key -> Event while one thread builds it
_FLIGHTS_LOCK = threading.Lock()


def _cache_put(key: str, data: dict, ttl: float, persist: float = 0.0, ts=None) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = {"ts": ts or time.time(), "ttl": ttl, "data": data}
        if len(_CACHE) > _CACHE_MAX:
            _prune_cache(_CACHE, _CACHE_MAX, 86400)
    if persist and netcache is not None and ts is None:
        netcache.put("srv:" + key, data, persist)


def _cache_drop(prefix: str) -> None:
    """Forget cached results whose key starts with `prefix` (memory + disk)."""
    with _CACHE_LOCK:
        for k in [k for k in _CACHE if k.startswith(prefix)]:
            _CACHE.pop(k, None)
    if netcache is not None:
        netcache.delete(prefix="srv:" + prefix)


def _cache_peek(key: str, max_age: float):
    """(age_s, data) of a cached result (memory, else disk) younger than max_age."""
    hit = _CACHE.get(key)
    now = time.time()
    if hit and now - hit["ts"] < max_age:
        return now - hit["ts"], hit["data"]
    if netcache is not None:
        e = netcache.get_entry("srv:" + key, max_stale=max_age)
        if e and now - e[0] < max_age and isinstance(e[1], dict):
            _cache_put(key, e[1], max_age, ts=e[0])   # warm memory, keep its age
            return now - e[0], e[1]
    return None


def _cached(key: str, ttl: float, build, refresh: bool = False, persist: float = 0.0):
    """Return a cached build() result younger than ttl, else rebuild (only
    successful {"ok": True} results are cached). `persist` (seconds) also keeps
    the result on disk (netcache) so it survives an app restart. Concurrent
    callers of the same key wait for one build instead of each asking Bandcamp."""
    if not refresh:
        hit = _cache_peek(key, ttl)
        if hit:
            return {**hit[1], "cached": True}
    with _FLIGHTS_LOCK:
        ev = _FLIGHTS.get(key)
        mine = ev is None
        if mine:
            ev = _FLIGHTS[key] = threading.Event()
    if not mine:
        ev.wait(120)
        hit = _cache_peek(key, ttl)
        if hit:
            return {**hit[1], "cached": True}
    try:
        data = build()
        if isinstance(data, dict) and data.get("ok"):
            _cache_put(key, data, ttl, persist)
        return data
    finally:
        if mine:
            with _FLIGHTS_LOCK:
                _FLIGHTS.pop(key, None)
            ev.set()


def _stream_ttl(obj, default: float = 3600.0, cap: float = 6 * 3600.0) -> float:
    """How long a payload holding signed preview-stream URLs may be cached: until
    the earliest `ts=` that lies in the future (an expiry, minus 5 min), else
    `default` (the client re-resolves a stale URL with ?fresh=1 anyway)."""
    now = time.time()
    best = None
    for m in re.finditer(r"[?&]ts=(\d{9,11})", json.dumps(obj, default=str)):
        t = int(m.group(1))
        if t > now + 600:
            best = t if best is None else min(best, t)
    if best is not None:
        return max(60.0, min(cap, best - now - 300))
    return default


_PREWARM_MAX = 2
FREE_CHECK_TTL = 3 * 86400
MYFEED_TTL = 3600            # My Feed rebuilt at most hourly (was 20 min, under a 30 min badge timer)
MYFEED_STALE = 6 * 3600      # ...and a cached one shown up to 6 h old by the badge check,
MYFEED_BADGE_REBUILD = 2 * 3600   # which rebuilds it (in the background) once past 2 h
FANFEED_TTL = 30 * 60        # one favourite fan's crates are re-read at most this often
FANFEED_BG_FANS = 8          # a periodic Fan Feed check re-reads at most this many fans


def _bg_rebuild(key: str, ttl: float, build, persist: float) -> None:
    """Rebuild a cached result on a daemon thread (one per key at a time)."""
    with _FLIGHTS_LOCK:
        if key in _FLIGHTS:
            return
    def run():
        bot.net_context("rebuild " + key.split(":", 1)[0])
        try:
            _cached(key, ttl, build, refresh=True, persist=persist)
        except Exception as e:  # noqa: BLE001
            _log(f"rebuild {key}: {e}")
    threading.Thread(target=run, name="cache-rebuild", daemon=True).start()


def _album_tracks(url: str, fresh: bool = False) -> dict:
    """/api/tracks: a release page's tracklist, cached (memory + disk) while its
    signed stream URLs stay valid; ?fresh=1 (a stream URL went stale) re-reads it.
    The same page carries the price, so it also fills the /api/free_check cache."""
    key = f"trk:{url}"
    if not fresh:
        hit = _cache_peek(key, 6 * 3600)
        if hit and hit[0] < (hit[1].get("_ttl") or 3600):
            return {k: v for k, v in hit[1].items() if k != "_ttl"}
    d = bot.album_tracks(url, cookie=BROWSER.cookie_header or None)
    st = d.pop("free_status", None) if isinstance(d, dict) else None
    if isinstance(d, dict) and d.get("ok"):
        ttl = _stream_ttl(d)
        _cache_put(key, {**d, "_ttl": ttl}, ttl, persist=ttl)
        if isinstance(st, dict) and st.get("free") is not None:
            _cache_put(f"fc:{url}", {"ok": True, **st}, FREE_CHECK_TTL, persist=FREE_CHECK_TTL)
    return d


def _tralbum(band_id: int, tralbum_id: int, ttype: str) -> dict:
    """/api/tralbum (mobile API tracklist), cached like _album_tracks."""
    key = f"tra:{band_id}:{tralbum_id}:{ttype}"
    hit = _cache_peek(key, 6 * 3600)
    if hit and hit[0] < (hit[1].get("_ttl") or 3600):
        return {k: v for k, v in hit[1].items() if k != "_ttl"}
    d = api.tralbum_tracks(band_id, tralbum_id, ttype, cookie=BROWSER.cookie_header or None)
    if isinstance(d, dict) and d.get("ok"):
        ttl = _stream_ttl(d)
        _cache_put(key, {**d, "_ttl": ttl}, ttl, persist=ttl)
    return d


def _engagement():
    """(engagement aggregate or None, already-played release urls) from the
    store; (None, []) when it is unavailable."""
    if not store:
        return None, []
    try:
        eng = store.engagement()
    except Exception as e:  # noqa: BLE001 — personalization is optional
        _log(f"engagement: {e}")
        return None, []
    return eng, (eng or {}).get("played") or []


def _feed_cache_put(key: str, data: dict) -> None:
    """Store a smart-feed build. The key embeds strong_n / exclusion count, so
    every like/download mints a new key; prune so stale variants (each a large
    payload) don't pile up for the 6h TTL. Also kept on disk (a build is ~40
    Bandcamp calls; an app restart shouldn't redo it)."""
    with _CACHE_LOCK:
        _FEED_CACHE[key] = {"ts": time.time(), "data": data}
        _prune_cache(_FEED_CACHE, _FEED_CACHE_MAX, _FEED_TTL)
    if netcache is not None:
        netcache.put("sf:" + key, data, _FEED_TTL)


def _feed_cache_get(key: str):
    """{"ts", "data"} of a smart-feed variant (memory, else disk), or None."""
    entry = _FEED_CACHE.get(key)
    if entry is None and netcache is not None:
        e = netcache.get_entry("sf:" + key)
        if e and isinstance(e[1], dict):
            entry = {"ts": e[0], "data": e[1]}
            with _CACHE_LOCK:
                _FEED_CACHE[key] = entry
    return entry


def _smartfeed_key(fan_id, exclude, free_only, genre_key, strong_n, n_excl,
                   focus_raw, seed_mode="all", playlist_id="", digest="") -> str:
    """Cache key of one smart-feed variant. The seed params (C5) — mode,
    playlist id and a fingerprint of the seed set (so a new like / playlist
    track mints a new key) — are appended after the legacy fields."""
    return (f"{fan_id}:{int(exclude)}:{int(free_only)}:{genre_key}"
            f":{strong_n}:{n_excl}:{focus_raw}:{seed_mode}:{playlist_id}:{digest}")


def _budget_starved(data: dict) -> bool:
    """A build that came back EMPTY because the 15 s budget cut its fetches
    (slow network) must not be cached for 6 h — the next open should retry."""
    st = data.get("stats") if isinstance(data, dict) else None
    return bool(isinstance(st, dict) and st.get("budget_hit")
                and not data.get("tracks"))


_EMPTY_REASONS = {
    "likes": "You haven’t liked anything yet — tap ♥ on a few tracks, then come back.",
    "playlist": "This playlist is empty — add a few tracks to it first.",
    "playlist_missing": "That playlist no longer exists.",
}


def _smartfeed_seeds(q: dict):
    """(seed_mode, playlist_id, taste seeds, liked urls, empty_reason|None,
    error|None) for a /api/smartfeed query. Unknown seed values fall back to
    "all"; seed=playlist without a playlist id is a client error."""
    mode = (_qstr(q, "seed", "all", 16) or "all").lower()
    if mode not in feed.SEED_MODES:
        mode = "all"
    pid = _qstr(q, "playlist", "", 64).strip() if mode == "playlist" else ""
    # Snapshot under the state lock: /api/playlists mutates `items` lists in
    # place (add_track / remove_track) from other request threads.
    with _STATE_LOCK:
        likes = list(STATE.get("collection") or [])
        playlists = list(STATE.get("playlists") or [])
        liked = [c.get("url") for c in likes if isinstance(c, dict) and c.get("url")]
        pl = next((p for p in playlists if isinstance(p, dict)
                   and str(p.get("id")) == pid), None) if mode == "playlist" else None
        taste = feed.taste_seeds(likes, playlists, mode=mode, playlist_id=pid) \
            if (mode != "playlist" or pl is not None) else []
    if mode == "playlist":
        if not pid:
            return mode, pid, [], liked, None, "missing playlist"
        if pl is None:
            return mode, pid, [], liked, _EMPTY_REASONS["playlist_missing"], None
    if mode != "all" and not taste:
        return mode, pid, [], liked, _EMPTY_REASONS[mode], None
    return mode, pid, taste, liked, None, None


_IDENTITY_TRY: dict = {}


def _identity_refresh_due() -> bool:
    """The avatar lookup (2-3 Bandcamp requests) runs at most once a day — a fan
    without a profile photo made it on every launch before."""
    now = time.time()
    last = _IDENTITY_TRY.get("t")
    if last is None and netcache is not None:
        last = netcache.get("acct:identity_try")
    if last and now - float(last) < 86400:
        return False
    _IDENTITY_TRY["t"] = now
    if netcache is not None:
        netcache.put("acct:identity_try", now, 86400)
    return True


def _session():
    """(cookie, fan_id, identity) from the saved login, or (None, None, {})."""
    try:
        sess = account.load_session() if account else None
    except Exception as e:  # noqa: BLE001 — account module may raise anything
        _log(f"load_session failed: {e}")
        sess = None
    ident = (sess or {}).get("identity") or {}
    return (sess or {}).get("cookie"), ident.get("fan_id"), ident


def _owned_ids(cookie, fan_id) -> set:
    """tralbum ids the signed-in fan owns (cached 1h; one cheap call)."""
    if not (api and cookie and fan_id):
        return set()
    def build():
        cs = api.collection_summary(cookie=cookie)
        look = ((cs or {}).get("collection_summary") or {}).get("tralbum_lookup") or {}
        return {"ok": True, "ids": [v.get("item_id") for v in look.values()
                                    if isinstance(v, dict)]}
    return set(_cached(f"owned:{fan_id}", 3600, build, persist=3600).get("ids") or [])

_VA_NAMES = {"various artists", "various", "va", "v/a", "v.a.", "compilation", "unknown artist"}
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|\+|/|\bfeat\.?|\bft\.?|\bvs\.?)\s*")


def _norm_artist(s) -> str:
    return " ".join(unicodedata.normalize("NFKC", s if isinstance(s, str) else "").lower().split())


def _artist_tokens(name) -> set:
    """The artist name plus each name in "A & B" / "A, B" / "A feat. B" — never
    "Various Artists". Mirrors artistTokens() in app.js."""
    n = _norm_artist(name)
    if not n:
        return set()
    toks = {n} | {p for p in _ARTIST_SPLIT.split(n) if p}
    return toks - _VA_NAMES


def _host(u) -> str:
    try:
        return (urlparse(u).netloc or "").lower() if isinstance(u, str) else ""
    except ValueError:
        return ""


def _excl_hit(release_url, artist, artist_url, excl: list) -> bool:
    """One rule for every list: an excluded release (exact URL), an artist excluded by
    name (whole-name match on any of the credited names), or by artist-page URL (same
    host — never a substring, so "dub" doesn't hide dubstep-label.bandcamp.com)."""
    toks = None
    ahost = None
    for e in excl:
        m = e.get("match") if isinstance(e, dict) else None
        if not isinstance(m, str) or not m:
            continue
        if e.get("kind") == "release":
            if release_url and m == release_url:
                return True
        elif m.lower().startswith(("http://", "https://")):
            if ahost is None:
                ahost = _host(artist_url)
            if ahost and _host(m) == ahost:
                return True
        else:
            if toks is None:
                toks = _artist_tokens(artist)
            if _norm_artist(m) in toks:
                return True
    return False


def _is_excluded(rel, excl: list) -> bool:
    return _excl_hit(rel.url or "", rel.artist, rel.label_url, excl)


def _excluded_track(t: dict, excl: list) -> bool:
    """_is_excluded for frontend track dicts (releaseUrl / artist / artistUrl)."""
    return _excl_hit(t.get("releaseUrl") or "", t.get("artist"), t.get("artistUrl"), excl)


def _version_info() -> dict:
    """Read version.json, bundled next to the app (or at the repo root in dev)."""
    bases = []
    if getattr(sys, "frozen", False):
        bases.append(getattr(sys, "_MEIPASS", ""))
    bases += [ROOT, HERE]
    for base in bases:
        if not base:
            continue
        p = os.path.join(base, "version.json")
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError) as e:
                _log(f"version.json unreadable ({p}): {e}")
    return {"version": "1.0.0", "build": 0}


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 keep-alive: the WebView reuses a handful of connections instead
    # of a TCP handshake (+ a new handler thread) per request. Safe because
    # every response carries a Content-Length (or closes the connection).
    protocol_version = "HTTP/1.1"
    # Idle keep-alive connections (and stalled clients) give their thread back
    # after this many seconds instead of pinning it forever.
    timeout = 60

    def log_message(self, fmt, *args):  # noqa: A003
        # stderr ends up in logcat on Android: never log the bootstrap secret
        # (/?k=...) or a cart helper-page token.
        sys.stderr.write("  %s\n" % _redact(fmt % args))

    # -- API secret ------------------------------------------------------------ #
    def _token_ok(self) -> bool:
        """True if the request carries the per-launch API secret (cookie or header)."""
        if _token_matches((self.headers.get(TOKEN_HEADER) or "").strip()):
            return True
        return any(_token_matches(v) for v in
                   _cookie_value(self.headers.get("Cookie") or "", TOKEN_COOKIE))

    def _deny_unauthorized(self) -> None:
        # "reauth": the UI may fetch / once to pick the cookie up again (legacy
        # mode) and retry. Unauthenticated keep-alive sockets aren't kept around.
        self.close_connection = True
        self._json({"ok": False, "error": "unauthorized", "reauth": True}, 401)

    def _may_issue_cookie(self) -> bool:
        """Legacy mode only: hand the cookie to a direct or same-origin load of
        the page. Never to a cross-site / same-site (another localhost port)
        request, nor to a foreign Origin (the Host header is checked already)."""
        if _TOKEN_STRICT:
            return False
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("none", "same-origin"):
            return False
        origin = self.headers.get("Origin")
        if origin is not None and not (origin != "null" and self._is_local_url(origin)):
            return False
        return True

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if self.close_connection and self.request_version == "HTTP/1.1":
            self.send_header("Connection", "close")   # tell the client too
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _same_origin_ok(self) -> bool:
        """Cross-origin guard for /api/ requests. FAILS OPEN: only blocks when a
        request POSITIVELY looks cross-origin. The app's own WKWebView requests
        are same-origin (Origin http://127.0.0.1:<port>, Sec-Fetch-Site
        same-origin/none) and always pass."""
        origin = self.headers.get("Origin")
        if origin:
            try:   # a bad port / bracket raises ValueError: treat as foreign
                parsed = urlparse(origin)
                host, port = (parsed.hostname or "").lower(), parsed.port
            except ValueError:
                return False
            allowed = {"127.0.0.1", "localhost"}
            return host in allowed and port == _SERVER_PORT
        site = self.headers.get("Sec-Fetch-Site")
        if site:
            return site not in ("cross-site", "same-site")
        # No Origin / Sec-Fetch-Site: fall back to Referer when present.
        ref = self.headers.get("Referer")
        if ref:
            return self._is_local_url(ref)
        return True

    @staticmethod
    def _is_local_url(url: str) -> bool:
        """True if `url` points at this server (local host, our port)."""
        try:
            p = urlparse(url)
            host, port = (p.hostname or "").lower(), p.port
        except ValueError:
            return False
        return host in _LOCAL_HOSTS and (_SERVER_PORT is None or port == _SERVER_PORT)

    def _host_header_ok(self) -> bool:
        """DNS-rebinding guard: the Host header must name the loopback
        interface (any port). A missing Host (HTTP/1.0 clients) is allowed —
        browsers always send one, so rebinding attacks can't omit it."""
        raw = (self.headers.get("Host") or "").strip()
        if not raw:
            return True
        try:
            host = (urlparse("//" + raw).hostname or "").lower()
        except ValueError:
            return False
        return host in _LOCAL_HOSTS

    def _post_origin_ok(self) -> bool:
        """Stricter check for state-changing requests: an Origin of "null" or a
        non-local Origin/Referer is rejected outright."""
        origin = self.headers.get("Origin")
        if origin is not None:
            return origin != "null" and self._is_local_url(origin)
        ref = self.headers.get("Referer")
        if ref:
            return self._is_local_url(ref)
        site = self.headers.get("Sec-Fetch-Site")
        return not site or site in ("same-origin", "none")

    def _api_stream_proxy(self, q) -> None:
        # All state here is LOCAL to this call so concurrent/sequential
        # requests under ThreadingHTTPServer never share a buffer; the client
        # always gets the COMPLETE body.
        url = _qstr(q, "url", maxlen=MAX_URL_LEN + 1)
        if not url:
            return self._json({"ok": False, "error": "missing url"}, 400)
        if not _host_allowed(url):
            return self._json({"ok": False, "error": "forbidden host"}, 403)
        # Fetch the full upstream body first; only start the response once we
        # have all the bytes so we never send a partial/chunked stream.
        url = bot.secure_url(url)   # never send anything over plain http
        try:
            headers = {"User-Agent": bot.USER_AGENT}
            cookie = BROWSER.cookie_header
            # The session cookie only ever goes to Bandcamp itself over https,
            # never to the bcbits CDN (signed URLs need no cookie).
            if cookie and bot.cookie_host_ok(url):
                headers["Cookie"] = cookie
            # The opener follows the bandcamp stream_redirect 302 -> bcbits,
            # but refuses redirects to any non-Bandcamp host (SSRF guard).
            req = urllib.request.Request(url, headers=headers)
            with _PROXY_OPENER.open(req, timeout=30) as resp:
                data = resp.read(MAX_PROXY_BYTES + 1)
                ctype = resp.headers.get("Content-Type") or "audio/mpeg"
            if len(data) > MAX_PROXY_BYTES:
                _log(f"stream_proxy: upstream body too large for {url}")
                return self._json({"ok": False, "error": "upstream too large"}, 502)
        except urllib.error.HTTPError as e:
            _log(f"stream_proxy: {url} -- HTTP {e.code} {e.reason}")
            # Bandcamp preview URLs are signed and expire (403/404/410 once the
            # token is stale): answer 410 + expired so the client re-resolves a
            # fresh URL from the release page instead of retrying a dead one.
            if e.code in (401, 403, 404, 410):
                return self._json({"ok": False, "expired": True,
                                   "error": f"upstream HTTP {e.code}"}, 410)
            return self._json({"ok": False, "error": f"upstream HTTP {e.code}"}, 502)
        except (urllib.error.URLError, OSError, ValueError) as e:
            _log(f"stream_proxy: {url} -- {e}")
            return self._json({"ok": False, "error": str(e)}, 502)
        # Always return the full body as 200 (ignore any client Range header;
        # Accept-Ranges: none tells the browser not to expect partial GETs).
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "none")
            self.send_header("Cache-Control", "private, max-age=3600")
            self.end_headers()
            self.wfile.write(data)
        except OSError as e:
            # Client went away (e.g. aborted waveform fetch). Headers may
            # already be sent; just log so we don't raise out of the handler.
            self.close_connection = True
            _log(f"stream_proxy: write failed {url} -- {e}")

    # -- routing ------------------------------------------------------------ #
    def do_GET(self):  # noqa: N802
        # Keep-alive reuses this handler instance across requests: never let a
        # previous POST's body leak into this one.
        self._raw_body = None
        if (self.headers.get("Content-Length") or "0").strip() not in ("", "0"):
            self.close_connection = True   # a GET body is never read: don't reuse
        if not self._host_header_ok():
            return self._json({"ok": False, "error": "bad host"}, 421)
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        if path.startswith("/api/") and not self._same_origin_ok():
            return self._json({"ok": False, "error": "cross-origin blocked"}, 403)
        if (path.startswith("/api/") and path not in _TOKEN_EXEMPT
                and not self._token_ok()):
            return self._deny_unauthorized()
        bot.net_context("GET " + path)   # NetMeter: tag outgoing requests with their cause
        try:
            return self._route_get(path, q)
        except Exception as e:  # noqa: BLE001 — last-resort: never drop the socket
            _log(f"GET {path} failed: {e!r}")
            # A partial response may already be on the wire: don't reuse it.
            self.close_connection = True
            try:
                return self._json({"ok": False, "error": str(e)}, 500)
            except OSError:
                return None

    def _route_get(self, path: str, q: dict):
        if path in ("/", "/index.html"):
            return self._serve_index(q)
        if path == "/api/debug/net":   # what the app has been asking Bandcamp for
            out = {"ok": True, **bot.net_summary(float(_qint(q, "window", 600, 60, 86400)))}
            if freefinds is not None:
                try:
                    out["freefinds"] = freefinds.debug_state()
                except Exception as e:  # noqa: BLE001
                    out["freefinds"] = {"error": str(e)}
            return self._json(out)
        if path == "/api/version":
            return self._json(_version_info())
        if path == "/api/free_check":
            url = _qstr(q, "url", maxlen=MAX_URL_LEN + 1)
            if not url:
                return self._json({"ok": False, "error": "missing url"}, 400)
            if not bot.release_url_ok(url):   # Bandcamp, or an artist's custom-domain release page
                return self._json({"ok": False, "error": "forbidden host"}, 400)
            try:
                def build():
                    st = bot.release_free_status(url, cookie=BROWSER.cookie_header or None)
                    return {"ok": st.get("free") is not None, **st}   # cache only real answers
                # A release's price rarely changes: kept 3 days, across restarts (one
                # release page fetch per row otherwise, every launch).
                st = _cached(f"fc:{url}", FREE_CHECK_TTL, build, persist=FREE_CHECK_TTL)
                if st.get("paused"):   # background budget spent / Bandcamp pushed back
                    return self._json({"ok": False, "retry": True, "error": st["paused"]})
                return self._json({**st, "ok": True})
            except Exception as e:  # noqa: BLE001 — scraper may raise anything
                _log(f"free_check {url}: {e}")
                return self._json({"ok": False, "error": str(e)}, 502)
        if path == "/api/stream_proxy":
            return self._api_stream_proxy(q)
        if path == "/api/search":
            return self._api_search(q)
        if path == "/api/tracks":
            url = _qstr(q, "url", maxlen=MAX_URL_LEN + 1)
            if not url:
                return self._json({"ok": False, "error": "missing url"}, 400)
            if not bot.release_url_ok(url):   # Bandcamp, or an artist's custom-domain release page
                return self._json({"ok": False, "error": "forbidden host"}, 400)
            return self._json(_album_tracks(url, fresh=_qstr(q, "fresh", maxlen=4) in ("1", "true")))
        if path == "/api/band":
            band_id = _qstr(q, "band_id", maxlen=32)
            if not band_id:
                return self._json({"ok": False, "error": "missing band_id"}, 400)
            if not band_id.isdigit():
                return self._json({"ok": False, "error": "invalid band_id"}, 400)
            if api is None:
                return self._json({"ok": False, "error": "api unavailable"}, 503)
            try:
                def build_band():
                    return api.band_discography(int(band_id), cookie=BROWSER.cookie_header or None)
                d = _cached(f"band:{band_id}", 6 * 3600, build_band, persist=6 * 3600)
                return self._json({**d, "ok": True})
            except Exception as e:  # noqa: BLE001 — upstream/network failure
                _log(f"band {band_id}: {e}")
                return self._json({"ok": False, "error": str(e)}, 502)
        if path == "/api/tralbum":
            band_id = _qstr(q, "band_id", maxlen=32)
            tralbum_id = _qstr(q, "id", maxlen=32)
            if not band_id:
                return self._json({"ok": False, "error": "missing band_id"}, 400)
            if not tralbum_id:
                return self._json({"ok": False, "error": "missing id"}, 400)
            if not (band_id.isdigit() and tralbum_id.isdigit()):
                return self._json({"ok": False, "error": "invalid id"}, 400)
            ttype = (_qstr(q, "type", maxlen=8) or "a")[:1].lower()
            if ttype not in ("a", "t"):
                ttype = "a"
            if api is None:
                return self._json({"ok": False, "error": "api unavailable"}, 503)
            try:
                return self._json({"ok": True, **_tralbum(int(band_id), int(tralbum_id), ttype)})
            except Exception as e:  # noqa: BLE001 — upstream/network failure
                _log(f"tralbum {band_id}/{tralbum_id}: {e}")
                return self._json({"ok": False, "error": str(e)}, 502)
        if path == "/api/exclusions":
            return self._json({"exclusions": STATE["exclusions"]})
        if path == "/api/account":
            return self._api_account()
        if path == "/api/me/collection":
            return self._api_me_feed("collection", q)
        if path == "/api/me/wishlist":
            return self._api_me_feed("wishlist", q)
        if path == "/api/smartfeed":
            return self._api_smartfeed(q)
        if path == "/api/freefinds":
            return self._api_freefinds(q)
        if path == "/api/textsearch":
            return self._api_textsearch(q)
        if path == "/api/myfeed":
            return self._api_myfeed(q)
        if path == "/api/following":
            return self._api_following(q)
        if path == "/api/supporters":
            return self._api_supporters(q)
        if path == "/api/fan":
            return self._api_fan(q)
        if path == "/api/supporter_radio":
            return self._api_supporter_radio(q)
        if path == "/api/collection":
            return self._json({"collection": STATE["collection"]})
        if path == "/api/playlists":
            return self._json({"playlists": STATE["playlists"]})
        if path == "/api/cart":
            with _STATE_LOCK:
                carts = STATE["carts"]
            return self._json({"ok": True, "carts": carts, "cart": carts[0]["items"]})
        if path == "/api/fav_fans":
            return self._json({"ok": True, "fans": STATE["fav_fans"]})
        if path == "/api/local_hq":
            return self._api_local_hq(q)
        if path == "/api/local_file":
            return self._api_local_file(q)
        if path == "/api/fanfeed":
            return self._api_fanfeed(q)
        if path == "/api/stations":
            return self._json({"stations": STATE["stations"]})
        if path == "/api/follows":
            return self._json({"follows": STATE["follows"]})
        if path == "/api/folders":
            return self._json({"ok": True, "folders": STATE["folders"]})
        if path == "/api/played":
            return self._json({"played": store.played_releases() if store else []})
        if path == "/api/tags":
            return self._api_tags()
        if path == "/api/tagged":
            return self._api_tagged(q)
        if path == "/api/open":
            target = _qstr(q, "url", maxlen=MAX_URL_LEN + 1)
            if (len(target) > MAX_URL_LEN
                    or not target.startswith(("http://", "https://"))
                    or any(c in target for c in "\r\n\x00")):
                return self._json({"ok": False, "error": "invalid url"}, 400)
            try:
                open_external(target)
            except (OSError, subprocess.SubprocessError) as e:
                _log(f"open_external failed: {e}")
                return self._json({"ok": False, "error": str(e)}, 500)
            return self._json({"ok": True})
        if path == "/api/download":
            return self._api_download(q)
        if path == "/api/dl/settings":
            if DL is None:
                return self._json({"ok": False, "error": "downloader unavailable"}, 503)
            return self._json({"ok": True, **DL.public_settings()})
        if path == "/api/dl/jobs":
            if DL is None:
                return self._json({"ok": False, "error": "downloader unavailable"}, 503)
            return self._json({"ok": True, "jobs": DL.jobs()})
        if path == "/api/shutdown":
            self._json({"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == "/api/cart/bandcamp/page":   # C8 desktop fallback helper page
            page = bccart.helper_page(_qstr(q, "t", maxlen=64))
            if page is None:
                return self._json({"ok": False, "error": "expired"}, 404)
            # Same origin as the API: the page may run its inline onclick, but
            # can't fetch / post / frame anything (defence in depth).
            return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8",
                              {"Content-Security-Policy": _HELPER_CSP,
                               "Referrer-Policy": "no-referrer",
                               "X-Content-Type-Options": "nosniff"})
        if path.startswith("/api/"):
            return self._json({"ok": False, "error": "not found"}, 404)
        safe = os.path.normpath(path.lstrip("/"))
        if not safe.startswith("..") and not os.path.isabs(safe):
            return self._serve_file(safe, _guess_type(safe))
        self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        # Early rejects below leave the request body unread on the socket;
        # close so it is never parsed as the next keep-alive request.
        if not self._host_header_ok():
            self.close_connection = True
            return self._json({"ok": False, "error": "bad host"}, 421)
        u = urlparse(self.path)
        path = u.path
        if not (self._same_origin_ok() and self._post_origin_ok()):
            self.close_connection = True
            return self._json({"ok": False, "error": "cross-origin blocked"}, 403)
        if not self._token_ok():
            return self._deny_unauthorized()
        # JSON only: a browser can't send application/json cross-origin without
        # a CORS preflight (which this server never answers), so no HTML form /
        # text/plain "simple request" can reach a handler.
        bot.net_context("POST " + path)   # NetMeter: tag outgoing requests with their cause
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self.close_connection = True
            return self._json({"ok": False, "error": "Content-Type must be application/json"}, 415)
        # Body-size cap: read (at most MAX_BODY bytes) once, up front.
        raw_len = self.headers.get("Content-Length")
        try:
            n = int(raw_len) if raw_len not in (None, "") else 0
        except ValueError:
            self.close_connection = True
            return self._json({"ok": False, "error": "invalid Content-Length"}, 400)
        if n < 0:
            self.close_connection = True
            return self._json({"ok": False, "error": "invalid Content-Length"}, 400)
        if n > MAX_BODY:
            self.close_connection = True   # unread body left on the socket
            return self._json({"ok": False, "error": "request body too large"}, 413)
        try:
            self._raw_body = self.rfile.read(n) if n else b""
        except OSError as e:
            _log(f"POST {path}: body read failed: {e}")
            self.close_connection = True
            return None
        try:
            return self._route_post(path)
        except Exception as e:  # noqa: BLE001 — last-resort: never drop the socket
            _log(f"POST {path} failed: {e!r}")
            # A partial response may already be on the wire: don't reuse it.
            self.close_connection = True
            try:
                return self._json({"ok": False, "error": str(e)}, 500)
            except OSError:
                return None

    def _route_post(self, path: str):
        if path == "/api/exclusions":
            return self._api_exclusions()
        if path == "/api/like":
            return self._api_like()
        if path == "/api/wishlist":
            return self._api_wishlist()
        if path == "/api/bc_follow":
            return self._api_bc_follow()
        if path == "/api/folders":
            return self._api_folders()
        if path == "/api/resolve_bands":
            return self._api_resolve_bands()
        if path == "/api/playlists":
            return self._api_playlists()
        if path == "/api/cart":
            return self._api_cart()
        if path == "/api/fav_fans":
            return self._api_fav_fans()
        if path == "/api/stations":
            return self._api_stations()
        if path == "/api/cart/bandcamp":
            return self._api_cart_bandcamp()
        if path == "/api/follows":
            return self._api_follows()
        if path == "/api/tag":
            return self._api_tag()
        if path == "/api/event":
            return self._api_event()
        if path == "/api/ff_seen":
            return self._api_ff_seen()
        if path == "/api/copy":   # clipboard fallback for the WKWebView
            text = str(self._read_body().get("text") or "")[:2000]
            if platform_hooks.copy_text(text):
                return self._json({"ok": True})
            _log("copy_text failed or unsupported")
            return self._json({"ok": False, "error": "clipboard unavailable"}, 500)
        if path.startswith("/api/dl/"):
            return self._api_dl(path)
        if path == "/api/logout":
            return self._api_logout()
        self._json({"ok": False, "error": "not found"}, 404)

    def _api_dl(self, path: str) -> None:
        """Automatic downloads: settings, queue, per-job actions, emailed links."""
        if DL is None:
            return self._json({"ok": False, "error": "downloader unavailable"}, 503)
        body = self._read_body()
        try:
            if path == "/api/dl/settings":
                return self._json({"ok": True, **DL.save_settings(body)})
            if path == "/api/dl/enqueue":
                rels = [r for r in (body.get("releases") or [])[:500]
                        if isinstance(r, dict) and _host_allowed(str(r.get("url") or ""))]
                ids = DL.enqueue(rels, force=bool(body.get("force")))
                return self._json({"ok": True, "ids": ids, "jobs": DL.jobs()})
            if path == "/api/dl/action":
                return self._json(DL.action(str(body.get("action") or ""), str(body.get("id") or "")))
            if path == "/api/dl/link":
                return self._json(DL.add_link(str(body.get("url") or "")[:MAX_URL_LEN]))
            if path == "/api/dl/test_inbox":
                return self._json(DL.test_inbox())
            if path == "/api/dl/open_folder":
                return self._json(DL.open_folder())
        except downloader.DownloadError as e:
            return self._json({"ok": False, "error": str(e)}, 400)
        return self._json({"ok": False, "error": "not found"}, 404)

    def _api_playlists(self) -> None:
        body = self._read_body()
        action = body.get("action")
        new_id = None
        with _STATE_LOCK:
            pls = STATE["playlists"]
            if action == "create":
                name = (_bstr(body.get("name")) or "New playlist")[:200]
                pid = (max([p["id"] for p in pls], default=0) + 1)
                new_id = pid
                pls.insert(0, {"id": pid, "name": name, "items": []})
            elif action == "delete":
                pls = [p for p in pls if p["id"] != body.get("id")]
            elif action == "rename":
                for p in pls:
                    if p["id"] == body.get("id"):
                        p["name"] = (_bstr(body.get("name")) or p["name"])[:200]
            elif action == "add_track":
                tr = _bdict(body.get("track"))
                for p in pls:
                    if p["id"] == body.get("id"):
                        if not any(it.get("stream") == tr.get("stream") for it in p["items"]):
                            # Server clock, always: a track copied from Liked or
                            # another playlist carries that row's (older) stamp.
                            tr["added_at"] = int(time.time())
                            p["items"].append(tr)
            elif action == "add_to_named":
                # Find-or-create a playlist by name and append the track (deduped
                # by release URL or stream). Used to auto-maintain "Downloaded".
                name = _bstr(body.get("name"))[:200]
                tr = _bdict(body.get("track"))
                if name and (tr.get("releaseUrl") or tr.get("stream")):
                    pl = next((p for p in pls if p.get("name") == name), None)
                    if pl is None:
                        pid = (max([p["id"] for p in pls], default=0) + 1)
                        pl = {"id": pid, "name": name, "items": []}
                        pls.append(pl)
                    ks, ku = tr.get("stream"), tr.get("releaseUrl")
                    dup = any((ks and it.get("stream") == ks) or
                              (ku and it.get("releaseUrl") == ku)
                              for it in pl["items"])
                    if not dup:
                        tr["added_at"] = int(time.time())
                        pl["items"].append(tr)
            elif action == "remove_track":
                idx = body.get("index")
                for p in pls:
                    if p["id"] == body.get("id") and isinstance(idx, int) and 0 <= idx < len(p["items"]):
                        p["items"].pop(idx)
            elif action == "reorder":
                order = body.get("order") or []
                rank = {pid: i for i, pid in enumerate(order)}
                pls = sorted(pls, key=lambda p: rank.get(p.get("id"), 1e9))
            STATE["playlists"] = pls
            _persist("playlists", pls)
        resp = {"ok": True, "playlists": pls}
        if new_id is not None:
            resp["id"] = new_id
        self._json(resp)

    # ---- in-app carts (contract C7) ----
    _CART_KEEP = ("url", "title", "artist", "art_id", "item_id", "item_type", "band_id",
                  "track", "track_url", "price", "currency", "nyp", "release")
    _CARTS_MAX = 50          # carts per user
    _CART_ITEMS_MAX = 2000   # items per cart

    @staticmethod
    def _cart_key(it: dict) -> str:
        """Identity of a cart item: the release URL plus the (case-folded) track
        title for a single track, empty for the whole release."""
        return f"{it.get('url', '')}#{(it.get('track') or '').strip().lower()}"

    @classmethod
    def _cart_item(cls, raw) -> dict | None:
        """Sanitize one item from the UI; None when it isn't a Bandcamp item."""
        if not isinstance(raw, dict) or not _host_allowed(str(raw.get("url") or "")):
            return None
        it = {k: raw.get(k) for k in cls._CART_KEEP if raw.get(k) not in (None, "")}
        for k in ("title", "artist", "track", "release"):
            if k in it:
                it[k] = str(it[k])[:300]
        if it.get("track_url") and not _host_allowed(str(it["track_url"])):
            it.pop("track_url")
        it["key"] = cls._cart_key(it)
        it["added"] = int(time.time())
        return it

    @classmethod
    def _carts_apply(cls, carts: list, body: dict) -> tuple[list, dict]:
        """Apply one POST /api/cart action to a copy of `carts`. Returns
        (new carts, extra response fields); raises ValueError on a bad request.
        Pure (no I/O), so it is unit-tested directly."""
        import uuid
        carts = [{**c, "items": list(c.get("items") or [])} for c in carts]
        by_id = {c["id"]: c for c in carts}
        action = body.get("action")

        def target_ids(required: bool = False) -> list:
            ids = body.get("carts")
            if isinstance(ids, list):
                ids = [str(i) for i in ids]
            elif body.get("cart") not in (None, ""):
                ids = [str(body.get("cart"))]
            elif required:
                raise ValueError("no cart given")
            else:
                ids = [carts[0]["id"]]   # legacy: no cart -> the first one
            known = [i for i in dict.fromkeys(ids) if i in by_id]
            if not known:
                raise ValueError("unknown cart")
            return known

        def add_to(c: dict, items: list) -> int:
            have = {it.get("key") for it in c["items"]}
            n = 0
            for it in items:
                if it["key"] in have or len(c["items"]) >= cls._CART_ITEMS_MAX:
                    continue
                have.add(it["key"])
                c["items"].append(dict(it))
                n += 1
            return n

        def clean_items() -> list:
            out = []
            for raw in (body.get("items") or [])[:500]:
                it = cls._cart_item(raw)
                if it:
                    out.append(it)
            return out

        def clean_name(default: str) -> str:
            name = re.sub(r"\s+", " ", str(body.get("name") or "")).strip()[:80]
            return name or default

        extra: dict = {}
        if action == "add":
            items = clean_items()
            extra["added"] = sum(add_to(by_id[i], items) for i in target_ids())
        elif action in ("remove", "bought"):
            keys = body.get("keys") if isinstance(body.get("keys"), list) else [body.get("key")]
            keys = {str(k) for k in keys if k}
            # A bought item is done everywhere; a removed one only leaves the given cart(s).
            ids = [c["id"] for c in carts] if action == "bought" else target_ids()
            removed = 0
            for i in ids:
                c = by_id[i]
                n = len(c["items"])
                c["items"] = [it for it in c["items"] if it.get("key") not in keys]
                removed += n - len(c["items"])
            extra["removed"] = removed
        elif action == "toggle":
            c = by_id[target_ids()[0]]
            items = clean_items()[:1]
            if not items:
                raise ValueError("no item")
            k = items[0]["key"]
            if any(it.get("key") == k for it in c["items"]):
                c["items"] = [it for it in c["items"] if it.get("key") != k]
                extra["in"] = False
            else:
                add_to(c, items)
                extra["in"] = True
            extra["key"] = k
        elif action == "update":
            k = str(body.get("key") or "")
            # Prices describe the item, not the cart: refresh every copy of it.
            for c in carts:
                for it in c["items"]:
                    if it.get("key") != k:
                        continue
                    for f in ("price", "currency", "nyp", "track_url"):
                        if f in body:
                            it[f] = body[f]
                    if it.get("track_url") and not _host_allowed(str(it["track_url"])):
                        it.pop("track_url")
        elif action == "clear":
            for i in target_ids(required=True):
                by_id[i]["items"] = []
        elif action == "create":
            if len(carts) >= cls._CARTS_MAX:
                raise ValueError(f"at most {cls._CARTS_MAX} carts")
            cid = uuid.uuid4().hex[:8]
            while cid in by_id:
                cid = uuid.uuid4().hex[:8]
            c = {"id": cid, "name": clean_name(f"Cart {len(carts) + 1}"), "items": [],
                 "created": int(time.time())}
            add_to(c, clean_items())
            carts.append(c)
            extra["id"] = cid
        elif action == "rename":
            c = by_id[target_ids(required=True)[0]]
            c["name"] = clean_name(c["name"])
        elif action == "delete":
            gone = set(target_ids(required=True))
            carts = [c for c in carts if c["id"] not in gone]
            if not carts:   # there is always at least one cart
                carts = [{"id": "default", "name": "Cart", "items": [], "created": int(time.time())}]
        else:
            raise ValueError("unknown action")
        return carts, extra

    def _api_cart(self) -> None:
        """In-app carts (contract C7): releases or single tracks to buy, kept until
        bought/removed. Actions: add {carts|cart, items}, remove {cart, key|keys},
        bought {key|keys} (leaves every cart), toggle {cart, items:[one]}, update
        {key, ...}, clear {cart}, create {name, items?}, rename {cart, name}, delete {cart}."""
        body = self._read_body()
        with _STATE_LOCK:
            try:
                carts, extra = self._carts_apply(STATE["carts"], body)
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            STATE["carts"] = carts
            cfg = load_config()
            cfg["carts"] = carts
            cfg.pop("cart", None)   # migrated (see _load_carts)
            save_config(cfg)
        self._json({"ok": True, "carts": carts, "cart": carts[0]["items"], **extra})

    def _api_local_hq(self, q: dict) -> None:
        """Is this track on disk in full quality (a download, not an [LQ] copy)?
        Returns an id to stream it from /api/local_file."""
        url = _qstr(q, "url", maxlen=MAX_URL_LEN + 1)
        if DL is None or not _host_allowed(url):
            return self._json({"ok": False})
        path = DL.local_hq_file(url, _qstr(q, "num", maxlen=8), _qstr(q, "title", maxlen=300))
        if not path:
            return self._json({"ok": False})
        fid = hashlib.sha1(path.encode("utf-8", "surrogatepass")).hexdigest()[:20]
        with _LOCAL_FILES_LOCK:
            _LOCAL_FILES[fid] = path
            _LOCAL_FILES.move_to_end(fid)
            while len(_LOCAL_FILES) > _LOCAL_FILES_MAX:
                _LOCAL_FILES.popitem(last=False)
        ext = os.path.splitext(path)[1].lower().lstrip(".")
        return self._json({"ok": True, "id": fid, "format": ext, "size": os.path.getsize(path),
                           "name": os.path.basename(path)})

    def _api_local_file(self, q: dict) -> None:
        """Stream a downloaded file (Range requests, so seeking works on big WAVs).
        Only ids handed out by /api/local_hq are served."""
        fid = _qstr(q, "id", maxlen=40)
        with _LOCAL_FILES_LOCK:
            path = _LOCAL_FILES.get(fid)
            if path:
                _LOCAL_FILES.move_to_end(fid)
        if not path or not os.path.isfile(path):
            return self._json({"ok": False, "error": "not found"}, 404)
        size = os.path.getsize(path)
        ctype = {".wav": "audio/wav", ".flac": "audio/flac", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
                 ".aac": "audio/aac", ".aif": "audio/aiff", ".aiff": "audio/aiff",
                 ".ogg": "audio/ogg", ".alac": "audio/mp4"}.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        start, end = 0, size - 1
        rng = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
        try:
            with open(path, "rb") as f:
                f.seek(start)
                self.send_response(206 if m and (m.group(1) or m.group(2)) else 200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                if m and (m.group(1) or m.group(2)):
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:   # file shrank: body is short of Content-Length
                        self.close_connection = True
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError as e:   # client went away mid-stream (seek, track change)
            self.close_connection = True
            _log(f"local_file: {e}")
        return None

    def _api_fav_fans(self) -> None:
        """Favourite supporters: add {fan:{fan_id,name,username,url,image}} / remove {fan_id}."""
        body = self._read_body()
        action = body.get("action")
        with _STATE_LOCK:
            fans = list(STATE["fav_fans"])
            if action == "add":
                f = body.get("fan") or {}
                fid = str(f.get("fan_id") or "")
                if not fid.isdigit():
                    return self._json({"ok": False, "error": "missing fan_id"}, 400)
                if not any(str(x.get("fan_id")) == fid for x in fans):
                    url = str(f.get("url") or "")
                    fans.append({"fan_id": int(fid), "name": str(f.get("name") or "")[:200],
                                 "username": str(f.get("username") or "")[:100],
                                 "url": url if _host_allowed(url) else "",
                                 "image": str(f.get("image") or "")[:500],
                                 "added": int(time.time())})
            elif action == "remove":
                fid = str(body.get("fan_id") or "")
                fans = [x for x in fans if str(x.get("fan_id")) != fid]
            else:
                return self._json({"ok": False, "error": "unknown action"}, 400)
            STATE["fav_fans"] = fans
            _persist("fav_fans", fans)
        self._json({"ok": True, "fans": fans})

    def _api_fanfeed(self, q: dict) -> None:
        """What your favourite supporters recently bought + wishlisted, newest first.

        Each fan's two crates (2 Bandcamp calls) are cached per fan for FANFEED_TTL
        (memory + disk), and only stale fans are re-read: an open re-reads every
        stale fan, `?bg=1` (the periodic check) at most FANFEED_BG_FANS of the
        stalest, `?refresh=1` every fan older than a minute."""
        if dig is None:
            return self._json({"ok": False, "error": "unavailable", "items": []})
        fans = list(STATE["fav_fans"])[:60]
        refresh = _qstr(q, "refresh") == "1"
        periodic = _qstr(q, "bg") == "1"
        cookie = BROWSER.cookie_header or None
        now = time.time()
        max_age = 60 if refresh else FANFEED_TTL
        jobs, have = [], {}
        for f in fans:
            for kind in ("collection", "wishlist"):
                hit = _cache_peek(f"fancrate:{f.get('fan_id')}:{kind}", 6 * 3600)
                if hit:
                    have[(str(f.get("fan_id")), kind)] = hit[1]
                if not hit or hit[0] >= max_age:
                    jobs.append(((f, kind), hit[0] if hit else 1e9))
        jobs.sort(key=lambda j: -j[1])                       # stalest first
        if periodic:
            jobs = jobs[:FANFEED_BG_FANS * 2]
        errors = 0

        def crate(job):
            f, kind = job
            try:
                return f, kind, dig.fan_crate(int(f["fan_id"]), kind, count=24, cookie=cookie)
            except Exception as e:  # noqa: BLE001 — one fan's failure never sinks the feed
                return f, kind, {"ok": False, "error": str(e), "items": []}

        if jobs:
            with ThreadPoolExecutor(max_workers=4) as ex:
                for f, kind, d in ex.map(bot.carry_context(crate), [j for j, _age in jobs]):
                    if not d.get("ok"):
                        errors += 1
                        continue
                    d = {"ok": True, "items": d.get("items") or []}
                    _cache_put(f"fancrate:{f['fan_id']}:{kind}", d, 6 * 3600, persist=6 * 3600)
                    have[(str(f["fan_id"]), kind)] = d
        items = []
        for f in fans:
            for kind in ("collection", "wishlist"):
                d = have.get((str(f.get("fan_id")), kind))
                for t in (d or {}).get("items") or []:
                    t = dict(t)
                    t.update(fan_id=f["fan_id"], fan_name=f.get("name") or f.get("username") or "",
                             fan_image=f.get("image") or "",
                             fan_act="bought" if kind == "collection" else "wishlisted")
                    items.append(t)
        items.sort(key=lambda t: t.get("added") or 0, reverse=True)
        self._json({"ok": True, "items": items[:600], "fans": len(fans), "errors": errors,
                    "ts": int(now), "fetched": len(jobs), "cached": not jobs})

    def _api_stations(self) -> None:
        body = self._read_body()
        action = body.get("action")
        with _STATE_LOCK:
            sts = STATE["stations"]
            if action == "create":
                sid = (max([s["id"] for s in sts], default=0) + 1)
                sts.append({
                    "id": sid,
                    "name": (_bstr(body.get("name")) or "Station")[:200],
                    "tags": body.get("tags") or [],
                    "slice": body.get("slice") or "new",
                    "loc": body.get("loc") or [],
                    "years": body.get("years") or "",
                    "minT": body.get("minT"),
                })
            elif action == "delete":
                sts = [s for s in sts if s.get("id") != body.get("id")]
            elif action == "update":
                sid = body.get("id")
                for s in sts:
                    if s.get("id") == sid:
                        s["name"] = (_bstr(body.get("name")) or s.get("name") or "Station")[:200]
                        s["tags"] = body.get("tags") or []
                        s["slice"] = body.get("slice") or "new"
                        s["loc"] = body.get("loc") or []
                        s["years"] = body.get("years") or ""
                        s["minT"] = body.get("minT")
                        break
            elif action == "reorder":
                order = body.get("order") or []
                pos = {sid: i for i, sid in enumerate(order)}
                sts = sorted(sts, key=lambda s: pos.get(s.get("id"), 1_000_000))
            STATE["stations"] = sts
            _persist("stations", sts)
        self._json({"ok": True, "stations": sts})

    def _api_tag(self) -> None:
        """Add/remove a tag on a track (or just read back the current tags)."""
        if not store:
            return self._json({"ok": False, "error": "store unavailable"})
        body = self._read_body()
        action = body.get("action")
        tag = _bstr(body.get("tag"))[:MAX_TEXT_LEN]
        track = body.get("track")
        if not isinstance(track, dict):
            return self._json({"ok": False, "error": "missing track"}, 400)
        try:
            if action == "add" and tag:
                store.tag_track(track, tag)
            elif action == "remove":
                store.untag_track(store.track_key(track), tag)
            # 'list' (or anything else) → no-op, just read back below.
            return self._json({"ok": True, "tags": store.list_tags(),
                               "trackTags": store.tags_for(store.track_key(track))})
        except Exception as e:  # noqa: BLE001 — sqlite / store errors
            _log(f"tag {action}: {e}")
            return self._json({"ok": False, "error": str(e)}, 500)

    def _api_tags(self) -> None:
        """Return all tags with their track counts."""
        if not store:
            return self._json({"ok": False, "error": "store unavailable"})
        try:
            return self._json({"ok": True, "tags": store.list_tags()})
        except Exception as e:  # noqa: BLE001 — sqlite / store errors
            _log(f"list_tags: {e}")
            return self._json({"ok": False, "error": str(e)}, 500)

    def _api_tagged(self, q: dict) -> None:
        """Return the full track dicts tagged with a given tag name."""
        if not store:
            return self._json({"ok": False, "error": "store unavailable"})
        tag = _qstr(q, "tag")
        try:
            items = store.tracks_with_tag(tag) if tag else []
            return self._json({"ok": True, "items": items})
        except Exception as e:  # noqa: BLE001 — sqlite / store errors
            _log(f"tracks_with_tag {tag!r}: {e}")
            return self._json({"ok": False, "error": str(e)}, 500)

    def _api_account(self) -> None:
        """Return the logged-in identity from the stored session (no network —
        avoids hammering Bandcamp / hitting rate limits on every call).

        One-time enrichment: if the stored identity lacks a non-empty image_url
        and we have a cookie, fetch a fresh identity once, merge & persist it."""
        if account is not None:
            try:
                sess = account.load_session()
                if sess and sess.get("identity"):
                    identity = sess["identity"]
                    cookie = sess.get("cookie")
                    if (not (identity.get("image_url") or "").strip() and cookie
                            and _identity_refresh_due()):
                        try:
                            fresh = account.fetch_identity(cookie)
                            if fresh and (fresh.get("image_url") or "").strip():
                                account.save_session(cookie, sess.get("crumb"), fresh)
                                return self._json({"logged_in": True, **fresh})
                        except Exception as e:  # noqa: BLE001 — network hiccup; fall back
                            _log(f"identity refresh failed: {e}")
                    return self._json({"logged_in": True, **identity})
            except Exception as e:  # noqa: BLE001 — unreadable session = signed out
                _log(f"account: {e}")
        self._json({"logged_in": False})

    def _api_logout(self) -> None:
        """Forget the persisted session and drop the in-memory auth cookie."""
        if account is not None:
            try:
                account.clear_session()
            except Exception as e:  # noqa: BLE001 — still drop the in-memory cookie
                _log(f"clear_session failed: {e}")
        BROWSER.cookie_header = ""
        self._json({"ok": True})

    def _api_me_feed(self, kind: str, q: dict) -> None:
        """Logged-in collection / wishlist as playable tracks (paginated via a
        cursor token). `kind` is 'collection' or 'wishlist'."""
        if api is None or account is None:
            return self._json({"ok": False, "error": "not signed in"})
        try:
            sess = account.load_session()
            fan_id = ((sess or {}).get("identity") or {}).get("fan_id")
            if not sess or not fan_id:
                return self._json({"ok": False, "error": "not signed in"})
            token = _qstr(q, "token", maxlen=512) or None
            count = _qint(q, "count", 40, 1, 100)
            fetch = api.collection_items if kind == "collection" else api.wishlist_items
            resp = fetch(fan_id, older_than_token=token, count=count,
                         cookie=sess.get("cookie"))
            if isinstance(resp, dict) and resp.get("error"):
                return self._json({"ok": False, "error": resp["error"]})
            return self._json({"ok": True, "items": api.collection_to_tracks(resp),
                               "next_token": resp.get("last_token"),
                               "more": bool(resp.get("more_available"))})
        except Exception as e:  # noqa: BLE001 — upstream/network failure
            _log(f"me/{kind}: {e}")
            return self._json({"ok": False, "error": str(e)}, 502)

    def _api_smartfeed(self, q: dict) -> None:
        """Collaborative-filtering recommendation feed for the signed-in user.

        Builds ~40 Bandcamp API calls (~15s) synchronously — fine under
        ThreadingHTTPServer — then caches per fan_id for 6h. `?refresh=1`
        forces a rebuild and bypasses the cache read."""
        if account is None:
            return self._json({"ok": False, "error": "not signed in"})
        try:
            sess = account.load_session()
            identity = (sess or {}).get("identity") or {}
            fan_id = identity.get("fan_id")
            cookie = (sess or {}).get("cookie")
            if not sess or not fan_id or not cookie:
                return self._json({"ok": False, "error": "not signed in"})
        except Exception as e:  # noqa: BLE001 — unreadable session = signed out
            _log(f"smartfeed session: {e}")
            return self._json({"ok": False, "error": "not signed in"})
        if feed is None:
            return self._json({"ok": False, "error": "feed engine unavailable"})
        refresh = (q.get("refresh", [""])[0] or "") in ("1", "true", "on")
        exclude = (q.get("nodj", ["1"])[0] or "1") not in ("0", "false", "off")
        free_only = (q.get("free", ["0"])[0] or "0") in ("1", "true", "on")
        genres_raw = _qstr(q, "genres", maxlen=512)
        feed_genres = [s.strip().lower() for s in genres_raw.split(",") if s.strip()][:8]
        # Genres only affect the build in free-only mode, so leave them out of
        # the cache key otherwise — avoids redundant rebuilds when the genre bar
        # changes in normal mode.
        genre_key = ','.join(feed_genres) if free_only else ""
        focus_raw = (_qstr(q, "focus", "auto") or "auto").lower()
        focus = focus_raw if focus_raw in ("auto", "off") else [
            int(x) for x in focus_raw.split(",")[:32] if x.strip().isdigit()] or "auto"
        # In-app engagement (plays/likes/downloads) + the user's exclusions
        # personalize the feed. `strong_n` (deliberate signals) and the exclusion
        # count go in the cache key so a new like/download/dislike invalidates the
        # cached feed; frequent plays don't thrash it (they fold in on rebuild).
        # The cache key only needs the strong-event count (one indexed COUNT);
        # the full engagement aggregate (a scan of every event) is computed
        # only when a build actually runs.
        exclusions = STATE["exclusions"]
        # C5: seed=all|likes|playlist (&playlist=<id>).
        seed_mode, pl_id, taste, liked, empty_reason, bad = _smartfeed_seeds(q)
        if bad:
            return self._json({"ok": False, "error": bad, "tracks": []}, 400)
        if empty_reason:
            return self._json({"ok": True, "tracks": [], "empty_reason": empty_reason,
                               "seed": seed_mode, "cached": False})
        try:
            strong_n = store.strong_count() if store else 0
        except Exception as e:  # noqa: BLE001 — personalization is optional
            _log(f"smartfeed strong_count: {e}")
            strong_n = 0
        key = _smartfeed_key(fan_id, exclude, free_only, genre_key, strong_n,
                             len(exclusions), focus_raw, seed_mode, pl_id,
                             feed.seed_digest(taste))
        seed_kw = {"taste": taste, "seed_mode": seed_mode, "liked_urls": liked}
        if not refresh:
            entry = _feed_cache_get(key)
            if entry and (time.time() - entry["ts"]) < _FEED_TTL:
                # Serve the cached result instantly. If it's getting stale
                # (older than an hour), kick a background daemon to rebuild
                # this exact variant so next time is fresh.
                if (time.time() - entry["ts"]) > 3600:
                    self._prewarm_feed(key, cookie, fan_id, exclude, free_only,
                                       feed_genres=feed_genres, focus=focus,
                                       exclusions=exclusions, seed_kw=seed_kw)
                return self._json({**entry["data"], "cached": True,
                                   "seed": seed_mode})
        engagement, played = _engagement()
        try:
            data = feed.build_feed(cookie, fan_id, limit=60,
                                   exclude_djsets=exclude, free_only=free_only,
                                   feed_genres=feed_genres, now=time.time(), focus=focus,
                                   engagement=engagement, exclusions=exclusions,
                                   played=played, **seed_kw)
            if data.get("ok") and not _budget_starved(data):
                _feed_cache_put(key, data)
            return self._json({**data, "cached": False, "seed": seed_mode})
        except Exception as e:  # noqa: BLE001 — feed engine / upstream failure
            _log(f"smartfeed build: {e}")
            return self._json({"ok": False, "error": str(e), "tracks": []}, 502)

    def _prewarm_feed(self, key: str, cookie: str, fan_id, exclude: bool,
                      free_only: bool, feed_genres=None, focus="auto",
                      engagement=None, exclusions=None, played=None,
                      seed_kw=None) -> None:
        """Rebuild a stale (but still cached) feed variant in the background and
        refresh `_FEED_CACHE[key]`. `_FEED_BUILDING` guards against starting a
        second build for the same key while one is already in flight."""
        with _CACHE_LOCK:   # check-and-add atomically: one build per key
            # ...and at most _PREWARM_MAX builds in flight overall, so a burst
            # of stale variants can't fan out into a thread (and ~40 upstream
            # calls) each.
            if key in _FEED_BUILDING or len(_FEED_BUILDING) >= _PREWARM_MAX:
                return
            _FEED_BUILDING.add(key)

        def _work():
            nonlocal engagement, played
            try:
                if engagement is None:
                    engagement, played = _engagement()
                data = feed.build_feed(cookie, fan_id, limit=60,
                                       exclude_djsets=exclude,
                                       free_only=free_only, focus=focus,
                                       feed_genres=feed_genres, now=time.time(),
                                       engagement=engagement, exclusions=exclusions,
                                       played=played, **(seed_kw or {}))
                if data.get("ok") and not _budget_starved(data):
                    _feed_cache_put(key, data)
            except Exception as e:  # noqa: BLE001
                _log(f"feed pre-warm {key}: {e}")
            finally:
                with _CACHE_LOCK:
                    _FEED_BUILDING.discard(key)

        threading.Thread(target=_work, daemon=True).start()

    # -- My Feed / following / supporters ----------------------------------- #
    def _api_myfeed(self, q: dict) -> None:
        """New releases from followed artists/labels (Bandcamp follows + local
        follows), newest first. Cached MYFEED_TTL (memory + disk); `?refresh=1`
        rebuilds. `?stale_ok=1` (the periodic badge check) answers from a cache up
        to MYFEED_STALE old at once and rebuilds it in the background only when it
        is older than MYFEED_TTL — so the badge never makes a build by itself more
        than once an hour, and never two at once."""
        if dig is None:
            return self._json({"ok": False, "error": "feed unavailable", "tracks": []})
        cookie, fan_id, _ = _session()
        days = _qint(q, "days", 45, 7, 120)
        refresh = (q.get("refresh", [""])[0] or "") in ("1", "true")
        stale_ok = (q.get("stale_ok", [""])[0] or "") in ("1", "true")
        follows = self._resolve_local_follows(cookie)
        key = f"myfeed:{fan_id}:{days}:{len(follows)}"

        def build():
            return dig.new_releases(cookie, fan_id, follows, days=days, max_pages=10)
        data = None
        if stale_ok and not refresh:
            hit = _cache_peek(key, MYFEED_STALE)
            if hit:
                data = {**hit[1], "cached": True, "age_s": int(hit[0])}
                if hit[0] > MYFEED_BADGE_REBUILD:
                    _bg_rebuild(key, MYFEED_TTL, build, MYFEED_STALE)
        if data is None:
            data = _cached(key, MYFEED_TTL, build, refresh=refresh, persist=MYFEED_STALE)
        excl = STATE["exclusions"]
        if excl and data.get("ok"):
            data = {**data, "tracks": [t for t in data["tracks"] if not _excluded_track(t, excl)]}
        return self._json({**data, "signed_in": bool(cookie and fan_id)})

    def _resolve_local_follows(self, cookie) -> list:
        """Locally-followed artists, backfilling missing band ids (one page
        scrape each, persisted) so their discographies can be read."""
        with _STATE_LOCK:
            follows = [dict(f) for f in STATE["follows"]]
        changed = False
        for f in follows:
            if not f.get("band_id") and f.get("artistUrl") and not f.get("_no_id"):
                bid = dig.resolve_band_id(f["artistUrl"], cookie=cookie)
                if bid:
                    f["band_id"] = bid
                else:
                    f["_no_id"] = True
                changed = True
        if changed:
            with _STATE_LOCK:
                STATE["follows"] = follows
                _persist("follows", follows)
        return [f for f in follows if f.get("band_id")]

    def _api_following(self, q: dict) -> None:
        """Artists/labels followed on Bandcamp (cached 1h) + local follows."""
        cookie, fan_id, _ = _session()
        bands = []
        if api and cookie and fan_id:
            def build():
                rows = api.all_following(fan_id, "bands", cookie=cookie)
                return {"ok": True, "bands": [{
                    "band_id": r.get("band_id"), "artist": r.get("name"),
                    "artistUrl": api.band_url(r.get("url_hints")),
                    "image": api.image_url(r.get("image_id"), 42),
                    "art_id": r.get("art_id"), "location": r.get("location"),
                    "source": "bandcamp"} for r in rows]}
            refresh = (q.get("refresh", [""])[0] or "") in ("1", "true")
            bands = _cached(f"following:{fan_id}", 3600, build, refresh,
                            persist=6 * 3600).get("bands") or []
        seen = {b["band_id"] for b in bands if b.get("band_id")}
        local = [{**f, "source": "local"} for f in STATE["follows"]
                 if not f.get("band_id") or f.get("band_id") not in seen]
        return self._json({"ok": True, "bands": bands, "local": local,
                           "signed_in": bool(cookie and fan_id)})

    def _tralbum_ref(self, q: dict):
        """(item_type, item_id) from ?type=&id=, else resolved from ?url=."""
        tid = _qstr(q, "id", maxlen=32)
        tt = ((_qstr(q, "type", "a", 16) or "a").lower() or "a")[:1]
        if tt not in ("a", "t"):
            tt = "a"
        if tid.isdigit():
            return tt, int(tid)
        url = _qstr(q, "url", maxlen=MAX_URL_LEN + 1)
        if url and _host_allowed(url):
            info = _album_tracks(url)   # shared with /api/tracks (cached)
            if info.get("item_id"):
                return info.get("item_type") or "a", int(info["item_id"])
        return None, None

    def _api_supporters(self, q: dict) -> None:
        if dig is None:
            return self._json({"ok": False, "error": "unavailable", "fans": []})
        tt, tid = self._tralbum_ref(q)
        if not tid:
            return self._json({"ok": False, "error": "unknown release", "fans": []})
        data = _cached(f"sup:{tt}{tid}", 1800, lambda: dig.supporters(
            tt, tid, cookie=BROWSER.cookie_header or None))
        return self._json({**data, "item_type": tt, "item_id": tid})

    def _api_fan(self, q: dict) -> None:
        """Any fan's collection (?kind=collection) or wishlist, paginated."""
        if dig is None:
            return self._json({"ok": False, "error": "unavailable", "items": []})
        fid = _qstr(q, "fan_id", maxlen=32)
        if not fid.isdigit():
            return self._json({"ok": False, "error": "missing fan_id", "items": []}, 400)
        kind = "wishlist" if _qstr(q, "kind") == "wishlist" else "collection"
        token = _qstr(q, "token", maxlen=512) or None
        return self._json(dig.fan_crate(int(fid), kind, token=token,
                                        cookie=BROWSER.cookie_header or None))

    def _api_supporter_radio(self, q: dict) -> None:
        """'Supporters of this also bought' playlist for a release."""
        if dig is None:
            return self._json({"ok": False, "error": "unavailable", "tracks": []})
        tt, tid = self._tralbum_ref(q)
        if not tid:
            return self._json({"ok": False, "error": "unknown release", "tracks": []})
        cookie, fan_id, _ = _session()
        owned = _owned_ids(cookie, fan_id)
        excl = STATE["exclusions"]
        skip_urls = [e["match"] for e in excl if e.get("kind") == "release"]
        skip_artists = [e["match"] for e in excl if e.get("kind") != "release"]
        data = _cached(f"srad:{tt}{tid}:{len(excl)}", 3600, lambda: dig.supporter_radio(
            tt, tid, cookie=BROWSER.cookie_header or None, owned=owned,
            skip_urls=skip_urls, skip_artists=skip_artists))
        return self._json({**data, "item_type": tt, "item_id": tid})

    def _api_textsearch(self, q: dict) -> None:
        """Normalized Bandcamp search results (bands/albums/tracks/fans)."""
        query = _qstr(q, "q")
        if not query:
            return self._json({"ok": True, "results": []})
        if api is None:
            return self._json({"ok": True, "results": []})
        types = _qstr(q, "type", maxlen=32)
        types = types if types and types != "all" else None
        cookie = None
        if account is not None:
            try:
                sess = account.load_session()
                cookie = (sess or {}).get("cookie")
            except Exception as e:  # noqa: BLE001 — search anonymously instead
                _log(f"textsearch session: {e}")
                cookie = None
        try:
            if types is None:
                # Everything: artists & labels, album and track names, fans, plus the
                # matching tags (the UI offers them as tag stations).
                d = api.search_everything(query, cookie=cookie)
                return self._json({"ok": True, "results": d["results"], "tags": d["tags"]})
            return self._json({"ok": True,
                               "results": api.search_results(query, types=types,
                                                             cookie=cookie)})
        except Exception as e:  # noqa: BLE001 — upstream/network failure
            _log(f"textsearch {query!r}: {e}")
            return self._json({"ok": False, "error": str(e)}, 502)

    def _api_wishlist(self) -> None:
        """Add/remove an item from the signed-in user's Bandcamp wishlist."""
        if api is None or account is None:
            return self._json({"ok": False, "error": "not signed in"})
        try:
            sess = account.load_session()
            identity = (sess or {}).get("identity") or {}
            fan_id = identity.get("fan_id")
            cookie = (sess or {}).get("cookie")
            if not sess or not fan_id or not cookie:
                return self._json({"ok": False, "error": "not signed in"})
            body = self._read_body()
            return self._json(account.wishlist_toggle(
                body.get("action"), cookie, fan_id, body.get("item_id"),
                body.get("item_type"), body.get("band_id"), identity.get("url")))
        except Exception as e:  # noqa: BLE001 — upstream/network failure
            _log(f"wishlist toggle: {e}")
            return self._json({"ok": False, "error": str(e)}, 502)

    def _api_folders(self) -> None:
        """Folders of followed artists/labels: create / rename / delete / add / remove."""
        body = self._read_body()
        action = str(body.get("action") or "")
        fid = str(body.get("id") or "")
        name = str(body.get("name") or "").strip()[:80]
        with _STATE_LOCK:
            folders = STATE["folders"]
            f = next((x for x in folders if x.get("id") == fid), None)
            out = {"ok": True}
            if action == "create":
                if not name:
                    return self._json({"ok": False, "error": "a folder needs a name"}, 400)
                f = next((x for x in folders if x["name"].casefold() == name.casefold()), None)
                if f is None:
                    import uuid
                    f = {"id": uuid.uuid4().hex[:8], "name": name, "members": [],
                         "created": int(time.time())}
                    folders.append(f)
                out["id"] = f["id"]
            elif f is None:
                return self._json({"ok": False, "error": "no such folder"}, 404)
            elif action == "rename":
                if not name:
                    return self._json({"ok": False, "error": "a folder needs a name"}, 400)
                f["name"] = name
            elif action == "delete":
                folders.remove(f)
            elif action == "add":
                have = {str(m.get("band_id")) for m in f["members"]}
                added = 0
                for m in (body.get("members") or [])[:500]:
                    bid = str((m or {}).get("band_id") or "")
                    if not bid.isdigit() or bid in have:
                        continue
                    url = str(m.get("artistUrl") or "")
                    f["members"].append({"band_id": int(bid), "artist": str(m.get("artist") or "")[:200],
                                         "artistUrl": url if (not url or _host_allowed(url)) else "",
                                         "image": str(m.get("image") or "")[:300] or None,
                                         "added": int(time.time())})
                    have.add(bid)
                    added += 1
                out["added"] = added
            elif action == "remove":
                bid = str(body.get("band_id") or "")
                f["members"] = [m for m in f["members"] if str(m.get("band_id")) != bid]
            else:
                return self._json({"ok": False, "error": f"unknown action {action!r}"}, 400)
            _persist("follow_folders", folders)
            out["folders"] = folders
        return self._json(out)

    def _api_resolve_bands(self) -> None:
        """Match typed names (bulk add) to Bandcamp artists/labels."""
        if api is None:
            return self._json({"ok": False, "error": "search unavailable"}, 503)
        body = self._read_body()
        names, seen = [], set()
        for n in (body.get("names") or [])[:150]:
            n = re.sub(r"\s+", " ", str(n or "")).strip()[:120]
            if n and n.casefold() not in seen:
                seen.add(n.casefold())
                names.append(n)
        cookie, _fan, _ = _session()
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as ex:
            results = list(ex.map(lambda n: _match_band(n, cookie), names))
        return self._json({"ok": True, "results": results})

    def _api_bc_follow(self) -> None:
        """Follow / unfollow an artist or label on Bandcamp (and drop any in-app
        follow of it on unfollow)."""
        cookie, fan_id, identity = _session()
        if account is None or not cookie or not fan_id:
            return self._json({"ok": False, "error": "sign in to change who you follow on Bandcamp"})
        body = self._read_body()
        band_id = str(body.get("band_id") or "").strip()
        if not band_id.isdigit():
            return self._json({"ok": False, "error": "invalid band_id"}, 400)
        action = (_bstr(body.get("action")) or "unfollow").lower()
        ref = str(body.get("artistUrl") or "")
        if not (ref and _host_allowed(ref)):
            ref = identity.get("url") or "https://bandcamp.com/"
        try:
            res = account.follow_band(action, cookie, fan_id, int(band_id), referer=ref)
        except Exception as e:  # noqa: BLE001 — upstream/network failure
            _log(f"bc_follow {band_id}: {e}")
            return self._json({"ok": False, "error": str(e)}, 502)
        if res.get("ok"):
            _cache_drop(f"following:{fan_id}")   # the follow list changed
            _cache_drop("myfeed")
            if api is not None:
                api.drop_cached(api.FOLLOWING_BANDS_URL)
            if action == "unfollow":
                with _STATE_LOCK:
                    before = len(STATE["follows"])
                    STATE["follows"] = [f for f in STATE["follows"]
                                        if str(f.get("band_id") or "") != band_id]
                    if len(STATE["follows"]) != before:
                        _persist("follows", STATE["follows"])
            res["follows"] = STATE["follows"]
        return self._json(res)

    def _api_like(self) -> None:
        """Like a track or a release: record the exact choice in the local Liked
        list. (The frontend separately mirrors it to the Bandcamp wishlist when
        signed in — the track itself for a track like, the release for a
        release like.)

        Body: {action: "add"|"remove", kind: "track"|"release", url (the
        release URL), track_id (track likes), title, …}. Entries stored before
        `kind` existed are release likes. A remove drops exactly the entry with
        the same identity (see _like_key) and returns it as `removed`, so the
        caller can un-wishlist precisely what was added."""
        body = self._read_body()
        url = str(body.get("url") or "").strip()
        if not url:
            return self._json({"ok": False, "error": "missing url"}, 400)
        if len(url) > MAX_URL_LEN:
            return self._json({"ok": False, "error": "url too long"}, 400)
        kind = "track" if body.get("kind") == "track" else "release"
        track_url = _bstr(body.get("trackUrl"))
        item = {"url": url, "kind": kind, "title": body.get("title") or "",
                "artist": body.get("artist") or "", "item_id": body.get("item_id"),
                "item_type": body.get("item_type"), "band_id": body.get("band_id"),
                "genre_id": body.get("genre_id"), "album": body.get("album") or "",
                "stream": body.get("stream") or "", "artistUrl": body.get("artistUrl") or "",
                "art_id": body.get("art_id"),
                # epoch of the like: recent likes weigh more as feed seeds (C5)
                "added_at": int(time.time())}
        if kind == "track":
            item["track_id"] = _like_track_id(body.get("track_id"))
            if track_url and len(track_url) <= MAX_URL_LEN:
                item["trackUrl"] = track_url
        key = _like_key(item)
        with _STATE_LOCK:
            coll = STATE["collection"]
            if body.get("action") == "remove":
                removed = [c for c in coll if _like_key(c) == key]
                coll = [c for c in coll if _like_key(c) != key]
                STATE["collection"] = coll
                _persist("collection", coll)
                return self._json({"ok": True, "liked": False, "removed": removed,
                                   "collection_count": len(coll), "collection": coll})

            if not any(_like_key(c) == key for c in coll):
                coll.append(item)
                STATE["collection"] = coll
                _persist("collection", coll)

        return self._json({"ok": True, "liked": True,
                    "collection_count": len(coll), "collection": coll})

    def _api_cart_bandcamp(self) -> None:
        """C8 fallback (no native bridge): POST {cart:id}. The user's Bandcamp cart
        lives in their own browser (cookie cart_client_id on .bandcamp.com), which
        this server can't reach, so nothing is added here: the items are resolved
        (exact item ids / prices, unbuyable ones reported in `failed`) and `url`
        is a local helper page opening each item's buy dialog (or the item's buy
        dialog itself when there is only one). See bccart.py."""
        body = self._read_body()
        cid = str(body.get("cart") or "")
        with _STATE_LOCK:
            carts = STATE.get("carts") or []
            cart = next((c for c in carts if str(c.get("id")) == cid), None) if cid else \
                (carts[0] if carts else None)
            items = [dict(it) for it in (cart or {}).get("items") or []]
            name = str((cart or {}).get("name") or "Cart")
        if cart is None:
            return self._json({"ok": False, "error": "no such cart"}, 404)
        res = bccart.prepare(items)
        ok_items, failed = res["items"], res["failed"]
        if not ok_items:
            url = bccart.CART_URL
        elif len(ok_items) == 1:
            url = bccart.buy_url(ok_items[0]["url"])
        else:
            tok = bccart.store_helper_page(bccart.helper_html(name, ok_items, failed))
            url = f"http://127.0.0.1:{_SERVER_PORT}/api/cart/bandcamp/page?t={tok}"
        return self._json({
            "ok": True, "url": url, "added": 0, "ready": len(ok_items), "failed": failed,
            "manual": True,
            "note": "Your Bandcamp cart lives in your browser: add each item from the page "
                    "that opens (\u201cAdd to cart\u201d), then check out on Bandcamp."})

    def _read_body(self) -> dict:
        """The POST body as a JSON object ({} if empty/invalid/not an object).
        do_POST reads (and size-caps) the raw bytes once; fall back to reading
        here, still capped, if called outside that path."""
        raw = getattr(self, "_raw_body", None)
        if raw is None:
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return {}
            if n <= 0 or n > MAX_BODY:
                return {}
            raw = self.rfile.read(n)
            self._raw_body = raw
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            _log(f"bad JSON body on {self.path}: {e}")
            return {}
        return data if isinstance(data, dict) else {}

    def _api_exclusions(self) -> None:
        body = self._read_body()
        action = body.get("action")
        value = _bstr(body.get("value"))[:MAX_URL_LEN]
        with _STATE_LOCK:
            cur = STATE["exclusions"]
            if action == "add" and value:
                kind = "release" if body.get("kind") == "release" else "artist"
                label = (_bstr(body.get("label")) or value)[:300]
                if not any(e["match"] == value and e["kind"] == kind for e in cur):
                    cur.append({"kind": kind, "match": value, "label": label})
            elif action == "remove":
                cur = [e for e in cur if e.get("match") != value]
            elif action == "clear":
                cur = []
            STATE["exclusions"] = cur
            _persist("exclusions", cur)
        self._json({"ok": True, "exclusions": cur})

    # -- static ------------------------------------------------------------- #
    def _serve_index(self, q: dict) -> None:
        """The app page. Bootstrap: /?k=<API_TOKEN> sets the cookie and redirects to
        / (so the secret never stays in the URL / history); in legacy mode a
        direct or same-origin load also gets the cookie."""
        k = _qstr(q, "k", maxlen=128)
        if k:
            if not _token_matches(k):
                self.close_connection = True
                return self._send(403, b"forbidden", "text/plain")
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", token_cookie())
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        extra = {"Content-Security-Policy": _index_csp(),
                 "X-Content-Type-Options": "nosniff",
                 "Referrer-Policy": "same-origin"}
        if self._may_issue_cookie():
            extra["Set-Cookie"] = token_cookie()
        return self._serve_file("index.html", "text/html; charset=utf-8", extra)

    def _serve_file(self, rel: str, ctype: str, extra: dict | None = None) -> None:
        root = os.path.realpath(WEB_DIR)
        try:
            full = os.path.realpath(os.path.join(root, rel))
            inside = os.path.commonpath([root, full]) == root
        except ValueError:   # NUL byte, mixed drives, ...
            inside = False
        # Never serve anything outside web/ (traversal, absolute paths, or a
        # symlink pointing elsewhere).
        if not inside or not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain")
        try:
            etag, body, gz = _static_entry(full, ctype)
        except OSError as e:
            _log(f"static {rel}: {e}")
            return self._send(404, b"not found", "text/plain")
        inm = self.headers.get("If-None-Match") or ""
        if etag in [t.strip() for t in inm.split(",")] or inm.strip() == "*":
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            return None
        use_gz = gz is not None and _accepts_gzip(self.headers.get("Accept-Encoding"))
        payload = gz if use_gz else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        # no-cache = "store, but revalidate": a reload costs one 304 instead of
        # re-sending ~400 KB of JS/CSS, and an updated app.js is never stale.
        self.send_header("Cache-Control", "no-cache")
        self.send_header("ETag", etag)
        if gz is not None:
            self.send_header("Vary", "Accept-Encoding")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)
        return None

    # -- API: search -------------------------------------------------------- #
    def _api_search(self, q: dict) -> None:
        def g(name, default=""):
            v = q.get(name, [default])
            return v[0] if v else default

        tags = [t for t in g("tags")[:1024].split(",") if t.strip()][:16]
        slice_ = g("slice", "new")
        max_results = _qint(q, "max", 40, 1, 100)
        verify = g("verify", "0") in ("1", "true", "on")
        include_paid = g("free_only", "1") not in ("1", "true", "on")
        cursor = (g("cursor", "*") or "*")[:1024]
        geoname = _qint(q, "geoname", 0, 0, 2**31 - 1) or None
        cookie = BROWSER.cookie_header or None
        # smart=1 (free-only): fan the tags out across free co-tags
        # ("free-download", "name-your-price", ...) — ~10x the free hit rate.
        if (not include_paid and tags and freefinds is not None
                and g("smart", "0") in ("1", "true", "on")):
            try:
                rows = freefinds.smart_search(
                    tags, slice_=slice_ if slice_ in freefinds.VALID_SLICES else "top",
                    max_results=max_results, geoname=geoname, cookie=cookie,
                    heard=set(store.played_releases()) if store else set())
                excl = STATE["exclusions"]
                if excl:
                    rows = [r for r in rows if not _excluded_track(
                        {"releaseUrl": r.get("url"), "artist": r.get("artist"),
                         "artistUrl": r.get("label_url")}, excl)]
                return self._json({"ok": True, "count": len(rows), "cursor": None,
                                   "smart": True, "results": rows})
            except Exception as e:  # noqa: BLE001 — fall back to the plain scan
                _log(f"search smart: {e}")
        errors: list = []
        try:
            rels, next_cursor = bot.search_page(
                tags=tags,
                # "rec" was removed by Bandcamp (DiscoverWebException) -> "top".
                slice_=slice_ if slice_ in ("top", "new", "rand") else
                ("top" if slice_ == "rec" else "new"),
                category_id=0, max_results=max_results,
                free_only=not include_paid, cookie=cookie, cursor=cursor,
                geoname_id=geoname, max_pages=20, errors=errors)
            excl = STATE["exclusions"]
            if excl:
                rels = [r for r in rels if not _is_excluded(r, excl)]
            if verify:
                rels = [bot.verify(r, cookie=cookie) for r in rels]
                rels = [r for r in rels if r.verified_free is not False]
            out = {"ok": True, "count": len(rels), "cursor": next_cursor,
                   "results": [asdict(r) for r in rels]}
            if errors and next_cursor:
                # Interrupted by a network/HTTP error (contract C4): `cursor`
                # is where to RETRY from, not end-of-listing.
                out["error"] = errors[-1]
                out["retry"] = True
            self._json(out)
        except Exception as e:  # noqa: BLE001 — upstream/network failure
            _log(f"search: {e}")
            self._json({"ok": False, "error": str(e)}, 502)

    # -- API: free finds ---------------------------------------------------- #
    def _api_freefinds(self, q: dict) -> None:
        """Free / NYP dance finds (see app/freefinds.py). Backward compatible:
        `rot` (now an offset into the pool's served order) + `max`, returning
        `results` and `cursor`. New optional params: pack, slice, mode,
        bucket/include, verify, budget, geoname, deep, per_label, refresh,
        packs=1 (list packs)."""
        if freefinds is None:
            return self._json({"ok": False, "error": "freefinds unavailable",
                               "results": []}, 503)
        if _qstr(q, "packs", maxlen=4) in ("1", "true"):
            return self._json({"ok": True, "packs": freefinds.packs(),
                               "default": freefinds.DEFAULT_PACK,
                               "slices": list(freefinds.VALID_SLICES)})
        try:
            offset = _qint(q, "cursor", _qint(q, "rot", 0, 0, 10**6), 0, 10**6)
            max_results = _qint(q, "max", 60, 10, 120)
            # One pack id or several, comma-separated ("house,techno" = union of
            # their lanes); unknown ids are dropped, none left = All dance.
            pack = freefinds.normalize_pack(
                _qstr(q, "pack", maxlen=400) or _qstr(q, "genre", maxlen=400)
                or freefinds.DEFAULT_PACK)
            surprise = _qstr(q, "mode", maxlen=16).lower() in ("surprise", "random")
            bucket = _qstr(q, "bucket", "curated", 16).lower()
            if "mass_upload" in _qstr(q, "include", maxlen=64).lower().split(","):
                bucket = "all"
            refresh = _qstr(q, "refresh", maxlen=4) in ("1", "true")
            cookie, fan_id, _ident = _session()
            owned = _owned_ids(cookie, fan_id) if cookie else set()
            # Played releases: the UI hides them (hide_heard=1, its default), so they
            # are hard-filtered here and pages come back full of visible rows.
            hide_heard = _qstr(q, "hide_heard", "1", 4) not in ("0", "false")
            heard = set()
            if store:
                try:
                    heard = set(store.played_releases())
                except Exception as e:  # noqa: BLE001
                    _log(f"freefinds heard: {e}")
            # A visit id from the UI: a new visit gets a fresh served order that
            # skips everything already seen on screen (or played, when shown grayed);
            # those come back only once nothing unseen is left anywhere back in time.
            session = _qstr(q, "sess", maxlen=40) or None
            seen = set()
            if session and store:
                try:
                    seen = store.ff_seen_urls() | (set() if hide_heard else heard)
                except Exception as e:  # noqa: BLE001
                    _log(f"freefinds seen: {e}")
            excl = STATE["exclusions"]

            def excluded(it):
                return bool(excl) and _excluded_track(
                    {"releaseUrl": it.get("url"), "artist": it.get("artist"),
                     "artistUrl": it.get("label_url")}, excl)

            res = freefinds.find(
                pack=pack, slice_=_qstr(q, "slice", "top", 8).lower(),
                max_results=max_results, offset=offset, bucket=bucket,
                budget=_qint(q, "budget", freefinds.DEFAULT_BUDGET, 1, freefinds.MAX_BUDGET),
                geoname=_qint(q, "geoname", 0, 0, 2**31 - 1) or None,
                deep=_qstr(q, "deep", maxlen=4) in ("1", "true"),
                refresh=refresh or (surprise and offset == 0), surprise=surprise,
                per_label=_qint(q, "per_label", 2, 0, 20),
                owned=owned, heard=heard, excluded=excluded,
                session=session, seen=seen, hide=heard if hide_heard else (),
                prefetch=True,
                # the calls that open a visit share one request allowance (see find)
                opening=True if _qstr(q, "open", maxlen=4) == "1" else None,
                verify=_qint(q, "verify", 0, 0, 12),
                verify_fn=lambda u: bot.release_free_status(
                    u, cookie=BROWSER.cookie_header or None),
                cookie=BROWSER.cookie_header or None)
            self._json(res)
        except Exception as e:  # noqa: BLE001 — upstream/network failure
            _log(f"freefinds: {e}")
            self._json({"ok": False, "error": str(e), "results": []}, 502)

    # -- API: download ------------------------------------------------------ #
    def _api_follows(self) -> None:
        """Followed artists. A download auto-follows the track's artist (called
        from the UI), and this also supports manual add / remove / clear."""
        body = self._read_body()
        action = body.get("action")
        added = False
        with _STATE_LOCK:
            follows = STATE["follows"]
            if action == "add":
                tr = _bdict(body.get("track"))
                artist = _bstr(tr.get("artist"))
                if artist:
                    key = (_bstr(tr.get("artistUrl")) or artist).lower()
                    hit = next((f for f in follows if _follow_key(f) == key), None)
                    if hit is None:
                        follows.insert(0, {
                            "artist": artist,
                            "artistUrl": tr.get("artistUrl") or "",
                            "art_id": tr.get("art_id"),
                            "band_id": tr.get("band_id"),
                            "added": int(time.time()),
                            "source": tr.get("source") or "download",
                        })
                        added = True
                    else:  # backfill metadata that may now be available
                        for k in ("artistUrl", "art_id", "band_id"):
                            if not hit.get(k) and tr.get(k):
                                hit[k] = tr.get(k)
                    _persist("follows", follows)
            elif action == "remove":
                key = _bstr(body.get("key")).lower()
                follows[:] = [f for f in follows if _follow_key(f) != key]
                _persist("follows", follows)
            elif action == "clear":
                follows[:] = []
                _persist("follows", follows)
        return self._json({"ok": True, "added": added, "follows": STATE["follows"]})

    def _api_ff_seen(self) -> None:
        """Free Finds releases that were on screen (batched by the UI). Best-effort."""
        body = self._read_body()
        urls = body.get("urls") if isinstance(body.get("urls"), list) else []
        n = 0
        if store:
            try:
                n = store.mark_ff_seen([u for u in urls[:500] if isinstance(u, str) and _host_allowed(u)])
            except Exception as e:  # noqa: BLE001 — never fail the UI over this
                _log(f"ff_seen: {e}")
        self._json({"ok": True, "n": n})

    def _api_event(self) -> None:
        """Record an in-app engagement event (play/complete/skip/like/download/
        playlist/tag/dislike) used to personalize My Feed. Best-effort — a store
        hiccup or unknown kind never fails the request."""
        body = self._read_body()
        kind = _bstr(body.get("kind"))
        track = body.get("track")
        if store and isinstance(track, dict):
            try:
                store.record_event(kind, track, completion=body.get("completion"))
            except Exception as e:  # noqa: BLE001
                _log(f"record_event: {e}")
        return self._json({"ok": True})

    def _api_download(self, q: dict) -> None:
        """Manual download: resolve the release's Bandcamp download page so the
        UI can open it for the user to download there. Automatic in-app
        downloading was removed — the app never fetches files itself."""
        url = _qstr(q, "url", maxlen=MAX_URL_LEN + 1)
        if not url:
            return self._json({"ok": False, "error": "missing url"}, 400)
        if not _host_allowed(url):
            return self._json({"ok": False, "error": "forbidden host"}, 400)
        links = bot.download_links(url, cookie=BROWSER.cookie_header or None)
        page = links.get("download_page") or url
        title = links.get("title") or url.rsplit("/", 1)[-1]
        return self._json({"ok": True, "manual": True, "download_page": page,
                           "release_url": url, "title": title})



# Static web assets, read (and gzipped) once and kept in memory: full path ->
# ((mtime_ns, size), etag, body, gzipped body | None). Re-read when the file's
# mtime/size changes (dev edits). Bounded: only files under web/ are cached,
# and anything over _STATIC_MAX_BYTES is served without caching.
_STATIC_CACHE: dict = {}
_STATIC_LOCK = threading.Lock()
_STATIC_MAX_BYTES = 2 * 1024 * 1024
_GZIP_MIN_BYTES = 1024


def _compressible(ctype: str) -> bool:
    return ctype.startswith(("text/", "image/svg", "application/json",
                             "application/javascript"))


def _accepts_gzip(header) -> bool:
    """True if an Accept-Encoding header allows gzip (honours gzip;q=0)."""
    for part in (header or "").split(","):
        name, _, params = part.partition(";")
        if name.strip().lower() not in ("gzip", "*"):
            continue
        q = 1.0
        for param in params.split(";"):
            k, _, v = param.partition("=")
            if k.strip().lower() == "q":
                try:
                    q = float(v)
                except ValueError:
                    q = 0.0
        return q > 0
    return False


def _static_entry(full: str, ctype: str):
    """(etag, body, gzipped_body_or_None) for a static file, cached."""
    st = os.stat(full)
    sig = (st.st_mtime_ns, st.st_size)
    with _STATIC_LOCK:
        hit = _STATIC_CACHE.get(full)
    if hit is not None and hit[0] == sig:
        return hit[1], hit[2], hit[3]
    with open(full, "rb") as f:
        body = f.read()
    etag = '"%x-%x"' % (st.st_mtime_ns, len(body))
    gz = None
    if _compressible(ctype) and len(body) >= _GZIP_MIN_BYTES:
        gz = gzip.compress(body, compresslevel=6, mtime=0)
        if len(gz) >= len(body):
            gz = None
    if len(body) <= _STATIC_MAX_BYTES:
        with _STATIC_LOCK:
            _STATIC_CACHE[full] = (sig, etag, body, gz)
    return etag, body, gz


_REDACT_RE = re.compile(r"([?&](?:k|t)=)[^&\s\"]+")


def _redact(line: str) -> str:
    """Mask query secrets (?k= bootstrap token, ?t= helper-page token) in a log line."""
    return _REDACT_RE.sub(r"\1***", line)


# The helper page (bccart.helper_html): inline styles + its inline onclick only;
# no network access from it at all.
_HELPER_CSP = ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
               "img-src 'none'; connect-src 'none'; form-action 'none'; "
               "frame-ancestors 'none'; base-uri 'none'")
_INLINE_SCRIPT_RE = re.compile(rb"<script>(.*?)</script>", re.S)
_CSP_CACHE: dict = {}


def _index_csp() -> str:
    """Content-Security-Policy for index.html: scripts only from the app itself
    (+ the exact inline <script>s in index.html, by hash), so injected markup can
    never run script even if an escaping bug slips into app.js. Network access
    is limited to the app's own origin; artwork / previews may come from any
    https (or legacy http) host. 'unsafe-eval' is kept for the desktop
    pywebview bridge."""
    full = os.path.join(WEB_DIR, "index.html")
    try:
        st = os.stat(full)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    hit = _CSP_CACHE.get("index")
    if hit and hit[0] == sig:
        return hit[1]
    hashes = []
    try:
        with open(full, "rb") as f:
            for m in _INLINE_SCRIPT_RE.finditer(f.read()):
                digest = base64.b64encode(hashlib.sha256(m.group(1)).digest()).decode()
                hashes.append(f"'sha256-{digest}'")
    except OSError:
        pass
    csp = ("default-src 'self'; "
           f"script-src 'self' 'unsafe-eval' {' '.join(hashes)}".rstrip() + "; "
           "style-src 'self' 'unsafe-inline'; "
           "img-src 'self' data: blob: https: http:; "
           "media-src 'self' blob: https: http:; "
           "connect-src 'self'; font-src 'self' data:; "
           "object-src 'none'; base-uri 'none'; form-action 'none'; "
           "frame-src 'none'; frame-ancestors 'none'")
    _CSP_CACHE["index"] = (sig, csp)
    return csp


def _guess_type(path: str) -> str:
    return {
        ".css": "text/css", ".js": "text/javascript",
        ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml",
        ".png": "image/png", ".ico": "image/x-icon",
    }.get(os.path.splitext(path)[1], "application/octet-stream")


def _free_port(preferred: int = 8777) -> int:
    for port in ((preferred, 0) if preferred else (0,)):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
            p = s.getsockname()[1]
            s.close()
            return p
        except OSError:
            continue
    return 0


class _Server(ThreadingHTTPServer):
    """ThreadingHTTPServer (daemon thread per connection) with a ceiling on
    concurrent connections: past _MAX_CONNECTIONS the accept loop waits for a
    slot instead of spawning threads without bound (each holds a stack + any
    in-flight upstream response). With keep-alive the UI needs ~6."""
    daemon_threads = True
    request_queue_size = 64   # listen backlog: the UI fires bursts of fetches
    _MAX_CONNECTIONS = 48

    def __init__(self, *a, **kw):
        self._slots = threading.BoundedSemaphore(self._MAX_CONNECTIONS)
        super().__init__(*a, **kw)

    def process_request(self, request, client_address):
        self._slots.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()   # thread never started
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # A client dropping an idle keep-alive socket (WebView reload, app
        # backgrounded) is routine, not a server error — don't log a traceback.
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError,
                                          ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def start_server(port: int = 8777):
    """Create and bind the HTTP server; return (httpd, port). Does not block,
    and does not open any UI window — the caller decides (CLI vs native app)."""
    # Initialize the local tags database once at startup.
    if store is not None:
        try:
            store.init_db()
        except Exception as e:  # noqa: BLE001 — degrade gracefully if the db can't open
            _log(f"store.init_db failed: {e}")
    # Restore the persisted login cookie so authenticated reads/downloads work
    # across restarts (the visible-browser login may not be up at startup).
    if account is not None:
        try:
            sess = account.load_session()
            if sess and sess.get("cookie"):
                BROWSER.cookie_header = sess["cookie"]
        except Exception as e:  # noqa: BLE001 — start signed-out
            _log(f"session restore failed: {e}")
    # Pick unfinished downloads back up (and keep waiting for emailed links).
    if DL is not None:
        try:
            n = DL.restore()
            if n:
                _log(f"resuming {n} download(s) from before the restart")
        except Exception as e:  # noqa: BLE001
            _log(f"restoring downloads failed: {e!r}")
    p = _free_port(port)
    global _SERVER_PORT
    _SERVER_PORT = p
    httpd = _Server(("127.0.0.1", p), Handler)
    return httpd, p


def main(argv=None) -> int:
    import argparse   # CLI entry only: keep it off the app's startup path
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--no-open", action="store_true")
    args = ap.parse_args(argv)

    httpd, port = start_server(args.port)
    url = f"http://127.0.0.1:{port}/"
    print(f"Bandcamp Digger running at {url}", file=sys.stderr)

    if not args.no_open:   # dev mode: the UI in the default browser
        import webbrowser
        threading.Thread(target=lambda: (time.sleep(0.6), webbrowser.open(url)),
                         daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
