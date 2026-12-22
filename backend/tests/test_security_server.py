"""Security tests for the local HTTP server (app/server.py) and the outbound
fetch helpers it relies on (bandcamp_bot, bccart).

Threat model: 127.0.0.1:<port> is reachable by every app on the phone and every
page in the phone's browser. Every /api/ request must carry the per-launch
secret (cookie or header); cross-origin / rebinding requests are refused; the
Bandcamp session cookie never leaves Bandcamp's https hosts. All offline: a real
server is bound to 127.0.0.1:0, Bandcamp is never contacted.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import _support  # noqa: F401

if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-sec-test-")
import server  # noqa: E402
import bandcamp_bot as bot  # noqa: E402
import bccart  # noqa: E402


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

    def setUp(self):
        p = mock.patch.object(server, "_TOKEN_STRICT", False)
        p.start()
        self.addCleanup(p.stop)

    @property
    def origin(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def auth_cookie(self):
        return f"{server.TOKEN_COOKIE}={server.API_TOKEN}"

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        c.request(method, path, body=data, headers=headers or {})
        r = c.getresponse()
        return r, r.read()


class TokenRequiredTests(_ServerCase):
    """Finding 1: no authentication -- any local app could read and act."""

    def test_api_get_without_token_is_401(self):
        for path in ("/api/account", "/api/dl/settings", "/api/collection",
                     "/api/version", "/api/cart"):
            r, body = self.req("GET", path)   # a local app: no Origin, no cookie
            self.assertEqual(r.status, 401, path)
            d = json.loads(body)
            self.assertEqual(d["error"], "unauthorized")
            self.assertTrue(d["reauth"])

    def test_unauthorized_closes_connection(self):
        r, _ = self.req("GET", "/api/account")
        self.assertEqual((r.getheader("Connection") or "").lower(), "close")

    def test_shutdown_needs_token(self):
        with mock.patch.object(self.httpd, "shutdown") as sd:
            r, _ = self.req("GET", "/api/shutdown")
        self.assertEqual(r.status, 401)
        sd.assert_not_called()

    def test_logout_without_token_keeps_session(self):
        with mock.patch.object(server.BROWSER, "cookie_header", "identity=SECRET"):
            r, _ = self.req("POST", "/api/logout", {},
                            {"Origin": self.origin, "Content-Type": "application/json"})
            self.assertEqual(r.status, 401)
            self.assertEqual(server.BROWSER.cookie_header, "identity=SECRET")

    def test_open_and_copy_need_token(self):
        with mock.patch.object(server, "open_external") as oe, \
                mock.patch.object(server.platform_hooks, "copy_text") as ct:
            r1, _ = self.req("GET", "/api/open?url=https%3A%2F%2Fevil.example%2F")
            r2, _ = self.req("POST", "/api/copy", {"text": "x"},
                             {"Content-Type": "application/json"})
        self.assertEqual((r1.status, r2.status), (401, 401))
        oe.assert_not_called()
        ct.assert_not_called()

    def test_wrong_token_is_401(self):
        r, _ = self.req("GET", "/api/version",
                        headers={"Cookie": f"{server.TOKEN_COOKIE}=nope",
                                 server.TOKEN_HEADER: "nope"})
        self.assertEqual(r.status, 401)

    def test_cookie_token_ok(self):
        r, _ = self.req("GET", "/api/version", headers={"Cookie": self.auth_cookie})
        self.assertEqual(r.status, 200)

    def test_stale_cookie_next_to_current_ok(self):
        ck = f"{server.TOKEN_COOKIE}=stale-from-last-launch; other=1; {self.auth_cookie}"
        r, _ = self.req("GET", "/api/version", headers={"Cookie": ck})
        self.assertEqual(r.status, 200)

    def test_header_token_ok(self):
        r, _ = self.req("GET", "/api/version", headers={server.TOKEN_HEADER: server.API_TOKEN})
        self.assertEqual(r.status, 200)

    def test_static_files_need_no_token(self):
        r, _ = self.req("GET", "/app.js")
        self.assertEqual(r.status, 200)

    def test_cart_helper_page_is_exempt_and_locked_down(self):
        tok = bccart.store_helper_page("<!doctype html><p>hi</p>")
        r, body = self.req("GET", f"/api/cart/bandcamp/page?t={tok}")
        self.assertEqual(r.status, 200)
        csp = r.getheader("Content-Security-Policy") or ""
        self.assertIn("connect-src 'none'", csp)
        self.assertIn("form-action 'none'", csp)
        r, _ = self.req("GET", "/api/cart/bandcamp/page?t=guess")
        self.assertEqual(r.status, 404)


class CookieIssuanceTests(_ServerCase):
    def _set_cookie(self, headers=None, path="/"):
        r, _ = self.req("GET", path, headers=headers)
        return r, r.getheader("Set-Cookie")

    def test_legacy_mode_index_sets_hardened_cookie(self):
        r, sc = self._set_cookie({"Sec-Fetch-Site": "none"})
        self.assertEqual(r.status, 200)
        self.assertIsNotNone(sc)
        self.assertIn(f"{server.TOKEN_COOKIE}={server.API_TOKEN}", sc)
        for attr in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(attr, sc)

    def test_same_origin_refetch_gets_cookie(self):   # the UI's reauth fetch('/')
        _, sc = self._set_cookie({"Sec-Fetch-Site": "same-origin"})
        self.assertIsNotNone(sc)

    def test_cross_site_or_foreign_origin_gets_no_cookie(self):
        for h in ({"Sec-Fetch-Site": "cross-site"},
                  {"Sec-Fetch-Site": "same-site"},           # another localhost port
                  {"Origin": "https://evil.example"},
                  {"Origin": "http://127.0.0.1:1"},
                  {"Origin": "null"}):
            _, sc = self._set_cookie(h)
            self.assertIsNone(sc, h)

    def test_strict_mode_never_hands_out_cookie(self):
        with mock.patch.object(server, "_TOKEN_STRICT", True):
            r, sc = self._set_cookie({"Sec-Fetch-Site": "none"})
        self.assertEqual(r.status, 200)   # the page still loads
        self.assertIsNone(sc)

    def test_bootstrap_query_sets_cookie_and_redirects(self):
        with mock.patch.object(server, "_TOKEN_STRICT", True):
            r, _ = self.req("GET", f"/?k={server.API_TOKEN}")
        self.assertEqual(r.status, 303)
        self.assertEqual(r.getheader("Location"), "/")
        self.assertIn(server.API_TOKEN, r.getheader("Set-Cookie") or "")

    def test_bootstrap_query_wrong_token_refused(self):
        r, _ = self.req("GET", "/?k=wrong")
        self.assertEqual(r.status, 403)
        self.assertIsNone(r.getheader("Set-Cookie"))

    def test_web_token_switches_to_strict(self):
        self.assertFalse(server._TOKEN_STRICT)
        self.assertEqual(server.web_token(), server.API_TOKEN)
        self.assertTrue(server._TOKEN_STRICT)
        self.assertEqual(server.web_token(strict=False), server.API_TOKEN)
        self.assertIn("HttpOnly", server.token_cookie())


class OriginHostTests(_ServerCase):
    def test_dns_rebinding_host_refused_even_with_token(self):
        r, _ = self.req("GET", "/api/version",
                        headers={"Host": f"evil.example:{self.port}", "Cookie": self.auth_cookie})
        self.assertEqual(r.status, 421)
        r, _ = self.req("GET", "/", headers={"Host": f"evil.example:{self.port}"})
        self.assertEqual(r.status, 421)

    def test_cross_origin_refused_even_with_token(self):
        r, _ = self.req("POST", "/api/exclusions", {"action": "clear"},
                        {"Origin": "https://evil.example", "Content-Type": "application/json",
                         "Cookie": self.auth_cookie})
        self.assertEqual(r.status, 403)
        r, _ = self.req("GET", "/api/account",
                        headers={"Sec-Fetch-Site": "cross-site", "Cookie": self.auth_cookie})
        self.assertEqual(r.status, 403)

    def test_post_requires_json_content_type(self):
        for ct in ("text/plain", "application/x-www-form-urlencoded", None):
            h = {"Origin": self.origin, "Cookie": self.auth_cookie}
            if ct:
                h["Content-Type"] = ct
            r, _ = self.req("POST", "/api/exclusions", b'{"action":"clear"}', h)
            self.assertEqual(r.status, 415, ct)

    def test_authorized_json_post_works(self):
        with mock.patch.dict(server.STATE, {"exclusions": []}), \
                mock.patch.object(server, "_persist"):
            r, body = self.req("POST", "/api/exclusions", {"action": "clear"},
                               {"Origin": self.origin, "Content-Type": "application/json",
                                "Cookie": self.auth_cookie})
        self.assertEqual(r.status, 200, body)

    def test_no_cors_headers(self):
        r, _ = self.req("GET", "/api/version", headers={"Cookie": self.auth_cookie,
                                                        "Origin": self.origin})
        self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))
        r, _ = self.req("OPTIONS", "/api/like", headers={"Origin": "https://evil.example"})
        self.assertNotEqual(r.status, 200)   # preflights never succeed
        self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))


class IndexCspTests(_ServerCase):
    def test_csp_blocks_inline_script_but_allows_index_bootstrap(self):
        r, _ = self.req("GET", "/")
        csp = r.getheader("Content-Security-Policy") or ""
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("'unsafe-inline' ", csp.split("script-src", 1)[1].split(";")[0] + " ")
        self.assertIn("connect-src 'self'", csp)
        self.assertIn("object-src 'none'", csp)
        with open(os.path.join(server.WEB_DIR, "index.html"), "rb") as f:
            inline = re.findall(rb"<script>(.*?)</script>", f.read(), re.S)
        for body in inline:
            h = base64.b64encode(hashlib.sha256(body).digest()).decode()
            self.assertIn(f"'sha256-{h}'", csp)
        self.assertEqual(r.getheader("X-Content-Type-Options"), "nosniff")


class LogRedactionTests(unittest.TestCase):
    def test_tokens_masked(self):
        line = server._redact('"GET /?k=SECRET123 HTTP/1.1" 303 -')
        self.assertNotIn("SECRET123", line)
        line = server._redact('"GET /api/cart/bandcamp/page?t=abc&x=1 HTTP/1.1"')
        self.assertNotIn("abc", line)
        self.assertIn("x=1", line)


def _redirect(handler, url, newurl, headers):
    req = urllib.request.Request(url, headers=headers)
    return handler.redirect_request(req, io.BytesIO(), 302, "Found", {}, newurl)


class SafeRedirectTests(unittest.TestCase):
    """Finding: urllib forwards Cookie on cross-host redirects (session leak)."""

    def setUp(self):
        self.h = bot.SafeRedirectHandler()
        pub = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        p = mock.patch.object(bot.socket, "getaddrinfo", return_value=pub)
        p.start()
        self.addCleanup(p.stop)

    def test_cookie_stripped_off_bandcamp(self):
        new = _redirect(self.h, "https://artist.bandcamp.com/album/x",
                        "https://music.artist-custom-domain.example/album/x",
                        {"Cookie": "identity=SECRET", "User-Agent": "x"})
        self.assertIsNotNone(new)
        self.assertFalse(new.has_header("Cookie"))
        self.assertTrue(new.has_header("User-agent"))

    def test_cookie_stripped_on_https_downgrade(self):
        new = _redirect(self.h, "https://bandcamp.com/a", "http://bandcamp.com/b",
                        {"Cookie": "identity=SECRET"})
        self.assertFalse(new.has_header("Cookie"))

    def test_cookie_kept_on_bandcamp_https(self):
        new = _redirect(self.h, "https://bandcamp.com/stream_redirect",
                        "https://t4.bcbits.com/stream/abc", {"Cookie": "identity=SECRET"})
        self.assertEqual(new.get_header("Cookie"), "identity=SECRET")

    def test_redirect_into_private_network_refused(self):
        for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1"):
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            with mock.patch.object(bot.socket, "getaddrinfo",
                                   return_value=[(fam, socket.SOCK_STREAM, 6, "", (ip, 0))]):
                with self.assertRaises(urllib.error.HTTPError, msg=ip):
                    _redirect(self.h, "https://artist.bandcamp.com/",
                              "http://rebind.example/admin", {})

    def test_non_http_scheme_refused(self):
        with self.assertRaises(urllib.error.HTTPError):
            _redirect(self.h, "https://bandcamp.com/", "file:///etc/passwd", {})

    def test_global_opener_installed(self):
        opener = urllib.request._opener
        self.assertIsNotNone(opener)
        self.assertTrue(any(isinstance(h, bot.SafeRedirectHandler) for h in opener.handlers))


class SafeRedirectLiveTests(unittest.TestCase):
    """End-to-end on loopback: a 'Bandcamp' server redirecting to another host
    must not hand that host the cookie. (Two local servers; the redirect target
    is resolved as public so the cookie rule, not the SSRF rule, is exercised.)"""

    def test_cookie_not_forwarded(self):
        got = {}

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                got["cookie"] = self.headers.get("Cookie")
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass

        tgt = HTTPServer(("127.0.0.1", 0), Target)
        threading.Thread(target=tgt.serve_forever, daemon=True).start()
        self.addCleanup(tgt.server_close)
        self.addCleanup(tgt.shutdown)

        class Origin(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{tgt.server_address[1]}/x")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        org = HTTPServer(("127.0.0.1", 0), Origin)
        threading.Thread(target=org.serve_forever, daemon=True).start()
        self.addCleanup(org.server_close)
        self.addCleanup(org.shutdown)

        opener = urllib.request.build_opener(bot.SafeRedirectHandler)
        with mock.patch.object(bot, "_resolves_public", return_value=True):
            req = urllib.request.Request(f"http://127.0.0.1:{org.server_address[1]}/",
                                         headers={"Cookie": "identity=SECRET"})
            with opener.open(req, timeout=5) as resp:
                self.assertEqual(resp.read(), b"ok")
        self.assertIsNone(got["cookie"])
        # ... and without the public-resolution override the hop into loopback is refused.
        req = urllib.request.Request(f"http://127.0.0.1:{org.server_address[1]}/")
        with self.assertRaises(urllib.error.HTTPError):
            opener.open(req, timeout=5)


class CookieScopeTests(unittest.TestCase):
    def test_secure_url(self):
        self.assertEqual(bot.secure_url("http://a.bandcamp.com/album/x?y=1"),
                         "https://a.bandcamp.com/album/x?y=1")
        self.assertEqual(bot.secure_url("http://t4.bcbits.com/s"), "https://t4.bcbits.com/s")
        self.assertEqual(bot.secure_url("http://example.com/"), "http://example.com/")

    def test_cookie_host_ok(self):
        self.assertTrue(bot.cookie_host_ok("https://bandcamp.com/x"))
        self.assertTrue(bot.cookie_host_ok("https://a.bandcamp.com/x"))
        self.assertFalse(bot.cookie_host_ok("http://bandcamp.com/x"))
        self.assertFalse(bot.cookie_host_ok("https://evilbandcamp.com/x"))
        self.assertFalse(bot.cookie_host_ok("https://bandcamp.com.evil.example/x"))

    def test_get_text_upgrades_and_scopes_cookie(self):
        seen = []

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake(req, timeout=None):
            seen.append((req.full_url, req.get_header("Cookie")))
            return Resp(b"page")
        with mock.patch("urllib.request.urlopen", fake):
            bot._get_text("http://a.bandcamp.com/album/x", cookie="identity=S")
            bot._get_text("https://example.com/", cookie="identity=S")
        self.assertEqual(seen[0], ("https://a.bandcamp.com/album/x", "identity=S"))
        self.assertEqual(seen[1], ("https://example.com/", None))

    def test_read_capped(self):
        with self.assertRaises(ValueError):
            bot._read_capped(io.BytesIO(b"x" * 11), limit=10)
        self.assertEqual(bot._read_capped(io.BytesIO(b"x" * 10), limit=10), b"x" * 10)


class StreamProxyCookieTests(unittest.TestCase):
    def _proxy(self, url):
        h = server.Handler.__new__(server.Handler)
        h.headers = {}
        sent = {}

        class Resp(io.BytesIO):
            headers = {"Content-Type": "audio/mpeg"}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=None):
            sent["url"], sent["cookie"] = req.full_url, req.get_header("Cookie")
            return Resp(b"mp3")
        h.send_response = h.send_header = h.end_headers = lambda *a, **k: None
        h.wfile = io.BytesIO()
        with mock.patch.object(server._PROXY_OPENER, "open", fake_open), \
                mock.patch.object(server.BROWSER, "cookie_header", "identity=S"):
            h._api_stream_proxy({"url": [url]})
        return sent

    def test_http_is_upgraded_before_cookie_is_sent(self):
        s = self._proxy("http://bandcamp.com/stream_redirect?x=1")
        self.assertEqual(s["url"], "https://bandcamp.com/stream_redirect?x=1")
        self.assertEqual(s["cookie"], "identity=S")

    def test_foreign_host_never_fetched(self):
        h = server.Handler.__new__(server.Handler)
        out = {}
        h._json = lambda obj, code=200: out.update(code=code)
        h._api_stream_proxy({"url": ["http://169.254.169.254/latest/meta-data"]})
        self.assertEqual(out["code"], 403)


class BccartHardeningTests(unittest.TestCase):
    def test_track_url_from_album_stays_on_bandcamp(self):
        t = {"trackinfo": [{"title": "Song", "title_link": "https://evil.example/track/song"}]}
        self.assertIsNone(bccart._track_url_from_album(t, "https://a.bandcamp.com/album/x", "Song"))
        t = {"trackinfo": [{"title": "Song", "title_link": "//evil.example/track/song"}]}
        self.assertIsNone(bccart._track_url_from_album(t, "https://a.bandcamp.com/album/x", "Song"))
        t = {"trackinfo": [{"title": "Song", "title_link": "/track/song"}]}
        self.assertEqual(bccart._track_url_from_album(t, "https://a.bandcamp.com/album/x", "Song"),
                         "https://a.bandcamp.com/track/song")

    def test_cart_entry_rejects_script_url(self):
        tralbum = {"url": "javascript:alert(1)", "artist": "A",
                   "current": {"type": "album", "id": 1, "title": "T", "download_pref": 2,
                               "is_set_price": 1, "set_price": 5, "band_id": 9}}
        self.assertIn("error", bccart.cart_entry(tralbum, 9))

    def test_helper_html_escapes_and_drops_script_links(self):
        items = [{"url": "javascript:alert(1)", "title": "x", "artist": "y", "unit_price": 1},
                 {"url": "https://a.bandcamp.com/album/x", "title": "<img src=x onerror=alert(1)>",
                  "artist": "\"><script>", "unit_price": 1, "currency": "USD"}]
        page = bccart.helper_html("<b>cart</b>", items, [{"title": "<i>", "error": "<s>"}])
        self.assertNotIn("javascript:", page)
        self.assertNotIn("<img src=x", page)
        self.assertNotIn("<script>", page)
        self.assertNotIn("<b>cart</b>", page)
        self.assertIn("&lt;img src=x", page)


if __name__ == "__main__":
    unittest.main()
