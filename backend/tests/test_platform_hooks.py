"""Offline tests for app/platform_hooks.py: env-var paths, Android overrides via
install(), the non-macOS fallbacks (file-backed secrets in a temp dir) and the
macOS `open` / `security` calls (subprocess is always mocked)."""
import os
import tempfile
import unittest
from unittest import mock

import _support  # noqa: F401
import platform_hooks as ph


class PlatformHooksTests(unittest.TestCase):
    def tearDown(self):
        ph.install(**{k: None for k in ph._DEFAULTS})

    def test_env_overrides(self):
        with mock.patch.dict(os.environ, {"BCD_SUPPORT_DIR": "/x/support",
                                          "BCD_DOWNLOAD_DIR": "/x/dl"}):
            self.assertEqual(ph.support_dir(), "/x/support")
            self.assertEqual(ph.default_download_dir(), "/x/dl")

    def test_defaults(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BCD_SUPPORT_DIR", None)
            os.environ.pop("BCD_DOWNLOAD_DIR", None)
            self.assertTrue(ph.support_dir().endswith("Library/Application Support/BandcampBot"))
            self.assertEqual(ph.default_download_dir(), "~/Music/Bandcamp Digger")

    def test_install_overrides(self):
        calls = []
        ph.install(open_url=lambda u: calls.append(u), reveal=lambda p: True,
                   copy_text=lambda t: True, secret_get=lambda a: "pw")
        ph.open_url("https://x")
        self.assertEqual(calls, ["https://x"])
        self.assertTrue(ph.reveal("/a"))
        self.assertTrue(ph.copy_text("t"))
        self.assertEqual(ph.secret_get("a"), "pw")
        with self.assertRaises(TypeError):
            ph.install(bogus=lambda: 1)

    def test_non_darwin_fallbacks(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"BCD_SUPPORT_DIR": d}), \
                mock.patch.object(ph, "_DARWIN", False), \
                mock.patch("subprocess.run", side_effect=AssertionError("no binaries")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("no binaries")):
            self.assertFalse(ph.reveal("/a"))
            self.assertFalse(ph.open_folder("/a"))
            self.assertFalse(ph.copy_text("t"))
            self.assertEqual(ph.secret_get("me"), "")
            self.assertTrue(ph.secret_set("me", "s3cret"))
            self.assertEqual(ph.secret_get("me"), "s3cret")
            path = os.path.join(d, "secrets.json")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertFalse(os.path.exists(path + ".tmp"))
            ph.secret_delete("me")
            self.assertEqual(ph.secret_get("me"), "")
            with mock.patch("webbrowser.open") as wo:
                ph.open_url("https://x")
                wo.assert_called_once_with("https://x")

    def test_darwin_open_failures_return_false(self):
        import subprocess
        with mock.patch.object(ph, "_DARWIN", True):
            for exc in (FileNotFoundError("open"), subprocess.TimeoutExpired("open", 10)):
                with mock.patch("subprocess.run", side_effect=exc):
                    self.assertFalse(ph.reveal("/a"))
                    self.assertFalse(ph.open_folder("/a"))
            done = subprocess.CompletedProcess(["open"], 1)
            with mock.patch("subprocess.run", return_value=done):
                self.assertFalse(ph.open_folder("/missing"))
            done.returncode = 0
            with mock.patch("subprocess.run", return_value=done):
                self.assertTrue(ph.reveal("/a"))

    def test_failed_secret_write_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"BCD_SUPPORT_DIR": d}), \
                mock.patch.object(ph, "_DARWIN", False):
            self.assertFalse(ph.secret_set("me", object()))   # not JSON-serializable
            self.assertFalse(os.path.exists(os.path.join(d, "secrets.json.tmp")))

    def test_darwin_secret_set_keeps_password_off_argv(self):
        import subprocess
        pw = 'p@ss "w\\rd\n-w leak'
        done = subprocess.CompletedProcess(["security"], 0)
        with mock.patch.object(ph, "_DARWIN", True), \
                mock.patch("subprocess.run", return_value=done) as run:
            self.assertTrue(ph.secret_set('me"@x.com', pw))
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["security", "-i"])
        self.assertFalse(any(pw in a or "leak" in a for a in argv))
        cmd = run.call_args.kwargs["input"]
        # one command line; account quoted for security's parser; password
        # only as hex, never in clear text
        self.assertEqual(cmd.count("\n"), 1)
        self.assertTrue(cmd.startswith('add-generic-password -U -a "me\\"@x.com" -s '))
        self.assertIn('"%s"' % ph.KEYCHAIN_SERVICE, cmd)
        self.assertTrue(cmd.rstrip("\n").endswith("-X " + pw.encode().hex()))
        self.assertNotIn("leak", cmd)

    def test_darwin_secret_set_failures(self):
        import subprocess
        with mock.patch.object(ph, "_DARWIN", True):
            with mock.patch("subprocess.run",
                            return_value=subprocess.CompletedProcess(["security"], 44)):
                self.assertFalse(ph.secret_set("me", "pw"))
            with mock.patch("subprocess.run", side_effect=FileNotFoundError("security")):
                self.assertFalse(ph.secret_set("me", "pw"))
            # A newline in the account could inject a second command: refused
            # before anything runs.
            with mock.patch("subprocess.run", side_effect=AssertionError("ran")):
                self.assertFalse(ph.secret_set("me\ndelete-keychain", "pw"))

    def test_security_quote(self):
        self.assertEqual(ph._security_quote('a b"c\\d'), '"a b\\"c\\\\d"')
        for bad in ("a\nb", "a\rb", "a\0b"):
            with self.assertRaises(ValueError):
                ph._security_quote(bad)


if __name__ == "__main__":
    unittest.main()
