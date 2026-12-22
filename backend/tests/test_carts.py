"""Offline tests for the multiple in-app carts (contract C7): migration of the
old single cart, add to several carts, toggle, remove / bought, update,
create / rename / delete (incl. the last cart), and the HTTP round trip with
the config persisted to a scratch support dir."""
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

import _support  # noqa: F401

# Keep server.py's config.json reads/writes away from the real support dir.
if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-carts-test-")
import server  # noqa: E402

H = server.Handler
REL = {"url": "https://a.bandcamp.com/album/one", "title": "One", "artist": "A"}
TRK = {**REL, "track": "Intro", "track_url": "https://a.bandcamp.com/track/intro"}
REL2 = {"url": "https://b.bandcamp.com/album/two", "title": "Two", "artist": "B"}


def _carts(*specs):
    return [{"id": i, "name": n, "items": list(items), "created": 1} for i, n, items in specs]


def _item(raw):
    return H._cart_item(raw)


class MigrationTests(unittest.TestCase):
    def test_old_single_cart_becomes_default(self):
        old = [_item(REL), _item(TRK)]
        carts = server._load_carts({"cart": old})
        self.assertEqual(len(carts), 1)
        self.assertEqual(carts[0]["id"], "default")
        self.assertEqual(carts[0]["name"], "Cart")
        self.assertEqual([it["key"] for it in carts[0]["items"]], [it["key"] for it in old])

    def test_empty_config_has_one_empty_cart(self):
        carts = server._load_carts({})
        self.assertEqual([(c["id"], c["name"], c["items"]) for c in carts], [("default", "Cart", [])])

    def test_existing_carts_win_and_are_cleaned(self):
        cfg = {"cart": [_item(REL)],
               "carts": [{"id": "x", "name": "Gigs", "items": [_item(REL2), "junk"]},
                         {"id": "x", "name": "dup"}, {"name": "no id"}, "junk"]}
        carts = server._load_carts(cfg)
        self.assertEqual([c["id"] for c in carts], ["x"])
        self.assertEqual([it["url"] for it in carts[0]["items"]], [REL2["url"]])


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.carts = _carts(("default", "Cart", []), ("gig", "Gig", []))

    def apply(self, body):
        self.carts, extra = H._carts_apply(self.carts, body)
        return extra

    def items(self, cid):
        return [it["key"] for c in self.carts if c["id"] == cid for it in c["items"]]

    def test_add_to_several_carts_dedupes(self):
        ex = self.apply({"action": "add", "carts": ["default", "gig", "nope"], "items": [REL, TRK]})
        self.assertEqual(ex["added"], 4)
        self.assertEqual(self.items("default"), self.items("gig"))
        self.assertEqual(self.items("gig"), [REL["url"] + "#", TRK["url"] + "#intro"])
        ex = self.apply({"action": "add", "carts": ["gig"], "items": [REL]})
        self.assertEqual(ex["added"], 0)

    def test_add_legacy_shapes(self):
        self.apply({"action": "add", "items": [REL]})                    # no cart -> first
        self.apply({"action": "add", "cart": "gig", "items": [REL2]})    # legacy cart id
        self.assertEqual(self.items("default"), [REL["url"] + "#"])
        self.assertEqual(self.items("gig"), [REL2["url"] + "#"])

    def test_add_rejects_foreign_hosts_and_unknown_carts(self):
        ex = self.apply({"action": "add", "items": [{"url": "https://evil.example/x"}, "x"]})
        self.assertEqual(ex["added"], 0)
        with self.assertRaises(ValueError):
            self.apply({"action": "add", "carts": ["nope"], "items": [REL]})

    def test_toggle(self):
        ex = self.apply({"action": "toggle", "cart": "gig", "items": [TRK]})
        self.assertTrue(ex["in"])
        self.assertEqual(ex["key"], TRK["url"] + "#intro")
        self.assertEqual(self.items("gig"), [TRK["url"] + "#intro"])
        self.assertEqual(self.items("default"), [])
        ex = self.apply({"action": "toggle", "cart": "gig", "items": [TRK]})
        self.assertFalse(ex["in"])
        self.assertEqual(self.items("gig"), [])
        with self.assertRaises(ValueError):
            self.apply({"action": "toggle", "cart": "gig", "items": []})

    def test_remove_one_cart_bought_everywhere(self):
        self.apply({"action": "add", "carts": ["default", "gig"], "items": [REL, REL2]})
        k1, k2 = REL["url"] + "#", REL2["url"] + "#"
        self.apply({"action": "remove", "cart": "gig", "key": k1})
        self.assertEqual(self.items("gig"), [k2])
        self.assertEqual(self.items("default"), [k1, k2])
        ex = self.apply({"action": "bought", "cart": "default", "key": k2})
        self.assertEqual(ex["removed"], 2)
        self.assertEqual(self.items("gig"), [])
        self.assertEqual(self.items("default"), [k1])

    def test_remove_many_keys_from_many_carts(self):
        self.apply({"action": "add", "carts": ["default", "gig"], "items": [REL, REL2, TRK]})
        ex = self.apply({"action": "remove", "carts": ["default", "gig"],
                         "keys": [REL["url"] + "#", REL2["url"] + "#"]})
        self.assertEqual(ex["removed"], 4)
        self.assertEqual(self.items("default"), [TRK["url"] + "#intro"])

    def test_update_refreshes_every_copy(self):
        self.apply({"action": "add", "carts": ["default", "gig"], "items": [REL]})
        self.apply({"action": "update", "cart": "gig", "key": REL["url"] + "#",
                    "price": 7, "currency": "EUR", "nyp": False, "track_url": "https://evil.example/t"})
        for c in self.carts:
            it = c["items"][0]
            self.assertEqual((it["price"], it["currency"]), (7, "EUR"))
            self.assertNotIn("track_url", it)

    def test_clear_needs_a_cart(self):
        self.apply({"action": "add", "carts": ["default", "gig"], "items": [REL]})
        self.apply({"action": "clear", "cart": "gig"})
        self.assertEqual(self.items("gig"), [])
        self.assertEqual(len(self.items("default")), 1)
        with self.assertRaises(ValueError):
            self.apply({"action": "clear"})

    def test_create_rename_delete(self):
        ex = self.apply({"action": "create", "name": "  Wish   list ", "items": [REL, REL]})
        cid = ex["id"]
        new = next(c for c in self.carts if c["id"] == cid)
        self.assertEqual(new["name"], "Wish list")
        self.assertEqual(len(new["items"]), 1)
        ex = self.apply({"action": "create", "name": ""})
        self.assertEqual(next(c for c in self.carts if c["id"] == ex["id"])["name"], "Cart 4")
        self.apply({"action": "rename", "cart": cid, "name": "Later"})
        self.assertEqual(next(c for c in self.carts if c["id"] == cid)["name"], "Later")
        self.apply({"action": "rename", "cart": cid, "name": "   "})   # blank keeps the name
        self.assertEqual(next(c for c in self.carts if c["id"] == cid)["name"], "Later")
        self.apply({"action": "delete", "cart": cid})
        self.assertNotIn(cid, [c["id"] for c in self.carts])
        with self.assertRaises(ValueError):
            self.apply({"action": "rename", "cart": cid, "name": "x"})

    def test_deleting_the_last_cart_leaves_an_empty_default(self):
        self.apply({"action": "add", "carts": ["default"], "items": [REL]})
        self.apply({"action": "delete", "cart": "gig"})
        self.apply({"action": "delete", "cart": "default"})
        self.assertEqual([(c["id"], c["name"], c["items"]) for c in self.carts],
                         [("default", "Cart", [])])

    def test_input_is_not_mutated_and_unknown_action(self):
        before = json.dumps(self.carts)
        H._carts_apply(self.carts, {"action": "add", "items": [REL]})
        self.assertEqual(json.dumps(self.carts), before)
        with self.assertRaises(ValueError):
            self.apply({"action": "explode"})


class HttpTests(unittest.TestCase):
    """GET/POST /api/cart through a real server bound to 127.0.0.1:0, with the
    config written to a scratch dir."""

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

    def setUp(self):
        d = tempfile.mkdtemp(prefix="bcd-carts-http-")
        self.cfg_path = os.path.join(d, "config.json")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump({"cart": [_item(REL)], "other": 1}, f)
        for p in (mock.patch.object(server, "CONFIG_PATH", self.cfg_path),
                  mock.patch.object(server, "SUPPORT_DIR", d)):
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.dict(server.STATE, {"carts": server._load_carts(server.load_config())}),):
            p.start()
            self.addCleanup(p.stop)

    def call(self, method, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        hdr = {"Origin": f"http://127.0.0.1:{self.port}", "Content-Type": "application/json",
               "Cookie": f"{server.TOKEN_COOKIE}={server.API_TOKEN}"}
        c.request(method, "/api/cart", body=json.dumps(body) if body is not None else None, headers=hdr)
        r = c.getresponse()
        return r.status, json.loads(r.read())

    def test_round_trip_and_persisted_migration(self):
        st, d = self.call("GET")
        self.assertEqual(st, 200)
        self.assertEqual([c["id"] for c in d["carts"]], ["default"])
        self.assertEqual(d["cart"][0]["url"], REL["url"])   # compatibility key
        st, d = self.call("POST", {"action": "create", "name": "Gig", "items": [REL2]})
        self.assertEqual(st, 200)
        gid = d["id"]
        st, d = self.call("POST", {"action": "toggle", "cart": gid, "items": [REL]})
        self.assertTrue(d["in"])
        self.assertEqual(len(d["carts"][1]["items"]), 2)
        with open(self.cfg_path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertNotIn("cart", saved)                      # old key migrated away
        self.assertEqual(saved["other"], 1)                  # other settings untouched
        self.assertEqual([c["name"] for c in saved["carts"]], ["Cart", "Gig"])
        st, d = self.call("POST", {"action": "rename", "cart": "nope", "name": "x"})
        self.assertEqual((st, d["ok"]), (400, False))


if __name__ == "__main__":
    unittest.main()
