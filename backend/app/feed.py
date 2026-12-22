#!/usr/bin/env python3
"""
Collaborative-filtering recommendation engine for the user's "My Feed".

The idea, in plain terms: people who collected the same niche releases as you
tend to share your taste. So we (1) build a taste profile from your collection
*and* wishlist (wishlist = stronger intent), (2) pick a handful of your most
*telling* albums (the niche ones — broadly-owned megahits say little about
taste) as seeds, (3) find the fans who also collected them ("neighbors"),
weighting niche overlaps higher, (4) pull those neighbors' collections and score
every release they own that you don't, then (5) shrink single-fan flukes,
(6) demote compilations, and (7) rank + diversify (MMR-ish calibration), with
(8) a reproducible exploration tail so each rebuild feels fresh.

This is a pure, stdlib-only module (``math``, ``random``, ``sys``). It does all
its data fetching through the ``api`` client (Bandcamp's internal JSON
endpoints), which already has retries and an internal rate limiter — so we do
NOT add our own sleeps here, and we keep the sample sizes modest to stay polite
to the API. Total API call volume is on the order of ``2 + seeds + neighbors``.

Like the rest of the backend, ``build_feed`` is defensive: it never raises. On
any failure it returns ``{"ok": False, "error": "...", "tracks": []}`` and logs
the problem to stderr. Every field access on raw API items uses ``.get()``
because these undocumented payloads can omit fields or change shape without
notice.

``now`` is an explicit epoch-seconds PARAMETER (defaults to ``time.time()``)
so recency decay and the exploration RNG seed are deterministic and testable;
the server passes ``time.time()``.
"""

from __future__ import annotations

import email.utils
import math
import random
import re
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import api
import bandcamp_bot


# --------------------------------------------------------------------------
# Tunable constants (research-backed defaults; exposed as module-level params).
# --------------------------------------------------------------------------
C = 2_000_000               # global-fan scale constant for IDF-style popularity terms
COLD_START_K = 20           # theta = n_profile / (n_profile + K)
WISHLIST_GENRE_MULT = 1.5   # wishlist items weigh more in the genre profile
WISHLIST_SEED_MULT = 1.3    # wishlist seeds get an extra affinity boost
SEED_ACC_LO = 2             # seed must have at least this also_collected_count
SEED_ACC_HI = 8000          # ...and at most this (niche, not megahit)
GENRE_BOOST = 0.8           # gb = 1 + GENRE_BOOST * genreW[gid]
RECENCY_TAU_DAYS = 180.0    # exp(-age / (tau * 86400))
SHRINK_K = 3                # score *= cooccur / (cooccur + SHRINK_K)
COMPILATION_PENALTY = 0.4   # multiplicative demotion for VA/compilation/reissue
BAND_PENALTY = 0.6          # diversification: 0.6 ** (already-selected same band)
LABEL_PENALTY = 0.75        # diversification: 0.75 ** (already-selected same label)
#                             — stops one prolific label flooding the feed
GENRE_PENALTY = 0.85        # diversification: 0.85 ** (already-selected same genre)
EXPLORE_FRAC = 0.15         # fraction of `limit` reserved for the exploration tail
EXPLORE_POOL_MULT = 4       # exploration samples from ranks limit .. limit*MULT
SEED_RECENCY_HALF = 40      # collection index at which a seed's weight halves
#                             (recent purchases describe current taste best)
ENGAGE_SEEDS_MAX = 8        # in-app liked/downloaded/completed releases used as seeds
ENGAGE_SEED_ACC = 60        # assumed also_collected_count for in-app seeds (unknown)
FOLLOWED_FANS_MAX = 15      # fans the user follows on Bandcamp -> trusted neighbors
FOLLOWED_FAN_PRIOR = 0.6    # their affinity = 0.6 x the strongest organic neighbor
FOCUS_MIN_SHARE = 0.45      # auto genre focus kicks in when one genre has >=45%
FOCUS_OFF_PENALTY = 0.35    # candidates with a known genre outside the focus
FOCUS_UNKNOWN_PENALTY = 0.8 # ...and a mild nudge for genre-less ones
NEIGHBOR_PENALTY = 0.5      # diversification: 0.5 ** (picks already sourced
#                             solely from the same neighbor) — stops one fan's
#                             crate from taking over the feed

# --- In-app ENGAGEMENT personalization (plays/likes/downloads/skips) -----------
# Signals captured inside the app (see store.engagement()). They shift the genre
# profile toward what you actually listen to and boost artists you engage with —
# a download counts most (see store._EVENT_WEIGHTS).
ENGAGE_GENRE_MULT = 0.5     # engagement adds up to 0.5x the owned genre mass
ENGAGE_ARTIST_BOOST = 0.6   # per-artist affinity: score *= 1 + BOOST*clamp(-1..1)

# --- Signal (1): WISHLIST-OF-NEIGHBORS (intent) --------------------------------
WISHLIST_NEIGHBORS_MAX = 15  # only the top min(neighbors, 15) neighbors get a
#                              wishlist pass (caps extra calls at <=15)
WISHLIST_INTENT_MULT = 1.4   # a wishlist co-occurrence is worth 1.4x a collection
#                              co-occurrence (aspirational / forward-looking)
WISHLIST_INTENT_BONUS = 0.04 # small flat per-wishlist-neighbor bonus baked into
#                              the multiplier: 1 + BONUS * (#neighbors wishlisting)

# --- Signal (2): FREE / NAME-YOUR-PRICE bias ----------------------------------
FREE_BOOST_DEFAULT = 1.25    # default multiplier for free/NYP-likely candidates

# --- free_only REAL verification (against the release page) -------------------
# When free_only is True we do NOT trust the cheap _is_free_or_nyp heuristic as
# authority — it is built from a neighbor's collection-item price fields, which
# routinely mislabels PAID ($5/$8) albums as free. Instead we verify each
# candidate against its real release page via bandcamp_bot.release_free_status,
# in score order, until we have enough confirmed-free or hit a hard cap (to
# bound latency / HTTP volume — one GET per verification).
FREE_VERIFY_HARD_CAP = 15    # small taste-matched free sample only; the free
#                              top-up (genre discovery) fills the rest. Keeping
#                              this low avoids rate-limiting the top-up and keeps
#                              free-feed builds fast.

# --- Signal (3): LABEL / SCENE-GRAPH boost ------------------------------------
SCENE_BOOST_MAX = 0.5        # scene boost = 1 + SCENE_BOOST_MAX * min(1, strength)

# Broad DJ-set / mix / compilation marker set. Matched (case-insensitive) on the
# band_name OR title of a candidate. Adds DJ-set / mix / live-set / radio
# markers on top of the VA/reissue/best-of markers.
# Used two ways depending on `exclude_djsets`:
#   True  -> DROP these candidates entirely (and skip them as seeds).
#   False -> keep them but apply the soft COMPILATION_PENALTY (x0.4) demotion.
_DJSET_COMP_RE = re.compile(
    r"dj[\s\-_]?set"
    r"|dj[\s\-_]?mix"
    r"|\bva\b"
    r"|v/a"
    r"|various"
    r"|compilation"
    r"|mixtape"
    r"|mixed by"
    r"|continuous mix"
    r"|\bb2b\b"
    r"|live set"
    r"|boiler room"
    r"|essential mix"
    r"|fabric(live)?"
    r"|podcast"
    r"|radio show"
    r"|\bmix\s*\d"
    r"|\bvol\.?\s*\d"
    r"|anthology"
    r"|best of"
    r"|greatest hits"
    r"|reissue"
    r"|remaster",
    re.IGNORECASE,
)


def _is_djset_or_comp(band_name, title, album=None) -> bool:
    """True if band_name, title OR album looks like a DJ-set / mix / compilation.

    Defensive: tolerates None / non-string inputs and never raises (only str
    values reach the regex, which cannot fail on a str).
    """
    return any(isinstance(val, str) and _DJSET_COMP_RE.search(val)
               for val in (band_name, title, album))


def _log(msg: str) -> None:
    """Progress / failure logging to stderr (quiet for the user, debuggable for us)."""
    print(f"[feed] {msg}", file=sys.stderr)


# --------------------------------------------------------------------------
# Shared helpers (also used by dig.py)
# --------------------------------------------------------------------------
# Bounded fan-out for independent read-only API calls. The process-wide rate
# limiter in bandcamp_bot still spaces requests out; a small pool merely lets
# their network round-trips overlap instead of being paid one after another.
MAX_WORKERS = 4


def _pmap(fn, items, workers: int = MAX_WORKERS, label: str = "task") -> list:
    """Run ``fn(item)`` for each item on a small thread pool.

    Returns results in INPUT order (so downstream scoring stays deterministic).
    A task that raises is logged and yields None — one failure never takes the
    rest down.
    """
    items = list(items)
    if not items:
        return []

    def _safe(item):
        try:
            return fn(item)
        except Exception as e:  # noqa: BLE001 — per-task isolation, logged
            _log(f"{label} failed for {item!r}: {type(e).__name__}: {e}")
            return None

    if workers <= 1 or len(items) == 1:
        return [_safe(it) for it in items]
    # carry_context: workers keep the caller's background priority + NetMeter cause
    with ThreadPoolExecutor(max_workers=min(workers, len(items)),
                            thread_name_prefix=f"bc-{label}") as ex:
        return list(ex.map(bandcamp_bot.carry_context(_safe), items))


def _background(fn, label: str = "task"):
    """Start ``fn()`` on a daemon thread; returns ``join()`` -> its result
    (None if it raised — logged). For a sequential chain of calls that can
    overlap with other work instead of blocking it."""
    box: dict = {}

    def run():
        try:
            box["v"] = fn()
        except Exception as e:  # noqa: BLE001 — isolated, logged
            _log(f"{label} failed: {type(e).__name__}: {e}")

    t = threading.Thread(target=bandcamp_bot.carry_context(run), name=f"bc-{label}", daemon=True)
    t.start()

    def join():
        t.join()
        return box.get("v")
    return join


def _norm_url(url) -> str | None:
    """Canonical form of a release URL for dedupe/exclusion matching:
    scheme-less, lowercase host, no query/fragment, no trailing slash.
    "https://X.bandcamp.com/album/y/?from=z" == "http://x.bandcamp.com/album/y".
    """
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        p = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    host = (p.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (p.path or "").rstrip("/")
    if not host:  # not an absolute URL — compare the raw string
        return url.strip().rstrip("/").lower()
    return f"{host}{path}"


def _tralbum_key(item_type, item_id):
    """(type-letter, int id) — album and track ids live in separate namespaces,
    so an album 123 and a track 123 must not collide. None if no usable id."""
    iid = _as_int(item_id)
    if iid is None:
        return None
    return ("t" if str(item_type or "a").lower().startswith("t") else "a", iid)


def _as_int(value, default=None):
    """Coerce a possibly-missing / string-y numeric field to int, defensively."""
    try:
        if value is None:
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default=None):
    """Coerce a possibly-missing / string-y numeric field to float, defensively."""
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_ts(value):
    """Epoch seconds from an int-ish value or a Bandcamp date string such as
    "11 Dec 2026 18:53:37 GMT" (collection items' `added`). None if unknown."""
    if value is None:
        return None
    n = _as_float(value, None)
    if n is not None:
        return n
    try:
        return email.utils.parsedate_to_datetime(str(value)).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _is_free_or_nyp(item: dict) -> bool:
    """Best-effort heuristic: does this raw item look free / name-your-price?

    We have no /api/free_check call here (kept cheap), so we infer from fields
    already present on the collection/wishlist item:

      * ``is_set_price`` is False AND ``is_purchasable`` is True
        -> a purchasable item with no fixed price == name-your-price (NYP),
        which on Bandcamp can be paid as little as $0; OR
      * ``price`` in (0, 0.0, None) AND ``has_digital_download`` is True
        -> an explicitly zero / unset price with a downloadable digital good.

    Defensive: tolerates missing fields / odd types and never raises.
    """
    # NOTE (Dec 2026): `is_set_price` is False on almost every release now
    # ("pay more if you like"), so it no longer signals name-your-price; only
    # an explicit $0 price counts.
    if not isinstance(item, dict):
        return False
    return _as_float(item.get("price"), None) == 0.0


# --------------------------------------------------------------------------
# TASTE SEEDS — in-app likes + playlist tracks (contract C5)
# --------------------------------------------------------------------------
# Likes (server STATE["collection"]) and playlist tracks (STATE["playlists"])
# are turned into weighted seeds. A seed with a Bandcamp id is mined like a
# collection item (its collectors become neighbors); every seed — with or
# without an id — also feeds a lightweight TASTE PROFILE (artists, release
# pages ~ labels, tags, genres) that boosts candidates sharing those traits.
SEED_MODES = ("all", "likes", "playlist")
LIKE_SEED_BASE = 1.0          # a like is a deliberate "more like this"
PLAYLIST_SEED_BASE = 0.8      # a playlist add is curation (a bit weaker in "all")
SEED_HALFLIFE_DAYS = 60.0     # like/playlist recency: weight halves every 60 days
SEED_RANK_HALF = 30           # ...or every 30 positions back when no timestamp
SEED_DECAY_FLOOR = 0.2        # old seeds never fully vanish
SEED_DUP_CAP = 2.5            # same release liked + in 3 playlists: capped weight
TASTE_SEEDS_ALL = 8           # likes/playlist seeds mined in seed=all
TASTE_SEEDS_FOCUSED = 16      # ...and in seed=likes / seed=playlist
ARTIST_TASTE_STEP = 0.25      # +25% per liked/playlisted release by this artist
ARTIST_TASTE_MAX = 0.75       #   (capped: 3+ items -> x1.75)
PAGE_TASTE_STEP = 0.2         # release page (label / artist subdomain) recurring
PAGE_TASTE_MAX = 0.5          #   across >= 2 seeds: +20% each, capped x1.5
TAG_TASTE_BOOST = 0.4         # x(1 + 0.4 * tag affinity in [0, 1])
OVERLAP_BONUS = 0.35          # neighbor who co-owns k seeds: aff x(1 + .35*(k-1))
OVERLAP_MAX_SEEDS = 4         #   (k capped at 4)
FAN_SIZE_SPAN_REF_DAYS = 365  # collection-size estimate: a full page bought in
FAN_SIZE_MAX_MULT = 30        #   N days ~ (365/N) pages a year, capped x30
SKIP_PENALTY = 0.8            # x0.8 per (recency-decayed) quick skip of an artist
SKIP_PENALTY_MAX = 3          #   at most 3 steps (x0.51)
FRESH_DAYS = 90               # releases younger than this get a freshness boost
FRESH_BOOST = 0.3             #   up to x1.3, fading linearly with age
MAX_PER_ARTIST = 2            # hard diversity caps in the final list
MAX_PER_LABEL = 3
INTERLEAVE_WINDOW = 8         # look-ahead when avoiding back-to-back same artist/seed
BUILD_BUDGET_S = 15.0         # fetches that would START after this are skipped


def _host(url) -> str | None:
    """Lowercased host of a release URL ("label.bandcamp.com"): on Bandcamp
    the page a release lives on is its artist's or its label's, so a host that
    recurs across seeds is a scene/label signal."""
    nu = _norm_url(url)
    if not nu:
        return None
    host = nu.split("/", 1)[0]
    return host if "." in host else None


def _page_name(host) -> str:
    """Human name for a release host: "ghostly.bandcamp.com" -> "ghostly"."""
    if not isinstance(host, str):
        return ""
    return host[:-len(".bandcamp.com")] if host.endswith(".bandcamp.com") else host


def _clean_tags(tags) -> list:
    if isinstance(tags, str):
        tags = tags.split(",")
    if not isinstance(tags, (list, tuple)):
        return []
    out = []
    for t in tags[:12]:
        if isinstance(t, dict):
            t = t.get("name") or t.get("norm_name")
        if isinstance(t, str) and t.strip():
            out.append(t.strip().lower().replace(" ", "-"))
    return out


def _seed_from_track(t: dict, source: str, base: float, decay: float,
                     playlist=None) -> dict | None:
    """One normalized seed from a like / playlist track dict (defensive)."""
    if not isinstance(t, dict):
        return None
    url = t.get("releaseUrl") or t.get("url") or ""
    url = url if isinstance(url, str) else ""
    artist = t.get("artist") or t.get("band_name") or ""
    artist = artist.strip() if isinstance(artist, str) else ""
    iid = _as_int(t.get("item_id"))
    itype = str(t.get("item_type") or "a")
    if not (url or artist or iid):
        return None
    return {
        "key": _tralbum_key(itype, iid) if iid else None,
        "item_id": iid, "item_type": "t" if itype.lower().startswith("t") else "a",
        "band_id": _as_int(t.get("band_id")),
        "artist": artist, "artist_l": artist.lower(),
        "host": _host(url), "url": url, "nurl": _norm_url(url),
        "genre_id": _as_int(t.get("genre_id")),
        "tags": _clean_tags(t.get("tags")),
        "weight": base * decay, "source": source, "playlist": playlist,
    }


def _decays(items: list, now: float) -> list:
    """Recency weight per item of an append-ordered list (oldest first):
    from its ``added_at``/``added`` timestamp when known, else from its
    position counted back from the newest entry.

    Legacy rows (stored before ``added_at`` existed) sit BEFORE every
    timestamped row, so an untimestamped item is never weighted as fresher
    than the oldest timestamped item that follows it (otherwise 100 old likes
    followed by 5 new ones would all look a few days old)."""
    n = len(items)
    out = [0.0] * n
    ceiling = 1.0            # decay of the nearest later timestamped item
    for i in range(n - 1, -1, -1):
        t = items[i]
        ts = _parse_ts(t.get("added_at") or t.get("added")) if isinstance(t, dict) else None
        if ts is not None and ts > 1e11:          # epoch milliseconds (JS Date.now())
            ts /= 1000.0
        if ts is not None and math.isfinite(ts) and ts > 0:
            d = 0.5 ** (max(0.0, now - ts) / (SEED_HALFLIFE_DAYS * 86400.0))
            ceiling = min(ceiling, d)
        else:
            d = min(ceiling, 0.5 ** ((n - 1 - i) / SEED_RANK_HALF))
        out[i] = max(SEED_DECAY_FLOOR, d)
    return out


def taste_seeds(likes=None, playlists=None, mode: str = "all",
                playlist_id=None, now: float | None = None) -> list:
    """Weighted seeds from in-app likes and playlist tracks.

    mode "likes": likes only; "playlist": only the playlist whose ``id``
    equals ``playlist_id`` (compared as strings); anything else ("all"): likes
    + every playlist. Duplicate releases merge (weights add, capped at
    SEED_DUP_CAP; a like wins the source label). Never raises; returns the
    seeds sorted by weight (desc).
    """
    now = _as_float(now, None) or time.time()
    raw: list = []
    if mode in ("all", "likes"):
        lk = [t for t in (likes or []) if isinstance(t, dict)] \
            if isinstance(likes, list) else []
        for t, d in zip(lk, _decays(lk, now)):
            raw.append(_seed_from_track(t, "like", LIKE_SEED_BASE, d))
    if mode in ("all", "playlist"):
        base = 1.0 if mode == "playlist" else PLAYLIST_SEED_BASE
        for p in (playlists if isinstance(playlists, list) else []):
            if not isinstance(p, dict):
                continue
            if mode == "playlist" and str(p.get("id")) != str(playlist_id):
                continue
            its = p.get("items")
            its = [t for t in its if isinstance(t, dict)] if isinstance(its, list) else []
            name = p.get("name") if isinstance(p.get("name"), str) else None
            for t, d in zip(its, _decays(its, now)):
                raw.append(_seed_from_track(t, "playlist", base, d, playlist=name))
    merged: dict = {}
    for s in raw:
        if s is None:
            continue
        mk = s["key"] or s["nurl"] or ("artist", s["artist_l"])
        cur = merged.get(mk)
        if cur is None:
            merged[mk] = s
            continue
        cur["weight"] = min(SEED_DUP_CAP, cur["weight"] + s["weight"])
        if s["source"] == "like" and cur["source"] != "like":
            cur["source"], cur["playlist"] = "like", None
        for f in ("key", "item_id", "band_id", "genre_id", "host", "url", "nurl"):
            if cur.get(f) is None and s.get(f) is not None:
                cur[f] = s[f]
        if not cur["artist"] and s["artist"]:
            cur["artist"], cur["artist_l"] = s["artist"], s["artist_l"]
        cur["tags"] = list(dict.fromkeys(cur["tags"] + s["tags"]))[:12]
    return sorted(merged.values(), key=lambda s: s["weight"], reverse=True)


def pick_seeds(seeds: list, n: int) -> list:
    """Up to ``n`` mineable seeds (those with a Bandcamp id), strongest first
    but one per artist before any artist gets a second — so a playlist with
    ten tracks by one act doesn't spend the whole lookup budget on it."""
    usable = [s for s in seeds if isinstance(s, dict) and s.get("key")]
    first, rest, seen = [], [], set()
    for s in usable:
        a = s.get("artist_l") or ("id", s.get("band_id") or s["key"])
        (rest if a in seen else first).append(s)
        seen.add(a)
    return (first + rest)[:max(0, n)]


def seed_digest(seeds: list) -> str:
    """Short stable fingerprint of a seed set (for cache keys).

    Built from seed IDENTITY (release + source + playlist), not from the
    time-decayed weights: those drift continuously with ``now``, and with many
    timestamped seeds some weight would cross a rounding boundary every few
    minutes, minting a new cache key (= a 15 s rebuild) on almost every open.
    A like / unlike / playlist add / removal still changes the digest."""
    import hashlib
    parts = sorted(
        f"{s.get('nurl') or s.get('key') or s.get('artist_l')}:{s.get('source')}"
        f":{s.get('playlist') or ''}"
        for s in seeds if isinstance(s, dict))
    return hashlib.sha1("|".join(parts).encode("utf-8", "replace")).hexdigest()[:10]


def taste_profile(seeds: list, eng_tags=None) -> dict:
    """Artist / release-page / tag / genre affinities from taste seeds.

    ``artist_n`` / ``host_n`` count DISTINCT seed releases per artist / page
    (co-occurrence across several liked/playlisted items is what matters).
    ``tag`` is normalized so the strongest tag is 1.0; positive in-app tag
    engagement (``eng_tags``) is folded in at half weight.
    """
    prof = {"artist": {}, "artist_n": {}, "artist_name": {}, "artist_liked": set(),
            "host_n": {}, "tag": {}, "genre": {}}
    for s in seeds or []:
        if not isinstance(s, dict):
            continue
        w = _as_float(s.get("weight"), 0.0) or 0.0
        a = s.get("artist_l")
        if a:
            prof["artist"][a] = prof["artist"].get(a, 0.0) + w
            prof["artist_n"][a] = prof["artist_n"].get(a, 0) + 1
            prof["artist_name"].setdefault(a, s.get("artist") or a)
            if s.get("source") == "like":
                prof["artist_liked"].add(a)
        h = s.get("host")
        if h:
            prof["host_n"][h] = prof["host_n"].get(h, 0) + 1
        tags = list(s.get("tags") or [])
        gid = s.get("genre_id")
        if gid is not None:
            prof["genre"][gid] = prof["genre"].get(gid, 0.0) + w
            gt = getattr(api, "GENRE_ID_TO_TAG", {}).get(gid)
            if gt:
                tags.append(gt)
        for tg in set(tags):
            prof["tag"][tg] = prof["tag"].get(tg, 0.0) + w
    if isinstance(eng_tags, dict) and prof["tag"]:
        top = max(prof["tag"].values())
        epos = {k.strip().lower(): v for k, v in eng_tags.items()
                if isinstance(k, str) and (_as_float(v, 0.0) or 0.0) > 0}
        emax = max(epos.values(), default=0.0)
        for k, v in epos.items():
            prof["tag"][k] = prof["tag"].get(k, 0.0) + 0.5 * top * v / emax
    tmax = max(prof["tag"].values(), default=0.0)
    if tmax > 0:
        prof["tag"] = {k: v / tmax for k, v in prof["tag"].items()}
    return prof


def taste_multiplier(entry: dict, prof: dict):
    """(multiplier >= 1, hint) for a candidate against a taste profile.

    * artist co-occurrence: +ARTIST_TASTE_STEP per seed release by the same
      artist (capped), and a release page (label) that recurs across >= 2
      seeds: +PAGE_TASTE_STEP each (capped) — the larger of the two applies
      (a self-released artist's page would otherwise count twice);
    * tag affinity: x(1 + TAG_TASTE_BOOST * best matching tag weight).
    ``hint`` is ("artist", name, n, liked?) / ("page", name, n) / ("tag", tag, w) /
    None — used for the ``why`` text.
    """
    if not prof:
        return 1.0, None
    a = entry.get("artist")
    a = a.strip().lower() if isinstance(a, str) else ""
    n_a = prof.get("artist_n", {}).get(a, 0) if a else 0
    artist_b = min(ARTIST_TASTE_MAX, ARTIST_TASTE_STEP * n_a) if n_a else 0.0
    h = _host(entry.get("releaseUrl"))
    n_h = prof.get("host_n", {}).get(h, 0) if h else 0
    page_b = min(PAGE_TASTE_MAX, PAGE_TASTE_STEP * n_h) if n_h >= 2 else 0.0
    hint = None
    if artist_b >= page_b and artist_b > 0:
        hint = ("artist", prof.get("artist_name", {}).get(a) or entry.get("artist"), n_a,
                a in prof.get("artist_liked", ()))
    elif page_b > 0:
        hint = ("page", _page_name(h), n_h)
    mult = 1.0 + max(artist_b, page_b)
    tags = _clean_tags(entry.get("tags"))
    gt = getattr(api, "GENRE_ID_TO_TAG", {}).get(entry.get("genre_id"))
    if gt:
        tags.append(gt)
    tw = prof.get("tag", {})
    best_t, best_w = None, 0.0
    for t in tags:
        if tw.get(t, 0.0) > best_w:
            best_t, best_w = t, tw[t]
    if best_w > 0:
        mult *= 1.0 + TAG_TASTE_BOOST * min(1.0, best_w)
        if hint is None and best_w >= 0.5:
            hint = ("tag", best_t, best_w)
    return mult, hint


def fan_size_estimate(resp, items) -> float:
    """Rough size of a fan's collection from one page: an explicit count when
    the payload carries one, else page length scaled by how fast the page was
    bought (a page that spans 10 days belongs to a mega-collector; one that
    spans two years to a selective fan)."""
    if isinstance(resp, dict):
        for k in ("collection_count", "item_count", "total_count", "total_items"):
            v = _as_int(resp.get(k))
            if v and v > 0:
                return float(v)
    n = len(items) if isinstance(items, list) else 0
    if not n or not (isinstance(resp, dict) and resp.get("more_available")):
        return float(n)
    stamps = [t for t in (_parse_ts(it.get("added") or it.get("purchased"))
                          for it in items if isinstance(it, dict)) if t]
    if len(stamps) < 2:
        return float(n) * 3
    span_days = max(1.0, (max(stamps) - min(stamps)) / 86400.0)
    mult = max(1.0, min(FAN_SIZE_MAX_MULT, FAN_SIZE_SPAN_REF_DAYS / span_days))
    return float(n) * mult


def freshness_mult(item: dict, now: float) -> float:
    """x(1 + FRESH_BOOST * (1 - age/FRESH_DAYS)) for releases younger than
    FRESH_DAYS (by ``release_date`` when the payload has one); else 1."""
    if not isinstance(item, dict):
        return 1.0
    ts = _parse_ts(item.get("release_date"))
    if ts is None:
        return 1.0
    age = (now - ts) / 86400.0
    if age < -30 or age >= FRESH_DAYS:   # far-future dates are junk
        return 1.0
    return 1.0 + FRESH_BOOST * (1.0 - max(0.0, age) / FRESH_DAYS)


def _seed_phrase(meta: dict) -> str | None:
    """'Because you liked X'-style phrase for one seed's metadata."""
    if not isinstance(meta, dict):
        return None
    a = meta.get("artist") or None
    src = meta.get("source")
    if src == "like":
        return f"Because you liked {a}" if a else "Because of a track you liked"
    if src == "playlist":
        pl = meta.get("playlist")
        who = f"Fans of {a}" if a else "Fans of a track"
        return f"{who} in “{pl}” also bought this" if pl else f"{who} in your playlists also bought this"
    if src == "wishlist":
        return f"Fans of {a} (on your wishlist) also bought this" if a else None
    if src == "engaged":
        return f"Because you've been playing {a}" if a else None
    if src == "collection":
        return f"Fans of {a} in your collection also bought this" if a else None
    return None


def why_for(entry: dict, seed_meta: dict, hint=None) -> str | None:
    """Short human reason for a pick. Taste hints about the candidate itself
    (an artist you keep liking, a label page recurring in your picks) win;
    otherwise name the seed(s) whose fans led here."""
    if hint and hint[0] == "artist" and hint[1]:
        return (f"New from {hint[1]} — you picked {hint[2]} of theirs"
                if hint[2] >= 2 else
                f"More from {hint[1]}, whom you liked" if len(hint) > 3 and hint[3] else
                f"More from {hint[1]}, from your playlists")
    if hint and hint[0] == "page" and hint[1]:
        return f"On {hint[1]}, home to {hint[2]} of your picks"
    votes = entry.get("seed_votes") or {}
    top = sorted(votes.items(), key=lambda kv: kv[1], reverse=True)
    names = []
    for sk, _v in top:
        a = (seed_meta.get(sk) or {}).get("artist")
        if a and a not in names:
            names.append(a)
        if len(names) == 2:
            break
    if top:
        first = seed_meta.get(top[0][0]) or {}
        if len(names) == 2 and first.get("source") in ("like", "playlist", None):
            return f"Fans of {names[0]} and {names[1]} also bought this"
        phrase = _seed_phrase(first)
        if phrase:
            return phrase
        if len(names) == 2:
            return f"Fans of {names[0]} and {names[1]} also bought this"
    if hint and hint[0] == "tag" and hint[1]:
        return f"Matches your {str(hint[1]).replace('-', ' ')} picks"
    return None


def interleave(tracks: list, window: int = INTERLEAVE_WINDOW) -> list:
    """Reorder so the same artist never plays back to back and no driving
    seed gets more than two picks in a row: greedily take the first of the
    next ``window`` items that breaks the run; fall back to rank order.
    Stable otherwise (a list that already alternates is unchanged)."""
    rest = list(tracks)
    out: list = []

    def ident(t):
        a = t.get("band_id") or (t.get("artist") or "").strip().lower() or None
        return a, t.get("_seed")

    def ok(t, strict_seed=True):
        a, s = ident(t)
        pa, ps = ident(out[-1])
        if pa is not None and a == pa:
            return False
        if strict_seed and s is not None and len(out) >= 2 and \
                ps == s and ident(out[-2])[1] == s:
            return False
        return True

    while rest:
        pick = 0
        if out:
            cands = rest[:window]
            pick = next((i for i, t in enumerate(cands) if ok(t)),
                        next((i for i, t in enumerate(cands) if ok(t, False)), 0))
        out.append(rest.pop(pick))
    return out


def build_feed(
    cookie: str | None,
    fan_id,
    limit: int = 60,
    seeds: int = 12,
    neighbors: int = 30,
    per_neighbor: int = 60,
    now: float | None = None,
    exclude_djsets: bool = True,
    use_wishlist: bool = True,
    free_boost: float = FREE_BOOST_DEFAULT,
    free_only: bool = False,
    use_scene_graph: bool = True,
    feed_genres=None,
    engagement=None,
    exclusions=None,
    played=None,
    focus="auto",
    taste=None,
    seed_mode: str = "all",
    liked_urls=None,
    budget_s: float | None = BUILD_BUDGET_S,
) -> dict:
    """
    Build a collaborative-filtering "My Feed" for the given fan.

    Contract C5 additions:
        taste         Seeds from in-app likes / playlists (``taste_seeds()``).
                      Those with a Bandcamp id are mined for neighbors; all of
                      them shape the taste profile (artist / label-page /
                      tag co-occurrence boosts — see ``taste_multiplier``).
        seed_mode     "all" (collection + wishlist + engagement + taste),
                      "likes" / "playlist" (ONLY the taste seeds drive the
                      neighbors and the genre profile; the collection is still
                      read so owned releases are never recommended). With no
                      mineable taste seed in a focused mode the result is
                      ``{"ok": True, "tracks": [], "empty_reason": ...}``.
        liked_urls    Release URLs the user already liked — never recommended.
        budget_s      Wall-clock budget: network fetches that would START
                      after it are skipped (logged, ``stats.budget_hit``).
    Every track also carries ``why`` (a short human reason naming the seed or
    taste trait behind it) next to the older ``reason``.

    Parameters
        cookie        Bandcamp auth cookie (passed through to `api`).
        fan_id        The fan to recommend for.
        limit         Number of tracks to return (default 60).
        seeds         Number of niche-first seed albums (default 12).
        neighbors     Number of top neighbor fans to mine (default 30).
        per_neighbor  Collection page size pulled per neighbor (default 60).
        now           Epoch seconds for recency decay + RNG seed (default
                      time.time()). Passing it keeps a build deterministic.
        exclude_djsets When True (default), DJ-sets / mixes / compilations
                      (see ``_is_djset_or_comp``) are DROPPED entirely — they
                      are skipped as seeds and never added as candidates. When
                      False they are kept but soft-demoted (x0.4) so they can
                      still surface, just lower.
        use_wishlist  When True (default), ALSO pull the wishlists of the top
                      min(neighbors, 15) neighbors and fold those co-occurrences
                      in as a forward-looking *intent* signal (see signal 1
                      below). Adds <=15 API calls. When False, only neighbor
                      collections are mined (original behaviour).
        free_boost    Multiplier (default 1.25) applied to candidates that look
                      free / name-your-price by ``_is_free_or_nyp`` (signal 2).
                      No extra network calls. Set to 1.0 to disable. When
                      ``free_only`` is True this multiplier is irrelevant (every
                      kept candidate is already free) and is skipped.
        free_only     When True, HARD-FILTER candidates to genuinely free /
                      name-your-price releases only — but VERIFIED against the
                      authoritative release page, NOT the unreliable
                      ``_is_free_or_nyp`` heuristic (which mislabels paid albums
                      as free). After scoring, candidates are sorted by score
                      desc and verified in that order via
                      ``bandcamp_bot.release_free_status(releaseUrl)``; a
                      candidate is kept iff that call's ``free`` is True (its
                      verified price/currency are also stamped onto the entry so
                      the UI can show them). Verification stops once
                      ``min(limit*2, limit+30)`` confirmed-free candidates are
                      collected OR ``FREE_VERIFY_HARD_CAP`` (=80) verifications
                      have run, whichever first. Each lookup is cached by
                      releaseUrl and wrapped in try/except (a failed page is
                      treated as not-free and skipped, never raised).
                      Diversification/exploration then run on the
                      confirmed-free subset, and the ``free_boost`` step is
                      skipped. ``_is_free_or_nyp`` survives only as an optional
                      pre-sort hint. When False (default), all releases are kept
                      and free ones are merely boosted by ``free_boost``.
        use_scene_graph When True (default), apply a mild "scene boost" to
                      candidates on labels/bands the user already supports or
                      that recur across kindred neighbors (signal 3). No extra
                      network calls. Set False to disable.
        feed_genres   Optional list of discover tag slugs to drive the free
                      top-up (capped at 6). When falsy (default), the fan's top
                      genres are auto-derived from taste weights (existing
                      behavior).
        focus         Genre focus. "auto" (default): if one Bandcamp genre holds
                      >= FOCUS_MIN_SHARE of the taste profile, candidates whose
                      known genre lies outside it are demoted (x0.35) so e.g. an
                      electronic digger isn't served indie rock. "off": no
                      focus. A list of genre ids: focus on exactly those.

    Seeds also include releases liked / downloaded / completed IN THE APP
    (engagement["seeds"]), and fans the user follows on Bandcamp join the
    neighbor set as trusted neighbors.

    Three research-backed signals layered on the CF core (all multiplicative,
    applied per-candidate BEFORE diversification/exploration):

      (1) WISHLIST-OF-NEIGHBORS (intent): a co-occurrence found in a neighbor's
          *wishlist* counts WISHLIST_INTENT_MULT (=1.4) x a collection one, plus
          a flat intent bonus 1 + WISHLIST_INTENT_BONUS (=0.04) * (#neighbors who
          wishlist it). When wishlist neighbors dominate the cooccurrence the
          ``reason`` says "On N kindred wishlists".
      (2) FREE / NYP bias: score *= free_boost (=1.25) when ``_is_free_or_nyp``.
      (3) LABEL / SCENE-GRAPH: score *= 1 + SCENE_BOOST_MAX (=0.5) * min(1,
          strength), where strength rewards labels/bands the user already owns/
          wishlists and labels recurring across the mined neighbors.

    Returns
        {"ok": True,
         "tracks": [ {title, artist, releaseUrl, art_id, band_id, item_id,
                      item_type, genre_id, stream, score, cooccur, reason}, ... ],
         "stats": {"seeds": <#used>, "neighbors": <#used>, "candidates": <total>}}
    or, on any failure (never raises):
        {"ok": False, "error": "<message>", "tracks": []}
    """
    try:
        if now is None:
            now = time.time()
        now = _as_float(now, time.time())
        seed_mode = seed_mode if seed_mode in SEED_MODES else "all"
        focused = seed_mode != "all"
        taste = [s for s in taste if isinstance(s, dict)] if isinstance(taste, list) else []
        t_start = time.monotonic()
        budget_hit = [0]

        def _in_budget(fn):
            """Wrap a fetch so it is skipped (None) once the budget is spent."""
            if not budget_s or budget_s <= 0:
                return fn

            def run(x):
                if time.monotonic() - t_start > budget_s:
                    budget_hit[0] += 1
                    return None
                return fn(x)
            return run

        try:
            fan_id_int = int(fan_id)
        except (TypeError, ValueError):
            fan_id_int = fan_id  # keep for comparison even if non-int

        # In-app engagement + user exclusions (dislikes). Both optional; when
        # absent the pipeline behaves exactly as before.
        engagement = engagement if isinstance(engagement, dict) else {}

        def _num_map(d):
            """{key: float} from a possibly-dirty mapping (drops non-numerics)."""
            if not isinstance(d, dict):
                return {}
            out = {}
            for k, v in d.items():
                fv = _as_float(v)
                if fv is not None and math.isfinite(fv):
                    out[k] = fv
            return out

        eng_genre = _num_map(engagement.get("genre"))
        eng_artist = _num_map(engagement.get("artist"))
        # Normalize artist affinity by its largest magnitude so the boost is a
        # bounded multiplier regardless of how many events exist.
        eng_art_norm = max((abs(v) for v in eng_artist.values()), default=0.0) or 1.0
        # Releases the user has already heard — never surface them again, so the
        # feed keeps offering fresh tracks (avoid hearing the same track twice).
        # URLs are canonicalized so ?from= / trailing-slash / http variants match.
        played_urls: set = {u for u in map(_norm_url, played or []) if u}
        # Already-liked releases are known — never surface them as "new".
        played_urls |= {u for u in map(_norm_url, liked_urls or []) if u}
        played_urls |= {s["nurl"] for s in taste if s.get("nurl")}
        # Quick skips (recency-decayed count per artist) -> soft demotion.
        eng_skip = _num_map(engagement.get("skip"))
        excl_urls: set = set()
        excl_names: set = set()
        excl_artist_urls: set = set()

        def _artist_url_excluded(url) -> bool:
            u = url.lower() if isinstance(url, str) else ""
            return bool(u) and any(m in u for m in excl_artist_urls)

        for e in (exclusions or []):
            match = e.get("match") if isinstance(e, dict) else None
            match = match.strip() if isinstance(match, str) else ""
            if not match:
                continue
            if e.get("kind") == "release":
                nu = _norm_url(match)
                if nu:
                    excl_urls.add(nu)
            else:  # artist by name (or label/band URL) — match on lowercased name
                excl_names.add(match.lower())
                # An artist excluded by its band/label URL (what the UI stores
                # when you dislike from an artist link) must also match the
                # candidate's band URL — like server._excluded_track does.
                if "/" in match or "." in match:
                    excl_artist_urls.add(match.lower())

        # ------------------------------------------------------------------
        # 1) PROFILE — one page each of the user's collection + wishlist.
        #    Track which list each item came from (wishlist = stronger intent).
        # ------------------------------------------------------------------
        owned: set = set()
        owned_more = None           # join() -> tralbum ids from older collection pages
        genre_w_raw: dict = {}      # genre_id -> weighted count
        genre_w_total = 0.0
        # seed candidates: (item, is_wishlist) for ALBUM items in the acc window
        seed_pool: list = []
        # Signal (3) scene graph: labels / bands the user already supports.
        user_labels: set = set()
        user_bands: set = set()

        # OWNED-set pagination: pull a few EXTRA pages of the collection (only)
        # SOLELY to populate `owned`, so users with big collections don't get
        # old purchases re-recommended. Bounded (won't fetch the whole crate).
        OWNED_EXTRA_PAGES = 3       # extra collection pages beyond the first
        OWNED_PAGE_COUNT = 80       # items per owned-only page

        def _owned_pages(resp) -> set:
            ids: set = set()
            token = resp.get("last_token")
            pages = 0
            while (
                token
                and pages < OWNED_EXTRA_PAGES
                and resp.get("more_available") is not False
            ):
                pages += 1
                try:
                    resp = api.collection_items(
                        fan_id_int,
                        older_than_token=token,
                        count=OWNED_PAGE_COUNT,
                        cookie=cookie,
                    )
                except Exception as e:
                    _log(f"owned-page fetch failed: {e}")
                    break
                if isinstance(resp, dict) and resp.get("error"):
                    _log(f"owned-page fetch returned error: {resp.get('error')}")
                    break
                more = resp.get("items") if isinstance(resp, dict) else None
                if not isinstance(more, list) or not more:
                    break
                for it in more:
                    if isinstance(it, dict):
                        tid = it.get("tralbum_id")
                        if tid is not None:
                            ids.add(tid)
                token = resp.get("last_token")
            return ids

        # Track fetch outcomes so we can distinguish a genuine failure (all seed
        # sources errored) from a legitimately-empty collection/wishlist.
        seed_sources = 0            # sources we actually attempted
        seed_source_errors = 0      # sources that returned an error dict / raised
        profile_sources = (
            (api.collection_items, False),
            (api.wishlist_items, True),
        )
        # Both pages are independent: fetch them concurrently. A raising fetch
        # is logged by _pmap and comes back as None.
        profile_resps = _pmap(
            lambda src: src[0](fan_id_int, count=80, cookie=cookie),
            profile_sources, label="profile fetch",
        )
        for (fetch, is_wishlist), resp in zip(profile_sources, profile_resps):
            seed_sources += 1
            if resp is None:
                seed_source_errors += 1
                continue
            if isinstance(resp, dict) and resp.get("error"):
                _log(
                    f"profile fetch {getattr(fetch, '__name__', fetch)} "
                    f"returned error: {resp.get('error')}"
                )
                seed_source_errors += 1
                continue
            items = resp.get("items") if isinstance(resp, dict) else None
            if not isinstance(items, list):
                continue
            gweight = WISHLIST_GENRE_MULT if is_wishlist else 1.0
            for idx, it in enumerate(items):
                if not isinstance(it, dict):
                    continue
                tid = it.get("tralbum_id")
                if tid is not None:
                    owned.add(tid)
                # Scene-graph (3): record labels & bands the user supports.
                lid = it.get("label_id")
                if lid is not None:
                    user_labels.add(lid)
                bid_u = it.get("band_id")
                if bid_u is not None:
                    user_bands.add(bid_u)
                gid = it.get("genre_id")
                if gid is not None:
                    genre_w_raw[gid] = genre_w_raw.get(gid, 0.0) + gweight
                    genre_w_total += gweight
                # collect album seed candidates within the niche acc window.
                # When excluding DJ-sets/comps, never let them become seeds —
                # seeding off a mix would pull in mix-loving neighbors.
                # (seed=likes / seed=playlist: the collection only defines
                # what you own, it doesn't seed.)
                if not focused and it.get("tralbum_type") == "a" and tid is not None:
                    acc = _as_int(it.get("also_collected_count"))
                    if acc is not None and SEED_ACC_LO <= acc <= SEED_ACC_HI:
                        if exclude_djsets and _is_djset_or_comp(
                            it.get("band_name"), it.get("item_title")
                        ):
                            continue
                        seed_pool.append((it, is_wishlist, idx))

            # OWNED-only extra pages: after the first collection page (used for
            # the full profile above), page a few more times with the returned
            # `last_token` to widen the `owned` set — so big collections don't
            # get old purchases re-recommended. We ONLY harvest tralbum_ids here.
            # The pages are sequential (each needs the previous token) but only
            # matter once candidates are scored, so they run in the background
            # while seeds' collectors and neighbors are fetched.
            if not is_wishlist and isinstance(resp, dict) and resp.get("last_token"):
                owned_more = _background(lambda first=resp: _owned_pages(first),
                                         "owned pages")

        # If EVERY seed source errored (as opposed to returning a genuinely
        # empty collection/wishlist), signal failure rather than caching an
        # empty feed for hours. Only fail when there were real error responses
        # AND no seeds were produced.
        if (
            seed_sources > 0
            and seed_source_errors >= seed_sources
            and not seed_pool
            and not any(s.get("key") for s in taste)
        ):
            _log("all profile seed sources failed to fetch — signalling failure")
            return {
                "ok": False,
                "error": "could not load your collection/wishlist",
                "tracks": [],
            }

        n_profile = len(owned)
        theta = n_profile / (n_profile + COLD_START_K) if n_profile else 0.0

        # Signal: blend in-app ENGAGEMENT into the genre profile. Positive genre
        # affinity (what you actually play/like/download) adds up to
        # ENGAGE_GENRE_MULT x the owned genre mass, distributed by engagement
        # proportion — so the feed leans toward genres you listen to, not just
        # ones you own. Negative affinity (skips) is ignored here (handled at the
        # artist level) so a single skip can never zero out a genre you own.
        # TASTE profile (likes / playlists). In a focused seed mode it also
        # REPLACES the collection's genre profile, so "auto" genre focus
        # follows the playlist/likes instead of the whole crate.
        prof = taste_profile(taste, engagement.get("tag"))
        if focused:   # (no genre info on the seeds -> no auto focus)
            genre_w_raw = dict(prof["genre"])
            genre_w_total = sum(genre_w_raw.values())
        eng_genre_pos = {g: v for g, v in eng_genre.items() if v > 0}
        if eng_genre_pos and genre_w_total > 0 and not focused:
            eng_tot = sum(eng_genre_pos.values())
            budget = ENGAGE_GENRE_MULT * genre_w_total
            for gid, v in eng_genre_pos.items():
                add = budget * (v / eng_tot)
                genre_w_raw[gid] = genre_w_raw.get(gid, 0.0) + add
                genre_w_total += add

        # genreW: normalized so values sum to 1.
        genreW: dict = {}
        if genre_w_total:
            for gid, c in genre_w_raw.items():
                genreW[gid] = c / genre_w_total

        # Genre focus (see docstring).
        focus_set: set = set()
        if isinstance(focus, (list, tuple, set)):
            focus_set = {g for g in (_as_int(x) for x in focus) if g is not None}
        elif focus == "auto" and genreW:
            top_gid, top_share = max(genreW.items(), key=lambda kv: kv[1])
            if top_share >= FOCUS_MIN_SHARE:
                focus_set = {top_gid}

        _log(
            f"profile: {n_profile} owned/wishlist, "
            f"{len(genreW)} genres, theta={theta:.3f}"
        )

        # ------------------------------------------------------------------
        # 2) SEEDS — niche-first (ascending also_collected_count), top `seeds`.
        #    idf_seed = max(0, log(C) - log1p(acc)); wishlist seeds x1.3.
        # ------------------------------------------------------------------
        # Rank seeds by niche-ness (idf) x how recently they were collected, so
        # the seeds describe CURRENT taste rather than the oldest obscurities.
        log_C = math.log(C)

        def _seed_w(triple):
            it, is_wishlist, idx = triple
            acc = _as_int(it.get("also_collected_count"), 0) or 0
            w = max(0.0, log_C - math.log1p(acc))
            if is_wishlist:
                w *= WISHLIST_SEED_MULT
            return w * (0.5 ** (idx / SEED_RECENCY_HALF)) * 0.5 + w * 0.5

        seed_pool.sort(key=_seed_w, reverse=True)
        seed_items: list = []
        # seed key -> {"artist", "source", "playlist"} for the `why` text.
        seed_meta: dict = {}

        def _meta(k, artist, source, playlist=None):
            if k is not None and k not in seed_meta:
                seed_meta[k] = {"artist": artist if isinstance(artist, str) and artist else None,
                                "source": source, "playlist": playlist}

        for triple in seed_pool[:seeds]:
            seed_items.append((triple[0], _seed_w(triple)))
            _meta(_tralbum_key(triple[0].get("tralbum_type"), triple[0].get("tralbum_id")),
                  triple[0].get("band_name"), "wishlist" if triple[1] else "collection")
        eng_idf = max(0.0, log_C - math.log1p(ENGAGE_SEED_ACC))
        # Likes / playlist tracks (C5): recency-weighted, one per artist first.
        # Registered BEFORE engagement seeds so a liked release is explained
        # as "you liked" rather than "you've been playing".
        taste_used = pick_seeds(taste, TASTE_SEEDS_FOCUSED if focused else TASTE_SEEDS_ALL)
        for sd in taste_used:
            seed_items.append(({"tralbum_id": sd["item_id"],
                                "tralbum_type": sd["item_type"]},
                               eng_idf * max(0.05, sd["weight"])))
            _meta(sd["key"], sd.get("artist"), sd.get("source"), sd.get("playlist"))
            owned.add(sd["item_id"])   # don't recommend the seed back
        if focused and not taste_used:
            why = ("None of your liked tracks can seed recommendations yet "
                   "(they carry no Bandcamp id) — like a few more and rebuild."
                   if seed_mode == "likes" and taste else
                   "None of this playlist’s tracks can seed recommendations "
                   "(no Bandcamp ids)." if taste else
                   "Nothing to start from yet.")
            return {"ok": True, "tracks": [], "empty_reason": why,
                    "stats": {"seeds": 0, "neighbors": 0, "candidates": 0,
                              "seed_mode": seed_mode, "taste_seeds": len(taste)}}
        # In-app seeds: releases you liked / downloaded / played through here.
        eng_seeds = engagement.get("seeds")
        eng_seeds = [sd for sd in eng_seeds if isinstance(sd, dict)] \
            if isinstance(eng_seeds, list) and not focused else []
        for sd in eng_seeds[:ENGAGE_SEEDS_MAX]:
            if sd.get("item_id") is None or sd.get("item_id") in owned:
                continue
            strength = min(1.5, max(0.0, 0.5 + (_as_float(sd.get("score"), 0.0) or 0.0) / 4.0))
            seed_items.append(({"tralbum_id": sd["item_id"],
                                "tralbum_type": sd.get("item_type") or "a"},
                               eng_idf * strength))
            _meta(_tralbum_key(sd.get("item_type") or "a", sd["item_id"]),
                  sd.get("artist"), "engaged")
            owned.add(sd["item_id"])   # don't recommend the seed back
        _log(f"seeds: {len(seed_items)} (of {len(seed_pool)} eligible albums, "
             f"{len(taste_used)} from likes/playlists, mode={seed_mode})")

        # ------------------------------------------------------------------
        # 3) NEIGHBORS — fans who also collected each seed, weighted by idf_seed.
        # ------------------------------------------------------------------
        neighbor_aff: dict = {}
        neighbor_name: dict = {}
        # Collapse duplicate seeds (same release from collection + an in-app
        # seed) so we don't fetch the same collectors list twice; affinities add.
        seed_by_key: dict = {}
        for it, idf_seed in seed_items:
            k = _tralbum_key(it.get("tralbum_type"), it.get("tralbum_id"))
            if k is not None:
                seed_by_key[k] = seed_by_key.get(k, 0.0) + idf_seed
        seed_keys = list(seed_by_key)
        collector_resps = _pmap(
            _in_budget(lambda k: api.tralbum_collectors(k[0], k[1], count=40,
                                                        cookie=cookie)),
            seed_keys, label="collectors fetch",
        )
        # Which seeds each neighbor co-owns (overlap breadth + `why`), and any
        # collection-size hint the collectors payload carries.
        neighbor_seeds: dict = {}
        neighbor_size: dict = {}
        for k, resp in zip(seed_keys, collector_resps):
            idf_seed = seed_by_key[k]
            results = resp.get("results") if isinstance(resp, dict) else None
            if not isinstance(results, list):
                continue
            for fan in results:
                if not isinstance(fan, dict):
                    continue
                nfid = fan.get("fan_id")
                if nfid is None or nfid == fan_id_int or nfid == fan_id:
                    continue
                neighbor_aff[nfid] = neighbor_aff.get(nfid, 0.0) + idf_seed
                neighbor_seeds.setdefault(nfid, set()).add(k)
                for sk in ("collection_count", "item_count"):
                    sz = _as_int(fan.get(sk))
                    if sz and sz > 0:
                        neighbor_size[nfid] = sz
                if nfid not in neighbor_name:
                    neighbor_name[nfid] = (
                        fan.get("name") or fan.get("username") or "a fan"
                    )

        # Collaborative OVERLAP: a fan who co-owns several of your seeds is a
        # much better taste match than one who shares a single release.
        for nfid, sks in neighbor_seeds.items():
            k_shared = min(OVERLAP_MAX_SEEDS, len(sks))
            if k_shared > 1:
                neighbor_aff[nfid] *= 1.0 + OVERLAP_BONUS * (k_shared - 1)

        # Fans you follow on Bandcamp are hand-picked taste neighbors (not in
        # a focused seed mode: they'd pull the feed away from the playlist).
        followed_fans = 0
        try:
            prior = FOLLOWED_FAN_PRIOR * (max(neighbor_aff.values()) if neighbor_aff
                                          else log_C)
            rows = [] if focused else api.all_following(
                fan_id_int, "fans", cookie=cookie, max_pages=1)
            for f in (rows if isinstance(rows, list) else [])[:FOLLOWED_FANS_MAX]:
                nfid = f.get("fan_id") if isinstance(f, dict) else None
                if nfid and nfid != fan_id_int:
                    neighbor_aff[nfid] = neighbor_aff.get(nfid, 0.0) + prior
                    neighbor_name.setdefault(nfid, f.get("name") or "a fan you follow")
                    followed_fans += 1
        except Exception as e:  # noqa: BLE001 — optional signal, logged
            _log(f"followed fans fetch failed: {type(e).__name__}: {e}")

        top_neighbors = sorted(
            neighbor_aff.items(), key=lambda kv: kv[1], reverse=True
        )[:neighbors]
        _log(f"neighbors: {len(top_neighbors)} (of {len(neighbor_aff)} found)")

        # ------------------------------------------------------------------
        # 4) CANDIDATES — releases owned (and, for signal 1, wishlisted) by
        #    neighbors that the user lacks.
        #    w = neighbor_aff * iuf_u * idf_v * gb * rec  (x WISHLIST_INTENT_MULT
        #    for a wishlist-sourced co-occurrence).
        # ------------------------------------------------------------------
        if owned_more is not None:      # older purchases: never recommend them
            owned |= owned_more() or set()
        cand: dict = {}
        # Signal (3): label co-occurrence across the mined neighbors (taste-
        # weighted by each neighbor's affinity). Used to detect labels that
        # recur across kindred neighbors even if the user doesn't own them yet.
        label_cooccur: dict = {}
        label_cooccur_max = 0.0

        def _scan_item(it, naff, iuf_u, nname, is_wishlist, tracklists=None,
                       nseeds=()):
            """Fold one neighbor item (collection or wishlist) into `cand`.

            Returns nothing; mutates the enclosing `cand` / `label_cooccur`.
            """
            nonlocal label_cooccur_max
            if not isinstance(it, dict):
                return
            tid = it.get("tralbum_id")
            if tid is None or tid in owned:
                return
            key = _tralbum_key(it.get("tralbum_type"), tid)
            if key is None:
                return
            # A track whose parent album the user already owns is not new.
            if it.get("album_id") is not None and it.get("album_id") in owned:
                return
            # Signal: honor the user's exclusions (dislikes) — never recommend a
            # release or artist they've dismissed.
            rurl = _norm_url(it.get("item_url"))
            if rurl and (rurl in excl_urls or rurl in played_urls):
                return
            bname = it.get("band_name")
            bname = bname.strip().lower() if isinstance(bname, str) else ""
            if bname and bname in excl_names:
                return
            if excl_artist_urls and _artist_url_excluded(it.get("band_url")):
                return
            # Hard filter: when excluding DJ-sets/comps, drop them before
            # they ever enter `cand` (so they can't be scored or surfaced).
            if exclude_djsets and _is_djset_or_comp(
                it.get("band_name"), it.get("item_title")
            ):
                return
            df_v = max(1, _as_int(it.get("also_collected_count"), 0) or 0)
            idf_v = max(0.0, log_C - math.log1p(df_v))  # popularity suppression
            gid = it.get("genre_id")
            gb = 1.0 + GENRE_BOOST * genreW.get(gid, 0.0)
            added = _parse_ts(it.get("added"))
            if added is not None:
                age = max(0.0, now - added)
                rec = math.exp(-age / (RECENCY_TAU_DAYS * 86400.0))
            else:
                rec = 1.0
            w = naff * iuf_u * idf_v * gb * rec
            # Freshness: a release out in the last FRESH_DAYS gets a lift.
            w *= freshness_mult(it, now)
            # Signal (1): a wishlist co-occurrence is forward-looking intent.
            if is_wishlist:
                w *= WISHLIST_INTENT_MULT

            lid = it.get("label_id")
            # Signal (3): tally label support across kindred neighbors,
            # affinity-weighted (a stronger neighbor's label vote counts more).
            if lid is not None:
                label_cooccur[lid] = label_cooccur.get(lid, 0.0) + naff
                if label_cooccur[lid] > label_cooccur_max:
                    label_cooccur_max = label_cooccur[lid]

            entry = cand.get(key)
            if entry is None:
                st = api.item_stream(it, tracklists) or {}
                entry = {
                    "_key": key,
                    "title": st.get("title") or it.get("item_title"),
                    "album": it.get("item_title"),
                    "duration": st.get("duration"),
                    "n_tracks": 1 if str(it.get("tralbum_type") or "a").startswith("t") else None,
                    "artistUrl": it.get("band_url"),
                    "artist": it.get("band_name"),
                    "releaseUrl": it.get("item_url"),
                    "art_id": it.get("item_art_id"),
                    "band_id": it.get("band_id"),
                    "item_id": tid,
                    "item_type": it.get("tralbum_type"),
                    "genre_id": gid,
                    "label_id": lid,
                    "also_collected_count": df_v,
                    "stream": st.get("stream"),
                    "score": 0.0,
                    "cooccur": 0,
                    "wishlist_cooccur": 0,
                    "free": _is_free_or_nyp(it),
                    "names": [],
                    "tags": _clean_tags(it.get("tags")),
                    "year": api.release_year(it.get("release_date"))
                    if hasattr(api, "release_year") else None,
                    "seed_votes": {},
                }
                cand[key] = entry
            entry["score"] += w
            entry["cooccur"] += 1
            # Credit the seeds that led to this neighbor (split evenly).
            if nseeds:
                share = w / len(nseeds)
                sv = entry["seed_votes"]
                for sk in nseeds:
                    sv[sk] = sv.get(sk, 0.0) + share
            if is_wishlist:
                entry["wishlist_cooccur"] += 1
            # Once any neighbor shows it free/NYP, keep that (best-effort OR).
            if not entry.get("free") and _is_free_or_nyp(it):
                entry["free"] = True
            if entry.get("label_id") is None and lid is not None:
                entry["label_id"] = lid
            if len(entry["names"]) < 3 and nname not in entry["names"]:
                entry["names"].append(nname)
            if not entry.get("releaseUrl") and it.get("item_url"):
                entry["releaseUrl"] = it.get("item_url")
            if entry.get("stream") is None:
                st = api.item_stream(it, tracklists) or {}
                if st.get("stream"):
                    entry["stream"] = st["stream"]
                    entry["title"] = st.get("title") or entry["title"]

        # 4a) Collection pass for every top neighbor and 4b) signal (1)
        #     wishlist pass for ONLY the top min(neighbors, 15) neighbors
        #     (intent signal, <=15 extra calls). All fetches are independent so
        #     they run on one bounded pool; folding into `cand` happens on this
        #     thread, in the original neighbor order, so scores are unchanged
        #     and no shared state is touched concurrently.
        jobs = [(nfid, naff, False) for nfid, naff in top_neighbors]
        if use_wishlist:
            jobs += [(nfid, naff, True)
                     for nfid, naff in top_neighbors[:WISHLIST_NEIGHBORS_MAX]]

        def _fetch_neighbor(job):
            nfid, _naff, is_wl = job
            if is_wl:
                return api.wishlist_items(nfid, count=40, cookie=cookie)
            return api.collection_items(nfid, count=per_neighbor, cookie=cookie)

        neighbor_resps = _pmap(_in_budget(_fetch_neighbor), jobs,
                               label="neighbor fetch")
        wishlist_calls = 0
        for (nfid, naff, is_wl), resp in zip(jobs, neighbor_resps):
            if resp is None:
                continue
            if is_wl:
                wishlist_calls += 1
            items = resp.get("items") if isinstance(resp, dict) else None
            if not isinstance(items, list):
                if isinstance(resp, dict) and resp.get("error"):
                    _log(f"neighbor {'wishlist' if is_wl else 'collection'} "
                         f"for {nfid}: {resp.get('error')}")
                continue
            nname = neighbor_name.get(nfid) or "a fan"
            # Prolific-collector downweight, by the fan's ESTIMATED collection
            # size (not just this page), so mega-collectors who own a bit of
            # everything don't dominate the overlap.
            size = neighbor_size.get(nfid) or fan_size_estimate(resp, items)
            iuf_u = 1.0 / math.log2(2 + max(len(items), size))
            tls = resp.get("tracklists")
            if not isinstance(tls, dict):
                tls = None
            for it in items:
                _scan_item(it, naff, iuf_u, nname, is_wishlist=is_wl, tracklists=tls,
                           nseeds=neighbor_seeds.get(nfid, ()))

        total_candidates = len(cand)
        _log(
            f"candidates: {total_candidates} "
            f"(wishlist pass: {wishlist_calls} neighbors)"
        )

        # NOTE: in free_only mode we no longer drop here by the cheap
        # ``_is_free_or_nyp`` heuristic — it is built from a neighbor's
        # collection-item price fields and routinely mislabels PAID albums as
        # free. The authoritative filter (verification against the real release
        # page) happens AFTER scoring, in step 6c below, so paid releases can
        # never slip through. The heuristic ``entry["free"]`` flag is retained
        # only as an optional pre-sort hint.
        # Count free/NYP-looking candidates in the pool (heuristic, for debug).
        free_count = sum(1 for e in cand.values() if e.get("free") is True)

        # ------------------------------------------------------------------
        # 5) SHRINKAGE — suppress single-fan flukes.
        # 6) DEMOTE — compilations / VA / reissues.
        # 6b) SIGNALS (1)(2)(3) — applied multiplicatively per candidate, AFTER
        #     shrinkage/demote but BEFORE diversification/exploration.
        # ------------------------------------------------------------------
        for entry in cand.values():
            co = entry["cooccur"]
            entry["score"] *= co / (co + SHRINK_K)
            # If exclude_djsets is True these were already dropped above. When
            # False, soft-demote the broad DJ-set/mix/compilation set (x0.4) so
            # they can still appear, just lower in the ranking.
            # (Check the ALBUM too: `title` is the featured track's title, and
            # "VA" / "Vol. 3" / "mixed by" usually live on the release name.)
            if _is_djset_or_comp(entry.get("artist"), entry.get("title"),
                                 entry.get("album")):
                entry["score"] *= COMPILATION_PENALTY

            # --- Signal (1): wishlist intent bonus -------------------------
            # The 1.4x per-co-occurrence weight is already baked into `score`
            # above. Add a small flat bonus the more neighbors WISHLIST it:
            #   score *= 1 + WISHLIST_INTENT_BONUS * (#wishlist neighbors).
            wco = entry.get("wishlist_cooccur", 0)
            if use_wishlist and wco > 0:
                entry["score"] *= 1.0 + WISHLIST_INTENT_BONUS * wco

            # --- Signal (2): free / name-your-price bias -------------------
            # In free_only mode everything kept is already free, so the boost
            # would be a no-op uniform scale — skip it.
            if (
                not free_only
                and entry.get("free")
                and free_boost
                and free_boost != 1.0
            ):
                entry["score"] *= free_boost

            # --- Signal (3): label / scene-graph boost ---------------------
            # strength in [0,1] combines two sources, capped at 1:
            #   * 1.0 if the candidate's label/band is one the user already
            #     supports (user_labels / user_bands) — strongest signal; else
            #   * the label's affinity-weighted co-occurrence across the mined
            #     neighbors, normalized by the max such tally (label recurs in
            #     kindred crates). Boost = 1 + SCENE_BOOST_MAX * min(1, strength).
            if use_scene_graph:
                lid = entry.get("label_id")
                bid = entry.get("band_id")
                if (lid is not None and lid in user_labels) or (
                    bid is not None and bid in user_bands
                ):
                    strength = 1.0
                elif lid is not None and label_cooccur_max > 0.0:
                    strength = label_cooccur.get(lid, 0.0) / label_cooccur_max
                else:
                    strength = 0.0
                if strength > 0.0:
                    entry["score"] *= 1.0 + SCENE_BOOST_MAX * min(1.0, strength)

            # --- Genre focus: keep the feed in your lane ---------------------
            gid_c = entry.get("genre_id")
            if focus_set and gid_c is not None and gid_c not in focus_set:
                entry["score"] *= FOCUS_OFF_PENALTY
            elif focus_set and gid_c is None:
                entry["score"] *= FOCUS_UNKNOWN_PENALTY

            # --- Signal: personal ARTIST affinity (in-app engagement) ------
            # Boost releases by artists you play/like/download (a download
            # weighs most); softly demote artists you skip. Genre-level
            # engagement is already folded into `genreW` above, so this is
            # artist-only to avoid double-counting.
            a = entry.get("artist")
            a = a.strip().lower() if isinstance(a, str) else ""
            av = eng_artist.get(a, 0.0) if (a and eng_artist) else 0.0
            if eng_artist:
                if av:
                    entry["score"] *= 1.0 + ENGAGE_ARTIST_BOOST * max(
                        -1.0, min(1.0, av / eng_art_norm))

            # --- Signal: TASTE profile from likes / playlists (C5) ---------
            # Artist / label-page co-occurrence across several liked or
            # playlisted items, plus tag affinity. Remembered for `why`.
            if taste:
                tm, hint = taste_multiplier(entry, prof)
                entry["score"] *= tm
                entry["_hint"] = hint

            # --- Signal: quick SKIPS of this artist (in-app) ----------------
            # Skips already feed the (net) artist affinity above; when that net
            # is negative the artist was demoted there, so don't demote it a
            # second time. This catches the case the net hides: an artist you
            # liked once but keep skipping.
            if eng_skip and av >= 0:
                sk_n = eng_skip.get(a, 0.0) if a else 0.0
                if sk_n >= 0.5:
                    entry["score"] *= SKIP_PENALTY ** min(SKIP_PENALTY_MAX, sk_n)

        # ------------------------------------------------------------------
        # 6c) free_only REAL VERIFICATION (authoritative, replaces heuristic).
        #     The cheap _is_free_or_nyp flag is NOT trusted as the authority —
        #     it mislabels paid releases as free. Instead, sort candidates by
        #     score desc and verify each against its real release page via
        #     bandcamp_bot.release_free_status(url). Keep a candidate ONLY if
        #     that result's `free` is True; stamp its verified price/currency
        #     onto the entry so the UI can show it. Bound latency: stop once we
        #     have min(limit*2, limit+30) confirmed-free, or after a hard cap of
        #     FREE_VERIFY_HARD_CAP (=80) verifications, whichever comes first.
        #     Results cached per releaseUrl; every lookup is try/except'd so a
        #     single failed page is treated as not-free and skipped, never
        #     raising.
        # ------------------------------------------------------------------
        free_checked = 0
        free_kept = 0
        if free_only:
            # Optional pre-sort HINT (not authority): heuristic-free candidates
            # first, then by score. Ties broken by score so we still verify the
            # most relevant first. We verify strictly in this order.
            verify_order = sorted(
                cand.values(),
                key=lambda e: (1 if e.get("free") is True else 0, e["score"]),
                reverse=True,
            )
            want = min(limit * 2, limit + 30)
            free_status_cache: dict = {}   # canonical URL -> status dict
            confirmed: list = []
            # Verify in score order, a small batch at a time (pages fetched
            # concurrently), re-checking the stop conditions between batches.
            queue = [(e, nu) for e, nu in
                     ((e, _norm_url(e.get("releaseUrl"))) for e in verify_order) if nu]
            pos = 0
            while (pos < len(queue) and free_kept < want
                   and free_checked < FREE_VERIFY_HARD_CAP):
                room = FREE_VERIFY_HARD_CAP - free_checked
                batch, to_fetch, fetching = [], [], set()
                while pos < len(queue) and len(to_fetch) < min(MAX_WORKERS, room):
                    e, nu = queue[pos]
                    pos += 1
                    batch.append((e, nu))
                    if nu not in free_status_cache and nu not in fetching:
                        fetching.add(nu)
                        to_fetch.append((e, nu))
                statuses = _pmap(
                    lambda en: bandcamp_bot.release_free_status(
                        en[0]["releaseUrl"], cookie=cookie),
                    to_fetch, label="free verify")
                free_checked += len(to_fetch)
                for (_e, nu), status in zip(to_fetch, statuses):
                    free_status_cache[nu] = status if isinstance(status, dict) else {}
                for entry, nu in batch:
                    if free_kept >= want:
                        break
                    status = free_status_cache.get(nu) or {}
                    if status.get("free") is True:
                        # Stamp verified price/currency so the UI shows the truth.
                        entry["verified_free"] = True
                        entry["verified_price"] = status.get("price")
                        entry["verified_currency"] = status.get("currency")
                        entry["verified_nyp"] = status.get("nyp")
                        confirmed.append(entry)
                        free_kept += 1
            # The rest of the pipeline (diversify + explore) sees ONLY the
            # confirmed-free subset. Paid releases cannot pass from here on.
            cand = {e["_key"]: e for e in confirmed}
            _log(
                f"free_only verify: checked {free_checked} pages, "
                f"kept {free_kept} confirmed-free (heuristic guessed "
                f"{free_count})"
            )

        # ------------------------------------------------------------------
        # 7) RANK + DIVERSIFY — greedy MMR-ish calibration. At each pick, the
        #    effective score of a remaining candidate is its base score times
        #    BAND_PENALTY ** (#already-selected with same band_id) times
        #    GENRE_PENALTY ** (#already-selected with same genre_id). We pick
        #    the current max each step.
        # ------------------------------------------------------------------
        ranked = sorted(cand.values(), key=lambda e: e["score"], reverse=True)

        n_explore = int(round(limit * EXPLORE_FRAC))
        n_exploit = max(0, limit - n_explore)

        selected: list = []
        picked_ids: set = set()   # candidate keys (type, id)
        band_count: dict = {}
        genre_count: dict = {}
        label_count: dict = {}
        solo_count: dict = {}   # neighbor name -> picks backed only by them

        def _solo(entry):
            return entry["names"][0] if entry["cooccur"] == 1 and entry["names"] else None

        def _label_key(entry):
            # A self-released record's "label" is the band itself — already
            # covered by BAND_PENALTY, so only count real (distinct) labels.
            lid = entry.get("label_id")
            return lid if lid is not None and lid != entry.get("band_id") else None

        def _eff(entry):
            bid = entry.get("band_id")
            gid = entry.get("genre_id")
            pen = (BAND_PENALTY ** band_count.get(bid, 0)) * (
                GENRE_PENALTY ** genre_count.get(gid, 0)
            ) * (LABEL_PENALTY ** label_count.get(_label_key(entry), 0)
            ) * (NEIGHBOR_PENALTY ** solo_count.get(_solo(entry), 0))
            return entry["score"] * pen

        # Hard caps (on top of the soft penalties): at most MAX_PER_ARTIST
        # picks per artist and MAX_PER_LABEL per real label, in every phase.
        art_count: dict = {}

        def _artist_key(entry):
            a = entry.get("artist")
            a = a.strip().lower() if isinstance(a, str) else ""
            return entry.get("band_id") if entry.get("band_id") is not None else (a or None)

        def _capped(entry):
            ak, lk = _artist_key(entry), _label_key(entry)
            return ((ak is not None and art_count.get(ak, 0) >= MAX_PER_ARTIST)
                    or (lk is not None and label_count.get(lk, 0) >= MAX_PER_LABEL))

        def _take(entry):
            selected.append(entry)
            picked_ids.add(entry["_key"])
            bid, gid = entry.get("band_id"), entry.get("genre_id")
            if bid is not None:
                band_count[bid] = band_count.get(bid, 0) + 1
            if gid is not None:
                genre_count[gid] = genre_count.get(gid, 0) + 1
            lk = _label_key(entry)
            if lk is not None:
                label_count[lk] = label_count.get(lk, 0) + 1
            ak = _artist_key(entry)
            if ak is not None:
                art_count[ak] = art_count.get(ak, 0) + 1
            solo = _solo(entry)
            if solo:
                solo_count[solo] = solo_count.get(solo, 0) + 1

        # Greedy exploit fill: re-evaluate penalties against already-selected.
        # Penalties only ever shrink a score (eff <= score) and `remaining` is
        # sorted by score desc, so we can stop scanning as soon as a raw score
        # can't beat the best effective score found — same pick as a full
        # max() scan, at a fraction of the cost on big candidate pools.
        remaining = list(ranked)
        while remaining and len(selected) < n_exploit:
            remaining = [e for e in remaining if not _capped(e)]
            if not remaining:
                break
            best_i, best_eff = 0, -1.0
            for i, e in enumerate(remaining):
                if e["score"] <= best_eff:
                    break
                v = _eff(e)
                if v > best_eff:
                    best_i, best_eff = i, v
            _take(remaining.pop(best_i))

        # ------------------------------------------------------------------
        # 8) EXPLORATION — fill the reserved ~15% from the NEXT band of
        #    candidates (ranks limit .. limit*4), score-weighted sampling, with
        #    an RNG seeded by `now` so a single build is reproducible but each
        #    rebuild (new `now`) is fresh.
        # ------------------------------------------------------------------
        if n_explore > 0:
            rng = random.Random(int(now))
            lo = limit
            hi = limit * EXPLORE_POOL_MULT
            pool = [
                e
                for e in ranked[lo:hi]
                if e["_key"] not in picked_ids and e["score"] > 0.0
                and not _capped(e)
            ]
            take = min(n_explore, len(pool))
            for _ in range(take):
                total_w = sum(e["score"] for e in pool)
                if total_w <= 0.0:
                    break
                r = rng.random() * total_w
                acc = 0.0
                chosen = pool[-1]
                for e in pool:
                    acc += e["score"]
                    if acc >= r:
                        chosen = e
                        break
                pool.remove(chosen)
                _take(chosen)
                pool = [e for e in pool if not _capped(e)]

        # ------------------------------------------------------------------
        # 8b) BACKFILL — exploitation fills n_exploit picks and exploration
        #     samples from ranks [limit : limit*MULT], leaving candidates ranked
        #     ~n_exploit .. limit unreachable. So the feed doesn't come up short,
        #     top up from any remaining `ranked` candidate not yet picked, in
        #     rank order, until we reach `limit`.
        # ------------------------------------------------------------------
        if len(selected) < limit:
            for entry in ranked:
                if len(selected) >= limit:
                    break
                if entry["_key"] in picked_ids or _capped(entry):
                    continue
                _take(entry)

        # ------------------------------------------------------------------
        # 9) Materialize output tracks with human-readable reasons.
        # ------------------------------------------------------------------
        tracks: list = []
        for entry in selected[:limit]:
            cooccur = entry["cooccur"]
            wco = entry.get("wishlist_cooccur", 0)
            # Signal (1): when wishlist co-occurrences dominate, frame it as
            # forward-looking intent ("On N kindred wishlists").
            if wco > 0 and wco * 2 >= cooccur:
                if wco >= 2:
                    reason = f"On {wco} kindred wishlists"
                else:
                    reason = "On a kindred wishlist"
            elif cooccur >= 3:
                reason = f"Loved by {cooccur} collectors who share your taste"
            elif cooccur == 2:
                reason = "Two kindred collectors have this"
            else:
                one = entry["names"][0] if entry["names"] else "a fan"
                reason = f"In {one}'s crate"
            tracks.append(
                {
                    "title": entry["title"],
                    "album": entry.get("album"),
                    "duration": entry.get("duration"),
                    "n_tracks": entry.get("n_tracks"),
                    "artist": entry["artist"],
                    "artistUrl": entry.get("artistUrl"),
                    "releaseUrl": entry["releaseUrl"],
                    "art_id": entry["art_id"],
                    "band_id": entry["band_id"],
                    "item_id": entry["item_id"],
                    "item_type": entry["item_type"],
                    "genre_id": entry["genre_id"],
                    "tags": list(entry.get("tags") or [])[:8],   # the rows' #tag chips
                    "year": entry.get("year"),
                    "stream": entry["stream"],
                    "score": entry["score"],
                    "cooccur": cooccur,
                    "reason": reason,
                    "why": why_for(entry, seed_meta, entry.get("_hint")) or reason,
                    "_seed": max(entry["seed_votes"].items(), key=lambda kv: kv[1])[0]
                    if entry.get("seed_votes") else None,
                }
            )
        # Interleave so one artist / one driving seed never plays back to back.
        tracks = interleave(tracks)
        for t in tracks:
            t.pop("_seed", None)

        # Free-first top-up: collaborative neighbors mostly BOUGHT music (paid), so a
        # free-only feed comes up short. Fill the rest with genre-matched free/NYP
        # discoveries from the fan's strongest taste genres.
        if free_only and len(tracks) < limit:
            try:
                have_ids = {
                    t["item_id"] for t in tracks if t.get("item_id") is not None
                }
                have_urls = {t["releaseUrl"] for t in tracks}
                # caller-chosen genres win outright; otherwise auto-derive
                if feed_genres:
                    tags = list(dict.fromkeys(
                        t for t in feed_genres if isinstance(t, str) and t))[:6]
                else:
                    # fan's top genres by weight -> discover tag slugs
                    top_gids = [gid for gid, _w in sorted(genreW.items(), key=lambda kv: kv[1], reverse=True)]
                    tags = []
                    for gid in top_gids:
                        t = api.GENRE_ID_TO_TAG.get(gid)
                        if t and t not in tags:
                            tags.append(t)
                    # pad with free-rich defaults so the top-up is diverse and each per-genre
                    # scan stays shallow (avoids one genre dominating + deep slow pagination)
                    for t in ("ambient", "experimental", "electronic", "hip-hop-rap", "folk", "jazz"):
                        if len(tags) >= 5:
                            break
                        if t not in tags:
                            tags.append(t)
                    tags = tags[:5]
                have_urls = {u for u in map(_norm_url, have_urls) if u}
                need = limit - len(tracks)
                per = max(6, need // max(1, len(tags)) + 4)

                def _search(tag):
                    res = bandcamp_bot.search_page(
                        tags=[tag], slice_="top", max_results=per,
                        free_only=True, cookie=cookie)
                    rels = res[0] if isinstance(res, tuple) and res else None
                    return list(rels) if isinstance(rels, (list, tuple)) else []

                # One genre failing must not stop the rest (_pmap isolates and
                # logs). Results are then interleaved round-robin across genres
                # so the first genre can't take every remaining slot.
                per_tag = [r or [] for r in _pmap(_search, tags, label="free top-up")]
                interleaved = []
                for i in range(max((len(x) for x in per_tag), default=0)):
                    for tag, rels in zip(tags, per_tag):
                        if i < len(rels):
                            interleaved.append((tag, rels[i]))
                for tag, r in interleaved:
                    if len(tracks) >= limit:
                        break
                    r_item_id = getattr(r, "item_id", None)
                    r_url = getattr(r, "url", None)
                    r_artist = getattr(r, "artist", None)
                    # Only dedup by item_id when it's a real id; a None id
                    # must not poison the set (URL dedup covers the rest).
                    if r_item_id is not None and (
                        r_item_id in owned or r_item_id in have_ids
                    ):
                        continue
                    nu = _norm_url(r_url)
                    if not nu or nu in have_urls:
                        continue
                    # Same "never twice / never disliked" rules as the CF part.
                    if nu in played_urls or nu in excl_urls:
                        continue
                    if (isinstance(r_artist, str)
                            and r_artist.strip().lower() in excl_names):
                        continue
                    if excl_artist_urls and _artist_url_excluded(
                            getattr(r, "label_url", None)):
                        continue
                    if not getattr(r, "preview_stream", None):
                        continue
                    if exclude_djsets and _is_djset_or_comp(
                            r_artist, getattr(r, "title", None)):
                        continue
                    # Best-effort band_id so the frontend's "add to
                    # Bandcamp wishlist" sync works. Search Releases don't
                    # reliably carry a band id; use it only if present,
                    # else leave None (don't fabricate).
                    r_band_id = getattr(r, "band_id", None)
                    if r_item_id is not None:
                        have_ids.add(r_item_id)
                    have_urls.add(nu)
                    tracks.append({
                        "title": getattr(r, "title", None), "artist": r_artist,
                        "releaseUrl": r_url,
                        "art_id": getattr(r, "art_id", None), "band_id": r_band_id,
                        "item_id": r_item_id,
                        "item_type": getattr(r, "item_type", None),
                        "genre_id": getattr(r, "genre_id", None),
                        "n_tracks": getattr(r, "track_count", None),
                        "tags": [tag],   # found by this genre search
                        "year": getattr(r, "year", None),
                        "stream": r.preview_stream, "score": 0.0, "cooccur": 0,
                        "reason": f"Free {tag.replace('-', ' ')} pick",
                        "why": f"Free {tag.replace('-', ' ')} pick in your genres",
                    })
                _log(f"free top-up: feed now {len(tracks)} tracks")
            except Exception as e:  # noqa: BLE001 — optional extra, logged
                _log(f"free top-up failed: {type(e).__name__}: {e}")

        return {
            "ok": True,
            "tracks": tracks,
            "stats": {
                "seeds": len(seed_items),
                "neighbors": len(top_neighbors),
                "candidates": total_candidates,
                "free_only": bool(free_only),
                "free_candidates": free_count,
                "free_checked": free_checked,
                "free_kept": free_kept,
                "followed_fans": followed_fans,
                "focus": sorted(focus_set),
                "seed_mode": seed_mode,
                "taste_seeds": len(taste_used),
                "budget_hit": budget_hit[0],
            },
        }
    except Exception as e:  # noqa: BLE001 — absolute backstop, never raise
        import traceback
        _log(f"build_feed failed: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        return {"ok": False, "error": str(e), "tracks": []}
