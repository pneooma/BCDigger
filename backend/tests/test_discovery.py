"""Offline tests for contract C5 — discovery seeded by in-app likes and
playlists: seed extraction, taste scoring, collaborative overlap, diversity,
`why` reasons, graceful degradation, and /api/smartfeed parameter handling.
All Bandcamp calls are fabricated (see test_feed.FakeBandcamp)."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from unittest import mock

import _support  # noqa: F401
import api
import feed
from test_feed import ME, NOW, FakeBandcamp, FeedTestCase, item

DAY = 86400.0


def like(iid, artist, url=None, **kw):
    d = {"url": url or f"https://l{iid}.bc/album/x", "title": f"T{iid}",
         "artist": artist, "item_id": iid, "item_type": "a", "band_id": iid}
    d.update(kw)
    return d


def ptrack(iid, artist, url=None, **kw):
    d = {"releaseUrl": url or f"https://p{iid}.bc/album/x", "title": f"P{iid}",
         "artist": artist, "item_id": iid, "item_type": "a", "band_id": iid}
    d.update(kw)
    return d


# --------------------------------------------------------------------------- #
# Seeding
# --------------------------------------------------------------------------- #
class TasteSeedTests(unittest.TestCase):
    def test_modes_select_sources(self):
        likes = [like(1, "A")]
        pls = [{"id": 3, "name": "Night", "items": [ptrack(2, "B")]},
               {"id": 4, "name": "Day", "items": [ptrack(5, "C")]}]
        all_ = feed.taste_seeds(likes, pls, "all", now=NOW)
        self.assertEqual({s["item_id"] for s in all_}, {1, 2, 5})
        lk = feed.taste_seeds(likes, pls, "likes", now=NOW)
        self.assertEqual([s["source"] for s in lk], ["like"])
        pl = feed.taste_seeds(likes, pls, "playlist", playlist_id="3", now=NOW)
        self.assertEqual([(s["item_id"], s["playlist"]) for s in pl], [(2, "Night")])
        self.assertEqual(feed.taste_seeds(likes, pls, "playlist", playlist_id="99"), [])

    def test_recent_likes_weigh_more(self):
        old = like(1, "Old", added_at=NOW - 365 * DAY)
        new = like(2, "New", added_at=NOW - 1 * DAY)
        w = {s["item_id"]: s["weight"] for s in feed.taste_seeds([old, new], now=NOW)}
        self.assertGreater(w[2], w[1])
        self.assertGreaterEqual(w[1], feed.SEED_DECAY_FLOOR)   # never vanishes

    def test_position_decay_without_timestamps(self):
        ls = [like(i, f"A{i}") for i in range(1, 61)]       # appended oldest first
        w = {s["item_id"]: s["weight"] for s in feed.taste_seeds(ls, now=NOW)}
        self.assertGreater(w[60], w[30])
        self.assertGreater(w[30], w[1])

    def test_duplicates_merge_and_like_wins(self):
        likes = [like(7, "X", url="https://x.bc/album/y")]
        pls = [{"id": 1, "name": "P", "items": [
            ptrack(7, "X", url="https://x.bc/album/y"),
            ptrack(7, "X", url="https://x.bc/album/y")]}]
        seeds = feed.taste_seeds(likes, pls, "all", now=NOW)
        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0]["source"], "like")
        self.assertLessEqual(seeds[0]["weight"], feed.SEED_DUP_CAP)
        self.assertGreater(seeds[0]["weight"], 1.0)

    def test_garbage_never_raises(self):
        self.assertEqual(feed.taste_seeds("x", {"a": 1}, "all"), [])
        out = feed.taste_seeds([None, 3, {}, {"artist": "Only name"}],
                               [None, {"id": 1, "items": "no"}, {"items": [None]}])
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0]["key"])          # id-less: profile only

    def test_pick_seeds_one_per_artist_first(self):
        seeds = feed.taste_seeds(
            [like(1, "Same"), like(2, "Same"), like(3, "Same"), like(4, "Other"),
             {"url": "https://n.bc/album/z", "artist": "NoId"}], now=NOW)
        picked = feed.pick_seeds(seeds, 2)
        self.assertEqual({s["artist"] for s in picked}, {"Same", "Other"})
        self.assertTrue(all(s["key"] for s in feed.pick_seeds(seeds, 10)))

    def test_digest_changes_with_seed_set(self):
        a = feed.taste_seeds([like(1, "A")], now=NOW)
        b = feed.taste_seeds([like(1, "A"), like(2, "B")], now=NOW)
        self.assertNotEqual(feed.seed_digest(a), feed.seed_digest(b))
        self.assertEqual(feed.seed_digest(a), feed.seed_digest(list(a)))

    def test_digest_stable_as_time_passes(self):
        # Regression: the digest used rounded time-decayed weights, so with
        # timestamped likes it drifted every few minutes -> cache never hit.
        ls = [like(i, f"A{i}", added_at=NOW - i * 3 * DAY) for i in range(1, 40)]
        d0 = feed.seed_digest(feed.taste_seeds(ls, now=NOW))
        for dt in (60, 3600, 6 * 3600, 3 * DAY):
            self.assertEqual(feed.seed_digest(feed.taste_seeds(ls, now=NOW + dt)), d0)
        # ...but membership / source / playlist edits still change it.
        self.assertNotEqual(feed.seed_digest(feed.taste_seeds(ls[:-1], now=NOW)), d0)
        p1 = [{"id": 1, "name": "P", "items": [ptrack(1, "A")]}]
        p2 = [{"id": 2, "name": "Q", "items": [ptrack(1, "A")]}]
        self.assertNotEqual(feed.seed_digest(feed.taste_seeds([], p1, now=NOW)),
                            feed.seed_digest(feed.taste_seeds([], p2, now=NOW)))

    def test_legacy_rows_never_fresher_than_later_stamped_rows(self):
        # 50 likes stored before `added_at` existed, then one liked a year ago
        # with a stamp: the legacy rows must not look newer than it.
        ls = [like(i, f"L{i}") for i in range(1, 51)]
        ls.append(like(99, "Stamped", added_at=NOW - 365 * DAY))
        w = {s["item_id"]: s["weight"] for s in feed.taste_seeds(ls, now=NOW)}
        self.assertTrue(all(w[i] <= w[99] + 1e-9 for i in range(1, 51)))
        self.assertGreaterEqual(min(w.values()), feed.SEED_DECAY_FLOOR)

    def test_millisecond_timestamps(self):
        old = like(1, "Old", added_at=(NOW - 365 * DAY) * 1000)
        new = like(2, "New", added_at=NOW - DAY)
        w = {s["item_id"]: s["weight"] for s in feed.taste_seeds([old, new], now=NOW)}
        self.assertLess(w[1], w[2])


# --------------------------------------------------------------------------- #
# Scoring helpers
# --------------------------------------------------------------------------- #
class TasteScoringTests(unittest.TestCase):
    def prof(self, tracks, eng_tags=None):
        return feed.taste_profile(feed.taste_seeds(tracks, now=NOW), eng_tags)

    def test_artist_cooccurrence_grows_and_caps(self):
        one = self.prof([like(1, "Burial")])
        three = self.prof([like(i, "Burial") for i in range(1, 4)])
        five = self.prof([like(i, "Burial") for i in range(1, 6)])
        cand = {"artist": "burial", "releaseUrl": "https://burial.bc/album/new"}
        m1, h1 = feed.taste_multiplier(cand, one)
        m3, h3 = feed.taste_multiplier(cand, three)
        m5, _ = feed.taste_multiplier(cand, five)
        self.assertGreater(m1, 1.0)
        self.assertGreater(m3, m1)
        self.assertAlmostEqual(m5, m3)                      # capped
        self.assertEqual(h3[:2], ("artist", "Burial"))
        self.assertEqual(feed.taste_multiplier({"artist": "Nobody"}, one), (1.0, None))

    def test_label_page_needs_two_seeds(self):
        url = lambda i: f"https://hyperdub.bandcamp.com/album/r{i}"
        cand = {"artist": "Someone New", "releaseUrl": "https://hyperdub.bandcamp.com/album/z"}
        m1, _ = feed.taste_multiplier(cand, self.prof([like(1, "A", url=url(1))]))
        m2, h2 = feed.taste_multiplier(cand, self.prof([like(1, "A", url=url(1)),
                                                        like(2, "B", url=url(2))]))
        self.assertEqual(m1, 1.0)
        self.assertGreater(m2, 1.0)
        self.assertEqual(h2[:2], ("page", "hyperdub"))

    def test_tag_affinity_from_seed_tags_genre_and_engagement(self):
        gid = next(iter(api.GENRE_ID_TO_TAG))
        prof = self.prof([ptrack(1, "A", tags=["Dub Techno"]), ptrack(2, "B", genre_id=gid)],
                         eng_tags={"ambient": 5.0, "noise": -3})
        self.assertGreater(prof["tag"]["dub-techno"], 0.9)      # ~top (older seed)
        self.assertEqual(max(prof["tag"].values()), 1.0)       # normalized
        self.assertIn(api.GENRE_ID_TO_TAG[gid], prof["tag"])
        self.assertIn("ambient", prof["tag"])
        self.assertNotIn("noise", prof["tag"])
        m, h = feed.taste_multiplier({"artist": "Z", "tags": ["dub techno"]}, prof)
        self.assertAlmostEqual(m, 1.0 + feed.TAG_TASTE_BOOST * prof["tag"]["dub-techno"])
        self.assertEqual(h[0], "tag")
        m2, _ = feed.taste_multiplier({"artist": "Z", "genre_id": gid}, prof)
        self.assertGreater(m2, 1.0)

    def test_fan_size_estimate(self):
        self.assertEqual(feed.fan_size_estimate({"item_count": 900}, [{}] * 60), 900)
        self.assertEqual(feed.fan_size_estimate({"more_available": False}, [{}] * 20), 20)
        fast = [{"added": NOW - i * 3600} for i in range(60)]          # 60 in 2.5 days
        slow = [{"added": NOW - i * 12 * DAY} for i in range(60)]      # 60 in 2 years
        big = feed.fan_size_estimate({"more_available": True}, fast)
        small = feed.fan_size_estimate({"more_available": True}, slow)
        self.assertGreater(big, small * 10)
        self.assertLessEqual(big, 60 * feed.FAN_SIZE_MAX_MULT)
        self.assertEqual(small, 60)

    def test_freshness(self):
        self.assertAlmostEqual(feed.freshness_mult({"release_date": NOW}, NOW),
                               1 + feed.FRESH_BOOST)
        mid = feed.freshness_mult({"release_date": NOW - 45 * DAY}, NOW)
        self.assertTrue(1.0 < mid < 1 + feed.FRESH_BOOST)
        self.assertEqual(feed.freshness_mult({"release_date": NOW - 400 * DAY}, NOW), 1.0)
        self.assertEqual(feed.freshness_mult({"release_date": "junk"}, NOW), 1.0)
        self.assertEqual(feed.freshness_mult({}, NOW), 1.0)
        self.assertEqual(feed.freshness_mult(
            {"release_date": "01 Dec 2026 00:00:00 GMT"},
            feed._parse_ts("11 Dec 2026 00:00:00 GMT")) > 1.0, True)


class WhyTests(unittest.TestCase):
    META = {("a", 1): {"artist": "Burial", "source": "like"},
            ("a", 2): {"artist": "Kode9", "source": "playlist", "playlist": "Night bus"},
            ("a", 3): {"artist": "Actress", "source": "collection"},
            ("a", 4): {"artist": None, "source": "like"}}

    def test_seed_reasons(self):
        w = lambda votes, hint=None: feed.why_for({"seed_votes": votes}, self.META, hint)
        self.assertEqual(w({("a", 1): 1.0}), "Because you liked Burial")
        self.assertEqual(w({("a", 2): 1.0}), "Fans of Kode9 in “Night bus” also bought this")
        self.assertEqual(w({("a", 3): 1.0}), "Fans of Actress in your collection also bought this")
        self.assertEqual(w({("a", 4): 1.0}), "Because of a track you liked")
        self.assertEqual(w({("a", 1): 2.0, ("a", 2): 1.0}),
                         "Fans of Burial and Kode9 also bought this")
        self.assertIsNone(w({}))

    def test_hints_win(self):
        w = lambda hint: feed.why_for({"seed_votes": {("a", 1): 1}}, self.META, hint)
        self.assertEqual(w(("artist", "Burial", 3)), "New from Burial — you picked 3 of theirs")
        self.assertEqual(w(("artist", "Burial", 1, True)), "More from Burial, whom you liked")
        # A playlist-only artist must not be described as "liked".
        self.assertEqual(w(("artist", "Burial", 1, False)),
                         "More from Burial, from your playlists")
        self.assertEqual(w(("page", "hyperdub", 2)), "On hyperdub, home to 2 of your picks")
        self.assertEqual(feed.why_for({}, {}, ("tag", "dub-techno", 1.0)),
                         "Matches your dub techno picks")


class InterleaveTests(unittest.TestCase):
    def test_no_back_to_back_artist_and_seed_runs(self):
        ts = [{"band_id": b, "_seed": s, "n": i} for i, (b, s) in enumerate(
            [(1, "x"), (1, "x"), (2, "x"), (3, "x"), (4, "y"), (5, "y")])]
        out = feed.interleave(ts)
        self.assertEqual(sorted(t["n"] for t in out), list(range(6)))
        for a, b in zip(out, out[1:]):
            self.assertNotEqual(a["band_id"], b["band_id"])
        for a, b, c in zip(out, out[1:], out[2:]):
            self.assertFalse(a["_seed"] == b["_seed"] == c["_seed"])

    def test_stable_when_already_mixed(self):
        ts = [{"band_id": i, "_seed": i % 2} for i in range(6)]
        self.assertEqual(feed.interleave(ts), ts)

    def test_single_artist_degrades_to_rank_order(self):
        ts = [{"artist": "Same", "n": i} for i in range(3)]
        self.assertEqual([t["n"] for t in feed.interleave(ts)], [0, 1, 2])


# --------------------------------------------------------------------------- #
# build_feed with likes / playlists
# --------------------------------------------------------------------------- #
class LikesFakeBandcamp(FakeBandcamp):
    """Adds a liked release (900) whose collectors are fans 20/21."""

    def __init__(self):
        super().__init__()
        self.collectors[900] = [{"fan_id": 20, "name": "Lia"}, {"fan_id": 21, "name": "Max"}]
        self.collectors[901] = [{"fan_id": 20, "name": "Lia"}]
        self.collections[20] = {"items": [item(500), item(501), item(502, band_id=77)]}
        self.collections[21] = {"items": [item(500), item(503)]}
        self.calls = []

    def tralbum_collectors(self, tt, tid, count=40, cookie=None):
        self.calls.append(tid)
        return super().tralbum_collectors(tt, tid, count, cookie)


class BuildFeedSeedTests(FeedTestCase):
    LIKES = [like(900, "Liked Artist", url="https://liked.bc/album/a")]

    def taste(self, likes=None, pls=None, mode="likes", pid=None):
        return feed.taste_seeds(likes if likes is not None else self.LIKES,
                                pls or [], mode, pid, now=NOW)

    def test_seed_likes_uses_only_likes(self):
        bc = LikesFakeBandcamp()
        out = self.run_feed(bc, limit=10, taste=self.taste(), seed_mode="likes")
        self.assertTrue(out["ok"], out.get("error"))
        self.assertEqual(bc.calls, [900])                 # no collection seeds mined
        ids = [t["item_id"] for t in out["tracks"]]
        self.assertEqual(ids[0], 500)                    # both liked-seed fans own it
        self.assertTrue(set(ids) <= {500, 501, 502, 503})
        self.assertNotIn(900, ids)
        self.assertEqual(out["stats"]["seed_mode"], "likes")
        self.assertEqual(out["stats"]["taste_seeds"], 1)
        for t in out["tracks"]:
            self.assertEqual(t["why"], "Because you liked Liked Artist")
            self.assertNotIn("_seed", t)

    def test_seed_all_adds_likes_to_collection_seeds(self):
        bc = LikesFakeBandcamp()
        out = self.run_feed(bc, limit=20, taste=self.taste(mode="all"))
        self.assertIn(900, bc.calls)
        self.assertTrue({1, 2, 3} & set(bc.calls))
        ids = {t["item_id"] for t in out["tracks"]}
        self.assertTrue(ids & {100, 101} and ids & {500, 503})

    def test_playlist_seed_and_why(self):
        bc = LikesFakeBandcamp()
        pls = [{"id": 5, "name": "Late night", "items": [ptrack(900, "Liked Artist")]}]
        out = self.run_feed(bc, limit=10, seed_mode="playlist",
                            taste=feed.taste_seeds([], pls, "playlist", 5, now=NOW))
        self.assertEqual(bc.calls, [900])
        self.assertIn("“Late night”", out["tracks"][0]["why"])

    def test_focused_mode_without_ids_reports_empty_reason(self):
        out = self.run_feed(LikesFakeBandcamp(), seed_mode="likes",
                            taste=self.taste([{"url": "https://x.bc/album/q", "artist": "A"}]))
        self.assertTrue(out["ok"])
        self.assertEqual(out["tracks"], [])
        self.assertIn("empty_reason", out)

    def test_collection_errors_but_likes_still_work(self):
        bc = LikesFakeBandcamp()
        bc.collections[ME] = {"error": "HTTP 500"}
        bc.wishlists[ME] = {"error": "HTTP 500"}
        out = self.run_feed(bc, limit=10, taste=self.taste(), seed_mode="likes")
        self.assertTrue(out["ok"])
        self.assertIn(500, [t["item_id"] for t in out["tracks"]])

    def test_liked_urls_never_returned(self):
        out = self.run_feed(LikesFakeBandcamp(), limit=20,
                            liked_urls=["https://a100.bc/album/r/?from=x"])
        self.assertNotIn(100, [t["item_id"] for t in out["tracks"]])

    def test_overlap_neighbor_outranks_single_seed_fan(self):
        # Fan 20 co-owns BOTH liked seeds; fan 21 only one. Each owns one
        # exclusive pick -> 20's pick must rank higher.
        bc = LikesFakeBandcamp()
        bc.collectors[900] = [{"fan_id": 20}, {"fan_id": 21}]
        bc.collectors[901] = [{"fan_id": 20}]
        bc.collections[20] = {"items": [item(600)]}
        bc.collections[21] = {"items": [item(601)]}
        likes = [like(900, "A"), like(901, "B")]
        out = self.run_feed(bc, limit=10, seed_mode="likes",
                            taste=self.taste(likes))
        s = {t["item_id"]: t["score"] for t in out["tracks"]}
        self.assertGreater(s[600], s[601] * 1.5)
        self.assertIn("A", out["tracks"][0]["why"])

    def test_mega_collector_downweighted(self):
        bc = LikesFakeBandcamp()
        bc.collections[20] = {"items": [item(600)], "item_count": 20000}
        bc.collections[21] = {"items": [item(601)], "item_count": 40}
        out = self.run_feed(bc, limit=10, seed_mode="likes", taste=self.taste())
        s = {t["item_id"]: t["score"] for t in out["tracks"]}
        self.assertGreater(s[601], s[600])

    def test_taste_artist_boost_and_why(self):
        bc = LikesFakeBandcamp()
        bc.collections[20]["items"].append(item(504, band="Liked Artist"))
        out = self.run_feed(bc, limit=10, seed_mode="likes", taste=self.taste())
        t = next(t for t in out["tracks"] if t["item_id"] == 504)
        self.assertEqual(t["why"], "More from Liked Artist, whom you liked")

    def test_skip_penalty(self):
        base = self.run_feed(LikesFakeBandcamp(), limit=20, taste=self.taste(),
                             seed_mode="likes")
        out = self.run_feed(LikesFakeBandcamp(), limit=20, taste=self.taste(),
                            seed_mode="likes", engagement={"skip": {"artist 503": 2.0}})
        s = lambda o: {t["item_id"]: t["score"] for t in o["tracks"]}[503]
        self.assertAlmostEqual(s(out), s(base) * feed.SKIP_PENALTY ** 2)

    def test_skip_penalty_not_doubled_when_artist_already_demoted(self):
        # Skips also drive the net artist affinity; if that is negative the
        # artist was already demoted there -> no second (skip) multiplier.
        eng = {"artist": {"artist 503": -2.0, "artist 500": 1.0}}
        base = self.run_feed(LikesFakeBandcamp(), limit=20, taste=self.taste(),
                             seed_mode="likes", engagement=eng)
        out = self.run_feed(LikesFakeBandcamp(), limit=20, taste=self.taste(),
                            seed_mode="likes",
                            engagement={**eng, "skip": {"artist 503": 2.0}})
        s = lambda o: {t["item_id"]: t["score"] for t in o["tracks"]}[503]
        self.assertAlmostEqual(s(out), s(base))

    def test_freshness_boost_in_build(self):
        bc = LikesFakeBandcamp()
        bc.collections[20] = {"items": [item(600, release_date=NOW - DAY)]}
        bc.collections[21] = {"items": [item(601, release_date=NOW - 900 * DAY)]}
        bc.collectors[900] = [{"fan_id": 20}, {"fan_id": 21}]
        out = self.run_feed(bc, limit=10, seed_mode="likes", taste=self.taste())
        s = {t["item_id"]: t["score"] for t in out["tracks"]}
        self.assertGreater(s[600], s[601])

    def test_artist_cap(self):
        bc = LikesFakeBandcamp()
        bc.collections[20] = {"items": [item(700 + i, band_id=99, band="Prolific")
                                        for i in range(6)] + [item(800)]}
        out = self.run_feed(bc, limit=10, seed_mode="likes", taste=self.taste())
        n = sum(1 for t in out["tracks"] if t["band_id"] == 99)
        self.assertEqual(n, feed.MAX_PER_ARTIST)
        self.assertIn(800, [t["item_id"] for t in out["tracks"]])

    def test_label_cap(self):
        bc = LikesFakeBandcamp()
        bc.collections[20] = {"items": [item(700 + i, label_id=5) for i in range(6)]}
        bc.collections[21] = {"items": []}
        out = self.run_feed(bc, limit=10, seed_mode="likes", taste=self.taste())
        self.assertEqual(len(out["tracks"]), feed.MAX_PER_LABEL)

    def test_budget_skips_late_fetches(self):
        bc = LikesFakeBandcamp()
        clock = iter([0.0] + [100.0] * 1000)
        with mock.patch.object(feed.time, "monotonic", lambda: next(clock)):
            out = self.run_feed(bc, limit=10, seed_mode="likes", taste=self.taste(),
                                budget_s=5)
        self.assertTrue(out["ok"])
        self.assertGreater(out["stats"]["budget_hit"], 0)
        self.assertEqual(out["tracks"], [])


# --------------------------------------------------------------------------- #
# /api/smartfeed parameter handling
# --------------------------------------------------------------------------- #
if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-disc-test-")
import server  # noqa: E402


class SmartfeedEndpointTests(unittest.TestCase):
    def call(self, q, collection=(), playlists=(), build=None, cache=None):
        acct = mock.Mock()
        acct.load_session.return_value = {"cookie": "c", "identity": {"fan_id": 5}}
        st = mock.Mock()
        st.strong_count.return_value = 0
        st.engagement.return_value = {"played": []}
        build = build or mock.Mock(return_value={"ok": True, "tracks": [{"x": 1}]})
        out = []
        with mock.patch.object(server, "account", acct), \
                mock.patch.object(server, "store", st), \
                mock.patch.object(server.feed, "build_feed", build), \
                mock.patch.object(server, "_FEED_CACHE", {} if cache is None else cache), \
                mock.patch.dict(server.STATE, {"exclusions": [],
                                               "collection": list(collection),
                                               "playlists": list(playlists)}):
            h = server.Handler.__new__(server.Handler)
            h._json = lambda obj, code=200: out.append((code, obj))
            h._api_smartfeed({k: [v] for k, v in q.items()})
        return out[0], build

    def test_default_all_passes_likes_and_playlists(self):
        (code, d), build = self.call(
            {}, collection=[like(1, "A")],
            playlists=[{"id": 2, "name": "P", "items": [ptrack(3, "B")]}])
        self.assertEqual(code, 200)
        self.assertTrue(d["ok"])
        self.assertEqual(d["seed"], "all")
        kw = build.call_args.kwargs
        self.assertEqual(kw["seed_mode"], "all")
        self.assertEqual({s["item_id"] for s in kw["taste"]}, {1, 3})
        self.assertEqual(kw["liked_urls"], ["https://l1.bc/album/x"])

    def test_unknown_seed_falls_back_to_all(self):
        (_c, d), build = self.call({"seed": "bogus"})
        self.assertEqual(build.call_args.kwargs["seed_mode"], "all")

    def test_likes_empty_reason(self):
        (code, d), build = self.call({"seed": "likes"})
        self.assertEqual(code, 200)
        self.assertEqual((d["ok"], d["tracks"]), (True, []))
        self.assertTrue(d["empty_reason"])
        build.assert_not_called()

    def test_playlist_params(self):
        pls = [{"id": 7, "name": "Mine", "items": [ptrack(3, "B")]},
               {"id": 8, "name": "Empty", "items": []}]
        (code, d), _b = self.call({"seed": "playlist"}, playlists=pls)
        self.assertEqual((code, d["ok"]), (400, False))
        (code, d), _b = self.call({"seed": "playlist", "playlist": "99"}, playlists=pls)
        self.assertEqual((code, d["tracks"]), (200, []))
        self.assertIn("empty_reason", d)
        (code, d), _b = self.call({"seed": "playlist", "playlist": "8"}, playlists=pls)
        self.assertIn("empty_reason", d)
        (code, d), build = self.call({"seed": "playlist", "playlist": "7"}, playlists=pls)
        kw = build.call_args.kwargs
        self.assertEqual(kw["seed_mode"], "playlist")
        self.assertEqual([s["item_id"] for s in kw["taste"]], [3])
        self.assertEqual(d["seed"], "playlist")

    def test_cache_key_includes_seed_params(self):
        cache = {}
        pls = [{"id": 7, "name": "Mine", "items": [ptrack(3, "B")]}]
        lk = [like(1, "A")]
        self.call({}, collection=lk, playlists=pls, cache=cache)
        self.call({"seed": "likes"}, collection=lk, playlists=pls, cache=cache)
        self.call({"seed": "playlist", "playlist": "7"}, collection=lk, playlists=pls,
                  cache=cache)
        self.assertEqual(len(cache), 3)
        modes = sorted(k.split(":")[7] for k in cache)
        self.assertEqual(modes, ["all", "likes", "playlist"])
        # Same variant again -> served from cache, no rebuild.
        (_c, d), build = self.call({"seed": "likes"}, collection=lk, playlists=pls,
                                   cache=cache)
        build.assert_not_called()
        self.assertTrue(d["cached"])
        # A new like mints a new key (rebuild).
        (_c, d), build = self.call({"seed": "likes"}, collection=lk + [like(2, "C")],
                                   playlists=pls, cache=cache)
        build.assert_called_once()

    def test_like_and_playlist_add_are_timestamped(self):
        h = server.Handler.__new__(server.Handler)
        out = []
        h._json = lambda obj, code=200: out.append(obj)
        with mock.patch.dict(server.STATE, {"collection": [], "playlists": [
                {"id": 1, "name": "P", "items": []}]}), \
                mock.patch.object(server, "_persist", lambda k, v: None):
            h._read_body = lambda: {"url": "https://a.bc/album/x", "title": "t"}
            h._api_like()
            self.assertGreater(server.STATE["collection"][0]["added_at"], time.time() - 60)
            h._read_body = lambda: {"action": "add_track", "id": 1,
                                    "track": {"stream": "s", "releaseUrl": "u"}}
            h._api_playlists()
            self.assertIn("added_at", server.STATE["playlists"][0]["items"][0])

    def test_playlist_add_restamps_client_added_at(self):
        # A track copied from Liked / another playlist carries that row's old
        # stamp; the playlist add must use the server clock.
        h = server.Handler.__new__(server.Handler)
        h._json = lambda obj, code=200: None
        with mock.patch.dict(server.STATE, {"playlists": [
                {"id": 1, "name": "P", "items": []}]}), \
                mock.patch.object(server, "_persist", lambda k, v: None):
            h._read_body = lambda: {"action": "add_track", "id": 1, "track": {
                "stream": "s", "releaseUrl": "u", "added_at": 1000}}
            h._api_playlists()
            h._read_body = lambda: {"action": "add_to_named", "name": "Downloaded",
                                    "track": {"stream": "s2", "releaseUrl": "u2",
                                              "added_at": "junk"}}
            h._api_playlists()
            for p in server.STATE["playlists"]:
                self.assertGreater(p["items"][0]["added_at"], time.time() - 60)

    def test_budget_starved_empty_build_not_cached(self):
        cache = {}
        starved = mock.Mock(return_value={"ok": True, "tracks": [],
                                          "stats": {"budget_hit": 9}})
        self.call({}, collection=[like(1, "A")], build=starved, cache=cache)
        self.assertEqual(cache, {})
        partial = mock.Mock(return_value={"ok": True, "tracks": [{"x": 1}],
                                          "stats": {"budget_hit": 2}})
        self.call({}, collection=[like(1, "A")], build=partial, cache=cache)
        self.assertEqual(len(cache), 1)       # partial-but-useful results are kept


if __name__ == "__main__":
    unittest.main()
