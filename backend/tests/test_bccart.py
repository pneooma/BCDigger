"""Offline tests for app/bccart.py (C8: buy an in-app cart on Bandcamp) and the
POST /api/cart/bandcamp fallback route. Pages are synthetic; Bandcamp is never
contacted (fetch is injected / bccart.prepare is patched)."""
from __future__ import annotations

import html
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

import _support  # noqa: F401

if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-bccart-test-")
import bccart  # noqa: E402
import server  # noqa: E402


def page(current: dict, band_id=111, url="https://a.bandcamp.com/album/x", trackinfo=None,
         free_page=None, artist="Art"):
    t = {"current": current, "url": url, "artist": artist, "trackinfo": trackinfo or [],
         "freeDownloadPage": free_page, "item_type": current.get("type")}
    return (f'<div data-band="{html.escape(json.dumps({"id": band_id, "name": artist}))}"></div>'
            f'<script data-tralbum="{html.escape(json.dumps(t))}"></script>')


ALBUM = {"type": "album", "id": 42, "title": "Alb", "minimum_price": 7.0, "set_price": 7.0,
         "is_set_price": None, "download_pref": 2, "band_id": 999}


class CartEntryTests(unittest.TestCase):
    def entry(self, cur, band_id=111, item=None, **kw):
        t, b = bccart.parse_page(page(cur, band_id, **kw))
        return bccart.cart_entry(t, b, item)

    def test_paid_album_uses_minimum_and_page_band(self):
        e = self.entry(ALBUM)
        self.assertEqual((e["item_type"], e["item_id"], e["band_id"], e["unit_price"]), ("a", 42, 111, 7.0))
        self.assertTrue(e["nyp"])

    def test_fixed_price_uses_set_price(self):
        e = self.entry({**ALBUM, "is_set_price": True, "set_price": 9.5, "minimum_price": 9.5})
        self.assertEqual(e["unit_price"], 9.5)
        self.assertFalse(e["nyp"])

    def test_zero_minimum_nyp_falls_back_to_app_price_else_none(self):
        cur = {**ALBUM, "minimum_price": 0.0, "set_price": 0.0}
        self.assertEqual(self.entry(cur, item={"price": 3})["unit_price"], 3.0)
        self.assertIsNone(self.entry(cur)["unit_price"])   # page JS picks Bandcamp's floor

    def test_not_buyable(self):
        self.assertIn("free download", self.entry({**ALBUM, "download_pref": 1})["error"])
        tr = {**ALBUM, "type": "track", "download_pref": None, "album_id": 5}
        self.assertIn("only sold with its album", self.entry(tr)["error"])
        self.assertIn("error", self.entry({**ALBUM, "type": "merch"}))

    def test_band_id_falls_back_to_current(self):
        t, _ = bccart.parse_page(page(ALBUM))
        self.assertEqual(bccart.cart_entry(t, None)["band_id"], 999)


class PrepareTests(unittest.TestCase):
    def test_resolves_tracks_dedupes_and_reports_failures(self):
        pages = {
            "https://a.bandcamp.com/album/x": page(
                ALBUM, trackinfo=[{"title": "Song One", "title_link": "/track/song-one"}]),
            "https://a.bandcamp.com/track/song-one": page(
                {"type": "track", "id": 7, "title": "Song One", "minimum_price": 1.0,
                 "download_pref": 2}, url="https://a.bandcamp.com/track/song-one"),
        }

        def fetch(url):
            if url not in pages:
                raise urllib.error.HTTPError(url, 404, "nf", {}, None)
            return pages[url]
        items = [
            {"url": "https://a.bandcamp.com/album/x", "title": "Alb"},
            {"url": "https://a.bandcamp.com/album/x", "title": "Alb", "track": "song one"},
            {"url": "https://a.bandcamp.com/album/x", "title": "Alb again"},   # duplicate
            {"url": "https://a.bandcamp.com/album/gone", "title": "Gone"},
            {"url": "https://evil.example/album/x", "title": "Evil"},
            "junk",
        ]
        r = bccart.prepare(items, fetch=fetch, workers=1)
        self.assertEqual([(i["item_type"], i["item_id"]) for i in r["items"]], [("a", 42), ("t", 7)])
        self.assertEqual(r["items"][1]["url"], "https://a.bandcamp.com/track/song-one")
        errs = {f["title"]: f["error"] for f in r["failed"]}
        self.assertIn("removed", errs["Gone"])
        self.assertIn("not a Bandcamp link", errs["Evil"])

    def test_prepare_json_bad_payload(self):
        self.assertFalse(json.loads(bccart.prepare_json("{nope"))["ok"])
        self.assertEqual(json.loads(bccart.prepare_json('{"items": []}'))["items"], [])

    def test_helper_html_escapes_and_links_buy_dialog(self):
        h = bccart.helper_html("<C>", [{"url": "https://a.bandcamp.com/album/x?q=1", "title": "<b>",
                                         "unit_price": 7.0, "nyp": True}], [{"title": "T", "error": "<e>"}])
        self.assertIn("album/x?q=1&amp;action=buy", h)
        self.assertNotIn("<b>", h)
        self.assertNotIn("<e>", h)
        self.assertIn(bccart.CART_URL, h)


class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log = mock.patch.object(server.Handler, "log_message", lambda *a: None)
        cls._log.start()
        cls.httpd = server._Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls._old_port = server._SERVER_PORT
        server._SERVER_PORT = cls.port
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server._SERVER_PORT = cls._old_port
        cls._log.stop()

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"Content-Type": "application/json",
                                                     "Origin": f"http://127.0.0.1:{self.port}",
                                                     server.TOKEN_HEADER: server.API_TOKEN})
        r = c.getresponse()
        return r, r.read()

    def test_fallback_returns_helper_page(self):
        carts = [{"id": "c1", "name": "Mine", "items": [{"url": "https://a.bandcamp.com/album/x"}] * 2}]
        prepared = {"items": [{"url": "https://a.bandcamp.com/album/x", "title": "X", "item_type": "a",
                               "item_id": 1, "band_id": 2, "unit_price": 5.0},
                              {"url": "https://b.bandcamp.com/album/y", "title": "Y", "item_type": "a",
                               "item_id": 3, "band_id": 4, "unit_price": 6.0}],
                    "failed": [{"title": "Z", "error": "free download"}]}
        with mock.patch.dict(server.STATE, {"carts": carts}), \
                mock.patch.object(bccart, "prepare", return_value=prepared):
            r, b = self.req("POST", "/api/cart/bandcamp", {"cart": "c1"})
            d = json.loads(b)
            self.assertEqual(r.status, 200)
            self.assertTrue(d["ok"])
            self.assertEqual((d["added"], d["ready"], len(d["failed"])), (0, 2, 1))
            path = d["url"].split(str(self.port), 1)[1]
            r2, b2 = self.req("GET", path)
            self.assertEqual(r2.status, 200)
            self.assertIn(b"action=buy", b2)
            r3, _ = self.req("POST", "/api/cart/bandcamp", {"cart": "nope"})
            self.assertEqual(r3.status, 404)
            one = {"items": prepared["items"][:1], "failed": []}
            with mock.patch.object(bccart, "prepare", return_value=one):
                d = json.loads(self.req("POST", "/api/cart/bandcamp", {"cart": "c1"})[1])
            self.assertEqual(d["url"], "https://a.bandcamp.com/album/x?action=buy")
        r4, _ = self.req("GET", "/api/cart/bandcamp/page?t=missing")
        self.assertEqual(r4.status, 404)


if __name__ == "__main__":
    unittest.main()
