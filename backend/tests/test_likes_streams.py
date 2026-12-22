"""Offline tests for per-track likes and stale stream URLs.

* /api/like stores the EXACT choice: track likes (kind "track" + track_id)
  and release likes (kind "release"; also every legacy entry without `kind`)
  are separate identities, and a remove drops only the matching entry and
  returns it (so the client un-wishlists exactly what was added).
* account.wishlist_toggle sends item_type "track" for a track like.
* Track ids are exposed by /api/tracks (bandcamp_bot.album_tracks), the
  tralbum API (api.tralbum_tracks) and the fan feed (dig._story_track).
* /api/stream_proxy answers 410 + expired when Bandcamp rejects a stale
  signed preview URL, so the client re-resolves instead of failing forever.
"""
from __future__ import annotations

import html
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

import _support  # noqa: F401

if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-likes-test-")
import account  # noqa: E402
import api  # noqa: E402
import bandcamp_bot as bot  # noqa: E402
import dig  # noqa: E402
import server  # noqa: E402

REL = "https://a.bandcamp.com/album/ep"


def _handler(body):
    h = server.Handler.__new__(server.Handler)
    out = []
    h._json = lambda obj, code=200: out.append((code, obj))
    h._read_body = lambda: body
    return h, out


class LikeKindTests(unittest.TestCase):
    def setUp(self):
        p1 = mock.patch.dict(server.STATE, {"collection": []})
        p2 = mock.patch.object(server, "_persist", lambda k, v: None)
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    def like(self, **body):
        h, out = _handler(body)
        h._api_like()
        return out[-1]

    def test_track_like_stores_kind_and_track_id(self):
        code, d = self.like(action="add", kind="track", url=REL, title="Two",
                            track_id="222", item_id=9, item_type="a", band_id=5,
                            trackUrl="https://a.bandcamp.com/track/two")
        self.assertEqual(code, 200)
        self.assertTrue(d["liked"])
        [e] = server.STATE["collection"]
        self.assertEqual((e["kind"], e["track_id"], e["url"], e["item_id"]),
                         ("track", "222", REL, 9))
        self.assertEqual(e["trackUrl"], "https://a.bandcamp.com/track/two")

    def test_tracks_of_one_release_are_separate_and_release_like_too(self):
        self.like(action="add", kind="track", url=REL, title="One", track_id=111)
        self.like(action="add", kind="track", url=REL, title="Two", track_id=222)
        self.like(action="add", kind="release", url=REL, title="One")
        self.like(action="add", kind="track", url=REL, title="One", track_id="111")  # dup
        kinds = [(e["kind"], e.get("track_id")) for e in server.STATE["collection"]]
        self.assertEqual(kinds, [("track", "111"), ("track", "222"), ("release", None)])

    def test_remove_track_leaves_siblings_and_returns_removed(self):
        self.like(action="add", kind="track", url=REL, title="One", track_id=111)
        self.like(action="add", kind="track", url=REL, title="Two", track_id=222)
        self.like(action="add", kind="release", url=REL)
        _c, d = self.like(action="remove", kind="track", url=REL, track_id=111)
        self.assertFalse(d["liked"])
        self.assertEqual([e["track_id"] for e in d["removed"]], ["111"])
        left = [(e["kind"], e.get("track_id")) for e in server.STATE["collection"]]
        self.assertEqual(left, [("track", "222"), ("release", None)])

    def test_legacy_entry_is_a_release_like(self):
        server.STATE["collection"] = [{"url": REL, "title": "Old", "item_id": 9}]
        # a track like on the same release does not collide with it...
        self.like(action="add", kind="track", url=REL, title="Old", track_id=1)
        self.assertEqual(len(server.STATE["collection"]), 2)
        # ...and an old client's remove (no kind) removes only the release like
        _c, d = self.like(action="remove", url=REL)
        self.assertEqual(d["removed"], [{"url": REL, "title": "Old", "item_id": 9}])
        self.assertEqual([e["kind"] for e in server.STATE["collection"]], ["track"])

    def test_track_like_without_id_keyed_by_title(self):
        self.like(action="add", kind="track", url=REL, title="Song  A", track_id="x1")
        self.assertIsNone(server.STATE["collection"][0]["track_id"])   # junk id dropped
        self.like(action="add", kind="track", url=REL, title="song a")   # same track
        self.like(action="add", kind="track", url=REL, title="Song B")
        self.assertEqual(len(server.STATE["collection"]), 2)
        self.like(action="remove", kind="track", url=REL, title="SONG A")
        self.assertEqual([e["title"] for e in server.STATE["collection"]], ["Song B"])

    def test_missing_url_rejected(self):
        before = list(server.STATE["collection"])
        code, d = self.like(action="add", kind="track", track_id=1)
        self.assertEqual(code, 400)
        self.assertFalse(d.get("ok"))
        self.assertEqual(server.STATE["collection"], before)


class WishlistTrackTests(unittest.TestCase):
    def test_track_item_type_sent_as_track(self):
        with mock.patch.object(account, "fetch_crumbs", return_value={"collect_item_cb": "c"}), \
                mock.patch.object(account, "_post_cb", return_value={"ok": True}) as post:
            r = account.wishlist_toggle("add", "cookie", 7, 222, "t", 5)
        self.assertTrue(r["wishlisted"])
        self.assertEqual(post.call_args.args[0], "collect_item_cb")
        self.assertEqual(post.call_args.args[1],
                         {"fan_id": 7, "item_id": 222, "item_type": "track", "band_id": 5})

    def test_release_remove_sent_as_album(self):
        with mock.patch.object(account, "fetch_crumbs", return_value={}), \
                mock.patch.object(account, "_post_cb", return_value={"ok": True}) as post:
            account.wishlist_toggle("remove", "cookie", 7, 9, "a", 5)
        self.assertEqual(post.call_args.args[0], "uncollect_item_cb")
        self.assertEqual(post.call_args.args[1]["item_type"], "album")


class TrackIdSourcesTests(unittest.TestCase):
    def test_album_tracks_has_track_ids(self):
        data = {"artist": "A", "current": {"title": "EP", "id": 9, "type": "album", "band_id": 5},
                "item_type": "album", "trackinfo": [
                    {"track_num": 1, "title": "One", "track_id": 111, "id": 111,
                     "title_link": "/track/one", "file": {"mp3-128": "https://s/1"}},
                    {"track_num": 2, "title": "Two", "id": 222, "file": None}]}
        page = f'<div data-tralbum="{html.escape(json.dumps(data))}"></div>'
        with mock.patch.object(bot, "_get_text", return_value=page):
            out = bot.album_tracks(REL)
        self.assertTrue(out["ok"])
        self.assertEqual([t["track_id"] for t in out["tracks"]], [111, 222])
        self.assertEqual(out["item_id"], 9)

    def test_tralbum_tracks_has_track_ids(self):
        resp = {"tracks": [{"title": "A", "track_num": 1, "track_id": 31,
                            "streaming_url": {"mp3-128": "a"}}]}
        with mock.patch.object(api, "_request", return_value=resp):
            out = api.tralbum_tracks(1, 2, "a")
        self.assertEqual(out["tracks"][0]["track_id"], 31)

    def test_story_track_has_featured_track_id(self):
        e = {"featured_track": 11, "item_title": "EP", "tralbum_id": 9, "tralbum_type": "a"}
        by_id = {11: {"title": "Cut", "streaming_url": {"mp3-128": "https://s/11"}}}
        self.assertEqual(dig._story_track(e, by_id)["track_id"], 11)
        self.assertIsNone(dig._story_track(e, {})["track_id"])   # no stream: no claim


class StreamProxyExpiredTests(unittest.TestCase):
    URL = "https://t4.bcbits.com/stream/abc/mp3-128/111?p=0&ts=1&t=x&token=1_y"

    def run_proxy(self, exc):
        h, out = _handler({})
        with mock.patch.object(server._PROXY_OPENER, "open", side_effect=exc), \
                mock.patch.object(server, "_log", lambda *a: None):
            h._api_stream_proxy({"url": [self.URL]})
        return out[-1]

    def test_stale_signed_url_is_410_expired(self):
        for code in (403, 404, 410):
            st, d = self.run_proxy(urllib.error.HTTPError(self.URL, code, "x", {}, None))
            self.assertEqual(st, 410)
            self.assertTrue(d["expired"])
            self.assertFalse(d["ok"])

    def test_server_error_stays_502(self):
        st, d = self.run_proxy(urllib.error.HTTPError(self.URL, 503, "x", {}, None))
        self.assertEqual(st, 502)
        self.assertNotIn("expired", d)
        st, d = self.run_proxy(urllib.error.URLError("down"))
        self.assertEqual(st, 502)


if __name__ == "__main__":
    unittest.main()
