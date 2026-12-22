"""Shared test setup: import paths + a hard network kill-switch.

The app modules import each other as top-level names (``import api``,
``import bandcamp_bot``), so both the project root and ``app/`` go on sys.path.
Every test must stay offline: ``urllib.request.urlopen`` is replaced with a
function that raises, so an un-mocked call fails loudly instead of hitting
Bandcamp.
"""
from __future__ import annotations

import os
import sys
import urllib.request

import tempfile

# Never let a test reach the user's real data (~/Library/Application Support/...):
# every app module resolves its support/download dirs from these, so point them at
# a throwaway folder before anything from app/ is imported.
_TMP = tempfile.mkdtemp(prefix="bcd-tests-")
os.environ["BCD_SUPPORT_DIR"] = os.path.join(_TMP, "support")
os.environ["BCD_DOWNLOAD_DIR"] = os.path.join(_TMP, "downloads")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
for _p in (APP, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)


class NetworkBlocked(RuntimeError):
    pass


def _blocked_urlopen(*args, **kwargs):  # pragma: no cover - only on a test bug
    raise NetworkBlocked("tests must not touch the network: %r" % (args[:1],))


urllib.request.urlopen = _blocked_urlopen

import api  # noqa: E402
import bandcamp_bot  # noqa: E402
import netcache  # noqa: E402

# The persistent cache (support dir) would carry answers from one test into the
# next: off by default; tests of persistence switch it on for themselves.
netcache.enabled = False


class _NoLimit:
    """Stand-in for bandcamp_bot._RateLimiter (same interface, never waits)."""

    def acquire(self):
        pass

    def note_throttle(self, retry_after=None):
        pass

    def note_ok(self):
        pass

    def note_block(self):
        pass

    def stats(self):
        return {}


# Never sleep in tests: neutralize the shared rate limiter and bandcamp_bot's
# retry backoff (api.py's retries sleep via time.sleep, which test_api patches).
bandcamp_bot._LIMITER = _NoLimit()
bandcamp_bot._backoff = lambda *a, **k: None
