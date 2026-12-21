import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (os.path.join(HERE, "..", "app"), os.path.join(HERE, "..")):
    if p not in sys.path:
        sys.path.insert(0, p)

import platform_hooks as ph  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
