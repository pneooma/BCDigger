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
    with ThreadPoolExecutor(max_workers=min(workers, len(items)),
                            thread_name_prefix=f"bc-{label}") as ex:
        return list(ex.map(_safe, items))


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
) -> dict:
    """
    Build a collaborative-filtering "My Feed" for the given fan.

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
        excl_urls: set = set()
        excl_names: set = set()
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

        # ------------------------------------------------------------------
        # 1) PROFILE — one page each of the user's collection + wishlist.
        #    Track which list each item came from (wishlist = stronger intent).
        # ------------------------------------------------------------------
        owned: set = set()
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
                if it.get("tralbum_type") == "a" and tid is not None:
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
            if not is_wishlist and isinstance(resp, dict):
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
                                owned.add(tid)
                    token = resp.get("last_token")

        # If EVERY seed source errored (as opposed to returning a genuinely
        # empty collection/wishlist), signal failure rather than caching an
        # empty feed for hours. Only fail when there were real error responses
        # AND no seeds were produced.
        if (
            seed_sources > 0
            and seed_source_errors >= seed_sources
            and not seed_pool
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
        eng_genre_pos = {g: v for g, v in eng_genre.items() if v > 0}
        if eng_genre_pos and genre_w_total > 0:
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
        for triple in seed_pool[:seeds]:
            seed_items.append((triple[0], _seed_w(triple)))
        # In-app seeds: releases you liked / downloaded / played through here.
        eng_idf = max(0.0, log_C - math.log1p(ENGAGE_SEED_ACC))
        eng_seeds = engagement.get("seeds")
        eng_seeds = [sd for sd in eng_seeds if isinstance(sd, dict)] \
            if isinstance(eng_seeds, list) else []
        for sd in eng_seeds[:ENGAGE_SEEDS_MAX]:
            if sd.get("item_id") is None or sd.get("item_id") in owned:
                continue
            strength = min(1.5, max(0.0, 0.5 + (_as_float(sd.get("score"), 0.0) or 0.0) / 4.0))
            seed_items.append(({"tralbum_id": sd["item_id"],
                                "tralbum_type": sd.get("item_type") or "a"},
                               eng_idf * strength))
            owned.add(sd["item_id"])   # don't recommend the seed back
        _log(f"seeds: {len(seed_items)} (of {len(seed_pool)} eligible albums)")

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
            lambda k: api.tralbum_collectors(k[0], k[1], count=40, cookie=cookie),
            seed_keys, label="collectors fetch",
        )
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
                if nfid not in neighbor_name:
                    neighbor_name[nfid] = (
                        fan.get("name") or fan.get("username") or "a fan"
                    )

        # Fans you follow on Bandcamp are hand-picked taste neighbors.
        followed_fans = 0
        try:
            prior = FOLLOWED_FAN_PRIOR * (max(neighbor_aff.values()) if neighbor_aff
                                          else log_C)
            rows = api.all_following(fan_id_int, "fans", cookie=cookie, max_pages=1)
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
        cand: dict = {}
        # Signal (3): label co-occurrence across the mined neighbors (taste-
        # weighted by each neighbor's affinity). Used to detect labels that
        # recur across kindred neighbors even if the user doesn't own them yet.
        label_cooccur: dict = {}
        label_cooccur_max = 0.0

        def _scan_item(it, naff, iuf_u, nname, is_wishlist, tracklists=None):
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
                }
                cand[key] = entry
            entry["score"] += w
            entry["cooccur"] += 1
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

        neighbor_resps = _pmap(_fetch_neighbor, jobs, label="neighbor fetch")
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
            iuf_u = 1.0 / math.log2(2 + len(items))  # prolific-collector downweight
            tls = resp.get("tracklists")
            if not isinstance(tls, dict):
                tls = None
            for it in items:
                _scan_item(it, naff, iuf_u, nname, is_wishlist=is_wl, tracklists=tls)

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
            if eng_artist:
                a = entry.get("artist")
                a = a.strip().lower() if isinstance(a, str) else ""
                av = eng_artist.get(a, 0.0) if a else 0.0
                if av:
                    entry["score"] *= 1.0 + ENGAGE_ARTIST_BOOST * max(
                        -1.0, min(1.0, av / eng_art_norm))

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
            queue = [e for e in verify_order if _norm_url(e.get("releaseUrl"))]
            pos = 0
            while (pos < len(queue) and free_kept < want
                   and free_checked < FREE_VERIFY_HARD_CAP):
                room = FREE_VERIFY_HARD_CAP - free_checked
                batch, to_fetch = [], []
                while pos < len(queue) and len(to_fetch) < min(MAX_WORKERS, room):
                    e = queue[pos]
                    pos += 1
                    batch.append(e)
                    nu = _norm_url(e.get("releaseUrl"))
                    if nu not in free_status_cache and nu not in {
                            _norm_url(x.get("releaseUrl")) for x in to_fetch}:
                        to_fetch.append(e)
                statuses = _pmap(
                    lambda e: bandcamp_bot.release_free_status(
                        e["releaseUrl"], cookie=cookie),
                    to_fetch, label="free verify")
                free_checked += len(to_fetch)
                for e, status in zip(to_fetch, statuses):
                    free_status_cache[_norm_url(e.get("releaseUrl"))] = (
                        status if isinstance(status, dict) else {})
                for entry in batch:
                    if free_kept >= want:
                        break
                    status = free_status_cache.get(_norm_url(entry.get("releaseUrl"))) or {}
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

        # Greedy exploit fill: re-evaluate penalties against already-selected.
        # Penalties only ever shrink a score (eff <= score) and `remaining` is
        # sorted by score desc, so we can stop scanning as soon as a raw score
        # can't beat the best effective score found — same pick as a full
        # max() scan, at a fraction of the cost on big candidate pools.
        remaining = list(ranked)
        while remaining and len(selected) < n_exploit:
            best_i, best_eff = 0, -1.0
            for i, e in enumerate(remaining):
                if e["score"] <= best_eff:
                    break
                v = _eff(e)
                if v > best_eff:
                    best_i, best_eff = i, v
            best = remaining.pop(best_i)
            selected.append(best)
            picked_ids.add(best["_key"])
            bid = best.get("band_id")
            gid = best.get("genre_id")
            if bid is not None:
                band_count[bid] = band_count.get(bid, 0) + 1
            if gid is not None:
                genre_count[gid] = genre_count.get(gid, 0) + 1
            lk = _label_key(best)
            if lk is not None:
                label_count[lk] = label_count.get(lk, 0) + 1
            solo = _solo(best)
            if solo:
                solo_count[solo] = solo_count.get(solo, 0) + 1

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
                selected.append(chosen)
                picked_ids.add(chosen["_key"])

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
                if entry["_key"] in picked_ids:
                    continue
                selected.append(entry)
                picked_ids.add(entry["_key"])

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
                    "stream": entry["stream"],
                    "score": entry["score"],
                    "cooccur": cooccur,
                    "reason": reason,
                }
            )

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
                        "stream": r.preview_stream, "score": 0.0, "cooccur": 0,
                        "reason": f"Free {tag.replace('-', ' ')} pick",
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
            },
        }
    except Exception as e:  # noqa: BLE001 — absolute backstop, never raise
        import traceback
        _log(f"build_feed failed: {type(e).__name__}: {e}\n{traceback.format_exc()}")
        return {"ok": False, "error": str(e), "tracks": []}
