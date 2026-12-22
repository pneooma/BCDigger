"""Request budget: the app asks Bandcamp only for what it needs.

Offline: fake fetchers count the requests each path makes. Covers the shared
limiter's background budgets / 429 / 403 handling, context carried into worker
threads, and the server's caches (persistent price checks, tracklists, My Feed's
badge, Fan Feed's per-fan refresh, the once-a-day avatar lookup, /api/debug/net).
"""
from __future__ import annotations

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
import bandcamp_bot as bb
import netcache

if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-netbudget-test-")
import server  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


class LimiterBudgets(unittest.TestCase):
    def setUp(self):
        self.clk = FakeClock()
        p = mock.patch.object(bb, "time", self.clk)
        p.start()
        self.addCleanup(p.stop)
        self.lim = bb._RateLimiter(1000.0, bg_per_min=5, bg_per_hour=8, all_per_min=1000)

    def _bg(self):
        with bb.background():
            self.lim.acquire()

    def test_background_per_minute_and_per_hour_budget(self):
        for _ in range(5):
            self._bg()
        with self.assertRaises(bb.BackgroundPaused):
            self._bg()                              # 6th in a minute: refused, no wait
        self.lim.acquire()                          # the user's own request still goes
        self.clk.t += 61
        for _ in range(3):
            self._bg()
        with self.assertRaises(bb.BackgroundPaused):
            self._bg()                              # 9th in an hour
        st = self.lim.stats()
        self.assertEqual(st["bg_last_hour"], 8)
        self.assertEqual(st["counts"]["bg_refused"], 2)
        self.assertGreater(st["bg_paused_s"], 0)

    def test_429_pauses_background_longer_and_honours_retry_after(self):
        self.lim.note_throttle("300")
        t0 = self.clk.t
        self.lim.acquire()                          # foreground: capped wait (<= 60 s)
        self.assertLessEqual(self.clk.t - t0, bb.FG_COOL_CAP + 0.6)
        with self.assertRaises(bb.BackgroundPaused):
            self._bg()                              # background: the full Retry-After
        self.clk.t = t0 + 301
        self._bg()

    def test_403_block_pauses_background_only_and_escalates(self):
        self.lim.note_block()
        t0 = self.clk.t
        self.lim.acquire()
        self.assertLess(self.clk.t - t0, 1)         # the user isn't held up
        with self.assertRaises(bb.BackgroundPaused):
            self._bg()
        self.clk.t += 121
        self._bg()
        self.lim.note_block()
        self.lim.note_block()                       # 3rd: 8 min
        self.clk.t += 300
        with self.assertRaises(bb.BackgroundPaused):
            self._bg()
        self.assertEqual(self.lim.stats()["counts"]["http_403"], 3)

    def test_all_traffic_per_minute_cap_waits(self):
        lim = bb._RateLimiter(1000.0, all_per_min=3)
        for _ in range(3):
            lim.acquire()
        t0 = self.clk.t
        lim.acquire()
        self.assertGreaterEqual(self.clk.t - t0, 59)

    def test_fetch_notes_a_bandcamp_403_but_not_a_stale_cdn_url(self):
        import urllib.error
        lim = mock.Mock()
        with mock.patch.object(bb, "_LIMITER", lim):
            for url, blocked in (("https://bandcamp.com/x", True),
                                 ("https://t4.bcbits.com/stream/a/mp3-128/1", False)):
                lim.reset_mock()
                err = urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
                with mock.patch("urllib.request.urlopen", side_effect=err), \
                        self.assertRaises(urllib.error.HTTPError):
                    bb._get_text(url)
                self.assertEqual(lim.note_block.called, blocked, url)


class CarryContext(unittest.TestCase):
    def test_pool_workers_keep_background_priority_and_cause(self):
        from concurrent.futures import ThreadPoolExecutor
        seen = []

        def work(_):
            seen.append((getattr(bb._PRIO, "bg", 0), getattr(bb._PRIO, "ctx", None)))
        bb.net_context("GET /api/x")
        with bb.background():
            with ThreadPoolExecutor(2) as ex:
                list(ex.map(bb.carry_context(work), range(4)))
        bb.net_context(None)
        self.assertEqual(seen, [(1, "GET /api/x")] * 4)

    def test_feed_pmap_carries_context(self):
        import feed
        seen = []
        with bb.background():
            feed._pmap(lambda i: seen.append(getattr(bb._PRIO, "bg", 0)), range(6), workers=3)
        self.assertEqual(seen, [1] * 6)


class _Srv(unittest.TestCase):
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

    def setUp(self):
        netcache.enabled = True
        netcache.clear()
        server._CACHE.clear()
        server._FEED_CACHE.clear()

    def tearDown(self):
        netcache.clear()
        netcache.enabled = False
        server._CACHE.clear()

    def restart(self):
        """What survives an app restart: the disk cache, not the memory caches."""
        server._CACHE.clear()
        server._FEED_CACHE.clear()
        server._IDENTITY_TRY.clear()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            c.request("GET", path, headers={"Cookie": f"{server.TOKEN_COOKIE}={server.API_TOKEN}"})
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"{}")
        finally:
            c.close()


REL = "https://artist.bandcamp.com/album/x"


class PriceAndTracklistCache(_Srv):
    def test_free_check_survives_restart(self):
        calls = []

        def status(url, cookie=None):
            calls.append(url)
            return {"free": True, "price": 0.0, "nyp": True, "currency": "EUR", "n_tracks": 3}
        with mock.patch.object(server.bot, "release_free_status", status):
            for _ in range(3):
                st, d = self.get("/api/free_check?url=" + REL)
                self.assertTrue(d["free"])
            self.restart()
            st, d = self.get("/api/free_check?url=" + REL)
        self.assertTrue(d["free"])
        self.assertEqual(len(calls), 1)

    def test_paused_price_check_is_not_cached(self):
        calls = []

        def status(url, cookie=None):
            calls.append(url)
            if len(calls) == 1:
                return {"free": None, "paused": "background requests paused for 30s"}
            return {"free": False, "price": 7.0}
        with mock.patch.object(server.bot, "release_free_status", status):
            st, d = self.get("/api/free_check?url=" + REL)
            self.assertFalse(d["ok"])
            self.assertTrue(d["retry"])
            st, d = self.get("/api/free_check?url=" + REL)
            self.assertIs(d["free"], False)
        self.assertEqual(len(calls), 2)

    def test_tracks_cached_fill_price_cache_and_fresh_refetches(self):
        calls = []

        def tracks(url, cookie=None):
            calls.append(url)
            return {"ok": True, "title": "X", "tracks": [{"title": "a", "stream":
                    "https://t4.bcbits.com/stream/h/mp3-128/1?p=0&ts=1&t=x&token=1_y"}],
                    "free_status": {"free": True, "price": 0.0, "nyp": True, "n_tracks": 1}}
        status = mock.Mock()
        with mock.patch.object(server.bot, "album_tracks", tracks), \
                mock.patch.object(server.bot, "release_free_status", status):
            st, d = self.get("/api/tracks?url=" + REL)
            self.assertNotIn("free_status", d)
            self.get("/api/tracks?url=" + REL)
            self.restart()
            self.get("/api/tracks?url=" + REL)
            self.assertEqual(len(calls), 1)           # cached, also across a restart
            st, d = self.get("/api/free_check?url=" + REL)
            self.assertTrue(d["free"])
            status.assert_not_called()                # the tracklist's page priced it
            self.get("/api/tracks?url=" + REL + "&fresh=1")
            self.assertEqual(len(calls), 2)           # a stale stream URL: re-read

    def test_stream_ttl_follows_future_expiry(self):
        now = time.time()
        self.assertEqual(server._stream_ttl({"s": "x?p=0&ts=1&t=a"}), 3600.0)
        ttl = server._stream_ttl({"s": f"x?p=0&ts={int(now) + 7200}&t=a"})
        self.assertTrue(6500 < ttl < 7000)


class MyFeedBadge(_Srv):
    def setUp(self):
        super().setUp()
        self.builds = []

        def new_releases(*a, **kw):
            self.builds.append(threading.current_thread().name)
            time.sleep(0.05)
            return {"ok": True, "tracks": [], "fan_picks": [], "tags": []}
        p = mock.patch.object(server.dig, "new_releases", new_releases)
        p.start()
        self.addCleanup(p.stop)
        p2 = mock.patch.object(server.Handler, "_resolve_local_follows", lambda self, c: [])
        p2.start()
        self.addCleanup(p2.stop)

    def test_badge_uses_cache_and_rebuilds_at_most_once(self):
        self.get("/api/myfeed")                       # the user opens My Feed: one build
        for _ in range(5):
            st, d = self.get("/api/myfeed?stale_ok=1")
            self.assertTrue(d["ok"])
        self.restart()
        self.get("/api/myfeed?stale_ok=1")            # after a restart: from disk
        self.assertEqual(len(self.builds), 1)

    def test_old_cache_is_served_and_rebuilt_in_background_once(self):
        self.get("/api/myfeed")
        for k, v in server._CACHE.items():            # age the cached feed by 3 h
            if k.startswith("myfeed"):
                v["ts"] -= 3 * 3600
        netcache.clear()
        for _ in range(4):
            st, d = self.get("/api/myfeed?stale_ok=1")
            self.assertTrue(d["cached"])
        for _ in range(100):
            if len(self.builds) >= 2 and not server._FLIGHTS:
                break
            time.sleep(0.02)
        self.assertEqual(len(self.builds), 2)         # one background rebuild, not four

    def test_concurrent_opens_share_one_build(self):
        ts = [threading.Thread(target=self.get, args=("/api/myfeed",)) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(self.builds), 1)


class FanFeedRefresh(_Srv):
    def test_periodic_check_reads_only_a_few_stale_fans(self):
        fans = [{"fan_id": i, "name": f"f{i}"} for i in range(1, 21)]
        calls = []

        def crate(fid, kind, count=24, cookie=None, token=None):
            calls.append((fid, kind))
            return {"ok": True, "items": [{"title": f"{fid}{kind}", "added": fid}]}
        with mock.patch.dict(server.STATE, {"fav_fans": fans}), \
                mock.patch.object(server.dig, "fan_crate", crate):
            st, d = self.get("/api/fanfeed?bg=1")
            self.assertEqual(len(calls), server.FANFEED_BG_FANS * 2)
            self.get("/api/fanfeed")                  # an open: the remaining stale fans
            self.assertEqual(len(calls), 40)
            st, d = self.get("/api/fanfeed?bg=1")     # everything fresh: nothing to do
            self.assertEqual(len(calls), 40)
            self.assertEqual(len(d["items"]), 40)
            self.restart()
            self.get("/api/fanfeed")                  # per-fan results survive a restart
            self.assertEqual(len(calls), 40)


class IdentityRefresh(_Srv):
    def test_avatar_lookup_runs_at_most_once_a_day(self):
        sess = {"cookie": "identity=x", "identity": {"fan_id": 1, "image_url": ""}}
        fetch = mock.Mock(return_value={"logged_in": True, "fan_id": 1, "image_url": None})
        with mock.patch.object(server.account, "load_session", return_value=sess), \
                mock.patch.object(server.account, "fetch_identity", fetch):
            for _ in range(3):
                self.get("/api/account")
            self.restart()
            self.get("/api/account")
        self.assertEqual(fetch.call_count, 1)


class DebugNet(_Srv):
    def test_debug_net_reports_limiter_and_free_finds(self):
        st, d = self.get("/api/debug/net?window=120")
        self.assertEqual(st, 200)
        self.assertIn("limiter", d)
        self.assertIn("by_cause", d)
        self.assertIn("freefinds", d)
        self.assertIn("prefetch_last_hour", d["freefinds"])


if __name__ == "__main__":
    unittest.main()
