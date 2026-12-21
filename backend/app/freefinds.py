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

Standard library only. All network access goes through ``fetch`` (defaults to
``bandcamp_bot._post_json``) so tests can inject fixtures.
"""
from __future__ import annotations

import email.utils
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


def packs() -> list:
    """Pack metadata for the UI."""
    out = [{"id": DANCE_ALL, "label": "All dance", "tags": sorted(
        {t for _, lanes in GENRE_PACKS.values() for lane in lanes for t in lane})}]
    for pid, (label, lanes) in GENRE_PACKS.items():
        out.append({"id": pid, "label": label,
                    "tags": sorted({t for lane in lanes for t in lane})})
    return out


def pack_lanes(pack: str, deep: bool = False, extra_tags=None, rng=None) -> list:
    """Lanes (tag tuples) for a pack, ordered so that the first budget covers
    every genre with the best co-tag before going deeper. Custom tags
    (`extra_tags`) form their own pack. `deep` adds plain-genre lanes (no
    co-tag) at the end, for NYP releases nobody tagged as free."""
    if extra_tags:
        genres = [tuple(t for t in extra_tags if t)]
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
    amount = (raw.get("price") or {}).get("amount")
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
def _ts(date_str: str) -> float | None:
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
         jitter: float = 0.0, rng=None) -> list:
    """Score + greedy diversity re-rank: each further pick from the same
    account loses 0.8, and past `per_label` picks drops behind everyone else."""
    rng = rng or random
    for it in items:
        it["score"] = score(it, now, owned, heard)
    base = {id(it): it["score"] + (rng.random() * jitter if jitter else 0) for it in items}
    left = sorted(items, key=lambda it: -base[id(it)])
    out, counts = [], {}
    while left:
        def eff(it):
            c = counts.get((it.get("label_url") or "").lower(), 0)
            return base[id(it)] - 0.8 * c - (100 if per_label and c >= per_label else 0)
        best = max(left, key=eff)
        left.remove(best)
        k = (best.get("label_url") or "").lower()
        counts[k] = counts.get(k, 0) + 1
        out.append(best)
    return out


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
        self.items: dict = {}                            # url -> item
        self.order: list = []                            # served order (urls)
        self.served_bucket: dict = {}                    # url -> bucket when served
        self.stats = {"requests": 0, "results": 0, "free_hits": 0, "errors": 0}
        self.ts = time.time()
        self.lock = threading.RLock()

    def exhausted(self) -> bool:
        return all(c is None for c in self.cursor.values())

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
    payload = {"category_id": 0, "tag_norm_names": list(lane), "slice": pool.slice,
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
                    # keep the cursor; but don't loop forever on a dead lane
                    if pool.stats["errors"] > 6:
                        pool.cursor[lane] = None
                    continue
                if data.get("error_type"):          # unknown tag / bad slice
                    pool.cursor[lane] = None
                    continue
                res = data.get("results") or []
                free = 0
                for raw in res:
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


_POOLS: dict = {}
_POOLS_LOCK = threading.Lock()


def get_pool(pack: str, slice_: str, geoname=None, deep=False, extra_tags=None,
             refresh=False, surprise=False) -> Pool:
    tags_key = ",".join(extra_tags or [])
    key = f"{pack}|{slice_}|{geoname or 0}|{int(deep)}|{tags_key}|{int(surprise)}"
    with _POOLS_LOCK:
        p = _POOLS.get(key)
        if p and not refresh and time.time() - p.ts < POOL_TTL:
            return p
        lanes = pack_lanes(pack, deep=deep, extra_tags=extra_tags,
                           rng=random if pack == DANCE_ALL else None)
        if surprise:
            random.shuffle(lanes)
        p = Pool(key, lanes, slice_, geoname)
        _POOLS[key] = p
        # drop stale pools
        for k in [k for k, v in _POOLS.items() if time.time() - v.ts > POOL_TTL * 2]:
            _POOLS.pop(k, None)
        return p


def find(pack: str = DEFAULT_PACK, slice_: str = "top", max_results: int = 60,
         offset: int = 0, bucket: str = "curated", budget: int = DEFAULT_BUDGET,
         geoname=None, deep=False, extra_tags=None, refresh=False, surprise=False,
         per_label: int = 2, owned=(), heard=(), excluded=None, verify: int = 0,
         verify_fn=None, fetch=None, cookie=None, now=None) -> dict:
    """Serve one page of free finds. Pages are stable: `offset` indexes the
    pool's served order, so 'more' never repeats an item. Returns the payload
    for /api/freefinds (see server)."""
    if slice_ not in VALID_SLICES:
        slice_ = "rand" if surprise else "top"
    if surprise:
        slice_ = "rand"
    if bucket not in ("curated", "mass_upload", "all"):
        bucket = "curated"
    pool = get_pool(pack, slice_, geoname, deep, extra_tags, refresh, surprise)
    t0, req0 = time.time(), pool.stats["requests"]

    def eligible():
        items = list(pool.items.values())
        classify(items)
        if excluded:
            items = [it for it in items if not excluded(it)]
        return items

    def in_bucket(it):
        return bucket == "all" or it.get("bucket", "curated") == bucket

    with pool.lock:
        served = set(pool.order)
        # grow until there are enough unserved items for this page
        need = offset + max_results - len(pool.order)
        spent = 0
        if pack == DANCE_ALL and pool.stats["requests"] == 0 and not extra_tags:
            spent = min(budget, 2 * MAX_WORKERS)
            scan(pool, spent, 10**6, fetch=fetch, cookie=cookie)
        while need > 0 and spent < budget and not pool.exhausted():
            avail = sum(1 for it in eligible() if in_bucket(it) and it["url"] not in served)
            if avail >= need:
                break
            step = min(budget - spent, max(MAX_WORKERS, math.ceil((need - avail) / 20)))
            scan(pool, step, need - avail, fetch=fetch, cookie=cookie)
            spent += step
        items = eligible()
        pool_by_bucket = {"curated": 0, "mass_upload": 0}
        for it in items:
            pool_by_bucket[it.get("bucket", "curated")] += 1
        ranked = rank([it for it in items if it["url"] not in served],
                      now=now, owned=owned, heard=heard, per_label=per_label,
                      jitter=1.0 if surprise else 0.0)
        # Serve order is per bucket: page = served-in-bucket[offset:offset+max]
        ordered = [u for u in pool.order
                   if bucket == "all" or pool.served_bucket.get(u) == bucket]
        for it in ranked:
            if len(ordered) >= offset + max_results:
                break
            if in_bucket(it):
                pool.order.append(it["url"])
                pool.served_bucket[it["url"]] = it.get("bucket", "curated")
                ordered.append(it["url"])
        page = [pool.items[u] for u in ordered[offset:offset + max_results] if u in pool.items]

    if verify and verify_fn:
        for it in page[:verify]:
            if it.get("verified_free") is None:
                try:
                    st = verify_fn(it["url"]) or {}
                    it["verified_free"] = st.get("free")
                    it["requires_email"] = st.get("requires_email")
                except Exception as e:  # noqa: BLE001
                    print(f"[!] freefinds verify {it['url']}: {e}", file=sys.stderr)
        page = [it for it in page if it.get("verified_free") is not False]

    st = pool.stats
    return {
        "ok": True, "count": len(page), "results": page,
        "cursor": str(offset + max_results), "pack": pack, "slice": slice_,
        "bucket": bucket,
        "mass_upload_count": pool_by_bucket["mass_upload"],
        "curated_count": pool_by_bucket["curated"],
        "pool_size": len(pool.items), "exhausted": pool.exhausted(),
        "stats": {**st, "requests_this_call": st["requests"] - req0,
                  "free_rate": round(st["free_hits"] / st["results"], 3) if st["results"] else None,
                  "ms": int((time.time() - t0) * 1000)},
    }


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
