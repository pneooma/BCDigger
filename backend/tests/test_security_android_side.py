"""Security regressions for the Android-side backend helpers (offline):
IMAP certificate verification, the session cookie never sent over http,
inbox password pinned to its server, downloads kept out of the private data
folder, and at-rest sealing of session.json / secrets.json via the
platform_hooks seal/unseal hooks (Android: Keystore AES-GCM)."""
import base64
import json
import os
import ssl
import tempfile
import unittest
import urllib.request
from unittest import mock

import _support  # noqa: F401
import account
import downloader as D
import platform_hooks as ph


def _fake_seal(text):
    return "k1:" + base64.b64encode(text.encode()[::-1]).decode()


def _fake_unseal(blob):
    if not blob.startswith("k1:"):
        return None
    return base64.b64decode(blob[3:])[::-1].decode()


class ImapTlsTests(unittest.TestCase):
    def test_default_factory_verifies_certificates(self):
        seen = {}

        def fake_ssl(host, timeout=None, ssl_context=None):
            seen.update(host=host, ctx=ssl_context)
            return object()

        with mock.patch.object(D.imaplib, "IMAP4_SSL", side_effect=fake_ssl):
            dl = D.Downloader(lambda: {}, lambda k, v: None, lambda: None)
            dl._imap_factory("imap.example.com")
        ctx = seen["ctx"]
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)


class CookieTransportTests(unittest.TestCase):
    def test_cookie_only_over_https(self):
        self.assertEqual(D._cookie_for("https://x.bandcamp.com/a", "identity=1"), "identity=1")
        self.assertIsNone(D._cookie_for("http://x.bandcamp.com/a", "identity=1"))

    def test_http_open_and_get_text_drop_cookie_on_http(self):
        h = D.Http()
        sent = []
        h._op = mock.Mock(open=lambda req, timeout=None: sent.append(req) or "r")
        h.open("http://bandcamp.com/download?x=1", "identity=1")
        h.open("https://bandcamp.com/download?x=1", "identity=1")
        self.assertIsNone(sent[0].get_header("Cookie"))
        self.assertEqual(sent[1].get_header("Cookie"), "identity=1")
        with mock.patch.object(D.bot, "_get_text", return_value="") as gt:
            h.get_text("http://bandcamp.com/x", "identity=1")
            self.assertIsNone(gt.call_args.kwargs["cookie"])

    def test_redirect_downgrade_strips_cookie(self):
        r = D._SafeRedirect()
        req = urllib.request.Request("https://bandcamp.com/a", headers={"Cookie": "identity=1"})
        new = r.redirect_request(req, None, 302, "Found", {}, "http://bandcamp.com/b")
        self.assertIsNone(new.get_header("Cookie"))
        new = r.redirect_request(req, None, 302, "Found", {}, "https://x.bcbits.com/b")
        self.assertEqual(new.get_header("Cookie"), "identity=1")
        with self.assertRaises(urllib.error.HTTPError):
            r.redirect_request(req, None, 302, "Found", {}, "https://evil.example/b")

    def test_account_never_sends_session_off_https_bandcamp(self):
        self.assertFalse(account._is_bandcamp("http://bandcamp.com/"))
        self.assertTrue(account._is_bandcamp("https://bandcamp.com/"))
        self.assertFalse(account._is_bandcamp("https://bandcamp.com.evil.example/"))
        urls = []
        with mock.patch.object(account.bot, "fetch_identity",
                               return_value={"logged_in": True, "url": "https://evil.example/u"}), \
                mock.patch.object(account.bot, "_get_text",
                                  side_effect=lambda u, cookie=None: urls.append(u) or "{}"):
            account.fetch_identity("identity=1")
        self.assertTrue(urls and all(account._is_bandcamp(u) for u in urls), urls)


class SettingsTests(unittest.TestCase):
    def _dl(self, cfg, pw="secret"):
        store = {"pw": {cfg["downloads"]["imap_user"]: pw} if pw else {}}

        def save(k, v):
            cfg[k] = v
        return D.Downloader(lambda: cfg, save, lambda: None,
                            kc_get=lambda a: store["pw"].get(a, ""),
                            kc_set=lambda a, p: store["pw"].__setitem__(a, p) or True)

    def test_changing_inbox_server_needs_the_password_again(self):
        cfg = {"downloads": {"imap_user": "me@x.com", "imap_host": "imap.x.com"}}
        dl = self._dl(cfg)
        with self.assertRaises(D.DownloadError):
            dl.save_settings({"imap_host": "imap.evil.example"})
        self.assertEqual(cfg["downloads"]["imap_host"], "imap.x.com")
        dl.save_settings({"imap_host": "imap.other.example", "imap_password": "newpw"})
        self.assertEqual(cfg["downloads"]["imap_host"], "imap.other.example")
        dl.save_settings({"email": "me@x.com"})          # unrelated change still fine

    def test_folder_not_inside_private_support_dir(self):
        cfg = {"downloads": {"imap_user": "", "imap_host": ""}}
        dl = self._dl(cfg, pw=None)
        with self.assertRaises(D.DownloadError):
            dl.save_settings({"folder": os.path.join(ph.support_dir(), "x")})
        with tempfile.TemporaryDirectory() as d:
            dl.save_settings({"folder": d})


class SealingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(lambda: ph.install(seal=None, unseal=None))
        p = mock.patch.object(account, "SESSION_PATH", os.path.join(self.tmp.name, "session.json"))
        p.start()
        self.addCleanup(p.stop)
        for name, val in (("_cache", None), ("_migrated", False)):
            q = mock.patch.object(account, name, val)
            q.start()
            self.addCleanup(q.stop)

    def _raw(self):
        with open(account.SESSION_PATH, encoding="utf-8") as f:
            return f.read()

    def test_session_sealed_at_rest(self):
        ph.install(seal=_fake_seal, unseal=_fake_unseal)
        account.save_session("identity=SECRETCOOKIE", None, {"logged_in": True, "fan_id": 1})
        raw = self._raw()
        self.assertNotIn("SECRETCOOKIE", raw)
        self.assertEqual(list(json.loads(raw)), ["sealed"])
        self.assertEqual(os.stat(account.SESSION_PATH).st_mode & 0o777, 0o600)
        s = account.load_session()
        self.assertEqual(s["cookie"], "identity=SECRETCOOKIE")
        self.assertEqual(account.load_session(), s)          # cached path

    def test_plaintext_session_migrates(self):
        with open(account.SESSION_PATH, "w", encoding="utf-8") as f:
            json.dump({"cookie": "identity=OLD", "crumb": None, "identity": {"fan_id": 2}}, f)
        ph.install(seal=_fake_seal, unseal=_fake_unseal)
        self.assertEqual(account.load_session()["cookie"], "identity=OLD")
        self.assertNotIn("identity=OLD", self._raw())

    def test_unreadable_seal_means_signed_out(self):
        ph.install(seal=_fake_seal, unseal=lambda b: None)    # e.g. key gone
        account.save_session("identity=X", None, {})
        self.assertIsNone(account.load_session())

    def test_no_hook_keeps_plain_file(self):
        account.save_session("identity=PLAIN", None, {})
        self.assertIn("identity=PLAIN", self._raw())
        self.assertEqual(account.load_session()["cookie"], "identity=PLAIN")

    def test_broken_seal_hook_falls_back(self):
        def boom(t):
            raise RuntimeError("keystore down")
        ph.install(seal=boom, unseal=_fake_unseal)
        account.save_session("identity=Y", None, {})
        self.assertEqual(account.load_session()["cookie"], "identity=Y")

    def test_secrets_file_sealed(self):
        with mock.patch.dict(os.environ, {"BCD_SUPPORT_DIR": self.tmp.name}), \
                mock.patch.object(ph, "_DARWIN", False), \
                mock.patch.object(ph, "_secrets_migrated", False):
            # a plaintext store from an older version is migrated on first read
            with open(os.path.join(self.tmp.name, "secrets.json"), "w") as f:
                json.dump({"old@x.com": "OLDPW"}, f)
            ph.install(seal=_fake_seal, unseal=_fake_unseal)
            self.assertEqual(ph.secret_get("old@x.com"), "OLDPW")
            self.assertTrue(ph.secret_set("me@x.com", "APPPASSWORD"))
            with open(os.path.join(self.tmp.name, "secrets.json")) as f:
                raw = f.read()
            self.assertNotIn("APPPASSWORD", raw)
            self.assertNotIn("OLDPW", raw)
            self.assertEqual(ph.secret_get("me@x.com"), "APPPASSWORD")


if __name__ == "__main__":
    unittest.main()
