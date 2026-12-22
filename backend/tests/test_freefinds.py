"""Offline tests for app/freefinds.py (free / NYP dance discovery).

Fixtures mirror the live discover_web shape validated in Dec 2026 (camelCase,
price.amount in cents, isSetPrice / isFreeDownload / isAlbumPreorder,
playerData.streamUrl). A fake `fetch` stands in for the network.
"""
from __future__ import annotations

import time
import unittest

import _support  # noqa: F401
import freefinds as ff

NOW = time.mktime(time.strptime("2026-12-19", "%Y-%m-%d"))
_ID = [1000]


def raw(title="Night Moves EP", band="Artist", amount=0, set_price=False,
        free_dl=False, tracks=4, duration=1500.0, date="2026-11-20",
        stream=True, preorder=False, genre=10, url=None, **kw):
    _ID[0] += 1
    slug = band.lower().replace(" ", "")
    r = {
        "itemId": _ID[0], "itemType": "a", "resultType": "a", "title": title,
        "itemUrl": url or f"https://{slug}.bandcamp.com/album/a{_ID[0]}?from=discover_page",
        "primaryImage": {"imageId": 5, "isArt": True}, "bandId": 7,
        "albumArtist": None, "bandName": band,
        "bandUrl": f"https://{slug}.bandcamp.com?from=discover_page",
        "isFreeDownload": free_dl, "isSetPrice": set_price,
        "price": {"amount": amount, "currency": "EUR", "is_money": True},
        "bandGenreId": genre, "bandLocation": "Berlin, Germany",
        "isAlbumPreorder": preorder, "releaseDate": f"{date} 00:00:00 UTC",
        "trackCount": tracks, "duration": duration,
        "isWishlisted": None, "isOwned": None,
        "playerData": {"title": "A1", "duration": 300.0,
                       "streamUrl": "https://t4.bcbits.com/stream/x" if stream else None},
    }
    r.update(kw)
    return r


def item(**kw):
    lane = kw.pop("lane", ("house", "free-download"))
    return ff.parse(raw(**kw), lane)


class FreeDetection(unittest.TestCase):
    def test_nyp_free_download_and_paid(self):
        self.assertEqual(ff.free_kind(raw(amount=0, set_price=False)), "nyp")
        self.assertEqual(ff.free_kind(raw(amount=0, set_price=True)), "free")
        self.assertEqual(ff.free_kind(raw(amount=500, free_dl=True)), "free_download")
        self.assertIsNone(ff.free_kind(raw(amount=100)))
        self.assertIsNone(ff.free_kind(raw(price={})))       # unknown price -> skip

    def test_parse_extras(self):
        it = item(preorder=True)
        self.assertEqual(it["free_kind"], "nyp")
        self.assertTrue(it["preorder"])
        self.assertEqual(it["lanes"], ["house+free-download"])
        self.assertEqual(it["genre_tags"], ["house"])
        self.assertEqual(it["url"].split("?")[0], it["url"])
        self.assertIsNone(ff.parse(raw(amount=300), ("house",)))

    def test_release_kind(self):
        self.assertEqual(item(title="100 FREE RAVE STABS SAMPLE PACK", tracks=100,
                              duration=74)["kind"], "sample_pack")
        self.assertEqual(item(title="Stuff", tracks=40, duration=900)["kind"], "sample_pack")
        self.assertEqual(item(title="Live at X", tracks=1, duration=3600)["kind"], "dj_mix")
        self.assertEqual(item()["kind"], "release")


class Packs(unittest.TestCase):
    def test_dance_all_round_robin_covers_every_pack_first(self):
        lanes = ff.pack_lanes(ff.DANCE_ALL)
        n_packs = len(ff.GENRE_PACKS)
        first = lanes[:n_packs]
        self.assertTrue(all(ln[-1] == "free-download" for ln in first))
        self.assertEqual(len({ln[0] for ln in first}), n_packs)  # one per pack

    def test_single_pack_and_deep_and_custom(self):
        lanes = ff.pack_lanes("house")
        self.assertEqual(lanes[0], ("house", "free-download"))
        self.assertEqual(len(lanes), len(ff.FREE_COTAGS))
        self.assertEqual(ff.pack_lanes("house", deep=True)[-1], ("house",))
        self.assertEqual(ff.pack_lanes("x", extra_tags=["acid", "techno"])[0],
                         ("acid", "techno", "free-download"))

    def test_ambiguous_tags_are_paired(self):
        for lane in ff.GENRE_PACKS["minimal"][1]:
            self.assertNotEqual(lane, ("minimal",))
        self.assertNotIn(("garage",), ff.GENRE_PACKS["uk-garage"][1])

    def test_packs_metadata(self):
        ids = [p["id"] for p in ff.packs()]
        self.assertEqual(ids[0], ff.DANCE_ALL)
        self.assertIn("jungle-dnb", ids)


class MultiPack(unittest.TestCase):
    def setUp(self):
        ff._POOLS.clear()

    def test_normalize_is_order_independent_and_drops_unknown(self):
        self.assertEqual(ff.normalize_pack("techno,house"), "house,techno")
        self.assertEqual(ff.normalize_pack(" House , techno ,bogus"), "house,techno")
        self.assertEqual(ff.normalize_pack("house"), "house")
        self.assertEqual(ff.normalize_pack("bogus"), ff.DANCE_ALL)
        self.assertEqual(ff.normalize_pack(""), ff.DANCE_ALL)
        self.assertEqual(ff.normalize_pack("house,dance-all"), ff.DANCE_ALL)
        self.assertEqual(ff.normalize_pack(",".join(ff.GENRE_PACKS)), ff.DANCE_ALL)

    def test_lanes_are_the_union_round_robin(self):
        lanes = ff.pack_lanes("house,acid")
        want = {g + (c,) for p in ("house", "acid") for g in ff.GENRE_PACKS[p][1]
                for c in ff.FREE_COTAGS}
        self.assertEqual(set(lanes), want)
        self.assertEqual(len(lanes), len(want))
        # both styles lead with the best co-tag before going deeper
        self.assertEqual(lanes[:2], [("house", "free-download"), ("acid-house", "free-download")])
        deep = ff.pack_lanes("house,acid", deep=True)
        self.assertIn(("house",), deep)
        self.assertIn(("acid", "techno"), deep)

    def test_find_serves_the_union_from_one_pool(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("h", 5)],
                             ("techno", "free-download"): [_page("t", 5)]})
        r = ff.find(pack="techno,house", max_results=8, budget=6, fetch=fake, now=NOW)
        self.assertEqual(r["pack"], "house,techno")
        titles = {i["title"] for i in r["results"]}
        self.assertTrue(any(t.startswith("h ") for t in titles))
        self.assertTrue(any(t.startswith("t ") for t in titles))
        lanes_hit = {c[0] for c in fake.calls}
        self.assertTrue(all(ln[0] in ("house", "techno") for ln in lanes_hit))
        n = len(fake.calls)
        r2 = ff.find(pack="house,techno", max_results=8, budget=6, fetch=fake, now=NOW)
        self.assertEqual(len(fake.calls), n)                  # same pool, either order
        self.assertEqual([i["url"] for i in r2["results"]], [i["url"] for i in r["results"]])


class MassUploadClassifier(unittest.TestCase):
    def test_normal_label_is_curated(self):
        items = [item(band="Banana Hill", title=f"Banana Hill Edits 00{i}",
                      date=f"2026-0{i}-10") for i in range(1, 4)]
        ff.classify(items)
        self.assertTrue(all(i["bucket"] == "curated" for i in items))
        self.assertTrue(all(i["bucket_reasons"] == [] for i in items))

    def test_burst_of_releases_in_30_days(self):
        items = [item(band="Spammy", title=f"Groove {i}", date=f"2026-11-{i + 1:02d}")
                 for i in range(9)]
        items.append(item(band="Good Label", title="Fine EP"))
        v = ff.classify(items)
        spam = [i for i in items if i["artist"] == "Spammy"]
        self.assertTrue(all(i["bucket"] == "mass_upload" for i in spam))
        self.assertIn("9 releases in 30d", spam[0]["bucket_reasons"])
        self.assertEqual(items[-1]["bucket"], "curated")
        self.assertEqual(len(v), 1)

    def test_same_day_batch(self):
        items = [item(band="Batch", title=f"Song {c}", date="2025-03-03") for c in "abcd"]
        ff.classify(items)
        self.assertEqual(items[0]["bucket"], "mass_upload")
        self.assertTrue(any("same day" in r for r in items[0]["bucket_reasons"]))

    def test_spam_keywords_single_release(self):
        items = [item(band="Beats4U", title="Dark Techno Type Beat (Royalty Free)")]
        ff.classify(items)
        self.assertEqual(items[0]["bucket"], "mass_upload")
        self.assertIn("spam keywords", items[0]["bucket_reasons"])

    def test_two_weak_signals_needed(self):
        one = [item(band="Shy", title="Untitled")]                       # generic only
        ff.classify(one)
        self.assertEqual(one[0]["bucket"], "curated")
        two = [item(band="Dump", title="Track 1", tracks=120, duration=600)]
        ff.classify(two)                                                 # generic + dump
        self.assertEqual(two[0]["bucket"], "mass_upload")
        self.assertIn("generic titles", two[0]["bucket_reasons"])
        self.assertIn("huge track dump", two[0]["bucket_reasons"])

    def test_netlabel_with_big_catalogue_is_curated(self):
        items = []
        for i in range(30):   # 30 free releases by many artists, ~5 per month
            it = item(band="Netlabel", title=f"Release {i} EP",
                      date=f"2026-{1 + i // 5:02d}-{1 + (i % 5) * 6:02d}")
            it["artist"] = f"Artist {i}"
            items.append(it)
        ff.classify(items)
        self.assertTrue(all(i["bucket"] == "curated" for i in items))

    def test_single_artist_rapid_fire_is_mass(self):
        items = [item(band="Solo", title=f"Groove {i}", date=f"2026-{1 + i // 4:02d}-{1 + i % 4 * 7:02d}")
                 for i in range(16)]   # 16 in scan + 4 per month
        ff.classify(items)
        self.assertEqual(items[0]["bucket"], "mass_upload")
        self.assertIn("16 releases in scan", items[0]["bucket_reasons"])

    def test_window_helper(self):
        d = 86400
        self.assertEqual(ff._max_in_window([0, 10 * d, 20 * d, 100 * d], 30), 3)
        self.assertEqual(ff._max_in_window([], 30), 0)


class Ranking(unittest.TestCase):
    def test_dj_useful_ep_beats_sample_pack_and_mix(self):
        ep = item(title="Warehouse Edits EP", tracks=3, duration=1200)
        pack = item(title="909 LOOPS SAMPLE PACK", tracks=196, duration=1237)
        mix = item(title="Summer Mix", tracks=1, duration=3600)
        out = ff.rank([pack, mix, ep], now=NOW)
        self.assertIs(out[0], ep)
        self.assertIs(out[-1], pack)

    def test_preview_recency_owned_heard(self):
        a = item(title="A", date="2026-12-01")
        old = item(title="B", date="2012-01-01")
        nostream = item(title="C", stream=False)
        self.assertGreater(ff.score(a, NOW), ff.score(old, NOW))
        self.assertGreater(ff.score(a, NOW), ff.score(nostream, NOW))
        base = ff.score(a, NOW)
        self.assertLess(ff.score(a, NOW, owned={a["item_id"]}), base - 2)
        self.assertLess(ff.score(a, NOW, heard={a["url"]}), base - 1)

    def test_preorder_and_multi_lane(self):
        a, b = item(title="Same"), item(title="Same")
        b["lanes"] = ["house+free-download", "house+name-your-price", "deep-house+free"]
        self.assertGreater(ff.score(b, NOW), ff.score(a, NOW))
        self.assertLess(ff.score(item(preorder=True), NOW), ff.score(item(), NOW))

    def test_per_label_diversity(self):
        big = [item(band="Big Label", title=f"EP {i}") for i in range(5)]
        small = [item(band=f"Small {i}", title="Single", date="2020-01-01") for i in range(3)]
        out = ff.rank(big + small, now=NOW, per_label=2)
        top5 = [o["artist"] for o in out[:5]]
        self.assertLessEqual(top5.count("Big Label"), 2)
        self.assertEqual(len(out), 8)                      # nothing dropped


class FakeBandcamp:
    """fetch(payload) fake: per-lane pages; records calls."""

    def __init__(self, pages, error_lanes=()):
        self.pages, self.error_lanes, self.calls = pages, set(error_lanes), []

    def __call__(self, payload, cookie=None):
        lane = tuple(payload["tag_norm_names"])
        self.calls.append((lane, payload["cursor"], payload["slice"]))
        if lane in self.error_lanes:
            return {"__api_special__": "exception",
                    "error_type": "Discover_1::DiscoverWebException"}
        pages = self.pages.get(lane, [])
        i = 0 if payload["cursor"] == "*" else int(payload["cursor"][1:])
        if i >= len(pages):
            return {"results": [], "cursor": None}
        return {"results": pages[i], "cursor": f"c{i + 1}" if i + 1 < len(pages) else None,
                "resultCount": 999}


def _page(prefix, n_free, n_paid=0):
    return ([raw(title=f"{prefix} EP {i}", band=f"{prefix}{i}") for i in range(n_free)]
            + [raw(title=f"{prefix} paid {i}", band=f"{prefix}p{i}", amount=700)
               for i in range(n_paid)])


class PoolAndFind(unittest.TestCase):
    def setUp(self):
        ff._POOLS.clear()

    def test_pages_are_stable_and_never_repeat(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 12, 3), _page("b", 12)],
                             ("house", "name-your-price"): [_page("c", 8)]})
        r1 = ff.find(pack="house", max_results=10, budget=5, fetch=fake, now=NOW)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["count"], 10)
        self.assertEqual(r1["cursor"], "10")
        n_calls = len(fake.calls)
        r1b = ff.find(pack="house", max_results=10, budget=5, fetch=fake, now=NOW)
        self.assertEqual([i["url"] for i in r1b["results"]], [i["url"] for i in r1["results"]])
        self.assertEqual(len(fake.calls), n_calls)          # served from the pool
        r2 = ff.find(pack="house", max_results=10, offset=10, budget=5, fetch=fake, now=NOW)
        self.assertFalse({i["url"] for i in r1["results"]} & {i["url"] for i in r2["results"]})
        self.assertEqual(r1["stats"]["free_hits"] + 0, r1["stats"]["free_hits"])
        self.assertIn("free_rate", r1["stats"])

    def test_invalid_lane_is_dropped_and_budget_respected(self):
        lanes = ff.pack_lanes("house")
        fake = FakeBandcamp({}, error_lanes=lanes)
        r = ff.find(pack="house", max_results=10, budget=4, fetch=fake, now=NOW)
        self.assertEqual(r["count"], 0)
        # An empty page may dig past the budget, but within EMPTY_BUDGET; every lane
        # (and the back-in-time plain-genre lane) is dropped after one error.
        self.assertLessEqual(len(fake.calls), len(lanes) + 1)
        self.assertLessEqual(len(fake.calls), ff.EMPTY_BUDGET)
        self.assertTrue(r["exhausted"])
        self.assertFalse(r["more"])

    def test_mass_upload_bucket_separate_and_kept(self):
        spam = [raw(title=f"Groove {i}", band="Spammer", date=f"2026-11-{i + 1:02d}")
                for i in range(8)]
        fake = FakeBandcamp({("house", "free-download"): [_page("g", 6) + spam]})
        cur = ff.find(pack="house", max_results=20, budget=2, fetch=fake, now=NOW)
        self.assertEqual(cur["mass_upload_count"], 8)
        self.assertTrue(all(i["bucket"] == "curated" for i in cur["results"]))
        self.assertEqual(cur["count"], 6)
        mass = ff.find(pack="house", max_results=20, bucket="mass_upload", budget=2,
                       fetch=fake, now=NOW)
        self.assertEqual(mass["count"], 8)
        self.assertTrue(all(i["bucket"] == "mass_upload" and i["bucket_reasons"]
                            for i in mass["results"]))

    def test_adaptive_prefers_high_yield_lanes(self):
        pool = ff.Pool("k", [("a", "x"), ("b", "x")], "top")
        pool.cursor = {("a", "x"): "c1", ("b", "x"): "c1"}
        pool.yields = {("a", "x"): (5, 60), ("b", "x"): (50, 60)}
        self.assertEqual(pool.next_lanes(1), [("b", "x")])
        pool.lanes.append(("c", "x"))
        pool.cursor[("c", "x")] = "*"
        self.assertEqual(pool.next_lanes(1), [("c", "x")])   # unstarted first

    def test_cross_lane_merge(self):
        shared = raw(title="Shared EP", band="Shared", url="https://s.bandcamp.com/album/x")
        fake = FakeBandcamp({("house", "free-download"): [[shared]],
                             ("house", "name-your-price"): [[dict(shared)]]})
        r = ff.find(pack="house", max_results=10, budget=7, fetch=fake, now=NOW)
        self.assertEqual(r["count"], 1)
        self.assertEqual(len(r["results"][0]["lanes"]), 2)

    def test_verify_drops_paid_and_flags_email(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("v", 3)]})
        urls = []

        def vf(u):
            urls.append(u)
            return {"free": len(urls) != 1, "requires_email": True}
        r = ff.find(pack="house", max_results=10, budget=7, verify=2, verify_fn=vf,
                    fetch=fake, now=NOW)
        self.assertEqual(len(urls), 2)
        self.assertEqual(r["count"], 2)
        self.assertTrue(any(i.get("requires_email") for i in r["results"]))

    def test_verify_pages_fetched_concurrently(self):
        import threading
        fake = FakeBandcamp({("house", "free-download"): [_page("w", 4)]})
        gate = threading.Barrier(2, timeout=5)

        def vf(u):
            gate.wait()          # only returns if a 2nd verification runs alongside
            return {"free": True}
        r = ff.find(pack="house", max_results=10, budget=7, verify=2, verify_fn=vf,
                    fetch=fake, now=NOW)
        self.assertEqual(sum(1 for i in r["results"] if i.get("verified_free")), 2)

    def test_pools_are_lru_capped(self):
        from unittest import mock
        fake = FakeBandcamp({})
        with mock.patch.object(ff, "MAX_POOLS", 3):
            for t in ("a", "b", "c"):
                ff.find(pack="custom", extra_tags=[t], budget=1, fetch=fake, now=NOW)
            ff.find(pack="custom", extra_tags=["a"], budget=1, fetch=fake, now=NOW)  # touch
            ff.find(pack="custom", extra_tags=["d"], budget=1, fetch=fake, now=NOW)
        self.assertEqual(len(ff._POOLS), 3)
        tags = {k.split("|")[4] for k in ff._POOLS}
        self.assertEqual(tags, {"a", "c", "d"})               # "b" was least recent

    def test_full_pool_evicts_served_and_keeps_growing(self):
        """A full pool stops fetching while nothing in it can go, then evicts
        served items (not stopping for good) so the next page digs further."""
        from unittest import mock
        fake = FakeBandcamp({("house", "free-download"): [_page("f", 10), _page("g", 10)]})
        with mock.patch.object(ff, "POOL_MAX_ITEMS", 10):
            r = ff.find(pack="house", max_results=30, budget=7, fetch=fake, now=NOW)
            self.assertEqual(r["pool_size"], 10)
            self.assertFalse(r["exhausted"])                    # full, not finished
            self.assertTrue(r["more"])
            self.assertLessEqual(len(fake.calls), ff.MAX_WORKERS)  # one wave, then stop
            self.assertNotIn("c1", [c[1] for c in fake.calls])     # no 2nd page fetched
            self.assertEqual(r["cursor"], "10")                 # right after what was served
            r2 = ff.find(pack="house", max_results=30, offset=10, budget=7, fetch=fake, now=NOW)
        self.assertIn("c1", [c[1] for c in fake.calls])
        self.assertEqual(r2["count"], 10)
        self.assertFalse({i["url"] for i in r["results"]} & {i["url"] for i in r2["results"]})
        self.assertTrue(all(i["title"].startswith("g ") for i in r2["results"]))

    def test_bad_slice_and_surprise(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("s", 3)]})
        r = ff.find(pack="house", slice_="rec", max_results=10, budget=1, fetch=fake, now=NOW)
        self.assertEqual(r["slice"], "top")
        r = ff.find(pack="house", surprise=True, max_results=10, budget=1, fetch=fake, now=NOW)
        self.assertEqual(r["slice"], "rand")
        self.assertTrue(fake.calls)
        self.assertTrue(all(c[2] in ff.VALID_SLICES for c in fake.calls))

    def test_smart_search_uses_cotags(self):
        fake = FakeBandcamp({("acid", "free-download"): [_page("q", 4)]})
        rows = ff.smart_search(["Acid"], max_results=10, budget=2, fetch=fake)
        self.assertEqual(len(rows), 4)
        self.assertEqual(fake.calls[0][0], ("acid", "free-download"))


class LaneErrors(unittest.TestCase):
    def test_errors_are_counted_per_lane(self):
        """One flaky lane must not get every other lane killed on its first
        hiccup (the old counter was pool-wide)."""
        bad, good = ("a", "x"), ("b", "x")
        pool = ff.Pool("k", [bad, good], "top")
        calls = {"n": 0}

        def fetch(payload, cookie=None):
            lane = tuple(payload["tag_norm_names"])
            if lane == bad:
                raise OSError("down")
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("one blip")         # good lane fails once...
            return {"results": [raw(title=f"G{calls['n']}", band=f"g{calls['n']}")],
                    "cursor": f"c{calls['n']}"}
        ff.scan(pool, budget=12, want_new=10**6, fetch=fetch, workers=1)
        self.assertIsNone(pool.cursor[bad])        # dead lane given up on
        self.assertIsNotNone(pool.cursor[good])    # ...but survives and keeps paging
        self.assertGreaterEqual(len(pool.items), 3)

    def test_odd_price_shape_is_not_free_and_does_not_raise(self):
        self.assertIsNone(ff.free_kind({"price": 0}))
        self.assertIsNone(ff.free_kind({"price": "free"}))

    def test_rank_limit_keeps_every_item(self):
        items = [item(title=f"T{i}", band="Same") for i in range(6)]
        full = ff.rank([dict(i) for i in items], now=NOW)
        part = ff.rank(items, now=NOW, limit=2)
        self.assertEqual(len(part), 6)
        self.assertEqual([i["url"] for i in part[:2]], [i["url"] for i in full[:2]])


class SearchPageResume(unittest.TestCase):
    """bandcamp_bot.search_page must not drop the rest of a page when
    max_results is reached part-way through it."""

    def test_resumes_mid_page(self):
        import bandcamp_bot as bot
        from unittest import mock
        page = [raw(title=f"P{i}", band=f"p{i}") for i in range(5)]
        sent = []

        def post(url, payload, cookie=None, timeout=30):
            sent.append(payload["cursor"])
            if payload["cursor"] == "*":
                return {"results": page, "cursor": "next"}
            return {"results": [], "cursor": None}
        with mock.patch.object(bot, "_post_json", post):
            r1, c1 = bot.search_page(["house"], "top", max_results=2)
            r2, c2 = bot.search_page(["house"], "top", max_results=10, cursor=c1)
        self.assertEqual([r.title for r in r1], ["P0", "P1"])
        self.assertEqual([r.title for r in r2], ["P2", "P3", "P4"])
        self.assertEqual(sent[:2], ["*", "*"])     # the same page, re-read
        self.assertIsNone(c2)

    def test_whole_page_used_moves_on(self):
        import bandcamp_bot as bot
        from unittest import mock
        page = [raw(title=f"P{i}", band=f"p{i}") for i in range(2)]
        with mock.patch.object(bot, "_post_json",
                               lambda *a, **k: {"results": page, "cursor": "next"}):
            rels, cur = bot.search_page(["house"], "top", max_results=2)
        self.assertEqual((len(rels), cur), (2, "next"))

    def test_parse_result_tolerates_odd_nested_fields(self):
        import bandcamp_bot as bot
        rel = bot._parse_result({"price": 0, "playerData": "x", "primaryImage": 5,
                                 "title": None, "itemUrl": 7, "albumArtist": "",
                                 "bandName": "Real Name", "releaseDate": 3})
        self.assertEqual(rel.artist, "Real Name")
        self.assertEqual((rel.url, rel.title, rel.release_date), ("", "", ""))

if __name__ == "__main__":
    unittest.main()


class VisitsDontReplay(unittest.TestCase):
    """A new visit (session) skips releases already seen; paging within a visit is stable."""
    def setUp(self):
        ff._POOLS.clear()

    def _fake(self):
        return FakeBandcamp({("house", "free-download"): [_page("a", 12), _page("b", 12)],
                             ("house", "name-your-price"): [_page("c", 12)]})

    def test_new_visit_skips_seen(self):
        fake = self._fake()
        v1 = ff.find(pack="house", max_results=10, budget=6, fetch=fake, now=NOW, session="v1")
        first = [i["url"] for i in v1["results"]]
        again = ff.find(pack="house", max_results=10, budget=6, fetch=fake, now=NOW, session="v1")
        self.assertEqual([i["url"] for i in again["results"]], first)        # same visit: stable
        v2 = ff.find(pack="house", max_results=10, budget=6, fetch=fake, now=NOW,
                     session="v2", seen=set(first))
        self.assertFalse(set(first) & {i["url"] for i in v2["results"]})     # new visit: nothing seen
        self.assertEqual(v2["count"], 10)

    def test_falls_back_to_seen_when_pool_runs_dry(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 5)],
                             ("house", "name-your-price"): [_page("c", 0)]})
        v1 = ff.find(pack="house", max_results=10, budget=6, fetch=fake, now=NOW, session="v1")
        seen = {i["url"] for i in v1["results"]}
        v2 = ff.find(pack="house", max_results=10, budget=6, fetch=fake, now=NOW,
                     session="v2", seen=seen)
        self.assertEqual({i["url"] for i in v2["results"]}, seen)            # never an empty page

    def test_digs_on_instead_of_replaying_seen_when_budget_is_spent(self):
        """Budget spent before the lanes ran dry: keep digging (bounded) for
        unseen releases instead of replaying seen ones."""
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 10), _page("b", 10), _page("d", 10)],
                             ("house", "name-your-price"): [_page("c", 10), _page("e", 10)]})
        v1 = ff.find(pack="house", max_results=10, budget=2, fetch=fake, now=NOW, session="v1")
        seen = {i["url"] for i in v1["results"]} | set(ff._POOLS[next(iter(ff._POOLS))].items)
        v2 = ff.find(pack="house", max_results=10, budget=1, fetch=fake, now=NOW,
                     session="v2", seen=seen)
        self.assertGreater(v2["count"], 0)                                    # not an empty page
        self.assertFalse(seen & {i["url"] for i in v2["results"]})           # ...and nothing seen


def _dated(prefix, n, year, band=None):
    """n free releases from `year` (newest first), like a "new"-slice page."""
    return [raw(title=f"{prefix} EP {i}", band=band or f"{prefix}{i}",
                date=f"{year}-{12 - (i % 12):02d}-01") for i in range(n)]


class BackInTime(unittest.TestCase):
    """Free Finds never runs empty: once the co-tag lanes run dry the pool pages
    the plain genre tags on the "new" slice, newest -> oldest."""
    def setUp(self):
        ff._POOLS.clear()

    def _fake(self, back_pages=4):
        return FakeBandcamp({
            ("tech-house", "free-download"): [_dated("co", 12, 2026)],
            ("tech-house",): [_dated(f"y{y}", 12, y) for y in range(2025, 2025 - back_pages, -1)],
        })

    def test_pool_extends_back_in_time_after_exhaustion(self):
        fake = self._fake()
        r1 = ff.find(pack="tech-house", max_results=12, budget=10, fetch=fake, now=NOW)
        self.assertEqual(r1["count"], 12)
        self.assertFalse(r1["back_in_time"])
        self.assertFalse(any(c[0] == ("tech-house",) for c in fake.calls))   # not needed yet
        r2 = ff.find(pack="tech-house", max_results=12, offset=12, budget=10, fetch=fake, now=NOW)
        self.assertEqual(r2["count"], 12)                                     # never empty
        self.assertTrue(r2["back_in_time"])
        self.assertFalse(r2["exhausted"])
        back = [c for c in fake.calls if c[0] == ("tech-house",)]
        self.assertTrue(back)
        self.assertTrue(all(c[2] == "new" for c in back))                    # newest -> oldest
        self.assertLess(r2["oldest"], "2026")
        # keeps going deeper (older) page after page until the listing really ends
        offset, years = 24, []
        for _ in range(6):
            r = ff.find(pack="tech-house", max_results=12, offset=offset, budget=10,
                        fetch=fake, now=NOW)
            offset = int(r["cursor"])
            if r["count"]:
                years.append(r["oldest"][:4])
            if r["exhausted"]:
                break
        self.assertTrue(r["exhausted"])
        self.assertEqual(offset, 12 + 12 * 4)                                # everything served once
        self.assertIn("2022", years)

    def test_never_an_empty_page_while_older_pages_exist(self):
        """Everything near the top is heard: dig past the budget (within the
        per-call request cap) rather than come back empty; a page cut short by the
        cap says `limited`, and the next call ("Dig deeper") carries on."""
        recent = [_dated(f"r{i}", 12, 2025) for i in range(5)]   # 5 pages, all heard
        old = [_dated("old", 12, 2019)]
        fake = FakeBandcamp({("tech-house", "free-download"): [_dated("co", 12, 2026)],
                             ("tech-house",): recent + old})
        heard = {ff.parse(x, ("tech-house",))["url"] for p in recent for x in p}
        heard |= {ff.parse(x, ("x",))["url"] for x in fake.pages[("tech-house", "free-download")][0]}
        kw = dict(pack="tech-house", max_results=12, budget=2, fetch=fake, now=NOW,
                  hide=heard, heard=heard, session="s")
        r = ff.find(**kw)
        # nothing fresh near the top: a user's request may dig past the open cap
        # (up to USER_DIG_MAX) rather than come back empty
        self.assertLessEqual(r["stats"]["requests_this_call"], ff.USER_DIG_MAX)
        if not r["count"]:
            self.assertTrue(r["limited"])
            self.assertTrue(r["more"])
            r = ff.find(offset=int(r["cursor"]), **kw)
            self.assertLessEqual(r["stats"]["requests_this_call"], ff.USER_DIG_MAX)
        self.assertGreater(r["count"], 0)
        self.assertTrue(r["back_in_time"])
        self.assertFalse(heard & {i["url"] for i in r["results"]})
        self.assertTrue(all(i["release_date"].startswith("2019") for i in r["results"]))

    def test_heard_is_hard_filtered_and_seen_only_returns_when_dry(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 10)]})
        v1 = ff.find(pack="house", max_results=10, budget=10, fetch=fake, now=NOW, session="v1")
        urls = [i["url"] for i in v1["results"]]
        heard, seen = set(urls[:5]), set(urls[5:])
        v2 = ff.find(pack="house", max_results=10, budget=10, fetch=fake, now=NOW,
                     session="v2", seen=seen | heard, hide=heard, heard=heard)
        got = {i["url"] for i in v2["results"]}
        self.assertFalse(got & heard)                  # heard: never, even when dry
        self.assertEqual(got, seen)                    # dry everywhere: seen ones come back
        self.assertTrue(v2["exhausted"])
        self.assertFalse(v2["more"])

    def test_short_page_cursor_skips_nothing(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 5), _page("b", 30)]})
        r1 = ff.find(pack="house", max_results=20, budget=1, fetch=fake, now=NOW)
        self.assertLess(r1["count"], 20)
        self.assertEqual(r1["cursor"], str(r1["count"]))
        self.assertTrue(r1["more"])
        r2 = ff.find(pack="house", max_results=20, offset=int(r1["cursor"]), budget=10,
                     fetch=fake, now=NOW)
        self.assertEqual(r2["count"], 20)
        self.assertFalse({i["url"] for i in r1["results"]} & {i["url"] for i in r2["results"]})

    def test_background_prefetch_digs_ahead(self):
        import threading
        from unittest import mock
        import bandcamp_bot
        inner = self._fake()
        bg_flags = []

        def fake(payload, cookie=None):          # records the priority of each request
            bg_flags.append((threading.current_thread().name.startswith(("ff-prefetch", "ff-scan")),
                             getattr(bandcamp_bot._PRIO, "bg", 0) > 0))
            return inner(payload, cookie)
        done = threading.Event()
        real = ff.scan

        def scan(*a, **kw):
            try:
                return real(*a, **kw)
            finally:
                if threading.current_thread().name == "ff-prefetch":
                    done.set()
        ff._PREFETCH_LOG.clear()
        with mock.patch.object(ff, "scan", scan), mock.patch.object(ff, "PREFETCH_IDLE_S", 0), \
                mock.patch.object(ff, "PREFETCH_QUIET_S", 0):
            r = ff.find(pack="tech-house", max_results=12, budget=1, fetch=fake, now=NOW,
                        prefetch=True)
            self.assertTrue(done.wait(5))
        pool = ff._POOLS[next(iter(ff._POOLS))]
        for _ in range(50):
            if not pool.prefetching:
                break
            time.sleep(0.02)
        fg_calls = r["stats"]["requests_this_call"]
        self.assertEqual(pool.stats["requests"], fg_calls + ff.MAX_WORKERS)   # one wave
        # every prefetch request ran at background priority, also on scan workers
        self.assertTrue(all(bg for in_bg_thread, bg in bg_flags[fg_calls:]))
        self.assertEqual(len(ff._PREFETCH_LOG), ff.MAX_WORKERS)

    def test_prefetch_waits_for_idle_and_respects_hourly_budget(self):
        from unittest import mock
        fake = self._fake()
        with mock.patch.object(ff, "_prefetch") as pf:
            ff.find(pack="tech-house", max_results=12, budget=1, fetch=fake, now=NOW,
                    prefetch=True)
        self.assertEqual(pf.call_count, 1)
        ff._POOLS.clear()
        # budget spent: the prefetch thread makes no request at all
        ff._PREFETCH_LOG.clear()
        ff._PREFETCH_LOG.extend([time.time()] * ff.PREFETCH_PER_HOUR)
        fake = self._fake()
        with mock.patch.object(ff, "PREFETCH_IDLE_S", 0), mock.patch.object(ff, "PREFETCH_QUIET_S", 0):
            r = ff.find(pack="tech-house", max_results=12, budget=1, fetch=fake, now=NOW,
                        prefetch=True)
            pool = ff._POOLS[next(iter(ff._POOLS))]
            for _ in range(100):
                if not pool.prefetching:
                    break
                time.sleep(0.02)
        self.assertEqual(len(fake.calls), r["stats"]["requests_this_call"])
        ff._PREFETCH_LOG.clear()
        # not idle yet (the pack was just used): nothing happens within the wait
        ff._POOLS.clear()
        fake = self._fake()
        with mock.patch.object(ff, "PREFETCH_MAX_WAIT_S", 0.3):
            r = ff.find(pack="tech-house", max_results=12, budget=1, fetch=fake, now=NOW,
                        prefetch=True)
            pool = ff._POOLS[next(iter(ff._POOLS))]
            for _ in range(200):
                if not pool.prefetching:
                    break
                time.sleep(0.02)
        self.assertEqual(len(fake.calls), r["stats"]["requests_this_call"])


class RequestCaps(unittest.TestCase):
    """Rate-limit safety: per-call and per-pool caps on discover requests."""
    def setUp(self):
        ff._POOLS.clear()

    def _all_heard(self):
        # 30 pages per lane, everything heard: a dig that never finds a fresh row
        pages = {ln: [_page(f"{'-'.join(ln)}{i}", 12) for i in range(30)]
                 for ln in ff.pack_lanes("dance-all", deep=False)}
        fake = FakeBandcamp(pages)
        heard = {ff.parse(x, ln)["url"] for ln, ps in pages.items() for p in ps for x in p}
        return fake, heard

    def test_open_and_more_are_capped(self):
        fake, heard = self._all_heard()
        kw = dict(pack="dance-all", max_results=20, fetch=fake, now=NOW, hide=heard,
                  heard=heard, session="s", budget=ff.MAX_BUDGET)
        # nothing fresh anywhere: each user request digs at most USER_DIG_MAX
        # (the floor that keeps a page from coming back empty), then says `limited`
        r = ff.find(**kw)
        self.assertLessEqual(len(fake.calls), ff.USER_DIG_MAX)
        self.assertTrue(r["limited"])
        n = len(fake.calls)
        r = ff.find(offset=int(r["cursor"]), **kw)
        self.assertLessEqual(len(fake.calls) - n, ff.USER_DIG_MAX)
        self.assertTrue(r["limited"])

    def test_opening_calls_share_one_allowance(self):
        fake, heard = self._all_heard()
        kw = dict(pack="dance-all", max_results=20, fetch=fake, now=NOW, hide=heard,
                  heard=heard, session="s", budget=ff.MAX_BUDGET, opening=True)
        r = ff.find(**kw)
        ff.find(offset=int(r["cursor"]), **kw)      # the visit's second opening call
        self.assertLessEqual(len(fake.calls), 2 * ff.USER_DIG_MAX)
        kw["session"] = "s2"                         # a new visit gets a new allowance
        n = len(fake.calls)
        ff.find(**kw)
        self.assertGreater(len(fake.calls), n)

    def test_runaway_client_loop_is_bounded_per_pool(self):
        fake, heard = self._all_heard()
        kw = dict(pack="dance-all", max_results=20, fetch=fake, now=NOW, hide=heard,
                  heard=heard, session="s", budget=ff.MAX_BUDGET)
        r = ff.find(**kw)
        for _ in range(30):                       # a client stuck in a fill loop
            r = ff.find(offset=int(r["cursor"]), **kw)
        # the user floor can't feed a runaway loop: hard ceiling per pool per window
        self.assertLessEqual(len(fake.calls), ff.FG_WINDOW_HARD)
        self.assertTrue(r["throttled"])
        self.assertEqual(r["stats"]["requests_this_call"], 0)


class Persistence(unittest.TestCase):
    """A pack's pool survives a restart: reopening it makes no discover request."""
    def setUp(self):
        import netcache
        self.nc = netcache
        netcache.enabled = True
        netcache.clear()
        ff._POOLS.clear()

    def tearDown(self):
        self.nc.clear()
        self.nc.enabled = False
        ff._POOLS.clear()

    def test_reopen_after_restart_uses_saved_pool(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 30), _page("b", 30)]})
        r1 = ff.find(pack="house", max_results=10, fetch=fake, now=NOW, session="v1")
        self.assertGreater(len(fake.calls), 0)
        n = len(fake.calls)
        pool = ff._POOLS[next(iter(ff._POOLS))]
        ff._save_pool(pool)                       # (normally debounced)
        ff._POOLS.clear()                         # "restart"
        r2 = ff.find(pack="house", max_results=10, fetch=fake, now=NOW, session="v2",
                     seen={i["url"] for i in r1["results"]})
        self.assertEqual(len(fake.calls), n)      # served from the saved pool
        self.assertEqual(r2["count"], 10)
        self.assertFalse({i["url"] for i in r1["results"]} & {i["url"] for i in r2["results"]})
        # cursors survived too: digging on continues where it left off
        self.assertEqual(ff._POOLS[next(iter(ff._POOLS))].cursor, pool.cursor)

    def test_expired_or_refreshed_pool_is_rebuilt(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 30)]})
        ff.find(pack="house", max_results=10, fetch=fake, now=NOW)
        pool = ff._POOLS[next(iter(ff._POOLS))]
        pool.created -= ff.POOL_TTL - 30          # saved with < 60 s left: not worth keeping
        ff._save_pool(pool)
        ff._POOLS.clear()
        n = len(fake.calls)
        ff.find(pack="house", max_results=10, fetch=fake, now=NOW)
        self.assertGreater(len(fake.calls), n)

    def test_surprise_pools_are_not_saved(self):
        fake = FakeBandcamp({("house", "free-download"): [_page("a", 30)]})
        ff.find(pack="house", surprise=True, max_results=10, fetch=fake, now=NOW)
        pool = ff._POOLS[next(iter(ff._POOLS))]
        ff._save_pool(pool)
        self.assertIsNone(self.nc.get("ffpool:" + pool.key))


class FfSeenStore(unittest.TestCase):
    def setUp(self):
        import tempfile, os
        import store
        self.store = store
        self._orig = store._DB_PATH
        store._conn = None
        store._conn_path = None
        store.connect(os.path.join(tempfile.mkdtemp(prefix="digger-test-"), "digger.db"))
        assert "Application Support" not in store._DB_PATH
        store.init_db()

    def tearDown(self):
        self.store._conn = None
        self.store._conn_path = None
        self.store._DB_PATH = self._orig

    def test_mark_and_read(self):
        store = self.store
        self.assertEqual(store.mark_ff_seen(["https://a.bandcamp.com/album/x", "junk", "https://a.bandcamp.com/album/x"], now=100), 1)
        store.mark_ff_seen(["https://b.bandcamp.com/album/y"], now=200)
        self.assertEqual(store.ff_seen_urls(), {"https://a.bandcamp.com/album/x", "https://b.bandcamp.com/album/y"})
        self.assertEqual(store.ff_seen_urls(before=150), {"https://a.bandcamp.com/album/x"})
