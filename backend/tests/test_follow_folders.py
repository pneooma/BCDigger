"""Offline tests for the folder contract the web UI's Follow toggle + folder picker
relies on (POST /api/folders): an artist/label can sit in several folders at once,
"add" is idempotent, "remove" only touches the named folder, "create" with an
existing name (any case) returns that folder, and the in-app follow add/remove used
when signed out round-trips (POST /api/follows)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from unittest import mock

import _support  # noqa: F401

if "server" not in sys.modules:
    os.environ["BCD_SUPPORT_DIR"] = tempfile.mkdtemp(prefix="bcd-folfollow-test-")
import server  # noqa: E402

ART = {"band_id": 123, "artist": "Some Artist", "artistUrl": "https://someartist.bandcamp.com/", "image": None}


class _Call:
    """Run one handler method with a given JSON body; capture the JSON reply."""

    def __init__(self):
        self.h = server.Handler.__new__(server.Handler)

    def __call__(self, method, body):
        out = {}
        self.h._read_body = lambda: body
        self.h._json = lambda obj, code=200: out.update(obj=obj, code=code)
        getattr(self.h, method)()
        return out["obj"], out["code"]


class FolderPickerContract(unittest.TestCase):
    def setUp(self):
        self._saved = (server.STATE["folders"], server.STATE["follows"])
        server.STATE["folders"], server.STATE["follows"] = [], []
        p = mock.patch.object(server, "_persist", lambda *a, **k: None)
        p.start()
        self.addCleanup(p.stop)
        self.call = _Call()

    def tearDown(self):
        server.STATE["folders"], server.STATE["follows"] = self._saved

    def folders(self, body):
        d, code = self.call("_api_folders", body)
        self.assertEqual(code, 200, d)
        self.assertTrue(d["ok"], d)
        return d

    def members(self, fid):
        f = next(x for x in server.STATE["folders"] if x["id"] == fid)
        return [m["band_id"] for m in f["members"]]

    def test_member_in_several_folders(self):
        a = self.folders({"action": "create", "name": "Organic house"})["id"]
        b = self.folders({"action": "create", "name": "Late-night"})["id"]
        self.assertEqual(self.folders({"action": "add", "id": a, "members": [ART]})["added"], 1)
        self.assertEqual(self.folders({"action": "add", "id": b, "members": [ART]})["added"], 1)
        self.assertEqual(self.members(a), [123])
        self.assertEqual(self.members(b), [123])
        # add again: no duplicate
        self.assertEqual(self.folders({"action": "add", "id": a, "members": [ART]})["added"], 0)
        self.assertEqual(self.members(a), [123])
        # remove from one folder leaves the other alone (picker unticks one box)
        self.folders({"action": "remove", "id": a, "band_id": 123})
        self.assertEqual(self.members(a), [])
        self.assertEqual(self.members(b), [123])

    def test_create_existing_name_returns_that_folder(self):
        a = self.folders({"action": "create", "name": "Late-night"})["id"]
        again = self.folders({"action": "create", "name": "late-NIGHT"})
        self.assertEqual(again["id"], a)
        self.assertEqual(len(server.STATE["folders"]), 1)

    def test_member_fields_are_kept(self):
        a = self.folders({"action": "create", "name": "Labels"})["id"]
        d = self.folders({"action": "add", "id": a, "members": [ART]})
        m = d["folders"][0]["members"][0]
        self.assertEqual((m["band_id"], m["artist"], m["artistUrl"]), (123, "Some Artist", ART["artistUrl"]))

    def test_bad_members_and_unknown_folder(self):
        a = self.folders({"action": "create", "name": "X"})["id"]
        d = self.folders({"action": "add", "id": a, "members": [{"band_id": "abc"}, {}, None]})
        self.assertEqual(d["added"], 0)
        d, code = self.call("_api_folders", {"action": "add", "id": "nope", "members": [ART]})
        self.assertEqual(code, 404)
        self.assertFalse(d["ok"])

    def test_in_app_follow_round_trip(self):
        tr = {"artist": "Some Artist", "artistUrl": ART["artistUrl"], "band_id": 123, "source": "local"}
        d, _ = self.call("_api_follows", {"action": "add", "track": tr})
        self.assertTrue(d["added"])
        self.assertEqual(d["follows"][0]["source"], "local")
        d, _ = self.call("_api_follows", {"action": "add", "track": tr})
        self.assertFalse(d["added"])                     # deduped by artist URL
        self.assertEqual(len(d["follows"]), 1)
        d, _ = self.call("_api_follows", {"action": "remove", "key": ART["artistUrl"]})
        self.assertEqual(d["follows"], [])

    def test_bc_follow_needs_sign_in(self):
        with mock.patch.object(server, "_session", lambda: ("", None, {})):
            d, _ = self.call("_api_bc_follow", {"action": "follow", "band_id": "123"})
        self.assertFalse(d["ok"])


if __name__ == "__main__":
    unittest.main()
