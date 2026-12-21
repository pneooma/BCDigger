"""Offline tests for app/dig.py (My Feed, supporters, fan crates, supporter radio).

All Bandcamp calls go through the ``api`` module, which is patched per test.
"""
from __future__ import annotations

import unittest
from unittest import mock

import _support  # noqa: F401
import api
import dig

NOW = 1_800_000_000.0           # fixed clock (Jan 2027)
RECENT = "10 Jan 2027 12:00:00 GMT"


def story(**kw):
    base = {
        "story_type": "nr", "featured_track": 11, "item_title": "New EP",
        "band_name": "Artist", "band_url": "https://artist.bc",
        "item_url": "https://artist.bc/album/new-ep", "item_art_id": 3,
        "tralbum_id": 500, "tralbum_type": "a", "band_id": 7, "genre_id": 10,
        "story_date": RECENT, "price": "5.00", "is_set_price": True,
        "currency": "EUR",
        "tags": [{"norm_name": "minimal"}, {"norm_name": "berlin", "isloc": True},
                 {"norm_name": "minimal"}, "junk", {"name": "no-norm"}],
    }
    base.update(kw)
    return base


def feed_page(entries, oldest=NOW - 1000, tracks=None, fans=None):
    return {"stories": {"entries": entries, "oldest_story_date": oldest,
                        "track_list": tracks if tracks is not None else [
                            {"track_id": 11, "title": "Cut 1", "duration": 321.0,
                             "streaming_url": {"mp3-128": "https://s/11.mp3"}}]},
            "fan_info": fans or {}}


class SmallHelpers(unittest.TestCase):
    def test_ts(self):
        self.assertIsNotNone(dig._ts(RECENT))
        for bad in (None, "", "garbage", 12):
            self.assertIsNone(dig._ts(bad))

    def test_price(self):
        self.assertEqual(dig._price("0", True, None),
                         {"free": True, "nyp": False, "price": 0.0, "currency": ""})
        self.assertEqual(dig._price("abc", False, "USD")["price"], None)
        self.assertTrue(dig._price(None, False, "USD")["nyp"])
        self.assertFalse(dig._price(None, None, None)["free"])

    def test_is_comp(self):
        self.assertTrue(dig._is_comp({"artist": "Various Artists", "album": "x"}))
        self.assertTrue(dig._is_comp({"album": "Summer Vol. 3"}))
        self.assertFalse(dig._is_comp({"artist": "Vava", "album": "Volume"}))
        self.assertFalse(dig._is_comp({}))


class NoiseTagTests(unittest.TestCase):
    def test_short_decades_and_years_are_noise(self):
        for t in ("80s", "1999", "bandcamp", "vinyl", "ep"):
            self.assertTrue(dig._NOISE_TAG.match(t), t)
        self.assertFalse(dig._NOISE_TAG.match("deep-house"))

    def test_four_digit_decades_are_noise(self):
        self.assertTrue(dig._NOISE_TAG.match("2020s"))


class StoryTrackTests(unittest.TestCase):
    def test_full_story(self):
        by_id = {11: {"title": "Cut 1", "duration": 321.0,
                      "streaming_url": {"mp3-128": "https://s/11.mp3"}}}
        t = dig._story_track(story(), by_id)
        self.assertEqual(t["title"], "Cut 1")
        self.assertEqual(t["stream"], "https://s/11.mp3")
        self.assertEqual(t["tags"], ["minimal"])
        self.assertEqual(t["location"], "berlin")
        self.assertEqual(t["price_info"]["price"], 5.0)
        self.assertIsNone(t["n_tracks"])
        self.assertIsInstance(t["date"], float)

    def test_minimal_story(self):
        t = dig._story_track({}, {})
        self.assertIsNone(t["stream"])
        self.assertEqual(t["item_type"], "a")
        self.assertEqual(t["tags"], [])
        self.assertIsNone(t["date"])

    def test_track_release_has_one_track(self):
        t = dig._story_track(story(tralbum_type="t", featured_track_title="Solo"), {})
        self.assertEqual(t["n_tracks"], 1)
        self.assertEqual(t["title"], "Solo")


class NewReleasesTests(unittest.TestCase):
    def test_merges_dedupes_and_counts_tags(self):
        e_new = story()
        e_dupe = story(story_date="09 Jan 2027 12:00:00 GMT")   # same releaseUrl
        e_old = story(item_url="https://x.bc/album/old", tralbum_id=501,
                      story_date="01 Jan 2027 12:00:00 GMT",
                      tags=[{"norm_name": "90s"}, {"norm_name": "afro-house"}])
        e_fp = story(story_type="fp", fan_id=77, item_url="https://y.bc/album/p")
        page = feed_page([e_new, e_dupe, e_old, e_fp, "junk"],
                         fans={"77": {"name": "Digger"}})
        with mock.patch.object(api, "fan_feed", side_effect=[page, feed_page([])]), \
                mock.patch.object(api, "all_following", return_value=[{"band_id": 7}]):
            out = dig.new_releases("c=1", 1, days=45, max_pages=3, now=NOW)
        self.assertTrue(out["ok"])
        urls = [t["releaseUrl"] for t in out["tracks"]]
        self.assertEqual(urls, ["https://artist.bc/album/new-ep", "https://x.bc/album/old"])
        self.assertEqual(out["fan_picks"][0]["reason"], "Bought by Digger")
        tags = dict(out["tags"])
        self.assertEqual(tags.get("minimal"), 1)      # dupe release counted once
        self.assertNotIn("90s", tags)                  # noise tag filtered
        self.assertEqual(out["stats"]["following"], 1)

    def test_no_cookie_skips_bandcamp_feed(self):
        with mock.patch.object(api, "fan_feed") as ff:
            out = dig.new_releases(None, None, now=NOW)
        ff.assert_not_called()
        self.assertTrue(out["ok"])
        self.assertEqual(out["tracks"], [])

    def test_feed_error_is_tolerated(self):
        with mock.patch.object(api, "fan_feed", return_value={"error": "HTTP 500"}), \
                mock.patch.object(api, "all_following", return_value=[]):
            out = dig.new_releases("c", 1, now=NOW)
        self.assertTrue(out["ok"])
        self.assertEqual(out["tracks"], [])

    def test_stops_paging_past_cutoff(self):
        page = feed_page([story()], oldest=NOW - 100 * 86400)
        with mock.patch.object(api, "fan_feed", return_value=page) as ff, \
                mock.patch.object(api, "all_following", return_value=[]):
            dig.new_releases("c", 1, days=45, max_pages=5, now=NOW)
        self.assertEqual(ff.call_count, 1)

    def test_stuck_fractional_cursor_stops_paging(self):
        """A feed whose oldest_story_date doesn't move (and is fractional, so
        it never equalled the int cursor we sent) must not be re-fetched
        until max_pages runs out."""
        page = feed_page([story()], oldest=NOW - 1000.5)
        with mock.patch.object(api, "fan_feed", return_value=page) as ff, \
                mock.patch.object(api, "all_following", return_value=[]):
            out = dig.new_releases("c", 1, days=45, max_pages=8, now=NOW)
        self.assertTrue(out["ok"])
        self.assertEqual(ff.call_count, 2)
        self.assertEqual(len(out["tracks"]), 1)

    def test_malformed_streaming_url_does_not_sink_feed(self):
        """One story whose track_list entry has a non-dict streaming_url must
        not wipe out the whole feed (other stories are fine)."""
        page = feed_page([story(), story(item_url="https://z.bc/album/z", featured_track=12)],
                         tracks=[{"track_id": 11, "streaming_url": {"mp3-128": "ok"}},
                                 {"track_id": 12, "streaming_url": "https://bare-string"}])
        with mock.patch.object(api, "fan_feed", side_effect=[page, feed_page([])]), \
                mock.patch.object(api, "all_following", return_value=[]):
            out = dig.new_releases("c", 1, now=NOW)
        self.assertTrue(out["ok"], out.get("error"))
        self.assertGreaterEqual(len(out["tracks"]), 1)

    def test_local_follows_use_discography(self):
        disco = {"ok": True, "items": [
            {"item_id": 900, "item_type": "album", "title": "Fresh",
             "release_date": RECENT, "band_id": 42, "art_id": 1},
            {"item_id": 901, "item_type": "album", "title": "Ancient",
             "release_date": "01 Jan 2001 00:00:00 GMT", "band_id": 42},
        ]}
        tracks = {"ok": True, "url": "https://l.bc/album/fresh", "artist": "Local",
                  "tracks": [{"title": "One", "stream": "s1", "duration": 100}]}
        follows = [{"band_id": 42, "artist": "Local", "artistUrl": "https://l.bc"},
                   {"band_id": None}]
        with mock.patch.object(api, "band_discography", return_value=disco), \
                mock.patch.object(api, "tralbum_tracks", return_value=tracks):
            out = dig.new_releases(None, None, local_follows=follows, now=NOW)
        self.assertEqual(len(out["tracks"]), 1)
        t = out["tracks"][0]
        self.assertEqual((t["title"], t["source"], t["n_tracks"]), ("One", "local", 1))


class SupportersTests(unittest.TestCase):
    def test_maps_and_filters(self):
        resp = {"results": [
            {"fan_id": 1, "name": "Ann", "username": "ann", "url": "u", "image_id": 5,
             "why": "so good", "fav_track_title": "T"},
            {"fan_id": 2, "username": "bob"},
            {"name": "no id"}, "junk",
        ]}
        with mock.patch.object(api, "tralbum_collectors", return_value=resp):
            out = dig.supporters("a", 1)
        self.assertTrue(out["ok"])
        self.assertEqual([f["fan_id"] for f in out["fans"]], [1, 2])
        self.assertEqual(out["fans"][1]["name"], "bob")
        self.assertTrue(out["fans"][0]["image"].endswith("5_42.jpg"))
        self.assertIsNone(out["fans"][1]["image"])

    def test_error(self):
        with mock.patch.object(api, "tralbum_collectors", return_value={"error": "x"}):
            out = dig.supporters("a", 1)
        self.assertEqual((out["ok"], out["error"]), (False, "x"))
        with mock.patch.object(api, "tralbum_collectors", return_value={}):
            self.assertFalse(dig.supporters("a", 1)["ok"])


class FanCrateTests(unittest.TestCase):
    def test_collection_page(self):
        resp = {"items": [{"tralbum_id": 1, "item_title": "X"}],
                "last_token": "tok", "more_available": 1}
        with mock.patch.object(api, "collection_items", return_value=resp) as ci:
            out = dig.fan_crate(5, "collection", token="t0", count=10)
        self.assertEqual(ci.call_args.kwargs["older_than_token"], "t0")
        self.assertEqual((out["ok"], out["next_token"], out["more"]), (True, "tok", True))
        self.assertEqual(len(out["items"]), 1)

    def test_private_wishlist(self):
        with mock.patch.object(api, "wishlist_items", return_value={"error": True}):
            out = dig.fan_crate(5, "wishlist")
        self.assertEqual(out, {"ok": False, "error": "this wishlist is private", "items": []})


class SupporterRadioTests(unittest.TestCase):
    def _items(self, *ids, band="Band"):
        return {"items": [{"tralbum_id": i, "tralbum_type": "a", "band_name": f"{band}{i}",
                           "band_id": i, "item_title": f"R{i}",
                           "item_url": f"https://b.bc/album/{i}",
                           "also_collected_count": 10} for i in ids]}

    def test_cooccurrence_ranks_first_and_skips_owned(self):
        sup = {"results": [{"fan_id": 1, "name": "A"}, {"fan_id": 2, "name": "B"}]}
        crates = {1: self._items(100, 200, 999), 2: self._items(200, 300)}
        with mock.patch.object(api, "tralbum_collectors", return_value=sup), \
                mock.patch.object(api, "collection_items",
                                  side_effect=lambda fid, **kw: crates[fid]):
            out = dig.supporter_radio("a", 999, owned=[300])
        self.assertTrue(out["ok"])
        ids = [t["item_id"] for t in out["tracks"]]
        self.assertEqual(ids[0], 200)
        self.assertNotIn(999, ids)       # the seed itself
        self.assertNotIn(300, ids)       # owned
        self.assertEqual(out["tracks"][0]["reason"], "2 supporters also bought this")
        self.assertNotIn("_score", out["tracks"][0])

    def test_skip_lists_and_errors(self):
        sup = {"results": [{"fan_id": 1, "name": "A"}]}
        with mock.patch.object(api, "tralbum_collectors", return_value=sup), \
                mock.patch.object(api, "collection_items",
                                  return_value=self._items(1, 2, 3)):
            out = dig.supporter_radio("a", 0, skip_urls=["https://b.bc/album/1"],
                                      skip_artists=["BAND2"])
        self.assertEqual([t["item_id"] for t in out["tracks"]], [3])
        with mock.patch.object(api, "tralbum_collectors", return_value={"error": "x"}):
            self.assertFalse(dig.supporter_radio("a", 1)["ok"])

    def test_nameless_supporter_reason(self):
        """A supporter with neither name nor username should not produce
        "In None's collection"."""
        sup = {"results": [{"fan_id": 1}]}
        with mock.patch.object(api, "tralbum_collectors", return_value=sup), \
                mock.patch.object(api, "collection_items", return_value=self._items(5)):
            out = dig.supporter_radio("a", 0)
        self.assertNotIn("None", out["tracks"][0]["reason"])


class BandIdCacheTests(unittest.TestCase):
    def setUp(self):
        dig._BAND_ID_CACHE.clear()
        self.addCleanup(dig._BAND_ID_CACHE.clear)

    def test_memoized_and_bounded_lru(self):
        import bandcamp_bot
        calls = []

        def page(url, cookie=None):
            calls.append(url)
            return '"band_id": %d' % len(calls)
        with mock.patch.object(bandcamp_bot, "_get_text", page), \
                mock.patch.object(dig, "_BAND_ID_MAX", 3):
            self.assertEqual(dig.resolve_band_id("https://a.bandcamp.com/"), 1)
            self.assertEqual(dig.resolve_band_id("https://a.bandcamp.com/music"), 1)
            self.assertEqual(len(calls), 1)                      # memoized
            for n in "bcd":
                dig.resolve_band_id(f"https://{n}.bandcamp.com")
            self.assertEqual(len(dig._BAND_ID_CACHE), 3)          # capped
            self.assertNotIn("a.bandcamp.com", dig._BAND_ID_CACHE)  # oldest evicted


if __name__ == "__main__":
    unittest.main()
