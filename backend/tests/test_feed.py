"""Offline tests for app/feed.py — helpers plus an end-to-end build_feed run
against a fabricated mini "Bandcamp" (all api calls patched)."""
from __future__ import annotations

import unittest
from unittest import mock

import _support  # noqa: F401
import api
import bandcamp_bot
import feed

NOW = 1_800_000_000.0
ME = 1


def item(tid, band_id=None, genre=10, acc=50, title=None, band=None, **kw):
    d = {"tralbum_id": tid, "tralbum_type": "a", "band_id": band_id or tid,
         "band_name": band or f"Artist {tid}", "item_title": title or f"Release {tid}",
         "item_url": f"https://a{tid}.bc/album/r", "genre_id": genre,
         "also_collected_count": acc, "added": "11 Dec 2026 18:53:37 GMT"}
    d.update(kw)
    return d


class FakeBandcamp:
    """Tiny in-memory stand-in for the api functions build_feed uses."""

    def __init__(self):
        self.collections = {
            ME: {"items": [item(1), item(2), item(3, genre=10)]},
            # neighbors
            10: {"items": [item(100), item(101), item(1), item(200, genre=23)],
                 "tracklists": {"a100": [{"id": 1, "title": "Hit",
                                          "file": {"mp3-128": "https://s/100"}}]}},
            11: {"items": [item(100), item(102),
                           item(103, band="Various Artists", title="VA Comp")]},
        }
        self.wishlists = {ME: {"items": [item(4)]}, 10: {"items": [item(104)]},
                          11: {"error": True}}
        self.collectors = {1: [{"fan_id": 10, "name": "Nina"}, {"fan_id": ME}],
                           2: [{"fan_id": 11, "username": "olaf"}, "junk"],
                           3: [{"fan_id": 10}], 4: []}

    def collection_items(self, fid, older_than_token=None, count=40, cookie=None):
        if older_than_token:
            return {"items": []}
        return self.collections.get(fid, {"items": []})

    def wishlist_items(self, fid, older_than_token=None, count=40, cookie=None):
        return self.wishlists.get(fid, {"items": []})

    def tralbum_collectors(self, tt, tid, count=40, cookie=None):
        return {"results": self.collectors.get(tid, [])}

    def all_following(self, fid, kind="bands", cookie=None, max_pages=5):
        return []

    def patches(self):
        return [mock.patch.object(api, n, getattr(self, n)) for n in
                ("collection_items", "wishlist_items", "tralbum_collectors",
                 "all_following")]


class FeedTestCase(unittest.TestCase):
    def run_feed(self, bc=None, **kw):
        bc = bc or FakeBandcamp()
        ps = bc.patches()
        for p in ps:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in ps])
        kw.setdefault("now", NOW)
        return feed.build_feed("c=1", ME, **kw)


class HelperTests(unittest.TestCase):
    def test_coercions(self):
        self.assertEqual(feed._as_int("7"), 7)
        self.assertIsNone(feed._as_int("x"))
        self.assertEqual(feed._as_int(None, 3), 3)
        self.assertEqual(feed._as_float("1.5"), 1.5)
        self.assertEqual(feed._as_float([], 0.0), 0.0)

    def test_parse_ts(self):
        self.assertEqual(feed._parse_ts(123), 123.0)
        self.assertEqual(feed._parse_ts("123"), 123.0)
        self.assertIsNotNone(feed._parse_ts("11 Dec 2026 18:53:37 GMT"))
        self.assertIsNone(feed._parse_ts(None))
        self.assertIsNone(feed._parse_ts("not a date"))

    def test_is_free_or_nyp(self):
        self.assertTrue(feed._is_free_or_nyp({"price": 0}))
        self.assertTrue(feed._is_free_or_nyp({"price": "0.00"}))
        self.assertFalse(feed._is_free_or_nyp({"price": 5}))
        self.assertFalse(feed._is_free_or_nyp({}))
        self.assertFalse(feed._is_free_or_nyp({"is_set_price": False}))

    def test_djset_or_comp(self):
        for s in ("Boiler Room Berlin", "DJ-Mix", "V/A Summer", "Live Set 2026",
                  "Essential Mix", "Remastered"):
            self.assertTrue(feed._is_djset_or_comp(s, None), s)
        self.assertTrue(feed._is_djset_or_comp(None, "Fabric 101"))
        self.assertFalse(feed._is_djset_or_comp("Mixmaster Morris", "Deep Cuts"))
        self.assertFalse(feed._is_djset_or_comp(None, 42))


class BuildFeedTests(FeedTestCase):
    def test_basic_shape_and_ranking(self):
        out = self.run_feed(limit=10, use_wishlist=True)
        self.assertTrue(out["ok"], out.get("error"))
        ids = [t["item_id"] for t in out["tracks"]]
        # Owned by both neighbors -> near the top. (104, a wishlist pick of
        # the neighbor who co-owns TWO seeds, may edge it out: overlap bonus.)
        self.assertIn(100, ids[:2])
        self.assertNotIn(1, ids)                       # already owned
        self.assertNotIn(103, ids)                     # VA comp dropped by default
        self.assertEqual(len(ids), len(set(ids)))
        top = next(t for t in out["tracks"] if t["item_id"] == 100)
        self.assertEqual(top["stream"], "https://s/100")
        self.assertEqual(top["cooccur"], 2)
        for k in ("title", "artist", "releaseUrl", "reason", "score", "item_type"):
            self.assertIn(k, top)
        self.assertGreaterEqual(out["stats"]["neighbors"], 2)

    def test_djsets_kept_when_not_excluded(self):
        out = self.run_feed(limit=20, exclude_djsets=False)
        self.assertIn(103, [t["item_id"] for t in out["tracks"]])

    def test_deterministic_for_same_now(self):
        a = self.run_feed(limit=5)
        b = self.run_feed(limit=5)
        self.assertEqual([t["item_id"] for t in a["tracks"]],
                         [t["item_id"] for t in b["tracks"]])

    def test_exclusions_and_played(self):
        out = self.run_feed(
            limit=20,
            exclusions=[{"kind": "release", "match": "https://a100.bc/album/r"},
                        {"kind": "artist", "match": "ARTIST 101"},
                        {"kind": "artist", "match": ""}, "junk"],
            played=["https://a102.bc/album/r"])
        ids = {t["item_id"] for t in out["tracks"]}
        self.assertTrue(out["ok"])
        self.assertFalse(ids & {100, 101, 102})

    def test_artist_excluded_by_url_is_dropped(self):
        """An artist exclusion stored as a band URL (not a name) must still
        keep that artist out of the feed, as server._excluded_track does."""
        bc = FakeBandcamp()
        bc.collections[10]["items"][1]["band_url"] = "https://a101.bandcamp.com"
        out = self.run_feed(bc, limit=20, exclusions=[
            {"kind": "artist", "match": "https://a101.bandcamp.com"}])
        self.assertTrue(out["ok"])
        ids = {t["item_id"] for t in out["tracks"]}
        self.assertNotIn(101, ids)
        self.assertIn(100, ids)

    def test_genre_focus_demotes_off_genre(self):
        on = self.run_feed(limit=20, focus="off")
        auto = self.run_feed(limit=20, focus="auto")
        score = lambda out: {t["item_id"]: t["score"] for t in out["tracks"]}[200]
        self.assertLess(score(auto), score(on))
        self.assertEqual(auto["stats"]["focus"], [10])

    def test_all_sources_error_signals_failure(self):
        bc = FakeBandcamp()
        bc.collections[ME] = {"error": "HTTP 500"}
        bc.wishlists[ME] = {"error": "HTTP 500"}
        out = self.run_feed(bc)
        self.assertFalse(out["ok"])
        self.assertEqual(out["tracks"], [])

    def test_empty_collection_is_ok_not_error(self):
        bc = FakeBandcamp()
        bc.collections[ME] = {"items": []}
        bc.wishlists[ME] = {"items": []}
        out = self.run_feed(bc)
        self.assertTrue(out["ok"])
        self.assertEqual(out["tracks"], [])

    def test_garbage_payloads_never_raise(self):
        bc = FakeBandcamp()
        bc.collections[ME] = {"items": ["x", None, {"tralbum_id": None}, item(1)]}
        bc.collections[10] = {"items": "not a list"}
        bc.collections[11] = "not a dict"
        bc.collectors[1] = "nope"
        out = self.run_feed(bc)
        self.assertIn("ok", out)
        self.assertIsInstance(out["tracks"], list)

    def test_engagement_seeds_and_artist_boost(self):
        bc = FakeBandcamp()
        bc.collectors[777] = [{"fan_id": 12, "name": "Eng"}]
        bc.collections[12] = {"items": [item(300)]}
        eng = {"seeds": [{"item_id": 777, "item_type": "a", "score": 3.0},
                         {"item_id": None}],
               "artist": {"artist 102": 5.0}, "genre": {10: 2.0, 23: -1.0}}
        base = self.run_feed(FakeBandcamp(), limit=20)
        out = self.run_feed(bc, limit=20, engagement=eng)
        ids = [t["item_id"] for t in out["tracks"]]
        self.assertIn(300, ids)
        self.assertNotIn(777, ids)
        s = lambda o: {t["item_id"]: t["score"] for t in o["tracks"]}[102]
        self.assertGreater(s(out), s(base))

    def test_free_only_uses_page_verification(self):
        def status(url, cookie=None):
            return {"free": url == "https://a102.bc/album/r", "price": 0.0,
                    "currency": "USD", "nyp": True}
        with mock.patch.object(bandcamp_bot, "release_free_status", side_effect=status), \
                mock.patch.object(bandcamp_bot, "search_page", return_value=([], None)):
            out = self.run_feed(limit=5, free_only=True)
        self.assertTrue(out["ok"])
        self.assertEqual([t["item_id"] for t in out["tracks"]], [102])
        self.assertEqual(out["stats"]["free_kept"], 1)

    def test_older_collection_pages_still_exclude_and_overlap(self):
        import threading
        bc = FakeBandcamp()
        bc.collections[ME]["last_token"] = "t1"
        collectors_started = threading.Event()
        overlapped = []
        real_coll, real_tc = bc.collection_items, bc.tralbum_collectors

        def coll(fid, older_than_token=None, count=40, cookie=None):
            if fid == ME and older_than_token == "t1":
                # only returns early if neighbor lookups run meanwhile
                overlapped.append(collectors_started.wait(2))
                return {"items": [item(100)], "more_available": False}
            return real_coll(fid, older_than_token, count, cookie)

        def tc(*a, **k):
            collectors_started.set()
            return real_tc(*a, **k)
        bc.collection_items, bc.tralbum_collectors = coll, tc
        out = self.run_feed(bc)
        ids = [t["item_id"] for t in out["tracks"]]
        self.assertNotIn(100, ids)          # owned (on an older page): never recommended
        self.assertIn(101, ids)
        self.assertEqual(overlapped, [True])

    def test_limit_respected(self):
        bc = FakeBandcamp()
        bc.collections[10]["items"] += [item(1000 + i) for i in range(40)]
        out = self.run_feed(bc, limit=7)
        self.assertEqual(len(out["tracks"]), 7)


if __name__ == "__main__":
    unittest.main()
