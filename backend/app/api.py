#!/usr/bin/env python3
"""
Centralized, defensive client for Bandcamp's *internal* JSON endpoints.

These are the same undocumented APIs the Bandcamp website and mobile apps call.
They are NOT a public contract: payload and response shapes can change without
notice. Every parser in here therefore uses `.get()` (never indexing that could
raise KeyError) and every public function returns a plain dict — `{}` or
`{"error": "..."}` on failure — rather than raising. Failures are logged via
the "digger.api" logger (stderr by default) so the calling backend stays quiet
for the user but debuggable for us.

Standard library only (urllib, json, time) — matches bandcamp_bot.py / server.py,
and reuses the same header style (`User-Agent`, optional `Cookie`, and
`Content-Type: application/json` for POST bodies). All public functions take an
optional `cookie: str | None` (a raw "k=v; k=v" Cookie header, as produced by
server.BROWSER.cookie_header) so authenticated calls (collection, wishlist,
ownership flags) work when a session is available.

Endpoints used (method, URL, what we believe it does):

  POST https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic
        Site-wide search / autocomplete. Body documented below.
        Reasonably stable — this powers the search box on bandcamp.com.

  GET  https://bandcamp.com/api/mobile/25/tralbum_details?band_id=..&tralbum_id=..&tralbum_type=..
        Full details for an album ("a") or track ("t"). Mobile API; the "/25/"
        version segment may bump over time. It lives in MOBILE_API_VERSION, and
        _request() logs an explicit "mobile API version may have changed"
        warning when a mobile endpoint answers 404/410, so a bump is obvious.

  GET  https://bandcamp.com/api/mobile/25/band_details?band_id=..
        Details for an artist/label (band). Same mobile API caveats as above.

  GET  https://bandcamp.com/api/fan/2/collection_summary
        The logged-in fan's identity + a lightweight collection summary.
        (bandcamp_bot.fetch_identity already relies on this; it is dependable.)

  POST https://bandcamp.com/api/fancollection/1/collection_items
        A page of the fan's purchased/collected items, cursor-paginated via an
        `older_than_token`. Body documented below.
        Cursor handling: the token is treated as OPAQUE. The first page is
        requested with the sentinel "9999999999::a::" (observed shape
        "<unixtime>::<type>::", i.e. "newer than anything"); every later page
        passes the previous response's `last_token` back verbatim, and paging
        stops when `more_available` is falsy. We never build or parse tokens
        ourselves, so their exact grammar does not matter to this client.

  POST https://bandcamp.com/api/fancollection/1/wishlist_items
        Same shape as collection_items but for the fan's wishlist.

  POST https://bandcamp.com/api/fancollection/1/following_bands
        Artists/labels a fan follows (cursor via `token` "<ts>:<band_id>").

  POST https://bandcamp.com/api/fancollection/1/following_fans
        Fans a fan follows (same shape).

  POST https://bandcamp.com/fan_dash_feed_updates   (form-encoded)
        The logged-in fan's home feed: `story_type` "nr" = new release from a
        followed artist/label, "fp" = purchase by a followed fan. Paginate with
        `older_than` = previous `stories.oldest_story_date`. Streams live in
        `stories.track_list` (matched by album_id / track_id).

  POST https://bandcamp.com/api/tralbumcollectors/2/thumbs
        The fans who bought ("supported") a release.
"""
from __future__ import annotations

import copy
import email.utils
import gzip
import hashlib
import http.client
import json
import logging
import random
import threading
import time
from collections import OrderedDict
import urllib.error
import urllib.parse
import urllib.request
import zlib

# Reuse the desktop-Chrome User-Agent string used elsewhere so all of the app's
# traffic looks consistent to Bandcamp.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# --- endpoint URLs (kept together so a version bump is a one-line change) ---- #
SEARCH_URL = "https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic"
MOBILE_API_VERSION = 25
MOBILE_API_BASE = f"https://bandcamp.com/api/mobile/{MOBILE_API_VERSION}/"
TRALBUM_DETAILS_URL = MOBILE_API_BASE + "tralbum_details"
BAND_DETAILS_URL = MOBILE_API_BASE + "band_details"
COLLECTION_SUMMARY_URL = "https://bandcamp.com/api/fan/2/collection_summary"
COLLECTION_ITEMS_URL = "https://bandcamp.com/api/fancollection/1/collection_items"
WISHLIST_ITEMS_URL = "https://bandcamp.com/api/fancollection/1/wishlist_items"
TRALBUM_COLLECTORS_URL = "https://bandcamp.com/api/tralbumcollectors/2/thumbs"
FOLLOWING_BANDS_URL = "https://bandcamp.com/api/fancollection/1/following_bands"
FOLLOWING_FANS_URL = "https://bandcamp.com/api/fancollection/1/following_fans"
FAN_FEED_URL = "https://bandcamp.com/fan_dash_feed_updates"
IMG_BASE = "https://f4.bcbits.com/img/"

# Bandcamp top-level genre_id -> discover tag slug (from bandcamp.com/discover
# initialState.genres). Used to turn a fan's taste genres into discover tags.
GENRE_ID_TO_TAG = {
    1: "acoustic", 2: "alternative", 3: "ambient", 4: "blues",
    5: "classical", 6: "comedy", 7: "country", 9: "devotional",
    10: "electronic", 11: "experimental", 12: "folk", 13: "funk",
    14: "hip-hop-rap", 15: "jazz", 16: "kids", 17: "latin",
    18: "metal", 19: "pop", 20: "punk", 21: "r-b-soul",
    22: "reggae", 23: "rock", 24: "soundtrack", 25: "spoken-word",
    26: "world", 27: "podcasts", 28: "audiobooks",
}

# search_filter values accepted by autocomplete_elastic.
SEARCH_FILTERS = {"", "b", "a", "t", "f"}  # all / bands+labels / albums / tracks / fans

DEFAULT_TIMEOUT = 30
MAX_TRIES = 4  # initial attempt + up to 3 retries on 429 / 5xx / network errors

# Backoff tuning: delay = BACKOFF_BASE * 2**attempt, jittered to 50–150% so
# concurrent feed-builder threads that fail together don't retry in lockstep,
# capped at BACKOFF_CAP. A server Retry-After wins over the computed delay but
# is clamped to RETRY_AFTER_CAP so one hostile header can't park a handler
# thread for an hour. RETRY_BUDGET bounds the total time one call may spend
# sleeping between retries.
BACKOFF_BASE = 0.5
BACKOFF_CAP = 15.0
RETRY_AFTER_CAP = 60.0
RETRY_BUDGET = 90.0

# In-memory response cache for idempotent GETs (mobile tralbum/band details,
# collection_summary). Bounded by entry count (LRU eviction) and TTL; keyed by
# URL + a hash of the cookie so different sessions never share entries.
# Errors are never cached.
CACHE_TTL = 300.0
CACHE_MAX_ENTRIES = 1024
# Per-endpoint TTLs (seconds). A release's details only change when the artist
# edits it, but its preview stream URLs are signed and expire, so tracklists live
# an hour; a discography a few hours. Read-only POSTs (feeds, follows, other fans'
# crates, search) are cached too — keyed by their payload — so re-opening a view
# doesn't re-ask Bandcamp the same thing.
TTL_TRALBUM = 3600.0
TTL_BAND = 6 * 3600.0
TTL_FAN_FEED = 600.0
TTL_FOLLOWING = 3600.0
TTL_SEARCH = 600.0
TTL_COLLECTORS = 1800.0

log = logging.getLogger("digger.api")


# --------------------------------------------------------------------------- #
# Rate limiting + HTTP
# --------------------------------------------------------------------------- #
def _limiter():
    """The single process-wide limiter shared with bandcamp_bot, so all of the
    app's Bandcamp traffic is throttled together (two independent limiters
    let concurrent builds reach ~4.5 rps and trip 429s)."""
    import bandcamp_bot
    return bandcamp_bot._LIMITER


def _headers(cookie: str | None = None, extra: dict | None = None) -> dict:
    """Build request headers (same style as bandcamp_bot._headers)."""
    h = {"User-Agent": USER_AGENT}
    if cookie:
        h["Cookie"] = cookie
    if extra:
        h.update(extra)
    return h


class _TTLCache:
    """Tiny thread-safe LRU cache with per-entry expiry."""

    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES):
        self.max_entries = max_entries
        self._data: OrderedDict = OrderedDict()   # key -> (expires_at, value)
        self._lock = threading.Lock()

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None
            expires, value = hit
            if expires <= now:
                del self._data[key]
                return None
            self._data.move_to_end(key)
        # Deep copy so callers that mutate a response can't poison the cache
        # (immutable str/bytes values — what _request stores — need none).
        return value if isinstance(value, (str, bytes)) else copy.deepcopy(value)

    def set(self, key, value, ttl: float) -> None:
        if ttl <= 0 or self.max_entries <= 0:
            return
        now = time.monotonic()
        stored = value if isinstance(value, (str, bytes)) else copy.deepcopy(value)
        with self._lock:
            self._data[key] = (now + ttl, stored)
            self._data.move_to_end(key)
            # Evict expired entries first, then least-recently-used overflow.
            if len(self._data) > self.max_entries:
                for k in [k for k, (exp, _) in self._data.items() if exp <= now]:
                    del self._data[k]
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def drop(self, pred) -> None:
        with self._lock:
            for k in [k for k in self._data if pred(k)]:
                del self._data[k]


_CACHE = _TTLCache()


def clear_cache() -> None:
    """Drop every cached GET response (e.g. after login/logout)."""
    _CACHE.clear()


def drop_cached(url: str) -> None:
    """Forget every cached response for `url` (any cookie / payload), e.g. the
    follow list right after the user followed someone."""
    _CACHE.drop(lambda k: k and k[0] == url)


def _cache_key(url: str, cookie: str | None, payload=None) -> tuple:
    ck = hashlib.sha256(cookie.encode("utf-8")).hexdigest()[:16] if cookie else ""
    if payload is None:
        return (url, ck)
    return (url, ck, json.dumps(payload, sort_keys=True, default=str))


def _request(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    cookie: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    form: bool = False,
    cache_ttl: float | None = None,
) -> dict:
    """Perform an HTTP request and return parsed JSON as a dict.

    Applies the shared rate limiter before each (re)try, and retries with
    jittered exponential backoff (honouring Retry-After) on HTTP 429/5xx and on
    transient network errors, up to MAX_TRIES attempts and RETRY_BUDGET seconds
    of total sleep. Every attempt carries a socket timeout.

    Successful GET responses are cached in memory for `cache_ttl` seconds
    (default CACHE_TTL; 0 disables). POSTs are cached only when the caller
    passes a `cache_ttl` (read-only endpoints), keyed by URL + payload.

    Politeness: a 429 is retried at most once (after the shared cool-down) and
    never for background work; a 403 from Bandcamp pauses background work; when
    the shared limiter refuses a background request it returns an error at once.

    On any unrecoverable failure returns {"error": "..."} instead of raising,
    and logs the failure. A non-dict JSON body (e.g. a bare list) is wrapped
    as {"results": <body>} so callers always get a dict.
    """
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    if timeout <= 0:
        timeout = DEFAULT_TIMEOUT

    if method == "GET":
        ttl = CACHE_TTL if cache_ttl is None else float(cache_ttl)
        key = _cache_key(url, cookie) if ttl > 0 else None
    else:
        ttl = float(cache_ttl or 0)
        key = _cache_key(url, cookie, payload) if ttl > 0 else None
    if key is not None:
        cached = _CACHE.get(key)
        if cached is not None:
            # Cached as the raw JSON text: re-parsing hands every caller a
            # private copy ~3x faster than deepcopy, and the text is several
            # times smaller in memory than the decoded object graph.
            try:
                return _as_dict(json.loads(cached))
            except ValueError:
                pass

    data = None
    extra = None
    if method == "POST" and form:
        data = urllib.parse.urlencode(payload or {}).encode("utf-8")
        extra = {"Content-Type": "application/x-www-form-urlencoded"}
    elif method == "POST":
        data = json.dumps(payload or {}).encode("utf-8")
        extra = {"Content-Type": "application/json"}

    # Ask for gzip; big collection payloads compress well. We decode below only
    # when the server actually gzipped the body (per Content-Encoding).
    req_extra = {"Accept-Encoding": "gzip"}
    if extra:
        req_extra.update(extra)

    last_err = "unknown error"
    slept = 0.0
    throttled = 0
    import bandcamp_bot
    for attempt in range(MAX_TRIES):
        retry_http: urllib.error.HTTPError | None = None
        try:
            _limiter().acquire()
        except bandcamp_bot.BackgroundPaused as e:
            return {"error": f"paused: {e}", "paused": True}
        try:
            req = urllib.request.Request(
                url, data=data, headers=_headers(cookie, req_extra), method=method,
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
        except urllib.error.HTTPError as e:
            last_err = f"HTTP {e.code} {e.reason} from {url}"
            # An HTTPError owns the (unread) response body/socket; release it
            # now rather than leaking one connection per failed attempt.
            try:
                e.close()
            except Exception:  # noqa: BLE001 — closing is best-effort
                pass
            if e.code in (404, 410) and url.startswith(MOBILE_API_BASE):
                log.warning("api: %s — the mobile API version (/%s/) may have "
                            "changed; check MOBILE_API_VERSION",
                            last_err, MOBILE_API_VERSION)
                return {"error": last_err}
            # Retry only on throttle / transient server errors.
            if not (e.code == 429 or 500 <= e.code < 600):
                if e.code == 403 and bandcamp_bot.is_bandcamp_block(e):
                    try:
                        _limiter().note_block()   # maybe a soft block: background pauses
                    except Exception:  # noqa: BLE001
                        pass
                log.warning("api: %s", last_err)
                return {"error": last_err}
            if e.code == 429:   # pause ALL Bandcamp traffic, not just this thread
                throttled += 1
                try:
                    _limiter().note_throttle(e.headers.get("Retry-After") if e.headers else None)
                except Exception:  # noqa: BLE001
                    pass
                # one retry after the cool-down at most; background work gives up
                if throttled >= 2 or getattr(bandcamp_bot._PRIO, "bg", 0) > 0:
                    log.warning("api: %s — giving up (throttled)", last_err)
                    return {"error": last_err, "throttled": True}
            retry_http = e
        except urllib.error.URLError as e:
            # Network-level hiccup (DNS, refused, TLS, connect timeout).
            last_err = f"network error for {url}: {e.reason}"
        except (TimeoutError, http.client.HTTPException, OSError) as e:
            # Read-phase failure (reset connection, IncompleteRead, socket
            # timeout) — retry with the same backoff as URLError.
            last_err = f"transient read error for {url}: {e!r}"
        except ValueError as e:
            # Malformed URL / unencodable header — a bug, not worth retrying.
            last_err = f"bad request for {url}: {e}"
            log.error("api: %s", last_err)
            return {"error": last_err}
        else:
            try:
                _limiter().note_ok()
            except Exception:  # noqa: BLE001
                pass
            return _decode(url, raw_bytes, enc, key, ttl)

        if attempt >= MAX_TRIES - 1:
            break
        delay = _backoff_delay(attempt, retry_http)
        if slept + delay > RETRY_BUDGET:
            log.warning("api: retry budget exhausted for %s", url)
            break
        log.info("api: %s — retry %d/%d in %.1fs",
                 last_err, attempt + 1, MAX_TRIES - 1, delay)
        time.sleep(delay)
        slept += delay

    log.warning("api: gave up after %d tries: %s", attempt + 1, last_err)
    return {"error": last_err}


def _decode(url: str, raw_bytes: bytes, enc: str, key, ttl: float) -> dict:
    """Decompress + JSON-decode a response body; cache it when `key` is set."""
    if "gzip" in enc:
        try:
            raw_bytes = gzip.decompress(raw_bytes)
        except (OSError, EOFError, zlib.error) as e:
            # zlib.error (corrupt deflate stream after a valid gzip header) is
            # not an OSError subclass, so it must be listed explicitly.
            err = f"bad gzip from {url}: {e}"
            log.warning("api: %s", err)
            return {"error": err}
    raw = raw_bytes.decode("utf-8", errors="replace")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as e:
        err = f"bad JSON from {url}: {e}"
        log.warning("api: %s", err)
        return {"error": err}
    out = _as_dict(body)
    if key is not None and "error" not in out:
        _CACHE.set(key, raw, ttl)
    return out


def _as_dict(body) -> dict:
    """Normalize so the public API always hands back a dict."""
    return body if isinstance(body, dict) else {"results": body}


def _retry_after_seconds(http_err: urllib.error.HTTPError | None) -> float | None:
    """Parse a Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if http_err is None or not http_err.headers:
        return None
    ra = http_err.headers.get("Retry-After")
    if not ra:
        return None
    ra = ra.strip()
    try:
        return max(0.0, float(ra))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(ra)
    except (TypeError, ValueError, IndexError):
        log.info("api: unparseable Retry-After %r", ra)
        return None
    if dt is None:
        return None
    return max(0.0, dt.timestamp() - time.time())


def _backoff_delay(attempt: int,
                   http_err: urllib.error.HTTPError | None = None) -> float:
    """Seconds to wait before retry `attempt + 1`: jittered exponential
    backoff, overridden (upwards) by a clamped Retry-After."""
    delay = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** attempt))
    delay *= random.uniform(0.5, 1.5)
    ra = _retry_after_seconds(http_err)
    if ra is not None:
        delay = min(max(delay, ra), RETRY_AFTER_CAP)
    return delay


def _norm_tags(tags) -> list[str]:
    """Normalize tag names: lowercase, spaces -> hyphens (matches bandcamp_bot).

    Accepts a single string or an iterable of strings; drops empties.
    """
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = [tags]
    out = []
    for t in tags:
        if not t:
            continue
        norm = str(t).strip().lower().replace(" ", "-")
        if norm:
            out.append(norm)
    return out


def release_year(value) -> int | None:
    """4-digit release year from any date Bandcamp hands out: epoch seconds
    (mobile tralbum_details), "08 Feb 2019 00:00:00 GMT" (band / collection
    items) or "2019-02-08". None when unknown or implausible. Never raises."""
    if value is None or isinstance(value, bool) or value == "":
        return None
    y = None
    if isinstance(value, (int, float)):
        try:
            y = time.gmtime(float(value)).tm_year
        except (OverflowError, OSError, ValueError):
            return None
    else:
        sv = str(value).strip()
        if sv.isdigit() and len(sv) > 4:
            return release_year(int(sv))
        try:
            y = email.utils.parsedate_to_datetime(sv).year
        except (TypeError, ValueError, OverflowError, IndexError):
            m = __import__("re").search(r"\b(19|20)\d{2}\b", sv)
            y = int(m.group(0)) if m else None
    return y if isinstance(y, int) and 1900 <= y <= 2100 else None


def tralbum_tags(raw, limit: int = 8) -> list[str]:
    """Genre tags of a release from the mobile tralbum_details `tags` list.

    Items are dicts ({"name", "norm_name", "isloc"}) or plain strings. Location
    tags (isloc) are dropped; names are normalized like discover slugs
    ("deep house" -> "deep-house"), de-duplicated, order kept. Never raises.
    """
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for t in raw:
        if isinstance(t, dict):
            if t.get("isloc"):
                continue
            name = t.get("norm_name") or t.get("name")
        else:
            name = t
        if not isinstance(name, str):
            continue
        for n in _norm_tags(name):
            if n not in out:
                out.append(n)
        if len(out) >= limit:
            break
    return out[:limit]


# --------------------------------------------------------------------------- #
# Public endpoints
# --------------------------------------------------------------------------- #
def search(query: str, types: str | None = None, limit: int = 20,
           cookie: str | None = None) -> dict:
    """Site-wide search via the autocomplete_elastic endpoint.

    `types` maps to Bandcamp's `search_filter`: "" (all, default), "b"
    (bands/labels), "a" (albums), "t" (tracks), "f" (fans). Anything not in
    SEARCH_FILTERS falls back to "" (all). `limit` is best-effort — the endpoint
    decides how many autocomplete rows to return, so we also slice client-side.

    Returns the raw parsed response dict (typically with `auto.results`), or
    {"error": "..."} on failure.
    """
    q = (query or "").strip()
    if not q:
        return {"error": "empty query"}
    sf = types if types in SEARCH_FILTERS else ""
    payload = {
        "search_text": q,
        "search_filter": sf,
        "full_page": False,
        "fan_id": None,
    }
    data = _request(SEARCH_URL, method="POST", payload=payload, cookie=cookie,
                    cache_ttl=TTL_SEARCH)
    if "error" in data:
        return data
    # Defensively trim the results list to `limit` if present.
    auto = data.get("auto")
    if isinstance(auto, dict) and isinstance(auto.get("results"), list) and limit:
        auto["results"] = auto["results"][:limit]
    return data


def tralbum_details(band_id: int, tralbum_id: int, tralbum_type: str = "a",
                    cookie: str | None = None) -> dict:
    """Full details for an album ("a") or track ("t") via the mobile API.

    Returns the parsed response dict (tracks, art id, price, about, etc.), or
    {"error": "..."} on failure.
    """
    tt = tralbum_type if tralbum_type in ("a", "t") else "a"
    # urlencode so a non-numeric id can't smuggle extra query parameters.
    qs = urllib.parse.urlencode({"band_id": band_id, "tralbum_id": tralbum_id,
                                 "tralbum_type": tt})
    return _request(f"{TRALBUM_DETAILS_URL}?{qs}", method="GET", cookie=cookie,
                    cache_ttl=TTL_TRALBUM)


def band_details(band_id: int, cookie: str | None = None) -> dict:
    """Details for an artist/label (band) via the mobile API.

    Returns the parsed response dict (discography, bio, etc.), or
    {"error": "..."} on failure.
    """
    qs = urllib.parse.urlencode({"band_id": band_id})
    return _request(f"{BAND_DETAILS_URL}?{qs}", method="GET", cookie=cookie,
                    cache_ttl=TTL_BAND)


def band_discography(band_id: int, cookie: str | None = None) -> dict:
    """An artist/label's full discography, normalized and sorted latest-first.

    Wraps band_details() and flattens its `discography` list. Each source item
    has: item_id, item_type ("album"/"track"), title, art_id, release_date (a
    string like "26 Sep 2025 00:00:00 GMT"), band_id, band_name, artist_name,
    is_purchasable. (There is no url field.)

    Returns:
        {
          "ok": True,
          "band_id": <id>,
          "name": <band name>,
          "items": [ {item_id, item_type, title, art_id, release_date,
                      band_id, band_name}, ... ]   # latest-first by release_date
        }

    Items with unparseable/missing release_date sort last but are still
    included. On any failure returns {"ok": False, "error": "...", "items": []}.
    Never raises.
    """
    try:
        data = band_details(band_id, cookie=cookie)
        if not isinstance(data, dict) or "error" in data:
            return {"ok": False,
                    "error": (data.get("error") if isinstance(data, dict)
                              else "bad response"),
                    "items": []}

        disco = data.get("discography")
        if not isinstance(disco, list):
            disco = []

        def _sort_key(it: dict):
            # Sort latest-first: parsed datetimes descending, unparseable last.
            rd = it.get("release_date") if isinstance(it, dict) else None
            if rd:
                try:
                    dt = email.utils.parsedate_to_datetime(rd)
                    if dt is not None:
                        return (0, -dt.timestamp())
                except (TypeError, ValueError, OverflowError):
                    pass
            return (1, 0.0)

        items = [it for it in disco if isinstance(it, dict)]
        items.sort(key=_sort_key)

        out = [{
            "item_id": it.get("item_id"),
            "item_type": it.get("item_type"),
            "title": it.get("title"),
            "art_id": it.get("art_id"),
            "release_date": it.get("release_date"),
            "year": release_year(it.get("release_date")),
            "band_id": it.get("band_id"),
            "band_name": it.get("band_name"),
        } for it in items]

        return {
            "ok": True,
            "band_id": data.get("id", band_id),
            "name": data.get("name"),
            "items": out,
        }
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        # Unexpected payload shape — degrade to an empty result, but log it.
        log.warning("api: band_discography(%s) parse failed: %r", band_id, e)
        return {"ok": False, "error": str(e), "items": []}


def tralbum_tracks(band_id: int, tralbum_id: int, tralbum_type: str = "a",
                   cookie: str | None = None) -> dict:
    """An album/track's playable tracklist, normalized for the frontend.

    Wraps tralbum_details(). `tralbum_type` accepts "album"/"track" or "a"/"t"
    and is normalized to its first letter ("a"/"t", default "a").

    VALIDATED source keys: title, bandcamp_url (the page URL), art_id, band
    (dict, may have `name`) and/or tralbum_artist (string), tracks (list). Each
    track has title, track_num, duration, and streaming_url (a dict
    {"mp3-128": "<url>"}); stream_url/file are usually None.

    Returns:
        {
          "ok": True,
          "title": <album title>,
          "url": <bandcamp_url>,
          "art_id": <art_id>,
          "artist": <tralbum_artist or band.name>,
          "tracks": [ {"title":..., "stream": <mp3-128 or None>,
                       "duration":..., "track_num":...}, ... ], # ordered by track_num
          "tags": [<genre tag slug>, ...],   # see tralbum_tags()
          "n_tracks": <every track, streamable or not>
        }

    Tracks with no stream are skipped, but the surviving tracks keep their
    track_num order. On failure returns {"ok": False, "error": "...",
    "tracks": []}. Never raises.
    """
    try:
        tt = str(tralbum_type or "a").lower()[:1]
        if tt not in ("a", "t"):
            tt = "a"

        data = tralbum_details(band_id, tralbum_id, tt, cookie=cookie)
        if not isinstance(data, dict) or "error" in data:
            return {"ok": False,
                    "error": (data.get("error") if isinstance(data, dict)
                              else "bad response"),
                    "tracks": []}

        band = data.get("band")
        band_name = band.get("name") if isinstance(band, dict) else None
        artist = _first(data, "tralbum_artist") or band_name

        raw_tracks = data.get("tracks")
        if not isinstance(raw_tracks, list):
            raw_tracks = []

        # Keep order by track_num (None sorts last, stable for ties).
        def _track_key(t: dict):
            n = t.get("track_num") if isinstance(t, dict) else None
            return (0, n) if isinstance(n, (int, float)) else (1, 0)

        ordered = [t for t in raw_tracks if isinstance(t, dict)]
        ordered.sort(key=_track_key)

        tracks = []
        for t in ordered:
            su = t.get("streaming_url")
            stream = su.get("mp3-128") if isinstance(su, dict) else None
            if not stream:
                continue
            tracks.append({
                "title": t.get("title"),
                "track_id": t.get("track_id") or t.get("id"),
                "stream": stream,
                "duration": t.get("duration"),
                "track_num": t.get("track_num"),
            })

        return {
            "ok": True,
            "title": data.get("title"),
            "url": data.get("bandcamp_url"),
            "art_id": data.get("art_id"),
            "artist": artist,
            "tracks": tracks,
            # genre tags (location tags dropped) and the full track count, streamable
            # or not — the UI's #tag chips and Single / EP / Album badge
            "tags": tralbum_tags(data.get("tags")),
            "n_tracks": len(ordered) or None,
            "release_date": data.get("release_date"),
            "year": release_year(data.get("release_date")),
        }
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        log.warning("api: tralbum_tracks(%s, %s) parse failed: %r",
                    band_id, tralbum_id, e)
        return {"ok": False, "error": str(e), "tracks": []}


def collection_summary(cookie: str | None = None) -> dict:
    """The logged-in fan's identity + lightweight collection summary.

    Requires a session `cookie`; without one Bandcamp returns a not-logged-in
    payload (no `fan_id`). Returns the parsed dict, or {"error": "..."} on
    failure.
    """
    # Short TTL: ownership changes the moment the user buys something.
    return _request(COLLECTION_SUMMARY_URL, method="GET", cookie=cookie,
                    cache_ttl=60)


def collection_items(fan_id: int, older_than_token: str | None = None,
                     count: int = 40, cookie: str | None = None,
                     cache_ttl: float = 0) -> dict:
    """A cursor-paginated page of a fan's collected (purchased/owned) items.

    Pass the previous page's `last_token` as `older_than_token` to page further
    back; the default sentinel "9999999999::a::" starts from the newest item.

    The token is opaque: pass `last_token` back verbatim and stop when
    `more_available` is falsy (see the module docstring).

    Returns the parsed dict (look for `items` and `last_token`/`more_available`),
    or {"error": "..."} on failure.
    """
    payload = {
        "fan_id": fan_id,
        "older_than_token": older_than_token or "9999999999::a::",
        "count": count,
    }
    return _request(COLLECTION_ITEMS_URL, method="POST", payload=payload, cookie=cookie,
                    cache_ttl=cache_ttl)


def wishlist_items(fan_id: int, older_than_token: str | None = None,
                   count: int = 40, cookie: str | None = None,
                   cache_ttl: float = 0) -> dict:
    """A cursor-paginated page of a fan's wishlist items.

    Same shape and pagination as collection_items().

    Tokens are opaque — pass `last_token` back verbatim (see collection_items).

    Returns the parsed dict, or {"error": "..."} on failure.
    """
    payload = {
        "fan_id": fan_id,
        "older_than_token": older_than_token or "9999999999::a::",
        "count": count,
    }
    return _request(WISHLIST_ITEMS_URL, method="POST", payload=payload, cookie=cookie,
                    cache_ttl=cache_ttl)


def tralbum_collectors(tralbum_type: str = "a", tralbum_id: int = 0,
                       count: int = 40, cookie: str | None = None) -> dict:
    """The fans who have collected (own) a given album/track.

    `tralbum_type` accepts "album"/"track" or "a"/"t" and is normalized to its
    first letter ("a"/"t", default "a"). These are the fans surfaced by the
    "supported by" thumbnails on a release page; we use them as the seed for
    collaborative-filtering recommendations (fans who own X also own Y).

    VALIDATED response:
        {"results": [ {"fan_id": int, "username": str, "name": str,
                       "url": str, "image_id": int, ...}, ... ]}

    Returns the parsed dict (defensive — `{}`/`{"error": "..."}` on failure).
    """
    tt = str(tralbum_type or "a").lower()[:1]
    if tt not in ("a", "t"):
        tt = "a"
    try:
        payload = {
            "tralbum_type": tt,
            "tralbum_id": int(tralbum_id),
            "count": int(count),
        }
    except (TypeError, ValueError):
        return {"error": f"bad tralbum_id/count: {tralbum_id!r}/{count!r}"}
    return _request(TRALBUM_COLLECTORS_URL, method="POST", payload=payload,
                    cookie=cookie, cache_ttl=TTL_COLLECTORS)


def following_bands(fan_id: int, token: str | None = None, count: int = 100,
                    cookie: str | None = None) -> dict:
    """A page of the artists/labels `fan_id` follows (`followeers` list)."""
    payload = {"fan_id": fan_id, "older_than_token": token or "9999999999:9999999999",
               "count": count}
    return _request(FOLLOWING_BANDS_URL, method="POST", payload=payload, cookie=cookie,
                    cache_ttl=TTL_FOLLOWING)


def following_fans(fan_id: int, token: str | None = None, count: int = 100,
                   cookie: str | None = None) -> dict:
    """A page of the fans `fan_id` follows (`followeers` list)."""
    payload = {"fan_id": fan_id, "older_than_token": token or "9999999999:9999999999",
               "count": count}
    return _request(FOLLOWING_FANS_URL, method="POST", payload=payload, cookie=cookie,
                    cache_ttl=TTL_FOLLOWING)


def all_following(fan_id: int, kind: str = "bands", cookie: str | None = None,
                  max_pages: int = 5) -> list[dict]:
    """Every followed band (or fan), walking the cursor up to `max_pages`."""
    fetch = following_bands if kind == "bands" else following_fans
    out: list[dict] = []
    token = None
    for _ in range(max_pages):
        resp = fetch(fan_id, token=token, cookie=cookie)
        rows = resp.get("followeers") if isinstance(resp, dict) else None
        if not isinstance(rows, list) or not rows:
            break
        out.extend(r for r in rows if isinstance(r, dict))
        if not resp.get("more_available"):
            break
        token = rows[-1].get("token")
        if not token:
            break
    return out


def fan_feed(fan_id: int, older_than: int | str | None = None,
             cookie: str | None = None) -> dict:
    """One page (~20 stories) of the logged-in fan's home feed."""
    payload = {"fan_id": fan_id, "older_than": str(older_than or 9999999999)}
    return _request(FAN_FEED_URL, method="POST", payload=payload, cookie=cookie,
                    form=True, cache_ttl=TTL_FAN_FEED)


def image_url(image_id, size: int = 42, art: bool = False) -> str | None:
    """CDN URL for a band/fan photo (bare id) or album art (`a` prefix)."""
    try:
        iid = int(image_id)
    except (TypeError, ValueError):
        return None
    if iid <= 0:
        return None
    return f"{IMG_BASE}{'a' if art else ''}{iid}_{size}.jpg"


def band_url(hints: dict | None) -> str:
    """Build a band's URL from `url_hints` ({subdomain, custom_domain})."""
    h = hints if isinstance(hints, dict) else {}
    if h.get("custom_domain"):
        return f"https://{h['custom_domain']}"
    if h.get("subdomain"):
        return f"https://{h['subdomain']}.bandcamp.com"
    return ""


# --------------------------------------------------------------------------- #
# Response normalizers (raw API shape -> frontend Track dicts)
# --------------------------------------------------------------------------- #
def _first(d: dict, *keys):
    """Return the first present, non-None value among `keys` in dict `d`."""
    if not isinstance(d, dict):
        return None
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def item_stream(it: dict, tracklists: dict | None) -> dict | None:
    """The playable featured track of a raw collection/wishlist item.

    VALIDATED (Dec 2026): `featured_track` is a bare track id; streams live in
    the response's `tracklists`, keyed "<tralbum_type><tralbum_id>" (e.g.
    "a51927773", "t486113382"), each a list of {id, title, artist, duration,
    file: {"mp3-128": url}}. Prefer the entry matching featured_track.
    Returns {"stream", "title", "duration"[, "track_id"]} or None.
    """
    if not isinstance(it, dict) or not isinstance(tracklists, dict):
        return None
    tt = str(_first(it, "tralbum_type", "item_type") or "a").lower()[:1]
    tid = _first(it, "tralbum_id", "item_id")
    tl = tracklists.get(f"{tt}{tid}") or tracklists.get(str(tid))
    if not isinstance(tl, list) or not tl:
        return None
    feat = it.get("featured_track")
    pick = next((t for t in tl if isinstance(t, dict) and t.get("id") == feat), None)
    for t in ([pick] if pick else []) + [t for t in tl if isinstance(t, dict)]:
        f = t.get("file") if isinstance(t.get("file"), dict) else {}
        url = f.get("mp3-128") or f.get("mp3-v0")
        if url:
            return {"stream": url, "title": t.get("title"), "duration": t.get("duration"),
                    **({"track_id": t["id"]} if t.get("id") else {})}
    return None


def collection_item_to_track(it: dict, tracklists: dict | None = None) -> dict | None:
    """One raw collection/wishlist item -> a frontend Track dict."""
    if not isinstance(it, dict):
        return None
    item_id = _first(it, "tralbum_id", "item_id")
    item_type = "t" if str(_first(it, "tralbum_type", "item_type") or "a").lower().startswith("t") else "a"
    title = _first(it, "item_title", "album_title", "title")
    st = item_stream(it, tracklists) or {}
    url = _first(it, "item_url", "url")
    return {
        "title": st.get("title") or it.get("featured_track_title") or title,
        "album": title,
        "artist": _first(it, "band_name", "artist"),
        "stream": st.get("stream"),
        "track_id": st.get("track_id"),
        "duration": st.get("duration") or it.get("featured_track_duration"),
        "releaseUrl": url,
        "artistUrl": _first(it, "band_url"),
        "art_id": _first(it, "item_art_id", "art_id"),
        "rel": {"url": url, "title": title},
        "item_id": item_id,
        "item_type": item_type,
        "band_id": _first(it, "band_id"),
        "genre_id": it.get("genre_id"),
        "n_tracks": 1 if item_type == "t" else None,   # albums: filled from the release page
        "label": it.get("label"),
        "why": it.get("why"),      # the fan's own note on this purchase, if any
        "year": release_year(it.get("release_date")),
    }


def collection_to_tracks(resp: dict) -> list[dict]:
    """Map a raw collection_items()/wishlist_items() response to Track dicts
    (see collection_item_to_track). Always returns a list; never raises."""
    if not isinstance(resp, dict) or not isinstance(resp.get("items"), list):
        return []
    tls = resp.get("tracklists") if isinstance(resp.get("tracklists"), dict) else {}
    out = []
    for it in resp["items"]:
        t = collection_item_to_track(it, tls)
        if t:
            # when the fan bought / wishlisted it (epoch secs) — powers the fan feed
            try:
                t["added"] = int(email.utils.parsedate_to_datetime(it.get("added") or it.get("purchased")).timestamp())
            except (TypeError, ValueError, IndexError, OverflowError):
                t["added"] = None
            out.append(t)
    return out


def search_results(query: str, types: str | None = None,
                   cookie: str | None = None) -> list[dict]:
    """Run search() and normalize autocomplete results to flat Track-ish dicts.

    Each returned dict is:

        {
          "kind":      "b"|"a"|"t"|"f"  (band/label, album, track, fan),
          "name":      result title / name,
          "band":      artist / band name,
          "url":       page URL,
          "art_id":    cover/image id (album/track/band art, else None),
          "item_id":   result id,
          "band_id":   owning band id (None for fans),
          "item_type": "a"|"t" when applicable, else the raw type,
          "stream":    mp3-128 preview (tracks, if present), else None,
        }

    RESPONSE-SHAPE ASSUMPTIONS / NEEDS LIVE VALIDATION:
      * search() (autocomplete_elastic) returns {"auto": {"results": [...]}}.
        We also defensively check a top-level "results" list.
      * Per-result type lives in "type" — Bandcamp uses single letters
        ("b" band, "a" album, "t" track, "f" fan) but has also used words
        ("band","album","track","fan"); we normalize both.
      * Name keys tried: "name"/"title". Band keys: "band_name"/"band".
      * Art id keys tried: "art_id"/"img_id"/"image_id".
      * A track stream URL is rarely in autocomplete; we look for "stream"
        and a nested file["mp3-128"] but expect it to usually be None — the
        caller can fetch the stream via tralbum_details when needed.
      * Junk/blank rows (no name AND no url) are skipped.

    Always returns a list (possibly empty); never raises.
    """
    data = search(query, types=types, cookie=cookie)
    if not isinstance(data, dict) or "error" in data:
        return []
    return _normalize_search(data)


def _normalize_search(data: dict) -> list[dict]:
    """The row normalizer behind search_results() (one parsed autocomplete response)."""

    results = None
    auto = data.get("auto")
    if isinstance(auto, dict) and isinstance(auto.get("results"), list):
        results = auto["results"]
    elif isinstance(data.get("results"), list):
        results = data["results"]
    if not isinstance(results, list):
        return []

    _kind_map = {"band": "b", "label": "b", "b": "b",
                 "album": "a", "a": "a",
                 "track": "t", "song": "t", "t": "t",
                 "fan": "f", "f": "f"}

    out: list[dict] = []
    for r in results:
        if not isinstance(r, dict):
            continue
        raw_type = str(_first(r, "type", "kind") or "").lower()
        kind = _kind_map.get(raw_type)
        if kind is None:
            # Unknown row type — skip rather than emit junk.
            continue

        name = _first(r, "name", "title")
        # Live shape: albums/tracks carry the page URL in "item_url_path";
        # bands/labels/fans use "item_url_root". "url" is null in practice.
        url = _first(r, "url", "item_url", "item_url_path", "item_url_root")
        if not name and not url:
            continue  # junk entry

        band = _first(r, "band_name", "band", "artist")
        album = _first(r, "album_name") if kind == "t" else None
        art_id = _first(r, "art_id", "img_id", "image_id")
        item_id = _first(r, "id", "item_id", "tralbum_id", "fan_id")
        # For a band/label/fan the entity id IS the result id; albums carry band_id.
        band_id = _first(r, "band_id") or (item_id if kind in ("b", "f") else None)

        # item_type only meaningful for albums/tracks.
        item_type = None
        if kind in ("a", "t"):
            item_type = kind

        stream = _first(r, "stream", "stream_url")
        if stream is None:
            f = r.get("file")
            if isinstance(f, dict):
                stream = f.get("mp3-128")

        out.append({
            "kind": kind,
            "name": name,
            "band": band,
            "url": url,
            "art_id": art_id,
            "item_id": item_id,
            "band_id": band_id,
            "item_type": item_type,
            "stream": stream,
            "album": album,
            # genre tags when the autocomplete row carries them (albums / tracks)
            "tags": (_norm_tags(r.get("tag_names"))[:6]
                     if kind in ("a", "t") and isinstance(r.get("tag_names"), list) else []),
        })
    return out


def _search_tags(data) -> list[dict]:
    """Tags / genres Bandcamp matched for the query (the response's "tag" and "genre"
    blocks): [{"name": display name, "tag": norm_name, "count": n}]."""
    out, seen = [], set()
    for k in ("genre", "tag"):
        block = data.get(k) if isinstance(data, dict) else None
        for m in (block.get("matches") if isinstance(block, dict) else None) or []:
            if not isinstance(m, dict):
                continue
            norm = str(m.get("norm_name") or "").strip()
            if not norm or norm in seen:
                continue
            seen.add(norm)
            name = " ".join(str(m.get("display_name") or norm.replace("-", " ")).split())
            out.append({"name": name, "tag": norm, "count": m.get("count") or 0})
    return out[:8]


def search_everything(query: str, cookie: str | None = None) -> dict:
    """Search ALL of Bandcamp for `query`: artists & labels, albums and tracks (track
    names), plus the matching tags/genres. Bandcamp's autocomplete caps an unfiltered
    query at a mixed ~50 (mostly albums), so each type is asked for separately (up to
    50 each), concurrently — the shared rate limiter still spaces the requests.

    Returns {"results": [...search_results rows...], "tags": [...]}; artists first
    (a name hit is usually what you typed), then tracks and albums interleaved in
    Bandcamp's own rank order, then a few fans. Never raises."""
    from concurrent.futures import ThreadPoolExecutor
    q = (query or "").strip()
    if not q:
        return {"results": [], "tags": []}
    filters = ["b", "t", "a", "f"]
    # "" (unfiltered) is only asked for its tag/genre matches — filtered queries omit them.
    import bandcamp_bot
    one = bandcamp_bot.carry_context(lambda f: search(q, types=f, limit=50, cookie=cookie))
    with ThreadPoolExecutor(max_workers=5) as ex:
        raw = dict(zip(filters + [""], ex.map(one, filters + [""])))
    tags = _search_tags(raw.get(""))
    rows = {}
    for f in filters:
        d = raw.get(f)
        if not isinstance(d, dict) or "error" in d:
            rows[f] = []
            continue
        # reuse the normalizer on this one response
        rows[f] = [r for r in _normalize_search(d) if r.get("kind") == f]
    seen: set = set()
    out: list[dict] = []

    def put(r):
        u = r.get("url") or f"{r.get('kind')}:{r.get('item_id')}"
        if u in seen:
            return
        seen.add(u)
        out.append(r)

    for r in rows["b"][:15]:
        put(r)
    t, a = rows["t"], rows["a"]
    for i in range(max(len(t), len(a))):
        if i < len(t):
            put(t[i])
        if i < len(a):
            put(a[i])
    for r in rows["f"][:5]:
        put(r)
    return {"results": out, "tags": tags}
