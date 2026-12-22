"""Offline tests for bandcamp_bot.search_page pagination and the
interrupted-search contract (C4): on a network/HTTP error the scan stops
without raising and returns the cursor to RETRY FROM (never None), reporting
the error through the optional `errors` list."""
from __future__ import annotations

import io
import unittest
import urllib.error
from contextlib import redirect_stderr
from unittest import mock

import _support  # noqa: F401
import bandcamp_bot as bot


def _res(i, free=True):
    return {"title": f"T{i}", "itemUrl": f"https://a{i}.bandcamp.com/album/t{i}",
            "bandName": f"A{i}", "price": {"amount": 0 if free else 500, "currency": "USD"}}


class _FakeDiscover:
    """Scripted discover_web: `pages` maps request cursor -> response dict or
    an exception instance to raise."""

    def __init__(self, pages):
        self.pages = pages
        self.cursors = []

    def __call__(self, url, payload, cookie=None, **kw):
        self.cursors.append(payload["cursor"])
        r = self.pages[payload["cursor"]]
        if isinstance(r, BaseException):
            raise r
        return r


class SearchPageTests(unittest.TestCase):
    def run_search(self, pages, **kw):
        fake = _FakeDiscover(pages)
        with mock.patch.object(bot, "_post_json", fake), redirect_stderr(io.StringIO()):
            rels, cur = bot.search_page(["techno"], "new", **kw)
        return rels, cur, fake

    def test_exhausted_returns_none_and_no_error(self):
        errors = []
        rels, cur, _ = self.run_search(
            {"*": {"results": [_res(1), _res(2)], "cursor": "c2"},
             "c2": {"results": [], "cursor": None}}, errors=errors)
        self.assertEqual([r.title for r in rels], ["T1", "T2"])
        self.assertIsNone(cur)
        self.assertEqual(errors, [])

    def test_error_on_first_page_returns_start_cursor(self):
        errors = []
        err = urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        rels, cur, _ = self.run_search({"c5": err}, cursor="c5", errors=errors)
        self.assertEqual(rels, [])
        self.assertEqual(cur, "c5")
        self.assertEqual(errors, ["Bandcamp HTTP 429: Too Many Requests"])

    def test_error_default_cursor_is_star(self):
        rels, cur, _ = self.run_search({"*": OSError("reset")}, cursor=None)
        self.assertEqual((rels, cur), ([], "*"))

    def test_error_mid_scan_keeps_results_and_retry_cursor(self):
        errors = []
        rels, cur, fake = self.run_search(
            {"*": {"results": [_res(1), _res(2, free=False)], "cursor": "c2"},
             "c2": TimeoutError("timed out")}, errors=errors)
        self.assertEqual([r.title for r in rels], ["T1"])
        self.assertEqual(cur, "c2")     # retry the page that failed
        self.assertEqual(len(errors), 1)
        self.assertIn("timed out", errors[0])
        # Retrying from it continues where the scan stopped.
        rels2, cur2, fake2 = self.run_search(
            {"c2": {"results": [_res(3)], "cursor": None}}, cursor=cur)
        self.assertEqual(fake2.cursors, ["c2"])
        self.assertEqual([r.title for r in rels2], ["T3"])
        self.assertIsNone(cur2)

    def test_error_keeps_mid_page_skip(self):
        errors = []
        _rels, cur, fake = self.run_search({"c3": ValueError("bad json")},
                                           cursor="c3|skip=4", errors=errors)
        self.assertEqual(fake.cursors, ["c3"])
        self.assertEqual(cur, "c3|skip=4")
        self.assertEqual(len(errors), 1)

    def test_errors_param_optional(self):
        rels, cur, _ = self.run_search({"*": OSError("down")})
        self.assertEqual((rels, cur), ([], "*"))

    def test_skip_cursor_resumes_mid_page(self):
        page = {"results": [_res(i) for i in range(1, 6)], "cursor": "n"}
        rels, cur, _ = self.run_search({"*": page}, max_results=2)
        self.assertEqual([r.title for r in rels], ["T1", "T2"])
        self.assertEqual(cur, "*|skip=2")
        rels2, _cur2, _ = self.run_search({"*": page, "n": {"results": []}},
                                          cursor=cur, max_results=10)
        self.assertEqual([r.title for r in rels2], ["T3", "T4", "T5"])


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code):
    return urllib.error.HTTPError("https://bandcamp.com/x", code, "err", {}, None)


class FetchRetryTests(unittest.TestCase):
    """_get_text / _post_json share one retry loop (_fetch); _support stubs the
    limiter and the backoff sleep."""

    def script(self, *outcomes):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req)
            r = outcomes[len(calls) - 1]
            if isinstance(r, BaseException):
                raise r
            return _Resp(r)
        return calls, mock.patch("urllib.request.urlopen", fake_urlopen)

    def test_retries_5xx_then_succeeds(self):
        calls, p = self.script(_http_error(503), b"hello")
        with p:
            self.assertEqual(bot._get_text("https://bandcamp.com/x"), "hello")
        self.assertEqual(len(calls), 2)

    def test_retries_transient_network_error(self):
        calls, p = self.script(TimeoutError("slow"), b'{"ok": 1}')
        with p:
            self.assertEqual(bot._post_json("https://bandcamp.com/x", {"a": 1}), {"ok": 1})
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1].get_method(), "POST")
        self.assertEqual(calls[1].data, b'{"a": 1}')

    def test_client_error_is_not_retried(self):
        calls, p = self.script(_http_error(404))
        with p, self.assertRaises(urllib.error.HTTPError):
            bot._get_text("https://bandcamp.com/x")
        self.assertEqual(len(calls), 1)

    def test_gives_up_after_max_tries(self):
        calls, p = self.script(*[_http_error(503)] * bot.MAX_HTTP_TRIES)
        with p, self.assertRaises(urllib.error.HTTPError) as cm:
            bot._get_text("https://bandcamp.com/x")
        self.assertEqual(cm.exception.code, 503)
        self.assertEqual(len(calls), bot.MAX_HTTP_TRIES)

    def test_429_retried_once_and_never_in_background(self):
        calls, p = self.script(*[_http_error(429)] * bot.MAX_HTTP_TRIES)
        with p, self.assertRaises(urllib.error.HTTPError) as cm:
            bot._get_text("https://bandcamp.com/x")
        self.assertEqual(cm.exception.code, 429)
        self.assertEqual(len(calls), 2)
        calls, p = self.script(*[_http_error(429)] * bot.MAX_HTTP_TRIES)
        with p, bot.background(), self.assertRaises(urllib.error.HTTPError):
            bot._get_text("https://bandcamp.com/x")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()


class CustomDomainReleases(unittest.TestCase):
    """Artists can serve their Bandcamp page from their own domain: reading the release
    page is allowed (public addresses only); the session cookie never goes there."""

    def test_release_url_ok(self):
        from unittest import mock
        import bandcamp_bot as b
        with mock.patch.object(b, "_resolves_public", return_value=True):
            self.assertTrue(b.release_url_ok("https://snazzytrax.com/album/open-minded-ep"))
            self.assertTrue(b.release_url_ok("https://artist.bandcamp.com/track/x"))
            self.assertFalse(b.release_url_ok("https://snazzytrax.com/admin"))          # not a release page
            self.assertFalse(b.release_url_ok("ftp://snazzytrax.com/album/x"))
        with mock.patch.object(b, "_resolves_public", return_value=False):
            self.assertFalse(b.release_url_ok("https://intranet.example/album/x"))     # LAN / loopback

    def test_cookie_never_goes_to_custom_domains(self):
        import bandcamp_bot as b
        import downloader as D
        self.assertFalse(b.cookie_host_ok("https://snazzytrax.com/album/x"))
        self.assertIsNone(D._cookie_for("https://snazzytrax.com/album/x", "identity=secret"))
        self.assertEqual(D._cookie_for("https://artist.bandcamp.com/album/x", "identity=secret"), "identity=secret")
