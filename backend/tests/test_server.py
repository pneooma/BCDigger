"""Offline tests for app/server.py's HTTP layer: static asset caching (ETag /
304 / gzip), HTTP/1.1 keep-alive, the interrupted-search contract (C4), and
the bounded in-memory registries. A real server is bound to 127.0.0.1:0 in a
thread (no start_server(): that would open the user's DB / session); Bandcamp
is never contacted — bot.search_page is replaced per test."""
from __future__ import annotations

import gzip
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import _support  # noqa: F401

# Keep server.py's config.json reads/writes away from the real support dir.
if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-server-test-")
import server  # noqa: E402


class _ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log = mock.patch.object(server.Handler, "log_message", lambda *a: None)
        cls._log.start()
        cls.httpd = server._Server(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        cls._old_port = server._SERVER_PORT
        server._SERVER_PORT = cls.port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server._SERVER_PORT = cls._old_port
        cls._log.stop()

    def conn(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        return c

    def get(self, c, path, headers=None):
        # The app's own WebView always carries the per-launch API secret.
        h = {"Cookie": f"{server.TOKEN_COOKIE}={server.API_TOKEN}"}
        h.update(headers or {})
        c.request("GET", path, headers=h)
        r = c.getresponse()
        return r, r.read()


class StaticFileTests(_ServerCase):
    def setUp(self):
        with open(os.path.join(server.WEB_DIR, "app.js"), "rb") as f:
            self.js = f.read()

    def test_gzip_etag_and_304(self):
        c = self.conn()
        r, body = self.get(c, "/app.js", {"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("Content-Encoding"), "gzip")
        self.assertEqual(r.getheader("Vary"), "Accept-Encoding")
        self.assertEqual(r.getheader("Cache-Control"), "no-cache")
        self.assertEqual(int(r.getheader("Content-Length")), len(body))
        self.assertEqual(gzip.decompress(body), self.js)
        etag = r.getheader("ETag")
        self.assertTrue(etag)
        # Revalidation on the SAME (keep-alive) connection: 304, empty body.
        r2, body2 = self.get(c, "/app.js", {"If-None-Match": etag})
        self.assertEqual(r2.status, 304)
        self.assertEqual(body2, b"")
        self.assertEqual(r2.getheader("ETag"), etag)
        # ...and the connection is still usable afterwards.
        r3, body3 = self.get(c, "/app.js")
        self.assertEqual(r3.status, 200)
        self.assertIsNone(r3.getheader("Content-Encoding"))   # no Accept-Encoding
        self.assertEqual(body3, self.js)

    def test_keep_alive_reuses_socket(self):
        c = self.conn()
        self.get(c, "/logo.svg")
        sock = c.sock
        self.assertIsNotNone(sock)
        r, _ = self.get(c, "/api/version")
        self.assertEqual(r.status, 200)
        self.assertIs(c.sock, sock)

    def test_gzip_refused_with_q0(self):
        r, body = self.get(self.conn(), "/app.js", {"Accept-Encoding": "gzip;q=0"})
        self.assertIsNone(r.getheader("Content-Encoding"))
        self.assertEqual(body, self.js)

    def test_traversal_still_404(self):
        for path in ("/../server.py", "/%2e%2e/server.py", "/web/../../server.py"):
            r, _ = self.get(self.conn(), path)
            self.assertEqual(r.status, 404, path)

    def test_changed_file_is_reread(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.css")
            with open(p, "wb") as f:
                f.write(b"a{}" * 1000)
            e1, b1, gz1 = server._static_entry(p, "text/css")
            self.assertIsNotNone(gz1)
            self.assertIs(server._static_entry(p, "text/css")[1], b1)   # cached
            with open(p, "wb") as f:
                f.write(b"b{}" * 999)
            os.utime(p, ns=(time.time_ns(), time.time_ns() + 10**9))
            e2, b2, _ = server._static_entry(p, "text/css")
            self.assertNotEqual(e1, e2)
            self.assertEqual(b2, b"b{}" * 999)
            server._STATIC_CACHE.pop(p, None)

    def test_accepts_gzip(self):
        ok = server._accepts_gzip
        self.assertTrue(ok("gzip"))
        self.assertTrue(ok("deflate, gzip;q=0.5"))
        self.assertTrue(ok("*"))
        self.assertFalse(ok(None))
        self.assertFalse(ok("br, deflate"))
        self.assertFalse(ok("gzip;q=0"))
        self.assertFalse(ok("gzip; q=0.000"))


class KeepAliveSafetyTests(_ServerCase):
    def test_rejected_post_closes_connection(self):
        c = self.conn()
        c.request("POST", "/api/like", body=b'{"url": "x"}',
                  headers={"Origin": "https://evil.example",
                           "Content-Type": "application/json"})
        r = c.getresponse()
        r.read()
        self.assertEqual(r.status, 403)
        self.assertEqual((r.getheader("Connection") or "").lower(), "close")

    def test_connection_slots_released(self):
        for _ in range(5):
            r, _b = self.get(self.conn(), "/api/version")
            self.assertEqual(r.status, 200)
        # Close this test's keep-alive connections so their handler threads
        # finish; every slot must then come back.
        self.doCleanups()
        deadline = time.time() + 5
        while (self.httpd._slots._value != self.httpd._MAX_CONNECTIONS
               and time.time() < deadline):
            time.sleep(0.02)
        self.assertEqual(self.httpd._slots._value, self.httpd._MAX_CONNECTIONS)


class SearchInterruptedTests(_ServerCase):
    """Contract C4: /api/search adds "error" + "retry" only when interrupted."""

    def setUp(self):
        p = mock.patch.dict(server.STATE, {"exclusions": []})
        p.start()
        self.addCleanup(p.stop)

    def _search(self, fake):
        with mock.patch.object(server.bot, "search_page", side_effect=fake):
            r, body = self.get(self.conn(), "/api/search?tags=techno&cursor=abc")
        self.assertEqual(r.status, 200)
        return json.loads(body)

    def test_interrupted(self):
        rel = server.bot.Release(title="T", artist="A", url="https://a.bandcamp.com/album/t",
                                 label_url="", genre_id=None, location="", release_date="",
                                 year=None, track_count=1, min_price=0.0, currency="USD",
                                 preview_stream=None)

        def fake(**kw):
            self.assertEqual(kw["cursor"], "abc")
            kw["errors"].append("Bandcamp HTTP 429: Too Many Requests")
            return [rel], "next|skip=3"
        d = self._search(fake)
        self.assertEqual(d["count"], 1)
        self.assertEqual(d["cursor"], "next|skip=3")
        self.assertTrue(d["retry"])
        self.assertEqual(d["error"], "Bandcamp HTTP 429: Too Many Requests")
        self.assertTrue(d["ok"])

    def test_not_interrupted_shape_unchanged(self):
        d = self._search(lambda **kw: ([], None))
        self.assertEqual(set(d), {"ok", "count", "cursor", "results"})
        self.assertIsNone(d["cursor"])


class BoundedStateTests(unittest.TestCase):
    def test_local_files_lru_cap(self):
        with mock.patch.object(server, "_LOCAL_FILES_MAX", 3), \
                mock.patch.object(server, "_LOCAL_FILES", server.OrderedDict()), \
                mock.patch.object(server, "DL") as dl, \
                tempfile.TemporaryDirectory() as d:
            h = server.Handler.__new__(server.Handler)
            h._json = lambda obj, code=200: obj
            paths = []
            for i in range(5):
                p = os.path.join(d, f"{i}.flac")
                open(p, "wb").close()
                paths.append(p)
                dl.local_hq_file.return_value = p
                h._api_local_hq({"url": ["https://a.bandcamp.com/album/x"]})
            self.assertEqual(list(server._LOCAL_FILES.values()), paths[2:])

    def test_prewarm_concurrency_cap(self):
        with mock.patch.object(server, "_FEED_BUILDING", {"k1", "k2"}), \
                mock.patch.object(server.threading, "Thread") as th:
            server.Handler._prewarm_feed(None, "k3", "c", 1, True, False)
            th.assert_not_called()

    def test_smartfeed_cache_hit_skips_engagement_scan(self):
        store = mock.Mock()
        store.strong_count.return_value = 7
        store.engagement.side_effect = AssertionError("full scan on a cache hit")
        acct = mock.Mock()
        acct.load_session.return_value = {"cookie": "c", "identity": {"fan_id": 5}}
        key = server._smartfeed_key(5, True, False, "", 7, 0, "auto", "all", "",
                                    server.feed.seed_digest([]))
        cache = {key: {"ts": time.time(), "data": {"ok": True, "tracks": [1]}}}
        with mock.patch.object(server, "store", store), \
                mock.patch.object(server, "account", acct), \
                mock.patch.object(server.feed, "build_feed",
                                  side_effect=AssertionError("rebuilt on a hit")), \
                mock.patch.object(server, "_FEED_CACHE", cache), \
                mock.patch.dict(server.STATE, {"exclusions": [], "collection": [],
                                               "playlists": []}):
            h = server.Handler.__new__(server.Handler)
            out = []
            h._json = lambda obj, code=200: out.append(obj)
            h._api_smartfeed({})
        self.assertEqual(out, [{"ok": True, "tracks": [1], "cached": True,
                                "seed": "all"}])


if __name__ == "__main__":
    unittest.main()
