#!/usr/bin/env python3
"""
Discovery builders on top of ``api``:

* ``new_releases``  — "My Feed": the latest releases from the artists/labels
  you follow (your Bandcamp follows via the fan home feed, plus artists the app
  follows locally after a download), newest first, with genre tags so the UI
  can narrow it (e.g. only minimal / afro-house).
* ``supporters`` / ``fan_crate`` — who bought a release, and any fan's
  collection or wishlist as a playable crate.
* ``supporter_radio`` — "fans who bought this also bought": item-based
  collaborative filtering over a release's supporters' collections.

Stdlib only, defensive like the rest of the backend: public functions never
raise; failures come back as ``{"ok": False, "error": ...}``.
"""
from __future__ import annotations

import collections
import email.utils
import http.client
import math
import re
import sys
import threading
import time

import api
import bandcamp_bot
from feed import MAX_WORKERS, _norm_url, _pmap, _tralbum_key

try:
    import netcache
except Exception:  # noqa: BLE001
    netcache = None

LOCAL_BAND_TTL = 6 * 3600

LOG_C = math.log(2_000_000)
LABEL_PENALTY = 0.75   # supporter radio: 0.75 ** (already-picked same label)
BAND_PENALTY = 0.55    # supporter radio: 0.55 ** (already-picked same artist)


# Tags that say nothing about sound: decades, "bandcamp", "deep" alone, etc.
_NOISE_TAG = re.compile(r"^(\d0s|\d{4}s?|bandcamp|deep|music|new|vinyl|digital|ep|lp)$")


def _log(msg: str) -> None:
    print(f"[dig] {msg}", file=sys.stderr)


def _ts(date_str) -> float | None:
    try:
        return email.utils.parsedate_to_datetime(str(date_str)).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _price(price, is_set_price, currency) -> dict:
    """Normalize a story/collection price into the frontend's price info."""
    try:
        p = float(price) if price is not None else None
    except (TypeError, ValueError):
        p = None
    return {"free": p == 0.0, "nyp": is_set_price is False, "price": p,
            "currency": currency or ""}


# --------------------------------------------------------------------------- #
# My Feed — new releases from followed artists / labels
# --------------------------------------------------------------------------- #
def _d(v) -> dict:
    """`v` if it is a dict, else {} — for nested fields that may be null/odd."""
    return v if isinstance(v, dict) else {}


def _story_track(e: dict, tracks_by_id: dict) -> dict | None:
    if not isinstance(e, dict):
        return None
    ft = e.get("featured_track")
    tl = _d(tracks_by_id.get(ft)) if isinstance(ft, (int, str)) else {}
    stream = _d(tl.get("streaming_url")).get("mp3-128")
    tags, loc = [], []
    raw_tags = e.get("tags")
    for t in raw_tags if isinstance(raw_tags, list) else []:
        if not isinstance(t, dict) or not t.get("norm_name"):
            continue
        (loc if t.get("isloc") else tags).append(t["norm_name"])
    return {
        "title": tl.get("title") or e.get("featured_track_title") or e.get("item_title"),
        "album": e.get("item_title"),
        "artist": e.get("band_name"),
        "artistUrl": e.get("band_url"),
        "releaseUrl": e.get("item_url"),
        "rel": {"url": e.get("item_url"), "title": e.get("item_title")},
        "art_id": e.get("item_art_id"),
        "stream": stream,
        # the featured track's own id (a like wishlists just this track)
        "track_id": ft if (stream and isinstance(ft, (int, str))) else None,
        "duration": tl.get("duration") or e.get("featured_track_duration"),
        "item_id": e.get("tralbum_id") or e.get("item_id"),
        "item_type": e.get("tralbum_type") or "a",
        "band_id": e.get("band_id"),
        "genre_id": e.get("genre_id"),
        "label": e.get("label"),
        "tags": list(dict.fromkeys(tags))[:8],
        "location": loc[0] if loc else "",
        "date": _ts(e.get("story_date")),
        # release year; a new-release story without one is dated by the story itself
        "year": api.release_year(e.get("release_date")) or api.release_year(e.get("story_date")),
        "preorder": bool(e.get("is_preorder")),
        "price_info": _price(e.get("price"), e.get("is_set_price"), e.get("currency")),
        # num_streamable_tracks counts only previewable tracks (an EP can show 1),
        # so only a track release is certain here; albums are filled from the page.
        "n_tracks": 1 if str(e.get("tralbum_type") or "a").startswith("t") else None,
    }


def _bandcamp_feed(cookie: str, fan_id, days: int, max_pages: int, now: float):
    """Walk the fan home feed. Returns (new_releases, fan_picks, followed_ids)."""
    cutoff = now - days * 86400
    releases, picks = [], []
    older = None
    for _ in range(max_pages):
        resp = api.fan_feed(fan_id, older_than=older, cookie=cookie)
        st = resp.get("stories") if isinstance(resp, dict) else None
        if not isinstance(st, dict):
            if isinstance(resp, dict) and resp.get("error"):
                _log(f"fan feed: {resp['error']}")
            break
        entries = st.get("entries")
        entries = entries if isinstance(entries, list) else []
        tl_raw = st.get("track_list")
        by_id = {t.get("track_id"): t for t in (tl_raw if isinstance(tl_raw, list) else [])
                 if isinstance(t, dict) and isinstance(t.get("track_id"), (int, str))}
        fans = _d(resp.get("fan_info"))
        for e in entries:
            if not isinstance(e, dict):
                continue
            tr = _story_track(e, by_id)
            if not tr:
                continue
            if e.get("story_type") == "nr":
                tr["source"] = "bandcamp"
                releases.append(tr)
            elif e.get("story_type") == "fp":
                fid = e.get("fan_id")
                f = _d(fans.get(str(fid))) or (_d(fans.get(fid)) if isinstance(fid, (int, str)) else {})
                tr["reason"] = f"Bought by {f.get('name') or 'a fan you follow'}"
                tr["by_fan_id"] = fid
                picks.append(tr)
        # The cursor is epoch seconds but has arrived as a string before;
        # comparing str < float would raise and kill the whole feed.
        try:
            oldest = float(st.get("oldest_story_date"))
        except (TypeError, ValueError):
            oldest = None
        # Stop when the cursor doesn't move further back: comparing the float
        # `oldest` with the int we sent (`older`) never matched for fractional
        # stamps, so a stuck cursor re-fetched the same page max_pages times.
        if not entries or not oldest or oldest < cutoff or \
                (older is not None and int(oldest) >= older):
            break
        older = int(oldest)
    return releases, picks


def _release_keys(t: dict) -> list:
    """Every identity a release dict can be recognised by: its canonical URL
    and its (type, id). Two dicts sharing ANY key are the same release (same
    record reached via a custom domain vs *.bandcamp.com, a ?from= suffix, or
    one source lacking the URL)."""
    keys = []
    nu = _norm_url(t.get("releaseUrl") or _d(t.get("rel")).get("url"))
    if nu:
        keys.append(("u", nu))
    k = _tralbum_key(t.get("item_type"), t.get("item_id"))
    if k is not None:
        keys.append(k)
    return keys


def _dedupe_releases(tracks: list, merge_reasons: bool = False) -> list:
    """Order-preserving release dedupe. A later duplicate never replaces the
    kept one, but fills its gaps (stream, URL, tags...). With merge_reasons,
    fan-pick reasons are combined: "Bought by A, B and 2 more"."""
    seen: dict = {}
    out: list = []
    buyers: dict = {}
    for t in tracks:
        if not isinstance(t, dict):
            continue
        keys = _release_keys(t)
        if not keys:
            continue
        hit = next((seen[k] for k in keys if k in seen), None)
        if hit is None:
            idx = len(out)
            out.append(t)
            for k in keys:
                seen[k] = idx
            if merge_reasons:
                buyers[idx] = [t.get("reason")]
            continue
        kept = out[hit]
        for k in keys:            # learn the duplicate's other identities too
            seen.setdefault(k, hit)
        for f in ("stream", "releaseUrl", "duration", "art_id", "band_id",
                  "item_id", "genre_id", "label", "n_tracks", "date"):
            if kept.get(f) in (None, "") and t.get(f) not in (None, ""):
                kept[f] = t[f]
        if not kept.get("tags") and t.get("tags"):
            kept["tags"] = t["tags"]
        if merge_reasons and t.get("reason") and t.get("reason") not in buyers[hit]:
            buyers[hit].append(t.get("reason"))
    if merge_reasons:
        for idx, reasons in buyers.items():
            names = [r[len("Bought by "):] for r in reasons
                     if isinstance(r, str) and r.startswith("Bought by ")]
            if len(names) > 1:
                shown = ", ".join(names[:2])
                rest = len(names) - 2
                out[idx]["reason"] = (f"Bought by {shown}"
                                      + (f" and {rest} more" if rest > 0 else ""))
    return out


# Band-page scrapes are slow (a full HTML GET each) and band ids never change,
# so memoize per canonical artist URL for the life of the process. Misses are
# remembered for a while too (a page with no id won't grow one), but network
# errors are NOT cached so a transient failure is retried next time. Bounded
# (LRU) so a long session browsing thousands of artists can't grow it forever.
_BAND_ID_CACHE: collections.OrderedDict = collections.OrderedDict()
#                                    canonical url -> (band_id | None, stored_at)
_BAND_ID_MISS_TTL = 6 * 3600
_BAND_ID_MAX = 2000
_BAND_ID_LOCK = threading.Lock()


def resolve_band_id(artist_url: str, cookie: str | None = None):
    """Scrape a band page for its numeric id (data-band / band_id). None if not found."""
    if not isinstance(artist_url, str) or not artist_url.strip():
        return None
    base = artist_url.strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if base.endswith("/music"):
        base = base[: -len("/music")]
    key = _norm_url(base) or base.lower()
    with _BAND_ID_LOCK:
        hit = _BAND_ID_CACHE.get(key)
        if hit is not None:
            _BAND_ID_CACHE.move_to_end(key)
    if hit is not None:
        bid, at = hit
        if bid is not None or time.time() - at < _BAND_ID_MISS_TTL:
            return bid
    try:
        page = bandcamp_bot._get_text(base + "/music", cookie=cookie)
    except (OSError, ValueError, http.client.HTTPException) as e:
        # OSError covers urllib's URLError/HTTPError, timeouts, resets.
        _log(f"band id lookup failed for {artist_url}: {type(e).__name__}: {e}")
        return None
    bid = None
    for pat in (r'data-band="[^"]*?&quot;id&quot;:(\d+)', r'"band_id"\s*:\s*(\d+)',
                r'band_id=(\d+)'):
        m = re.search(pat, page or "")
        if m:
            bid = int(m.group(1))
            break
    with _BAND_ID_LOCK:
        _BAND_ID_CACHE[key] = (bid, time.time())
        _BAND_ID_CACHE.move_to_end(key)
        while len(_BAND_ID_CACHE) > _BAND_ID_MAX:
            _BAND_ID_CACHE.popitem(last=False)
    return bid


def _local_band_releases(f: dict, cutoff: float, cookie: str | None,
                         per_band: int) -> list:
    """Recent releases (newer than `cutoff`) of one locally-followed band."""
    bid = _as_int(f.get("band_id"))
    if bid is None:
        return []
    # One band's recent releases (a discography + up to `per_band` tracklists) are
    # kept LOCAL_BAND_TTL across restarts: My Feed re-reads them at most that often
    # instead of on every build (an app with ~100 local follows made 100-300 calls).
    ck = f"lbr:{bid}:{int(cutoff // 86400)}:{per_band}"
    if netcache is not None:
        hit = netcache.get(ck)
        if isinstance(hit, list):
            return [dict(t, artistUrl=t.get("artistUrl") or f.get("artistUrl")) for t in hit]
    out = _local_band_releases_fetch(f, bid, cutoff, cookie, per_band)
    if netcache is not None and out is not None:
        netcache.put(ck, out, LOCAL_BAND_TTL)
    return out or []


def _local_band_releases_fetch(f: dict, bid: int, cutoff: float, cookie, per_band: int):
    disco = api.band_discography(bid, cookie=cookie)
    if not isinstance(disco, dict) or not disco.get("ok"):
        if isinstance(disco, dict) and disco.get("error"):
            _log(f"discography for band {bid}: {disco.get('error')}")
        return None   # a failure: not cached
    items = disco.get("items")
    recent = [it for it in (items if isinstance(items, list) else [])
              if isinstance(it, dict) and _as_int(it.get("item_id")) is not None
              and (_ts(it.get("release_date")) or 0) >= cutoff][:per_band]
    out = []
    for it in recent:
        tt = "t" if str(it.get("item_type") or "a").lower().startswith("t") else "a"
        iid = _as_int(it.get("item_id"))
        d = api.tralbum_tracks(_as_int(it.get("band_id")) or bid, iid, tt, cookie=cookie)
        d = _d(d)
        tracks = d.get("tracks") if d.get("ok") and isinstance(d.get("tracks"), list) else []
        first = _d(tracks[0]) if tracks else {}
        out.append({
            "title": first.get("title") or it.get("title"),
            "album": it.get("title"),
            "artist": d.get("artist") or it.get("band_name") or f.get("artist"),
            "artistUrl": f.get("artistUrl"),
            "releaseUrl": d.get("url"),
            "rel": {"url": d.get("url"), "title": it.get("title")},
            "art_id": it.get("art_id"),
            "stream": first.get("stream"),
            "duration": first.get("duration"),
            "item_id": it.get("item_id"), "item_type": tt,
            "band_id": it.get("band_id") or bid,
            "tags": d.get("tags") if isinstance(d.get("tags"), list) else [],
            "date": _ts(it.get("release_date")),
            "year": api.release_year(it.get("release_date")) or d.get("year"),
            "n_tracks": d.get("n_tracks") or len(tracks) or None,
            "source": "local",
        })
    return out


def _as_int(v):
    try:
        return int(v) if v is not None and not isinstance(v, bool) else None
    except (TypeError, ValueError):
        return None


def _local_follow_releases(follows: list, skip_band_ids: set, days: int,
                           now: float, cookie: str | None, per_band: int = 2):
    """Recent releases from artists followed locally (not on Bandcamp).

    Bands are fetched on a bounded pool; one band failing (bad payload,
    network error) is logged and skipped without affecting the others.
    """
    cutoff = now - days * 86400
    skip = {_as_int(b) for b in skip_band_ids} - {None}
    todo, seen = [], set()
    for f in follows or []:
        if not isinstance(f, dict):
            continue
        bid = _as_int(f.get("band_id"))
        if bid is None or bid in skip or bid in seen:
            continue
        seen.add(bid)
        todo.append(f)
    results = _pmap(lambda f: _local_band_releases(f, cutoff, cookie, per_band),
                    todo, workers=MAX_WORKERS, label="local follow")
    return [t for r in results if r for t in r]


def new_releases(cookie: str | None, fan_id, local_follows=None, days: int = 45,
                 max_pages: int = 8, now: float | None = None) -> dict:
    """My Feed: latest releases by followed artists/labels, newest first.

    Returns {"ok", "tracks": [...], "fan_picks": [...], "tags": [[tag, n], ...],
    "stats": {...}}. Each track carries `date` (epoch), `tags`, `price_info`.
    """
    try:
        now = now or time.time()
        signed_in = bool(cookie and fan_id)

        # The home-feed walk (paginated, sequential by nature) and the
        # follows -> local discographies chain are independent: run both at
        # once. Each side failing degrades to empty rather than failing all.
        def _feed_side():
            return _bandcamp_feed(cookie, fan_id, days, max_pages, now) if signed_in \
                else ([], [])

        def _local_side():
            followed: set = set()
            if signed_in:
                rows = api.all_following(fan_id, "bands", cookie=cookie)
                followed = {b.get("band_id") for b in (rows if isinstance(rows, list) else [])
                            if isinstance(b, dict) and b.get("band_id") is not None}
            return followed, _local_follow_releases(local_follows or [], followed,
                                                    days, now, cookie)

        feed_res, local_res = _pmap(lambda fn: fn(), [_feed_side, _local_side],
                                    workers=2, label="my feed")
        releases, picks = feed_res or ([], [])
        followed_band_ids, local = local_res or (set(), [])

        def _date(t):
            d = t.get("date")
            return d if isinstance(d, (int, float)) else 0

        merged = _dedupe_releases(sorted(releases + local, key=_date, reverse=True))
        # The same release bought by several followed fans is one pick.
        picks = _dedupe_releases(picks, merge_reasons=True)
        counts: dict = {}
        for t in merged:
            for tg in t.get("tags") or []:
                if not isinstance(tg, str) or _NOISE_TAG.match(tg):
                    continue
                counts[tg] = counts.get(tg, 0) + 1
        top_tags = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:40]
        return {"ok": True, "tracks": merged, "fan_picks": picks, "tags": top_tags,
                "stats": {"bandcamp": len(releases), "local": len(local),
                          "following": len(followed_band_ids), "days": days}}
    except Exception as e:  # noqa: BLE001 — public API never raises; logged
        _log(f"new_releases failed: {type(e).__name__}: {e}")
        return {"ok": False, "error": str(e), "tracks": [], "fan_picks": [], "tags": []}


# --------------------------------------------------------------------------- #
# Supporters — who bought it, their crates, and supporter radio
# --------------------------------------------------------------------------- #
def supporters(item_type: str, item_id: int, cookie: str | None = None,
               count: int = 60) -> dict:
    """The fans who bought a release (newest supporters first)."""
    if _as_int(item_id) is None:
        return {"ok": False, "error": "bad item id", "fans": []}
    resp = api.tralbum_collectors(item_type, _as_int(item_id), count=count, cookie=cookie)
    rows = resp.get("results") if isinstance(resp, dict) else None
    if not isinstance(rows, list):
        return {"ok": False, "error": _d(resp).get("error") or "no supporters data",
                "fans": []}
    fans = [{
        "fan_id": r.get("fan_id"),
        "name": r.get("name") or r.get("username"),
        "username": r.get("username"),
        "url": r.get("url"),
        "image": api.image_url(r.get("image_id"), 42),
        "why": r.get("why"),                       # their note on this release
        "fav_track": r.get("fav_track_title"),
    } for r in rows if isinstance(r, dict) and r.get("fan_id")
        and isinstance(r.get("fan_id"), (int, str))]
    # The thumbs endpoint can repeat a fan across pages/sections.
    seen: set = set()
    fans = [f for f in fans if not (f["fan_id"] in seen or seen.add(f["fan_id"]))]
    return {"ok": True, "fans": fans}


def fan_crate(fan_id: int, kind: str = "collection", token: str | None = None,
              count: int = 40, cookie: str | None = None) -> dict:
    """A page of any fan's collection or wishlist as playable tracks."""
    fetch = api.wishlist_items if kind == "wishlist" else api.collection_items
    fid = _as_int(fan_id)
    if fid is None:
        return {"ok": False, "error": "bad fan id", "items": []}
    # Another fan's crate: cached 10 min (re-opening a fan, Fan Feed, radio).
    resp = fetch(fid, older_than_token=token, count=count, cookie=cookie, cache_ttl=600)
    if not isinstance(resp, dict) or resp.get("error"):
        err = _d(resp).get("error")
        # Bandcamp answers a hidden collection/wishlist with a bare {"error": true}.
        return {"ok": False, "error": err if isinstance(err, str) else f"this {kind} is private",
                "items": []}
    return {"ok": True, "items": api.collection_to_tracks(resp),
            "next_token": resp.get("last_token"),
            "more": bool(resp.get("more_available"))}


def supporter_radio(item_type: str, item_id: int, cookie: str | None = None,
                    owned=None, skip_urls=None, skip_artists=None,
                    fans: int = 16, per_fan: int = 60, limit: int = 60) -> dict:
    """ "Supporters of this also bought": score every release in the
    collections of a release's supporters.

    score(c) = sum over supporters u owning c of  iuf(u) * idf(c) * recency(u,c)
    then shrunk by co-occurrence (one fan's whim counts little), with a soft
    per-artist diversity penalty. iuf down-weights collectors who own
    everything; idf suppresses megahits everyone owns.
    """
    try:
        owned = set(owned or [])
        owned.add(item_id)
        seed_key = _tralbum_key(item_type, item_id)
        skip_urls = {u for u in map(_norm_url, skip_urls or []) if u}
        skip_artists = {a.strip().lower() for a in (skip_artists or [])
                        if isinstance(a, str)}
        sup = supporters(item_type, item_id, cookie=cookie, count=max(fans, 40))
        if not sup.get("ok"):
            return {"ok": False, "error": sup.get("error"), "tracks": []}
        now = time.time()
        cand: dict = {}
        used = 0
        mined = sup["fans"][:fans]
        # Fetch every supporter's crate on a bounded pool (input order kept,
        # per-fan failures isolated + logged); scoring stays single-threaded.
        crates = _pmap(lambda fan: api.collection_items(fan["fan_id"], count=per_fan,
                                                         cookie=cookie, cache_ttl=1800),
                       mined, label="supporter crate")
        for fan, resp in zip(mined, crates):
            items = resp.get("items") if isinstance(resp, dict) else None
            if not isinstance(items, list) or not items:
                continue
            used += 1
            fan_name = fan.get("name") or fan.get("username") or "a supporter"
            tls = _d(resp.get("tracklists"))
            iuf = 1.0 / math.log2(2 + len(items))
            for it in items:
                if not isinstance(it, dict):
                    continue
                tid = it.get("tralbum_id")
                key = _tralbum_key(it.get("tralbum_type"), tid)
                if key is None or tid in owned or key == seed_key:
                    continue
                # A track cut from the seed (or an owned) album isn't news.
                if it.get("album_id") is not None and it.get("album_id") in owned:
                    continue
                if _norm_url(it.get("item_url")) in skip_urls:
                    continue
                bname = it.get("band_name")
                if isinstance(bname, str) and bname.strip().lower() in skip_artists:
                    continue
                acc = max(1, _as_int(it.get("also_collected_count")) or 0)
                idf = max(0.0, LOG_C - math.log1p(acc))
                added = _ts(it.get("added"))
                rec = math.exp(-max(0.0, now - added) / (365 * 86400.0)) if added else 0.6
                e = cand.get(key)
                if e is None:
                    e = api.collection_item_to_track(it, tls) or {}
                    e.update({"_score": 0.0, "cooccur": 0, "_fans": [],
                              "_label": it.get("label_id") or (
                                  it.get("label").strip().lower()
                                  if isinstance(it.get("label"), str) and it.get("label").strip()
                                  else None)})
                    cand[key] = e
                elif not e.get("stream"):
                    st = api.item_stream(it, tls)
                    if st:
                        e["stream"], e["title"] = st["stream"], st.get("title") or e.get("title")
                e["_score"] += iuf * idf * (0.5 + 0.5 * rec)
                e["cooccur"] += 1
                if len(e["_fans"]) < 3 and fan_name not in e["_fans"]:
                    e["_fans"].append(fan_name)
        for e in cand.values():
            co = e["cooccur"]
            e["_score"] *= co / (co + 2.0)
            if _is_comp(e):
                e["_score"] *= 0.4
        ranked = sorted(cand.values(), key=lambda e: e["_score"], reverse=True)
        out, per_band, per_label = [], {}, {}

        def _eff(e):
            # Unknown band/label (None) must not be lumped together and
            # penalised as if they were one artist / one label.
            b, lab = e.get("band_id"), e.get("_label")
            pen = BAND_PENALTY ** per_band.get(b, 0) if b is not None else 1.0
            if lab is not None and lab != b:
                pen *= LABEL_PENALTY ** per_label.get(lab, 0)
            return e["_score"] * pen

        while ranked and len(out) < limit:
            # eff <= raw score and `ranked` is score-sorted: stop scanning once
            # no raw score can beat the best effective score seen.
            bi, bv = 0, -1.0
            for i, e in enumerate(ranked):
                if e["_score"] <= bv:
                    break
                v = _eff(e)
                if v > bv:
                    bi, bv = i, v
            best = ranked.pop(bi)
            b, lab = best.get("band_id"), best.pop("_label", None)
            if b is not None:
                per_band[b] = per_band.get(b, 0) + 1
            if lab is not None and lab != b:
                per_label[lab] = per_label.get(lab, 0) + 1
            co = best["cooccur"]
            first_fan = best["_fans"][0] if best["_fans"] else "a supporter"
            best["reason"] = (f"{co} supporters also bought this" if co >= 2
                              else f"In {first_fan}'s collection")
            best["score"] = round(best.pop("_score"), 4)
            best.pop("_fans", None)
            out.append(best)
        return {"ok": True, "tracks": out,
                "stats": {"supporters": len(sup["fans"]), "mined": used,
                          "candidates": len(cand)}}
    except Exception as e:  # noqa: BLE001 — public API never raises; logged
        _log(f"supporter_radio failed: {type(e).__name__}: {e}")
        return {"ok": False, "error": str(e), "tracks": []}


_COMP_RE = re.compile(r"\bva\b|v/a|various artists|compilation|\bvol\.?\s*\d|mixed by|"
                      r"dj[\s\-]?mix|best of|anthology", re.I)


def _is_comp(e: dict) -> bool:
    return bool(_COMP_RE.search(f"{e.get('artist') or ''} {e.get('album') or ''}"))
