"""Genre tags + release year on every release the backend hands the UI.

The web UI shows one row template everywhere (kind badge · year · #tags), so the
responses behind Following (/api/tralbum), the drop-down (/api/tracks), the lazy
price check (/api/free_check), text search, fan crates and My Feed must carry
`tags` and `year` whenever Bandcamp gives them.
"""
from __future__ import annotations

import html
import json
import unittest
from unittest import mock

import _support  # noqa: F401  (paths + network kill-switch)
import api  # noqa: E402
import bandcamp_bot as bot  # noqa: E402
import dig  # noqa: E402

REL = "https://artist.bandcamp.com/album/ep"


def _page(data: dict, keywords=None) -> str:
    ld = (f'<script type="application/ld+json">{json.dumps({"keywords": keywords})}</script>'
          if keywords is not None else "")
    return f'<html>{ld}<div data-tralbum="{html.escape(json.dumps(data))}"></div></html>'


class ReleaseYearTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(api.release_year(1549584000), 2019)            # epoch (mobile API)
        self.assertEqual(api.release_year("1549584000"), 2019)
        self.assertEqual(api.release_year("08 Feb 2019 00:00:00 GMT"), 2019)
        self.assertEqual(api.release_year("2019-02-08"), 2019)

    def test_unknown(self):
        for v in (None, "", "soon", True, "1800-01-01", float("inf")):
            self.assertIsNone(api.release_year(v), v)


class TralbumTagsTests(unittest.TestCase):
    def test_dicts_strings_location_dropped(self):
        raw = [{"name": "Deep House", "norm_name": "deep-house"},
               {"name": "Berlin", "norm_name": "berlin", "isloc": True},
               "Minimal", {"name": "Lo Fi"}, {"norm_name": "deep-house"}, 7, None]
        self.assertEqual(api.tralbum_tags(raw), ["deep-house", "minimal", "lo-fi"])

    def test_not_a_list(self):
        self.assertEqual(api.tralbum_tags(None), [])
        self.assertEqual(api.tralbum_tags("house"), [])

    def test_limit(self):
        self.assertEqual(len(api.tralbum_tags([f"t{i}" for i in range(20)])), 8)


class TralbumTracksTagsTests(unittest.TestCase):
    def test_tags_year_and_full_count(self):
        resp = {"title": "EP", "bandcamp_url": REL, "release_date": 1549584000,
                "tags": [{"name": "techno", "norm_name": "techno"},
                         {"name": "Detroit", "norm_name": "detroit", "isloc": True}],
                "tracks": [{"title": "A", "track_num": 1, "streaming_url": {"mp3-128": "a"}},
                           {"title": "B", "track_num": 2, "streaming_url": None}]}
        with mock.patch.object(api, "_request", return_value=resp):
            out = api.tralbum_tracks(1, 2, "a")
        self.assertTrue(out["ok"])
        self.assertEqual(out["tags"], ["techno"])
        self.assertEqual(out["year"], 2019)
        self.assertEqual(out["n_tracks"], 2)          # streamable or not
        self.assertEqual(len(out["tracks"]), 1)

    def test_missing_fields(self):
        with mock.patch.object(api, "_request", return_value={"tracks": []}):
            out = api.tralbum_tracks(1, 2, "t")
        self.assertEqual(out["tags"], [])
        self.assertIsNone(out["year"])
        self.assertIsNone(out["n_tracks"])


class DiscographyYearTests(unittest.TestCase):
    def test_items_carry_year(self):
        resp = {"name": "B", "discography": [
            {"item_id": 1, "item_type": "album", "title": "Old", "release_date": "01 Mar 2015 00:00:00 GMT"},
            {"item_id": 2, "item_type": "track", "title": "Undated"}]}
        with mock.patch.object(api, "_request", return_value=resp):
            out = api.band_discography(5)
        self.assertEqual([(i["item_id"], i["year"]) for i in out["items"]], [(1, 2015), (2, None)])


class PageTagsTests(unittest.TestCase):
    def test_keywords(self):
        page = _page({}, ["Deep House", "berlin", "deep house", ""])
        self.assertEqual(bot.page_tags(page), ["deep-house", "berlin"])

    def test_keywords_as_string_and_absent(self):
        self.assertEqual(bot.page_tags(_page({}, "ambient, drone")), ["ambient", "drone"])
        self.assertEqual(bot.page_tags(_page({})), [])
        self.assertEqual(bot.page_tags('<script type="application/ld+json">{bad</script>'), [])
        self.assertEqual(bot.page_tags(None), [])


class FreeCheckTagsTests(unittest.TestCase):
    def test_free_status_carries_tags_and_year(self):
        data = {"current": {"minimum_price": 0.0, "release_date": "08 Feb 2019 00:00:00 GMT"},
                "trackinfo": [{}, {}]}
        with mock.patch.object(bot, "_get_text", return_value=_page(data, ["Dub Techno"])):
            st = bot._release_free_status(REL)
        self.assertTrue(st["free"])
        self.assertEqual(st["tags"], ["dub-techno"])
        self.assertEqual(st["year"], 2019)
        self.assertEqual(st["n_tracks"], 2)

    def test_failure_keeps_keys(self):
        with mock.patch.object(bot, "_get_text", side_effect=OSError("down")):
            st = bot._release_free_status(REL)
        self.assertEqual(st["tags"], [])
        self.assertIsNone(st["year"])

    def test_album_tracks_carries_tags_and_year(self):
        data = {"artist": "A", "album_release_date": "02 Jan 2021 00:00:00 GMT",
                "current": {"title": "EP", "id": 9}, "trackinfo": []}
        with mock.patch.object(bot, "_get_text", return_value=_page(data, ["House"])):
            out = bot.album_tracks(REL)
        self.assertTrue(out["ok"])
        self.assertEqual(out["tags"], ["house"])
        self.assertEqual(out["year"], 2021)


class SearchTagsTests(unittest.TestCase):
    def test_album_rows_keep_tag_names(self):
        data = {"auto": {"results": [
            {"type": "a", "name": "EP", "item_url_path": REL, "tag_names": ["Deep House", "lo fi"]},
            {"type": "b", "name": "Band", "item_url_root": "https://b.bc", "tag_names": ["x"]},
            {"type": "t", "name": "Song", "item_url_path": REL + "/t"}]}}
        out = api._normalize_search(data)
        self.assertEqual(out[0]["tags"], ["deep-house", "lo-fi"])
        self.assertEqual(out[1]["tags"], [])        # artists carry no release tags
        self.assertEqual(out[2]["tags"], [])


class CollectionYearTests(unittest.TestCase):
    def test_collection_item_year(self):
        it = {"tralbum_id": 3, "tralbum_type": "a", "item_title": "LP", "band_name": "B",
              "item_url": REL, "release_date": "10 Oct 2018 00:00:00 GMT"}
        self.assertEqual(api.collection_item_to_track(it)["year"], 2018)
        it.pop("release_date")
        self.assertIsNone(api.collection_item_to_track(it)["year"])


class MyFeedTagsTests(unittest.TestCase):
    def test_story_track_tags_and_year(self):
        e = {"item_title": "EP", "tralbum_id": 9, "tralbum_type": "a", "story_date": "05 May 2026 10:00:00 GMT",
             "tags": [{"norm_name": "techno"}, {"norm_name": "berlin", "isloc": True}]}
        t = dig._story_track(e, {})
        self.assertEqual(t["tags"], ["techno"])
        self.assertEqual(t["location"], "berlin")
        self.assertEqual(t["year"], 2026)            # dated by the story when no release_date

    def test_local_follow_release_uses_tralbum_tags(self):
        f = {"artist": "B", "artistUrl": "https://b.bc", "band_id": 5}
        disco = {"ok": True, "items": [{"item_id": 1, "item_type": "album", "title": "New",
                                        "release_date": "01 Dec 2026 00:00:00 GMT", "band_id": 5}]}
        tr = {"ok": True, "url": REL, "artist": "B", "tags": ["house"], "n_tracks": 4, "year": 2026,
              "tracks": [{"title": "A", "stream": "s"}]}
        with mock.patch.object(dig.api, "band_discography", return_value=disco), \
                mock.patch.object(dig.api, "tralbum_tracks", return_value=tr):
            out = dig._local_band_releases(f, 0, None, 5)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["tags"], ["house"])
        self.assertEqual(out[0]["year"], 2026)
        self.assertEqual(out[0]["n_tracks"], 4)


if __name__ == "__main__":
    unittest.main()
