"""Offline tests for app/api.py: parsers, normalizers, and _request plumbing."""
from __future__ import annotations

import gzip
import io
import json
import unittest
import urllib.error
from unittest import mock

import _support  # noqa: F401  (paths + network kill-switch)
import api


class FakeResp:
    def __init__(self, body: bytes, headers=None):
        self._body = body
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, io.BytesIO(b""))


class RequestTests(unittest.TestCase):
    """Each test uses its own URL and clears any GET cache, so a response
    cached by one test (newer api.py versions cache GETs) can't leak."""

    def setUp(self):
        getattr(api, "clear_cache", lambda: None)()
        p = mock.patch("time.sleep")      # never actually back off
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(getattr(api, "clear_cache", lambda: None))
        self.url = "https://test.invalid/" + self.id()

    def test_dict_body_returned(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(b'{"a": 1}')):
            self.assertEqual(api._request(self.url), {"a": 1})

    def test_cached_get_returns_private_copies(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(b'{"items": [{"a": 1}]}')) as uo:
            first = api._request(self.url)
            first["items"][0]["a"] = "mutated"       # caller mutates its result
            second = api._request(self.url)
            third = api._request(self.url)
        self.assertEqual(uo.call_count, 1)            # served from the cache
        self.assertEqual(second, {"items": [{"a": 1}]})
        self.assertIsNot(second, third)
        self.assertIsNot(second["items"], third["items"])

    def test_cached_non_dict_body_stays_wrapped(self):
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(b'[1, 2]')) as uo:
            api._request(self.url)
            self.assertEqual(api._request(self.url), {"results": [1, 2]})
        self.assertEqual(uo.call_count, 1)

    def test_non_dict_body_is_wrapped(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(b'[1, 2]')):
            self.assertEqual(api._request(self.url), {"results": [1, 2]})

    def test_bad_json_returns_error(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(b"<html>nope")):
            out = api._request(self.url)
        self.assertIn("error", out)

    def test_gzip_body_is_decoded(self):
        body = gzip.compress(b'{"ok": true}')
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(body, {"Content-Encoding": "gzip"})):
            self.assertEqual(api._request(self.url), {"ok": True})

    def test_corrupt_gzip_returns_error(self):
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(b"notgzip", {"Content-Encoding": "gzip"})):
            self.assertIn("error", api._request(self.url))

    def test_corrupt_deflate_after_valid_gzip_header_returns_error(self):
        # A valid gzip header followed by a broken deflate stream raises
        # zlib.error (not OSError) — must not escape _request.
        body = gzip.compress(b'{"ok": true}' * 50)
        body = body[:12] + b"\xff" * 20 + body[32:]
        with mock.patch("urllib.request.urlopen",
                        return_value=FakeResp(body, {"Content-Encoding": "gzip"})):
            self.assertIn("error", api._request(self.url))

    def test_http_error_body_is_closed(self):
        errs = [_http_error(404), _http_error(503), _http_error(503)]
        m = mock.Mock(side_effect=errs[:1])
        with mock.patch("urllib.request.urlopen", m):
            api._request(self.url)
        self.assertTrue(errs[0].fp is None or errs[0].fp.closed)
        m = mock.Mock(side_effect=errs[1:] + [FakeResp(b"{}")])
        with mock.patch("urllib.request.urlopen", m):
            api._request(self.url + "/retry")
        for e in errs[1:]:
            self.assertTrue(e.fp is None or e.fp.closed)

    def test_404_not_retried(self):
        m = mock.Mock(side_effect=_http_error(404))
        with mock.patch("urllib.request.urlopen", m):
            out = api._request(self.url)
        self.assertIn("404", out["error"])
        self.assertEqual(m.call_count, 1)

    def test_5xx_retried_then_succeeds(self):
        m = mock.Mock(side_effect=[_http_error(503), FakeResp(b'{"x": 2}')])
        with mock.patch("urllib.request.urlopen", m):
            self.assertEqual(api._request(self.url), {"x": 2})
        self.assertEqual(m.call_count, 2)

    def test_429_is_retried_once_then_gives_up(self):
        # Hammering a throttled endpoint is how an app gets blocked: one retry
        # after the shared cool-down, then give up (5xx still get MAX_TRIES).
        m = mock.Mock(side_effect=_http_error(429))
        with mock.patch("urllib.request.urlopen", m):
            out = api._request(self.url)
        self.assertIn("error", out)
        self.assertTrue(out.get("throttled"))
        self.assertEqual(m.call_count, 2)

    def test_5xx_gives_up_after_max_tries(self):
        m = mock.Mock(side_effect=_http_error(503))
        with mock.patch("urllib.request.urlopen", m):
            out = api._request(self.url)
        self.assertIn("error", out)
        self.assertEqual(m.call_count, api.MAX_TRIES)

    def test_429_in_background_is_not_retried(self):
        import bandcamp_bot
        m = mock.Mock(side_effect=_http_error(429))
        with mock.patch("urllib.request.urlopen", m), bandcamp_bot.background():
            out = api._request(self.url)
        self.assertIn("error", out)
        self.assertEqual(m.call_count, 1)

    def test_post_cache_is_opt_in_and_keyed_by_payload(self):
        m = mock.Mock(side_effect=lambda *a, **k: FakeResp(b'{"v": 1}'))
        with mock.patch("urllib.request.urlopen", m):
            api._request(self.url + "/p", method="POST", payload={"a": 1})
            api._request(self.url + "/p", method="POST", payload={"a": 1})
            self.assertEqual(m.call_count, 2)               # not cached by default
            api._request(self.url + "/q", method="POST", payload={"a": 1}, cache_ttl=60)
            api._request(self.url + "/q", method="POST", payload={"a": 1}, cache_ttl=60)
            self.assertEqual(m.call_count, 3)               # cached
            api._request(self.url + "/q", method="POST", payload={"a": 2}, cache_ttl=60)
            self.assertEqual(m.call_count, 4)               # other payload: other entry
            api.drop_cached(self.url + "/q")
            api._request(self.url + "/q", method="POST", payload={"a": 1}, cache_ttl=60)
            self.assertEqual(m.call_count, 5)

    def test_background_refusal_returns_error_without_request(self):
        import bandcamp_bot

        class Refuse:
            def acquire(self):
                raise bandcamp_bot.BackgroundPaused("budget")
        m = mock.Mock()
        with mock.patch.object(bandcamp_bot, "_LIMITER", Refuse()), \
                mock.patch("urllib.request.urlopen", m):
            out = api._request(self.url + "/bg")
        self.assertTrue(out.get("paused"))
        m.assert_not_called()

    def test_post_json_and_form_bodies(self):
        seen = []

        def fake(req, timeout=None):
            seen.append(req)
            return FakeResp(b"{}")

        with mock.patch("urllib.request.urlopen", side_effect=fake):
            api._request(self.url, method="POST", payload={"a": 1}, cookie="c=1")
            api._request(self.url, method="POST", payload={"a": 1}, form=True)
        self.assertEqual(json.loads(seen[0].data), {"a": 1})
        self.assertEqual(seen[0].get_header("Cookie"), "c=1")
        self.assertEqual(seen[1].data, b"a=1")
        self.assertIn("urlencoded", seen[1].get_header("Content-type"))


class HelperTests(unittest.TestCase):
    def test_norm_tags(self):
        self.assertEqual(api._norm_tags(None), [])
        self.assertEqual(api._norm_tags("Deep House"), ["deep-house"])
        self.assertEqual(api._norm_tags(["Afro House", "", None, "  "]), ["afro-house"])

    def test_image_url(self):
        self.assertEqual(api.image_url(123, 10), "https://f4.bcbits.com/img/123_10.jpg")
        self.assertEqual(api.image_url("5", art=True), "https://f4.bcbits.com/img/a5_42.jpg")
        for bad in (None, "", "x", 0, -3):
            self.assertIsNone(api.image_url(bad))

    def test_band_url(self):
        self.assertEqual(api.band_url({"subdomain": "foo"}), "https://foo.bandcamp.com")
        self.assertEqual(api.band_url({"subdomain": "foo", "custom_domain": "foo.net"}),
                         "https://foo.net")
        self.assertEqual(api.band_url(None), "")
        self.assertEqual(api.band_url({}), "")

    def test_band_url_non_dict_hints(self):
        self.assertEqual(api.band_url("weird"), "")

    def test_first(self):
        self.assertEqual(api._first({"a": None, "b": 0}, "a", "b"), 0)
        self.assertIsNone(api._first("notadict", "a"))
        self.assertIsNone(api._first({}, "a"))


TRACKLISTS = {
    "a100": [
        {"id": 1, "title": "Intro", "duration": 60.0, "file": None},
        {"id": 2, "title": "Banger", "duration": 300.5,
         "file": {"mp3-128": "https://s/2.mp3"}},
    ],
    "t200": [{"id": 200, "title": "Single", "file": {"mp3-v0": "https://s/v0.mp3"}}],
}


class ItemStreamTests(unittest.TestCase):
    def test_prefers_featured_track(self):
        it = {"tralbum_type": "a", "tralbum_id": 100, "featured_track": 2}
        self.assertEqual(api.item_stream(it, TRACKLISTS),
                         {"stream": "https://s/2.mp3", "title": "Banger",
                          "duration": 300.5, "track_id": 2})

    def test_falls_back_to_first_playable(self):
        it = {"tralbum_type": "a", "tralbum_id": 100, "featured_track": 999}
        self.assertEqual(api.item_stream(it, TRACKLISTS)["stream"], "https://s/2.mp3")

    def test_mp3_v0_and_item_type_alias(self):
        it = {"item_type": "track", "item_id": 200}
        self.assertEqual(api.item_stream(it, TRACKLISTS)["stream"], "https://s/v0.mp3")

    def test_missing_or_malformed(self):
        self.assertIsNone(api.item_stream({"tralbum_id": 7}, TRACKLISTS))
        self.assertIsNone(api.item_stream({"tralbum_id": 100}, None))
        self.assertIsNone(api.item_stream(None, TRACKLISTS))
        self.assertIsNone(api.item_stream({"tralbum_id": 1}, {"a1": "garbage"}))
        self.assertIsNone(api.item_stream({"tralbum_id": 1}, {"a1": [None, 3]}))


class CollectionToTracksTests(unittest.TestCase):
    RESP = {
        "items": [
            {"tralbum_id": 100, "tralbum_type": "a", "featured_track": 2,
             "item_title": "LP", "band_name": "Artist", "item_url": "https://a.bc/album/lp",
             "band_url": "https://a.bc", "item_art_id": 9, "band_id": 5,
             "genre_id": 10, "why": "great"},
            {"tralbum_id": 200, "tralbum_type": "t", "item_title": "Single"},
            "junk", None, 42,
            {},  # every field missing
        ],
        "tracklists": TRACKLISTS,
    }

    def test_maps_items_and_skips_junk(self):
        out = api.collection_to_tracks(self.RESP)
        self.assertEqual(len(out), 3)
        first, single, empty = out
        self.assertEqual(first["title"], "Banger")
        self.assertEqual(first["album"], "LP")
        self.assertEqual(first["stream"], "https://s/2.mp3")
        self.assertEqual(first["releaseUrl"], "https://a.bc/album/lp")
        self.assertEqual(first["item_type"], "a")
        self.assertIsNone(first["n_tracks"])
        self.assertEqual(single["item_type"], "t")
        self.assertEqual(single["n_tracks"], 1)
        self.assertIsNone(empty["stream"])
        self.assertEqual(empty["item_type"], "a")

    def test_bad_shapes_return_empty_list(self):
        for bad in (None, [], "x", {}, {"items": "nope"}, {"items": None}):
            self.assertEqual(api.collection_to_tracks(bad), [])

    def test_tracklists_not_a_dict(self):
        out = api.collection_to_tracks({"items": [{"tralbum_id": 1}], "tracklists": []})
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0]["stream"])


class SearchResultsTests(unittest.TestCase):
    def _run(self, resp, **kw):
        with mock.patch.object(api, "_request", return_value=resp):
            return api.search_results("x", **kw)

    def test_normalizes_live_shape(self):
        resp = {"auto": {"results": [
            {"type": "a", "name": "LP", "band_name": "B", "id": 1, "band_id": 2,
             "art_id": 3, "item_url_path": "https://b.bc/album/lp"},
            {"type": "b", "name": "Band", "id": 2, "img_id": 4,
             "item_url_root": "https://b.bc"},
            {"type": "track", "title": "T", "id": 5, "file": {"mp3-128": "https://s"}},
            {"type": "f", "name": "Fan", "id": 6},
            {"type": "weird", "name": "skip me"},
            {"type": "a"},  # no name, no url -> junk
            "notadict",
        ]}}
        out = self._run(resp)
        self.assertEqual([r["kind"] for r in out], ["a", "b", "t", "f"])
        album, band, track, fan = out
        self.assertEqual(album["url"], "https://b.bc/album/lp")
        self.assertEqual(album["item_type"], "a")
        self.assertEqual(band["band_id"], 2)
        self.assertEqual(band["art_id"], 4)
        self.assertIsNone(band["item_type"])
        self.assertEqual(track["stream"], "https://s")
        self.assertEqual(fan["band_id"], 6)

    def test_top_level_results_fallback(self):
        out = self._run({"results": [{"type": "album", "name": "X"}]})
        self.assertEqual(out[0]["kind"], "a")

    def test_errors_and_garbage(self):
        self.assertEqual(self._run({"error": "boom"}), [])
        self.assertEqual(self._run({"auto": "nope"}), [])
        self.assertEqual(self._run({}), [])

    def test_empty_query_skips_network(self):
        with mock.patch.object(api, "_request") as m:
            self.assertEqual(api.search_results("   "), [])
            m.assert_not_called()

    def test_search_limit_and_filter(self):
        resp = {"auto": {"results": [{"type": "a", "name": str(i)} for i in range(10)]}}
        with mock.patch.object(api, "_request", return_value=resp) as m:
            out = api.search("q", types="zzz", limit=3)
        self.assertEqual(len(out["auto"]["results"]), 3)
        self.assertEqual(m.call_args.kwargs["payload"]["search_filter"], "")


class TralbumTracksTests(unittest.TestCase):
    def _run(self, resp, tt="a"):
        with mock.patch.object(api, "_request", return_value=resp):
            return api.tralbum_tracks(1, 2, tt)

    def test_orders_by_track_num_and_skips_unstreamable(self):
        resp = {
            "title": "LP", "bandcamp_url": "https://b.bc/album/lp", "art_id": 7,
            "band": {"name": "Band"},
            "tracks": [
                {"title": "C", "track_num": 3, "streaming_url": {"mp3-128": "c"}},
                {"title": "A", "track_num": 1, "streaming_url": {"mp3-128": "a"}},
                {"title": "B", "track_num": 2, "streaming_url": None},
                {"title": "Z", "track_num": None, "streaming_url": {"mp3-128": "z"}},
                "junk",
            ],
        }
        out = self._run(resp)
        self.assertTrue(out["ok"])
        self.assertEqual([t["title"] for t in out["tracks"]], ["A", "C", "Z"])
        self.assertEqual(out["artist"], "Band")
        self.assertEqual(out["url"], "https://b.bc/album/lp")

    def test_tralbum_artist_wins_and_missing_tracks(self):
        out = self._run({"tralbum_artist": "Feat", "band": "notadict", "tracks": "x"})
        self.assertTrue(out["ok"])
        self.assertEqual(out["artist"], "Feat")
        self.assertEqual(out["tracks"], [])

    def test_error_passthrough(self):
        out = self._run({"error": "HTTP 404"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "HTTP 404")

    def test_type_normalized(self):
        with mock.patch.object(api, "_request", return_value={}) as m:
            api.tralbum_tracks(1, 2, "track")
            self.assertIn("tralbum_type=t", m.call_args.args[0])
            api.tralbum_tracks(1, 2, "bogus")
            self.assertIn("tralbum_type=a", m.call_args.args[0])

    def test_ids_are_url_encoded(self):
        with mock.patch.object(api, "_request", return_value={}) as m:
            api.tralbum_details("1&evil=1", 2, "a")
            self.assertNotIn("&evil=", m.call_args.args[0])
            api.band_details("3&x=y")
            self.assertNotIn("&x=", m.call_args.args[0])
            api.band_details(42)
            self.assertTrue(m.call_args.args[0].endswith("band_details?band_id=42"))


class BandDiscographyTests(unittest.TestCase):
    def test_sorted_latest_first_unparseable_last(self):
        resp = {"id": 9, "name": "Label", "discography": [
            {"item_id": 1, "release_date": "01 Jan 2020 00:00:00 GMT"},
            {"item_id": 2, "release_date": "not a date"},
            {"item_id": 3, "release_date": "26 Sep 2025 00:00:00 GMT"},
            {"item_id": 4},
            "junk",
        ]}
        with mock.patch.object(api, "_request", return_value=resp):
            out = api.band_discography(9)
        self.assertTrue(out["ok"])
        self.assertEqual(out["name"], "Label")
        self.assertEqual([i["item_id"] for i in out["items"]][:2], [3, 1])
        self.assertEqual(sorted(i["item_id"] for i in out["items"][2:]), [2, 4])

    def test_error_and_missing_discography(self):
        with mock.patch.object(api, "_request", return_value={"error": "x"}):
            self.assertFalse(api.band_discography(1)["ok"])
        with mock.patch.object(api, "_request", return_value={"discography": None}):
            out = api.band_discography(1)
        self.assertTrue(out["ok"])
        self.assertEqual(out["items"], [])
        self.assertEqual(out["band_id"], 1)


class AllFollowingTests(unittest.TestCase):
    def test_walks_cursor_until_no_more(self):
        pages = [
            {"followeers": [{"band_id": 1, "token": "t1"}], "more_available": True},
            {"followeers": [{"band_id": 2, "token": "t2"}, "junk"], "more_available": False},
        ]
        with mock.patch.object(api, "_request", side_effect=pages) as m:
            out = api.all_following(1, "bands")
        self.assertEqual([r["band_id"] for r in out], [1, 2])
        self.assertEqual(m.call_args_list[1].kwargs["payload"]["older_than_token"], "t1")

    def test_stops_on_error_or_missing_token(self):
        with mock.patch.object(api, "_request", return_value={"error": "x"}):
            self.assertEqual(api.all_following(1), [])
        page = {"followeers": [{"band_id": 1}], "more_available": True}
        with mock.patch.object(api, "_request", return_value=page) as m:
            self.assertEqual(len(api.all_following(1)), 1)
            self.assertEqual(m.call_count, 1)

    def test_respects_max_pages(self):
        page = {"followeers": [{"band_id": 1, "token": "t"}], "more_available": True}
        with mock.patch.object(api, "_request", return_value=page) as m:
            api.all_following(1, "fans", max_pages=3)
        self.assertEqual(m.call_count, 3)


if __name__ == "__main__":
    unittest.main()


class SearchEverything(unittest.TestCase):
    """search_everything(): one call per type + an unfiltered one for tags, merged."""

    def _fake(self, query, types=None, limit=20, cookie=None):
        rows = {
            "b": [{"type": "b", "id": 1, "name": "Artist", "item_url_root": "https://artist.bandcamp.com"}],
            "t": [{"type": "t", "id": 10, "name": f"Track {i}", "band_name": "Artist",
                   "album_name": "LP", "item_url_path": f"https://artist.bandcamp.com/track/t{i}"} for i in range(3)],
            "a": [{"type": "a", "id": 20, "name": "LP", "band_name": "Artist",
                   "item_url_path": "https://artist.bandcamp.com/album/lp"}],
            "f": [],
            "": [],
        }[types or ""]
        out = {"auto": {"results": rows}}
        if not types:
            out["tag"] = {"matches": [{"norm_name": "deep-house", "display_name": "Deep   House", "count": 3}]}
        return out

    def test_merges_types_and_returns_tags(self):
        from unittest import mock
        with mock.patch.object(api, "search", side_effect=self._fake):
            d = api.search_everything("x")
        kinds = [r["kind"] for r in d["results"]]
        self.assertEqual(kinds[0], "b")                       # artists first
        self.assertEqual(kinds[1:], ["t", "a", "t", "t"])     # tracks & albums interleaved
        self.assertEqual(d["results"][1]["album"], "LP")      # tracks carry their album
        self.assertEqual(d["tags"], [{"name": "Deep House", "tag": "deep-house", "count": 3}])

    def test_upstream_errors_degrade_to_empty(self):
        from unittest import mock
        with mock.patch.object(api, "search", return_value={"error": "boom"}):
            self.assertEqual(api.search_everything("x"), {"results": [], "tags": []})
        self.assertEqual(api.search_everything("  "), {"results": [], "tags": []})
