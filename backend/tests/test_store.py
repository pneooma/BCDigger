"""Offline tests for app/store.py, always against a throwaway temp SQLite file
(never the real ~/Library/Application Support/BandcampBot/digger.db)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import unittest

import _support  # noqa: F401
import store

REAL_DB = os.path.join(store.SUPPORT_DIR, "digger.db")
NOW = 1_800_000_000.0
DAY = 86400.0


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="digger-test-")
        self.path = os.path.join(self.tmp, "digger.db")
        self._orig_path = store._DB_PATH
        store._conn = None
        store._conn_path = None
        store.connect(self.path)
        self.assertNotEqual(os.path.abspath(store._DB_PATH), os.path.abspath(REAL_DB))
        store.init_db()

    def tearDown(self):
        if store._conn is not None:
            store._conn.close()
        store._conn = None
        store._conn_path = None
        store._DB_PATH = self._orig_path
        shutil.rmtree(self.tmp, ignore_errors=True)


class TrackKeyTests(unittest.TestCase):
    def test_variants(self):
        self.assertEqual(store.track_key({"releaseUrl": "u", "title": "t"}), "u#t")
        self.assertEqual(store.track_key({"url": "u"}), "u#")
        self.assertEqual(store.track_key({"title": "t"}), "#t")
        self.assertEqual(store.track_key({"stream": "s"}), "s")
        self.assertEqual(store.track_key({}), "")


class SchemaTests(StoreTestCase):
    def test_init_is_idempotent_and_migrates_old_events(self):
        store.init_db()                          # second run is a no-op
        # Hand-build a pre-3.1 database (no item_id/... columns, a leftover
        # `library` table, user_version 0) and point the store at it.
        old = os.path.join(self.tmp, "old.db")
        raw = sqlite3.connect(old)
        raw.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts REAL NOT NULL,"
                    " kind TEXT NOT NULL, release_url TEXT, artist TEXT,"
                    " artist_url TEXT, label_url TEXT, genre_id INTEGER, title TEXT,"
                    " completion REAL)")
        raw.execute("INSERT INTO events(ts, kind, release_url) VALUES (?, 'like', 'u')",
                    (NOW,))
        raw.execute("CREATE TABLE library (x)")
        raw.commit()
        raw.close()
        store.connect(old)
        store.init_db()
        conn = store.connect()
        cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
        self.assertTrue({"item_id", "item_type", "band_id", "tags"} <= cols)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        self.assertNotIn("library", tables)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)

    def test_failed_commit_does_not_wedge_connection(self):
        real = store.connect()

        class FailingCommit:
            def __init__(self, conn):
                self._c = conn

            def execute(self, sql, *a):
                if sql.strip().upper() == "COMMIT":
                    raise sqlite3.OperationalError("database is locked")
                return self._c.execute(sql, *a)

            def __getattr__(self, name):
                return getattr(self._c, name)

        store._conn = FailingCommit(real)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                store.tag_track({"releaseUrl": "u", "title": "t"}, "x")
        finally:
            store._conn = real
        self.assertFalse(real.in_transaction)
        store.tag_track({"releaseUrl": "u", "title": "t"}, "y")   # still writable
        self.assertEqual(store.tags_for("u#t"), ["y"])

    def test_reconnects_when_path_changes(self):
        other = os.path.join(self.tmp, "other.db")
        c2 = store.connect(other)
        self.assertEqual(store._conn_path, other)
        self.assertIs(store.connect(), c2)


class TagTests(StoreTestCase):
    T1 = {"releaseUrl": "https://a.bc/album/x", "title": "One", "stream": "s1"}
    T2 = {"releaseUrl": "https://b.bc/album/y", "title": "Two"}

    def test_tag_roundtrip(self):
        store.tag_track(self.T1, "warmup")
        store.tag_track(self.T1, "Peak")
        store.tag_track(self.T2, "warmup")
        store.tag_track(self.T1, "warmup")      # duplicate is a no-op
        tags = {t["name"]: t["count"] for t in store.list_tags()}
        self.assertEqual(tags, {"Peak": 1, "warmup": 2})
        k1 = store.track_key(self.T1)
        self.assertEqual(store.tags_for(k1), ["Peak", "warmup"])
        listed = store.tracks_with_tag("warmup")
        self.assertEqual({t["track_key"] for t in listed},
                         {k1, store.track_key(self.T2)})
        self.assertEqual(next(t for t in listed if t["track_key"] == k1)["stream"], "s1")

    def test_untag_cleans_up_orphaned_items(self):
        store.tag_track(self.T1, "a")
        store.tag_track(self.T1, "b")
        k = store.track_key(self.T1)
        store.untag_track(k, "a")
        self.assertEqual(store.tags_for(k), ["b"])
        store.untag_track(k, "b")
        self.assertEqual(store.tags_for(k), [])
        n = store.connect().execute("SELECT COUNT(*) FROM tagged_items").fetchone()[0]
        self.assertEqual(n, 0)
        self.assertEqual({t["name"] for t in store.list_tags()}, {"a", "b"})
        store.untag_track("missing", "nope")    # no error

    def test_corrupt_json_rows_skipped(self):
        store.tag_track(self.T1, "x")
        conn = store.connect()
        conn.execute("UPDATE tagged_items SET track_json = '{broken'")
        conn.commit()
        self.assertEqual(store.tracks_with_tag("x"), [])
        conn.execute("UPDATE tagged_items SET track_json = '[1,2]'")
        conn.commit()
        self.assertEqual(store.tracks_with_tag("x"), [])


class EventTests(StoreTestCase):
    TRACK = {"releaseUrl": "https://a.bc/album/x", "artist": "Artist", "genre_id": "10",
             "item_id": "123", "item_type": "album", "band_id": 9, "title": "T",
             "tags": ["minimal", "berlin"]}

    def test_ignores_unknown_kinds_and_non_dicts(self):
        store.record_event("bogus", self.TRACK, now=NOW)
        store.record_event("play", "not a dict", now=NOW)
        store.record_event("play", None, now=NOW)
        self.assertEqual(store.engagement(now=NOW)["n"], 0)

    def test_record_normalizes_fields(self):
        store.record_event("play", dict(self.TRACK, genre_id="x", item_id=""),
                           completion=7, now=NOW)
        row = store.connect().execute("SELECT * FROM events").fetchone()
        self.assertIsNone(row["genre_id"])
        self.assertIsNone(row["item_id"])
        self.assertEqual(row["completion"], 1.0)
        self.assertEqual(row["item_type"], "a")
        self.assertEqual(row["tags"], "minimal,berlin")

    def test_engagement_aggregation(self):
        store.record_event("download", self.TRACK, now=NOW)
        store.record_event("like", self.TRACK, now=NOW)
        store.record_event("play", self.TRACK, now=NOW)
        store.record_event("skip", {"releaseUrl": "https://z.bc/album/z",
                                    "artist": "Skipped"}, now=NOW)
        e = store.engagement(now=NOW)
        self.assertEqual(e["n"], 4)
        self.assertEqual(e["strong_n"], 2)
        self.assertAlmostEqual(e["genre"][10], 3.0 + 1.5 + 0.3)
        self.assertAlmostEqual(e["artist"]["artist"], 4.8)
        self.assertLess(e["artist"]["skipped"], 0)
        self.assertAlmostEqual(e["tag"]["minimal"], 4.8)
        self.assertEqual(e["downloaded"], ["https://a.bc/album/x"])
        self.assertEqual(set(e["played"]), {"https://a.bc/album/x", "https://z.bc/album/z"})
        self.assertEqual(len(e["seeds"]), 1)
        seed = e["seeds"][0]
        self.assertEqual((seed["item_id"], seed["item_type"], seed["band_id"]), (123, "a", 9))
        self.assertAlmostEqual(seed["score"], 4.5)   # plays don't count toward seeds

    def test_recency_half_life(self):
        store.record_event("like", self.TRACK, now=NOW - 30 * DAY)
        e = store.engagement(now=NOW, half_life_days=30)
        self.assertAlmostEqual(e["artist"]["artist"], 0.75, places=6)
        flat = store.engagement(now=NOW, half_life_days=0)
        self.assertAlmostEqual(flat["artist"]["artist"], 1.5)

    def test_old_events_pruned(self):
        store.record_event("like", self.TRACK, now=NOW - 800 * DAY)
        if hasattr(store, "_last_prune"):       # newer store throttles pruning
            store._last_prune = 0.0
        store.record_event("play", self.TRACK, now=NOW)
        n = store.connect().execute("SELECT COUNT(*) FROM events").fetchone()[0]
        self.assertEqual(n, 1)

    def test_played_releases(self):
        store.record_event("play", self.TRACK, now=NOW)
        store.record_event("complete", self.TRACK, now=NOW)
        store.record_event("like", {"releaseUrl": "https://only-liked"}, now=NOW)
        store.record_event("play", {"title": "no url"}, now=NOW)
        self.assertEqual(store.played_releases(), ["https://a.bc/album/x"])

    def test_engagement_survives_missing_table(self):
        store.connect().execute("DROP TABLE events")
        e = store.engagement(now=NOW)
        self.assertEqual((e["n"], e["seeds"]), (0, []))
        self.assertEqual(store.played_releases(), [])

    def test_strong_count_matches_engagement(self):
        for kind in ("download", "like", "play", "skip", "dislike", "playlist",
                     "complete", "tag"):
            store.record_event(kind, self.TRACK, now=NOW)
        self.assertEqual(store.strong_count(), store.engagement(now=NOW)["strong_n"])
        self.assertEqual(store.strong_count(), 4)

    def test_played_releases_memo_tracks_writes_and_prunes(self):
        store.record_event("play", self.TRACK, now=NOW)
        self.assertEqual(store.played_releases(), ["https://a.bc/album/x"])   # memoized
        store.record_event("skip", {"releaseUrl": "https://b.bc/album/y"}, now=NOW)
        store.record_event("like", {"releaseUrl": "https://c.bc/album/z"}, now=NOW)
        self.assertEqual(set(store.played_releases()),
                         {"https://a.bc/album/x", "https://b.bc/album/y"})
        # The returned list is a copy: mutating it can't poison the memo.
        store.played_releases().append("junk")
        self.assertNotIn("junk", store.played_releases())
        # A retention prune that deletes rows invalidates the memo.
        store.record_event("play", {"releaseUrl": "https://old"}, now=NOW - 800 * DAY)
        self.assertIn("https://old", store.played_releases())
        store._last_prune = 0.0
        store.record_event("play", self.TRACK, now=NOW)
        self.assertNotIn("https://old", store.played_releases())

    def test_played_memo_is_per_connection(self):
        store.record_event("play", self.TRACK, now=NOW)
        self.assertEqual(len(store.played_releases()), 1)
        store.connect(os.path.join(self.tmp, "other.db"))
        store.init_db()
        self.assertEqual(store.played_releases(), [])


if __name__ == "__main__":
    unittest.main()
