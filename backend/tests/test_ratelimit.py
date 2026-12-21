"""Shared Bandcamp rate limiter: 429 cool-down for every thread, and background
(bulk price-check) requests yielding to foreground ones."""
import unittest
from unittest import mock

import _support  # noqa: F401
import bandcamp_bot as bb


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Limiter(unittest.TestCase):
    def setUp(self):
        self.clk = FakeClock()
        p = mock.patch.object(bb, "time", self.clk)
        p.start()
        self.addCleanup(p.stop)
        self.lim = bb._RateLimiter(2.0)

    def test_min_interval(self):
        self.lim.acquire(); t0 = self.clk.t
        self.lim.acquire()
        self.assertAlmostEqual(self.clk.t - t0, 0.5, places=3)

    def test_429_pauses_everyone_and_escalates(self):
        self.lim.acquire()
        self.lim.note_throttle()          # 2 s
        t0 = self.clk.t; self.lim.acquire()
        self.assertGreaterEqual(self.clk.t - t0, 2.0)
        self.lim.note_throttle()          # second strike: 4 s
        t0 = self.clk.t; self.lim.acquire()
        self.assertGreaterEqual(self.clk.t - t0, 4.0)
        self.lim.note_ok()
        self.lim.note_throttle()          # reset by success: back to 2 s
        t0 = self.clk.t; self.lim.acquire()
        self.assertLess(self.clk.t - t0, 2.6)

    def test_retry_after_is_honoured_and_capped(self):
        self.lim.note_throttle("10")
        t0 = self.clk.t; self.lim.acquire()
        self.assertGreaterEqual(self.clk.t - t0, 10.0)
        self.lim.note_throttle("99999")
        t0 = self.clk.t; self.lim.acquire()
        self.assertLessEqual(self.clk.t - t0, 60.6)

    def test_background_yields_and_runs_at_half_rate(self):
        self.lim.acquire()                # a foreground request just ran
        t0 = self.clk.t
        with bb.background():
            self.lim.acquire()
        self.assertGreaterEqual(self.clk.t - t0, 1.0)   # waited for the fg grace period
        t1 = self.clk.t
        with bb.background():
            self.lim.acquire()
        self.assertGreaterEqual(self.clk.t - t1, 1.0)   # bg spacing is 2x

    def test_price_checks_are_background(self):
        seen = []
        with mock.patch.object(bb, "_release_free_status", side_effect=lambda u, c=None: seen.append(bb._PRIO.bg) or {}):
            bb.release_free_status("https://x.bandcamp.com/album/y")
        self.assertEqual(seen, [1])
        self.assertEqual(getattr(bb._PRIO, "bg", 0), 0)


if __name__ == "__main__":
    unittest.main()
