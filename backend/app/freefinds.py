"""Free Finds: discovery of free / name-your-price (NYP) dance music.

Bandcamp's discover_web has no price filter, but its ``tag_norm_names`` are
AND-ed, and artists tag giveaways with tags like ``free-download`` or
``name-your-price``. Querying ``[genre, free-co-tag]`` (VALIDATED live, Dec
2026) turns a ~8% free hit rate (plain ``house``/``top``) into ~75-93%.

Pipeline:
  lanes   (genre tags x free co-tags, per pack)  -> fan out, bounded threads,
          every request still goes through bandcamp_bot's shared rate limiter
  pool    per (pack, slice, geoname) with per-lane resume cursors + TTL; an
          adaptive budget favours lanes with the best free yield
  classify  mass-upload / spam accounts go to their own bucket (never dropped)
  rank    recency, DJ-usefulness (track length/count), preview present,
          cross-lane agreement, owned/heard penalties, per-label diversity
  back in time  once a pool's co-tag lanes run dry, plain-genre lanes on the
          "new" slice page newest -> oldest through the genre's whole
          catalogue, so a pack (practically) never ends; see Pool.dry()

VALIDATED live (Dec 2026) for going back in time:
  * a discover_web listing is the full AND-ed tag set for ALL time:
    ["tech-house", "free-download"] reports resultCount 258 and pages to the
    end (cursor None after 4 full pages + 18), "top" and "new" alike (same 258
    urls). "new" is ordered by release date, newest first (page 0: Dec 2026 ->
    Jul 2026, page 1: -> Jul 2025, page 2: -> Oct 2022, page 3: -> 2018,
    page 4: -> 2012), so the cursor IS the "go back in time" control.
  * the co-tag universe of a single genre is small (tech-house: free-download
    258, free 44, name-your-price 7, free-music 10; freebie / giveaway / nyp /
    pwyw / free-track / free-edit 0), so a pack runs dry after ~10 requests.
  * the plain genre listing is huge (["tech-house"]: resultCount 93438) with a
    ~3% free hit rate (2 of 60 per page): slow, but it does not end.
  * `time_facet_id` is accepted but only NARROWS to recent weeks (0..7: about
    one week each, 7 = ~2 months ago at most; >= 8 or -1 -> DiscoverWebException),
    so it can't reach further back; paging the cursor deeper is the only way.

Standard library only. All network access goes through ``fetch`` (defaults to
``bandcamp_bot._post_json``) so tests can inject fixtures.
"""
from __future__ import annotations

import collections
import email.utils
import functools
import math
import random
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

import bandcamp_bot as bot

# discover_web slices that work (VALIDATED Dec 2026: "rec", "pop", "hot" and
# "bestselling" now return a DiscoverWebException).
VALID_SLICES = ("top", "new", "rand")

# Free co-tags, best first. Pool sizes seen with "house" (Dec 2026):
# free-download 1239 (75% $0), free 341 (70%), name-your-price 120 (93%),
# free-downloads 65, pay-what-you-want 26, free-dl 23, freedownload 20 (85%).
FREE_COTAGS = ("free-download", "name-your-price", "free", "free-downloads",
               "pay-what-you-want", "free-dl", "freedownload")

# pack id -> (label, lanes). A lane is a tuple of tags that are AND-ed. Tags
# that are ambiguous on their own ("minimal" = also minimalist classical,
# "garage" = garage rock) are paired with a dance tag. All names validated live.
GENRE_PACKS: dict = {
    "house":      ("House", [("house",)]),
    "deep-house": ("Deep House", [("deep-house",)]),
    "tech-house": ("Tech House", [("tech-house",)]),
    "minimal":    ("Minimal / Micro", [("microhouse",), ("minimal-house",),
                                       ("minimal", "techno"), ("minimal", "house")]),
    "techno":     ("Techno", [("techno",)]),
    "dub-techno": ("Dub Techno", [("dub-techno",)]),
    "acid":       ("Acid", [("acid-house",), ("acid", "techno"), ("acid", "house")]),
    "electro":    ("Electro", [("electro", "techno"), ("electro", "breaks"), ("electro",)]),
    "breaks":     ("Breaks", [("breaks",), ("breakbeat",)]),
    "disco":      ("Disco / Nu-Disco / Edits", [("disco",), ("nu-disco",),
                                                ("italo-disco",), ("edits",)]),
    "afro-house": ("Afro House", [("afro-house",)]),
    "melodic":    ("Melodic / Progressive", [("melodic-house",), ("melodic-techno",),
                                             ("progressive-house",)]),
    "uk-garage":  ("UK Garage / 2-Step", [("uk-garage",), ("2-step",), ("garage", "house")]),
    "jungle-dnb": ("Jungle / DnB", [("jungle",), ("drum-and-bass",)]),
    "lofi-house": ("Lo-Fi House", [("lo-fi-house",)]),
}
DANCE_ALL = "dance-all"
DEFAULT_PACK = DANCE_ALL
ELECTRONIC_GENRE_ID = 10

POOL_TTL = 30 * 60
MAX_WORKERS = 3          # overlaps latency; the shared limiter caps the rate
DEFAULT_BUDGET = 10      # discover requests per call (adaptive, see scan())
MAX_BUDGET = 40
PAGE_SIZE = 60
LANE_MAX_ERRORS = 3      # consecutive failures before a lane is given up on
MAX_POOLS = 12           # pools kept in memory (least recently used dropped first)
POOL_MAX_ITEMS = 4000    # items kept in memory; past this, served / hidden / seen
                         # items are evicted so the pool keeps growing (back in time)
KEEP_SERVED_TAIL = 240   # the most recently served items are never evicted (re-reads)
BACK_SLICE = "new"       # back-in-time lanes: newest -> oldest by release date
MIN_FILL = 12            # a page with fewer fresh picks than this may spend...
RESCUE_BUDGET = MAX_WORKERS   # ...one extra wave of requests before coming back short
EMPTY_BUDGET = 20        # requests one call may spend rather than return an EMPTY page
PREFETCH_WAVES = 3       # background waves queued after a page that left the pool thin


def packs() -> list:
    """Pack metadata for the UI."""
    out = [{"id": DANCE_ALL, "label": "All dance", "tags": sorted(
        {t for _, lanes in GENRE_PACKS.values() for lane in lanes for t in lane})}]
    for pid, (label, lanes) in GENRE_PACKS.items():
        out.append({"id": pid, "label": label,
                    "tags": sorted({t for lane in lanes for t in lane})})
    return out


def pack_ids(pack) -> list:
    """The genre pack ids selected by `pack`: one id, a comma-separated list
    ("house,techno") or a list. Unknown ids are dropped; an empty selection or
    one that includes "dance-all" means every pack ([] = All dance)."""
    raw = pack.split(",") if isinstance(pack, str) else list(pack or [])
    want = {str(p).strip().lower() for p in raw if str(p).strip()}
    if not want or DANCE_ALL in want:
        return []
    return [p for p in GENRE_PACKS if p in want]     # canonical (GENRE_PACKS) order


def normalize_pack(pack) -> str:
    """Canonical pack key: "dance-all", one pack id, or several ids joined by
    commas in GENRE_PACKS order, so "techno,house" and "house,techno" share one
    pool. Anything unknown falls back to All dance."""
    ids = pack_ids(pack)
    if not ids or len(ids) == len(GENRE_PACKS):
        return DANCE_ALL
    return ",".join(ids)


def pack_label(pack) -> str:
    ids = pack_ids(pack)
    if not ids:
        return "All dance"
    return " + ".join(GENRE_PACKS[p][0] for p in ids)


def pack_lanes(pack: str, deep: bool = False, extra_tags=None, rng=None) -> list:
    """Lanes (tag tuples) for a pack, ordered so that the first budget covers
    every genre with the best co-tag before going deeper. Custom tags
    (`extra_tags`) form their own pack. Several packs ("house,techno") give the
    union of their lanes, round-robin so every selected style leads early.
    `deep` adds plain-genre lanes (no co-tag) at the end, for NYP releases
    nobody tagged as free."""
    multi = pack_ids(pack) if isinstance(pack, str) and "," in pack else []
    if extra_tags:
        genres = [tuple(t for t in extra_tags if t)]
    elif len(multi) > 1:
        per = [GENRE_PACKS[p][1] for p in multi]
        genres = []
        for i in range(max(len(x) for x in per)):
            genres += [x[i] for x in per if i < len(x)]
    elif multi:
        genres = list(GENRE_PACKS[multi[0]][1])
    elif pack == DANCE_ALL or pack not in GENRE_PACKS:
        # Round-robin over packs so a small budget still spans every style.
        per = [GENRE_PACKS[p][1] for p in GENRE_PACKS]
        if rng is not None:
            rng.shuffle(per)       # vary which styles lead each fresh pool
        genres = []
        for i in range(max(len(x) for x in per)):
            genres += [x[i] for x in per if i < len(x)]
    else:
        genres = list(GENRE_PACKS[pack][1])
    lanes = [g + (c,) for c in FREE_COTAGS for g in genres]
    if deep:
        lanes += genres
    return lanes


# --------------------------------------------------------------------------- #
# Parsing / free detection
# --------------------------------------------------------------------------- #
def free_kind(raw: dict) -> str | None:
    """'free_download' | 'nyp' | 'free' for $0 items, None if paid/unknown.

    discover_web: price.amount is in cents; isSetPrice False means "or more"
    (so $0 + not set = name-your-price); isFreeDownload marks plain freebies."""
    if raw.get("isFreeDownload") or raw.get("is_free_download"):
        return "free_download"
    price = raw.get("price")
    amount = price.get("amount") if isinstance(price, dict) else None
    if not isinstance(amount, (int, float)) or amount != 0:
        return None
    set_price = raw.get("isSetPrice", raw.get("is_set_price"))
    return "free" if set_price else "nyp"


_SAMPLE_RE = re.compile(r"sample[\s-]*pack|\bloops?\b|\bstabs\b|\bone[\s-]*shots?\b|"
                        r"\bdrum[\s-]*kit\b|\bpresets?\b|\bsamples\b", re.I)
_DJ_RE = re.compile(r"\bedits?\b|\bremix(es)?\b|\brework\b|\bbootleg\b|\bdub\b|"
                    r"\btools?\b|\bre-?edit\b|\bvip\b|\bep\b", re.I)
_GENERIC_RE = re.compile(r"^\s*(track|untitled|song|beat|demo|test|new)\s*#?\d*\s*$|"
                         r"^\s*\d+\s*$|^\s*vol(ume)?\.?\s*\d+\s*$|^\s*\W*\s*$", re.I)
_SPAM_RE = re.compile(r"type[\s-]*beat|royalty[\s-]*free|copyright[\s-]*free|"
                      r"no[\s-]*copyright|ai[\s-]*generated|\bfor (tiktok|youtube)\b|"
                      r"study\s*music|sleep\s*music|\d{2,}\s*(hits|songs|tracks)\b", re.I)


def release_kind(item: dict) -> str:
    """'sample_pack' | 'dj_mix' | 'release'."""
    n = item.get("track_count") or 0
    dur = item.get("duration") or 0
    avg = dur / n if n and dur else None
    if _SAMPLE_RE.search(item.get("title") or "") or (avg is not None and avg < 45 and n >= 10):
        return "sample_pack"
    if n == 1 and dur > 1800:
        return "dj_mix"
    return "release"


def parse(raw: dict, lane: tuple) -> dict | None:
    """One discover_web result -> enriched dict (Release fields + extras), or
    None when not free."""
    kind = free_kind(raw)
    if kind is None:
        return None
    rel = bot._parse_result(raw)
    if not rel.url:
        return None
    d = asdict(rel)
    pd = raw.get("playerData") or {}
    d.update({
        "free_kind": kind,
        "preorder": bool(raw.get("isAlbumPreorder") or pd.get("isPreorder")),
        "album_artist": raw.get("albumArtist") or "",
        "duration": raw.get("duration") or d.get("duration"),
        "lanes": ["+".join(lane)],
        "genre_tags": [t for t in lane if t not in FREE_COTAGS],
        "first_seen": time.time(),
    })
    d["kind"] = release_kind(d)
    return d


# --------------------------------------------------------------------------- #
# Mass-upload classifier
# --------------------------------------------------------------------------- #
@functools.lru_cache(maxsize=4096)
def _ts(date_str: str) -> float | None:
    # Pure, and called for every item on every score/classify pass: memoized.
    if not date_str:
        return None
    try:
        return time.mktime(time.strptime(date_str[:10], "%Y-%m-%d"))
    except ValueError:
        try:
            return email.utils.parsedate_to_datetime(date_str).timestamp()
        except (TypeError, ValueError):
            return None


def _max_in_window(stamps: list, days: float) -> int:
    stamps = sorted(stamps)
    best, j = 0, 0
    for i, s in enumerate(stamps):
        while s - stamps[j] > days * 86400:
            j += 1
        best = max(best, i - j + 1)
    return best


def classify(items: list) -> dict:
    """Assign item['bucket'] ('curated' | 'mass_upload') and
    item['bucket_reasons'] to every item, in place. Signals are per account
    (band_url), computed over the pool we have seen. Strong signal -> mass
    upload; two weak signals -> mass upload. Returns {account: reasons}."""
    by_band: dict = {}
    for it in items:
        by_band.setdefault((it.get("label_url") or it.get("artist") or "").lower(), []).append(it)
    verdicts = {}
    for band, rels in by_band.items():
        strong, weak = [], []
        stamps = [s for s in (_ts(r.get("release_date") or "") for r in rels) if s]
        n30 = _max_in_window(stamps, 30) if stamps else 0
        # A label/netlabel page hosts many different artists: a big catalogue
        # there is normal, so only a much faster release rate counts.
        artists = {(r.get("artist") or "").strip().lower() for r in rels}
        is_label = len(artists) >= 4 and len(artists) >= 0.3 * len(rels)
        hi, lo = (12, 6) if is_label else (8, 4)
        if n30 >= hi:
            strong.append(f"{n30} releases in 30d")
        elif n30 >= lo:
            weak.append(f"{n30} releases in 30d")
        if len(rels) >= 15 and not is_label:
            weak.append(f"{len(rels)} releases in scan")
        days: dict = {}
        for r in rels:
            if r.get("release_date"):
                days[r["release_date"][:10]] = days.get(r["release_date"][:10], 0) + 1
        same = max(days.values()) if days else 0
        if same >= 4:
            strong.append(f"{same} releases same day")
        titles = [r.get("title") or "" for r in rels]
        if any(_SPAM_RE.search(t) for t in titles):
            strong.append("spam keywords")
        if titles and sum(1 for t in titles if _GENERIC_RE.search(t)) * 2 >= len(titles):
            weak.append("generic titles")
        if any((r.get("track_count") or 0) >= 50 for r in rels):
            weak.append("huge track dump")
        if rels and all(r.get("kind") == "sample_pack" for r in rels) and len(rels) >= 2:
            weak.append("sample-pack account")
        reasons = strong + weak
        mass = bool(strong) or len(weak) >= 2
        for r in rels:
            r["bucket"] = "mass_upload" if mass else "curated"
            r["bucket_reasons"] = reasons if mass else []
        if mass:
            verdicts[band] = reasons
    return verdicts


# --------------------------------------------------------------------------- #
# Ranking
# --------------------------------------------------------------------------- #
def score(item: dict, now: float | None = None, owned=(), heard=()) -> float:
    now = now or time.time()
    s = 0.0
    ts = _ts(item.get("release_date") or "")
    if ts:
        age_days = (now - ts) / 86400
        s += 1.5 * math.exp(-max(age_days, 0) / 365)       # fresh is better
        if age_days < -1 or item.get("preorder"):
            s -= 0.6                                        # $0 pre-order: not downloadable yet
    n = item.get("track_count") or 0
    dur = item.get("duration") or 0
    avg = dur / n if n and dur else None
    kind = item.get("kind") or release_kind(item)
    if kind == "sample_pack":
        s -= 2.5
    elif kind == "dj_mix":
        s -= 0.8
    if avg is not None and 180 <= avg <= 720:
        s += 0.6                                            # club-length tracks
    if 1 <= n <= 8:
        s += 0.4                                            # singles / EPs
    elif n > 20:
        s -= 0.4                                            # giant comps
    s += 0.5 if item.get("preview_stream") else -1.5
    if item.get("genre_id") == ELECTRONIC_GENRE_ID:
        s += 0.3
    s += 0.25 * min(len(item.get("lanes") or []) - 1, 3)    # found via several lanes
    if _DJ_RE.search(item.get("title") or ""):
        s += 0.3
    if item.get("verified_free") is False:
        s -= 5
    if item.get("requires_email"):
        s -= 0.2
    if item.get("is_owned") or (item.get("item_id") in owned if owned else False):
        s -= 3
    if item.get("is_wishlisted"):
        s -= 1
    if heard and item.get("url") in heard:
        s -= 1.5
    return round(s, 3)


def rank(items: list, now=None, owned=(), heard=(), per_label: int = 2,
         jitter: float = 0.0, rng=None, limit: int | None = None) -> list:
    """Score + greedy diversity re-rank: each further pick from the same
    account loses 0.8, and past `per_label` picks drops behind everyone else.
    With `limit`, only the first `limit` picks are diversified (the greedy pass
    is O(n^2)); the rest follow by score — `find` only serves one page."""
    rng = rng or random
    for it in items:
        it["score"] = score(it, now, owned, heard)
    base = {id(it): it["score"] + (rng.random() * jitter if jitter else 0) for it in items}
    lab = {id(it): (it.get("label_url") or "").lower() for it in items}
    left = sorted(items, key=lambda it: -base[id(it)])
    out, counts = [], {}
    while left and (limit is None or len(out) < limit):
        # Same pick as max(left, key=effective score), but the penalties only
        # ever lower a score and `left` is sorted by base score, so the scan
        # stops once no base score can beat the best effective one found.
        bi, bv = 0, None
        for i, it in enumerate(left):
            b = base[id(it)]
            if bv is not None and b <= bv:
                break
            c = counts.get(lab[id(it)], 0)
            v = b - 0.8 * c - (100 if per_label and c >= per_label else 0)
            if bv is None or v > bv:
                bi, bv = i, v
        best = left.pop(bi)
        k = lab[id(best)]
        counts[k] = counts.get(k, 0) + 1
        out.append(best)
    return out + left


# --------------------------------------------------------------------------- #
# Pool + adaptive scanning
# --------------------------------------------------------------------------- #
class Pool:
    def __init__(self, key, lanes, slice_, geoname=None):
        self.key = key
        self.slice = slice_
        self.geoname = geoname
        self.lanes = list(lanes)
        self.cursor = {ln: "*" for ln in self.lanes}   # None == exhausted
        self.yields: dict = {}                           # lane -> (free, seen)
        self.lane_errors: dict = {}                      # lane -> consecutive failures
        self.items: dict = {}                            # url -> item
        self.order: list = []                            # served order (urls)
        self.served_bucket: dict = {}                    # url -> bucket when served
        self.session = None                              # client visit the served order belongs to
        # Back in time: once every lane above runs dry, the plain genre tags (no
        # free co-tag) are added on the "new" slice and paged ever deeper/older.
        self.back_lanes = list(dict.fromkeys(
            g for g in (tuple(t for t in ln if t not in FREE_COTAGS) for ln in self.lanes) if g))
        self.back_added = False
        self.lane_slice: dict = {}                       # lane -> slice override
        self.hidden: set = set()                         # never served (heard, hidden by the UI)
        self.seen: set = set()                           # served last, only once dry
        self.prefetching = False
        self.fg_waiting = 0                              # foreground calls waiting: prefetch yields
        self.stats = {"requests": 0, "results": 0, "free_hits": 0, "errors": 0}
        self.ts = time.time()
        self.lock = threading.RLock()

    def _go_back(self) -> None:
        if self.back_added or any(self.cursor.get(ln) is not None for ln in self.lanes):
            return
        self.back_added = True
        for ln in self.back_lanes:
            if ln not in self.cursor:        # a Deep-scan pool already pages these
                self.lanes.append(ln)
                self.cursor[ln] = "*"
                self.lane_slice[ln] = BACK_SLICE

    def dry(self) -> bool:
        """Nothing more anywhere back in time: every lane, back-in-time lanes
        included, ran dry. Adds the back-in-time lanes when the others run out."""
        self._go_back()
        return all(c is None for c in self.cursor.values())

    def evict(self) -> int:
        """Make room in a full pool: drop hidden items first, then served ones
        (except the most recent tail, so re-reads of the last pages still work),
        then seen ones, until it is back under ~90% of POOL_MAX_ITEMS."""
        target = int(POOL_MAX_ITEMS * 0.9)
        if len(self.items) < POOL_MAX_ITEMS:
            return 0
        tail = set(self.order[-min(KEEP_SERVED_TAIL, max(POOL_MAX_ITEMS // 4, 1)):])
        served = set(self.order)
        n0 = len(self.items)
        for pick in (lambda u: u in self.hidden,
                     lambda u: u in served and u not in tail,
                     lambda u: u in self.seen and u not in tail):
            for u in [u for u in self.items if pick(u)]:
                if len(self.items) <= target:
                    break
                del self.items[u]
        return n0 - len(self.items)

    def exhausted(self) -> bool:
        """Can't grow: dry everywhere back in time, or full of items that may
        still be served (nothing evictable)."""
        if self.dry():
            return True
        self.evict()
        return len(self.items) >= POOL_MAX_ITEMS

    def next_lanes(self, k: int) -> list:
        """Unstarted lanes first (in pack order), then started ones by free yield."""
        fresh = [ln for ln in self.lanes if self.cursor.get(ln) == "*"]
        started = [ln for ln in self.lanes
                   if self.cursor.get(ln) not in (None, "*")]
        started.sort(key=lambda ln: -(self.yields[ln][0] / max(self.yields[ln][1], 1))
                     if ln in self.yields else 0)
        return (fresh + started)[:k]


def _default_fetch(payload: dict, cookie=None) -> dict:
    return bot._post_json(bot.DISCOVER_URL, payload, cookie=cookie)


def _fetch_lane(pool: Pool, lane: tuple, fetch, cookie):
    payload = {"category_id": 0, "tag_norm_names": list(lane),
               "slice": pool.lane_slice.get(lane, pool.slice),
               "cursor": pool.cursor.get(lane) or "*", "size": PAGE_SIZE,
               "include_result_types": ["a"]}
    if pool.geoname:
        payload["geoname_id"] = pool.geoname
    try:
        return lane, fetch(payload, cookie), None
    except Exception as e:  # noqa: BLE001 — network / rate limit
        return lane, None, e


def scan(pool: Pool, budget: int, want_new: int, fetch=None, cookie=None,
         workers: int = MAX_WORKERS) -> int:
    """Spend up to `budget` discover requests growing `pool` until it gained
    `want_new` free items. Returns how many free items were added."""
    fetch = fetch or _default_fetch
    added = 0
    with pool.lock:
        spent = 0
        while spent < budget and added < want_new and not pool.exhausted():
            wave = pool.next_lanes(min(workers, budget - spent))
            if not wave:
                break
            if len(wave) == 1 or workers <= 1:
                results = [_fetch_lane(pool, ln, fetch, cookie) for ln in wave]
            else:
                with ThreadPoolExecutor(max_workers=len(wave)) as ex:
                    results = list(ex.map(lambda ln: _fetch_lane(pool, ln, fetch, cookie), wave))
            spent += len(wave)
            for lane, data, err in results:
                pool.stats["requests"] += 1
                if err is not None or not isinstance(data, dict):
                    pool.stats["errors"] += 1
                    print(f"[!] freefinds lane {lane}: {err}", file=sys.stderr)
                    # keep the cursor; but don't loop forever on a dead lane.
                    # Counted PER LANE: a pool-wide count killed every lane
                    # after its first hiccup once 6 errors had piled up anywhere.
                    n_err = pool.lane_errors.get(lane, 0) + 1
                    pool.lane_errors[lane] = n_err
                    if n_err >= LANE_MAX_ERRORS:
                        pool.cursor[lane] = None
                    continue
                pool.lane_errors.pop(lane, None)
                if data.get("error_type"):          # unknown tag / bad slice
                    pool.cursor[lane] = None
                    continue
                res = data.get("results") or []
                free = 0
                if not isinstance(res, list):
                    res = []
                for raw in res:
                    if not isinstance(raw, dict):
                        continue
                    it = parse(raw, lane)
                    if it is None:
                        continue
                    free += 1
                    old = pool.items.get(it["url"])
                    if old:
                        if it["lanes"][0] not in old["lanes"]:
                            old["lanes"].append(it["lanes"][0])
                            old["genre_tags"] = sorted(set(old["genre_tags"]) | set(it["genre_tags"]))
                        continue
                    pool.items[it["url"]] = it
                    added += 1
                f0, s0 = pool.yields.get(lane, (0, 0))
                pool.yields[lane] = (f0 + free, s0 + len(res))
                pool.stats["results"] += len(res)
                pool.stats["free_hits"] += free
                nc = data.get("cursor")
                pool.cursor[lane] = nc if (res and nc and nc != pool.cursor.get(lane)) else None
        pool.ts = time.time()
    return added


_POOLS: collections.OrderedDict = collections.OrderedDict()   # LRU, <= MAX_POOLS
_POOLS_LOCK = threading.Lock()


def get_pool(pack: str, slice_: str, geoname=None, deep=False, extra_tags=None,
             refresh=False, surprise=False) -> Pool:
    tags_key = ",".join(extra_tags or [])
    key = f"{pack}|{slice_}|{geoname or 0}|{int(deep)}|{tags_key}|{int(surprise)}"
    with _POOLS_LOCK:
        p = _POOLS.get(key)
        if p and not refresh and time.time() - p.ts < POOL_TTL:
            _POOLS.move_to_end(key)
            return p
        lanes = pack_lanes(pack, deep=deep, extra_tags=extra_tags,
                           rng=random if pack == DANCE_ALL else None)
        if surprise:
            random.shuffle(lanes)
        p = Pool(key, lanes, slice_, geoname)
        _POOLS[key] = p
        _POOLS.move_to_end(key)
        # drop stale pools, then the least recently used beyond the cap (every
        # distinct custom-tag search makes a pool of up to POOL_MAX_ITEMS items)
        now = time.time()
        for k in [k for k, v in _POOLS.items() if now - v.ts > POOL_TTL * 2]:
            _POOLS.pop(k, None)
        while len(_POOLS) > MAX_POOLS:
            _POOLS.popitem(last=False)
        return p


def find(pack: str = DEFAULT_PACK, slice_: str = "top", max_results: int = 60,
         offset: int = 0, bucket: str = "curated", budget: int = DEFAULT_BUDGET,
         geoname=None, deep=False, extra_tags=None, refresh=False, surprise=False,
         per_label: int = 2, owned=(), heard=(), excluded=None, verify: int = 0,
         verify_fn=None, fetch=None, cookie=None, now=None, session=None,
         seen=(), hide=(), prefetch=False) -> dict:
    """Serve one page of free finds. Pages are stable: `offset` indexes the
    pool's served order, so 'more' never repeats an item. Returns the payload
    for /api/freefinds (see server).

    `session` identifies one visit of the Free Finds page: a NEW session starts a
    fresh served order (the fetched pool is kept), so reopening the page doesn't
    replay the releases you already scrolled past. `seen` (releases you've seen or
    heard before) are left out of fresh picks and only come back once the pool is
    dry everywhere back in time. `hide` (e.g. heard releases the UI hides anyway)
    are never served, so pages come back full of rows the user will actually see.

    Never-ending: when the pack's lanes run dry the pool goes back in time (see
    Pool.dry) and a full pool evicts served / hidden items instead of stopping.
    A page may come back SHORT (even empty) while `more` is true: the next call
    keeps digging, and `cursor` points right after what was actually served, so
    nothing is skipped. With `prefetch`, a background thread (bandcamp_bot
    background priority) digs a couple more waves after a page left the pool thin."""
    if slice_ not in VALID_SLICES:
        slice_ = "rand" if surprise else "top"
    if surprise:
        slice_ = "rand"
    if bucket not in ("curated", "mass_upload", "all"):
        bucket = "curated"
    if not extra_tags and isinstance(pack, str) and "," in pack:
        pack = normalize_pack(pack)       # several packs: one order-independent pool key
    pool = get_pool(pack, slice_, geoname, deep, extra_tags, refresh, surprise)
    t0, req0 = time.time(), pool.stats["requests"]
    hide = set(hide or ())
    seen = set(seen or ()) - hide

    def eligible():
        items = list(pool.items.values())
        classify(items)               # over everything: hidden items still inform it
        items = [it for it in items if it["url"] not in hide]
        if excluded:
            items = [it for it in items if not excluded(it)]
        return items

    def in_bucket(it):
        return bucket == "all" or it.get("bucket", "curated") == bucket

    pool.fg_waiting += 1              # a background prefetch stops after its wave
    pool.lock.acquire()
    pool.fg_waiting -= 1
    try:
        pool.hidden, pool.seen = hide, seen
        if session and session != pool.session:
            pool.session = session
            pool.order = []
            pool.served_bucket = {}
        served = set(pool.order)
        # grow until there are enough unserved items for this page
        # (counted per bucket: curated pages served earlier don't fill a
        # mass-upload page, and vice versa)
        need = offset + max_results - sum(
            1 for u in pool.order if bucket == "all" or pool.served_bucket.get(u) == bucket)
        spent = 0
        if (pack == DANCE_ALL or "," in pack) and pool.stats["requests"] == 0 and not extra_tags:
            spent = min(budget, 2 * MAX_WORKERS)
            scan(pool, spent, 10**6, fetch=fetch, cookie=cookie)
        while need > 0 and not pool.exhausted():
            avail = sum(1 for it in eligible() if in_bucket(it) and it["url"] not in served
                        and it["url"] not in seen)
            if avail >= need or (pool.back_added and avail >= MIN_FILL):
                break     # digging back in time is slow: serve what's here, prefetch the rest
            # Nearly nothing fresh for this page: allow one rescue wave past the budget,
            # and keep digging (bounded) rather than return an empty page.
            cap = (budget if avail >= min(need, MIN_FILL) else
                   budget + RESCUE_BUDGET if avail else max(budget + RESCUE_BUDGET, EMPTY_BUDGET))
            if spent >= cap:
                break
            step = min(cap - spent, max(MAX_WORKERS, math.ceil((need - avail) / 20)))
            before = pool.stats["requests"]
            scan(pool, step, need - avail, fetch=fetch, cookie=cookie)
            if pool.stats["requests"] == before:
                break                     # nothing left to ask for this call
            spent = pool.stats["requests"] - req0     # requests actually made
        items = eligible()
        pool_by_bucket = {"curated": 0, "mass_upload": 0}
        for it in items:
            pool_by_bucket[it.get("bucket", "curated")] += 1
        # Serve order is per bucket: page = served-in-bucket[offset:offset+max]
        ordered = [u for u in pool.order
                   if bucket == "all" or pool.served_bucket.get(u) == bucket]
        # Only the picks this page still needs get the O(n^2) diversity pass.
        want = max(0, offset + max_results - len(ordered))
        fresh = [it for it in items if it["url"] not in served and in_bucket(it)]
        unseen = [it for it in fresh if it["url"] not in seen] if seen else fresh
        ranked = rank(unseen, now=now, owned=owned, heard=heard, per_label=per_label,
                      jitter=1.0 if surprise else 0.0, limit=want)
        # Seen releases come back only once nothing unseen is left anywhere back in
        # time; while lanes remain, a short page says `more` and the next call digs on.
        dry = pool.dry()
        if seen and len(ranked) < want and dry:
            # Out of unseen releases: fall back to ones seen before, least recent last.
            ranked += rank([it for it in fresh if it["url"] in seen], now=now, owned=owned,
                           heard=heard, per_label=per_label, limit=want - len(ranked))
        for it in ranked:
            if len(ordered) >= offset + max_results:
                break
            if in_bucket(it):
                pool.order.append(it["url"])
                pool.served_bucket[it["url"]] = it.get("bucket", "curated")
                ordered.append(it["url"])
        window = ordered[offset:offset + max_results]
        page = [pool.items[u] for u in window if u in pool.items]
        placed = set(window)
        left = [it for it in fresh if it["url"] not in placed]
        left_unseen = sum(1 for it in left if it["url"] not in seen)
        exhausted = dry and not left
        thin = not dry and left_unseen < 2 * max_results
        back = pool.back_added
    finally:
        pool.lock.release()
    if prefetch and thin:
        _prefetch(pool, fetch, cookie)

    if verify and verify_fn:
        todo = [it for it in page[:verify] if it.get("verified_free") is None]

        def _verify(it):
            try:
                return verify_fn(it["url"]) or {}
            except Exception as e:  # noqa: BLE001
                print(f"[!] freefinds verify {it['url']}: {e}", file=sys.stderr)
                return None
        # Independent page fetches: overlap them (the shared limiter still
        # spaces the requests); results are applied on this thread.
        if len(todo) > 1:
            with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(todo))) as ex:
                statuses = list(ex.map(_verify, todo))
        else:
            statuses = [_verify(it) for it in todo]
        for it, st in zip(todo, statuses):
            if st is not None:
                it["verified_free"] = st.get("free")
                it["requires_email"] = st.get("requires_email")
        page = [it for it in page if it.get("verified_free") is not False]

    st = pool.stats
    return {
        "ok": True, "count": len(page), "results": page,
        # right after what was actually served: a short page skips nothing
        "cursor": str(offset + len(window)), "pack": pack, "slice": slice_,
        "bucket": bucket,
        "mass_upload_count": pool_by_bucket["mass_upload"],
        "curated_count": pool_by_bucket["curated"],
        "pool_size": len(pool.items), "exhausted": exhausted, "more": not exhausted,
        "back_in_time": back,
        "oldest": min((it.get("release_date") or "9999")[:10] for it in page) if page else None,
        "stats": {**st, "requests_this_call": st["requests"] - req0,
                  "free_rate": round(st["free_hits"] / st["results"], 3) if st["results"] else None,
                  "ms": int((time.time() - t0) * 1000)},
    }


def _prefetch(pool: Pool, fetch=None, cookie=None) -> None:
    """Dig a couple more waves in the background (bandcamp_bot.background():
    the user's own requests go first) so the next page is ready. One prefetch
    per pool at a time; it stops early when a foreground call is waiting."""
    with pool.lock:
        if pool.prefetching:
            return
        pool.prefetching = True

    def run():
        try:
            with bot.background():
                for _ in range(PREFETCH_WAVES):
                    if pool.fg_waiting:
                        break
                    with pool.lock:
                        if pool.exhausted():
                            break
                        scan(pool, MAX_WORKERS, PAGE_SIZE, fetch=fetch, cookie=cookie)
        except Exception as e:  # noqa: BLE001 — best effort
            print(f"[!] freefinds prefetch: {e}", file=sys.stderr)
        finally:
            pool.prefetching = False
    threading.Thread(target=run, name="ff-prefetch", daemon=True).start()


def smart_search(tags: list, slice_: str = "top", max_results: int = 40,
                 budget: int = 8, geoname=None, fetch=None, cookie=None,
                 heard=(), owned=()) -> list:
    """Free-only search for arbitrary user tags: fans the tags out across the
    free co-tags (curated + mass-upload both kept, mass ones last)."""
    res = find(pack="custom", slice_=slice_, max_results=max_results, bucket="all",
               budget=budget, geoname=geoname, extra_tags=[t.strip().lower().replace(" ", "-")
                                                           for t in tags if t.strip()],
               refresh=True, fetch=fetch, cookie=cookie, heard=heard, owned=owned)
    return sorted(res["results"], key=lambda it: it.get("bucket") == "mass_upload")
