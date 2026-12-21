"""SQLite-backed local store for BandcampBot ("digger").

A thin, dependency-free layer (stdlib ``sqlite3`` only) that holds the
crate-digging state: free-form tags on tracks and in-app engagement events
(plays/likes/downloads/skips) that personalize recommendations.

The database lives at ``SUPPORT_DIR/digger.db`` alongside ``config.json``.
Nothing runs on import -- the connection is opened lazily the first time a
function needs it (or when ``init_db()`` is called). The connection is a
process-wide singleton (``check_same_thread=False``, WAL journal) and all
public functions serialize their access through a module-level re-entrant
lock, since callers run across the server's handler threads. Writes run in
explicit rolled-back-on-error transactions (``_tx``); the schema is versioned
via ``PRAGMA user_version`` with idempotent migrations (``init_db``).
Cookies/crumbs are NOT stored here; those live in the Keychain / browser
profile.
"""
from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Optional

# Mirrors server.py: ~/Library/Application Support/BandcampBot. Kept independent
# so importing this module never imports the (heavier) server.
import platform_hooks  # noqa: E402 — stdlib-only; lives next to this module
SUPPORT_DIR = platform_hooks.support_dir()

# Default on-disk location. Overridable (mainly for tests) via connect(path) or
# by assigning to _DB_PATH before the first connection is opened.
_DB_PATH = os.path.join(SUPPORT_DIR, "digger.db")

# Module-level singleton connection, keyed by the path it was opened against so
# that pointing _DB_PATH somewhere new (a temp DB) transparently reconnects.
_conn: Optional[sqlite3.Connection] = None
_conn_path: Optional[str] = None

# The connection is a process-wide singleton opened with check_same_thread=False
# (server callers run in ThreadingHTTPServer handler threads). SQLite writes are serialized through this re-entrant lock so a
# read-modify-write in one thread never interleaves with another. RLock (not a
# plain Lock) so a locked function may safely call another locked one.
_LOCK = threading.RLock()

log = logging.getLogger("digger.store")


def _locked(fn):
    """Serialize a public store function on the module-wide connection lock."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)
    return wrapper


# --------------------------------------------------------------------------- #
# Connection helpers
# --------------------------------------------------------------------------- #
# Connection-level pragmas, applied every time the connection is (re)opened.
#   journal_mode=WAL   readers never block the writer (and vice versa)
#   synchronous=NORMAL safe with WAL; avoids an fsync per commit
#   busy_timeout       wait (ms) instead of failing with "database is locked"
#                      if another process (e.g. a second app instance) holds it
#   foreign_keys=ON    enforce FKs should any be declared
#   temp_store=MEMORY  temp b-trees for ORDER BY / GROUP BY stay in RAM
#   cache_size=-8000   ~8 MB page cache (negative = KiB)
_PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA busy_timeout=5000",
    "PRAGMA foreign_keys=ON",
    "PRAGMA temp_store=MEMORY",
    "PRAGMA cache_size=-8000",
)


@_locked
def connect(path: Optional[str] = None) -> sqlite3.Connection:
    """Return the shared connection, opening it (with WAL) if needed.

    Pass ``path`` to target a specific database file -- this also updates the
    module default, which is convenient for tests pointing at ``/tmp``.

    The connection runs in autocommit mode (``isolation_level=None``); every
    multi-statement write goes through ``_tx()`` which wraps it in an explicit
    ``BEGIN IMMEDIATE`` ... ``COMMIT`` and rolls back on error, so a failed
    write can never leave a half-open transaction on the shared connection.
    """
    global _conn, _conn_path, _DB_PATH
    if path is not None:
        _DB_PATH = path
    if _conn is not None and _conn_path == _DB_PATH:
        return _conn
    # Reconnect if the target path changed underneath us.
    if _conn is not None:
        try:
            _conn.close()
        except sqlite3.Error as e:
            log.warning("store: closing old connection failed: %s", e)
        _conn, _conn_path = None, None
    os.makedirs(os.path.dirname(_DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, check_same_thread=False,
                           isolation_level=None, timeout=5.0)
    conn.row_factory = sqlite3.Row
    for pragma in _PRAGMAS:
        try:
            conn.execute(pragma)
        except sqlite3.Error as e:  # a pragma is an optimization, never fatal
            log.warning("store: %s failed: %s", pragma, e)
    _conn, _conn_path = conn, _DB_PATH
    return conn


@contextlib.contextmanager
def _tx():
    """Serialized write transaction on the shared connection.

    Holds the module lock for the whole transaction (so threads never
    interleave statements inside one), takes SQLite's write lock up front with
    BEGIN IMMEDIATE, commits on success and rolls back on any exception.
    """
    with _LOCK:
        conn = connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error as e:
                log.warning("store: rollback failed: %s", e)
            raise
        else:
            try:
                conn.execute("COMMIT")
            except BaseException:
                # A failed COMMIT (e.g. SQLITE_BUSY / disk full) leaves the
                # transaction open on the shared connection, and every later
                # BEGIN would then fail with "cannot start a transaction
                # within a transaction". Roll back so the connection recovers.
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error as e:
                    log.warning("store: rollback after failed commit failed: %s", e)
                raise


def _now() -> str:
    """ISO-8601 UTC timestamp used for the ``added``/``created``/... columns."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# --------------------------------------------------------------------------- #
# Schema + versioned migrations
# --------------------------------------------------------------------------- #
# Each migration upgrades the DB from version N-1 to N (tracked in SQLite's
# PRAGMA user_version). Every step is written to be idempotent (IF NOT EXISTS,
# column-existence checks) because databases created before versioning was
# introduced report user_version 0 yet already contain some of these objects.
_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS tags (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE
);

CREATE TABLE IF NOT EXISTS track_tags (
    track_key TEXT,
    tag_id    INTEGER,
    PRIMARY KEY (track_key, tag_id)
);

CREATE TABLE IF NOT EXISTS tagged_items (
    track_key  TEXT PRIMARY KEY,
    track_json TEXT NOT NULL,
    added      TEXT
);

-- In-app engagement signals (plays/likes/downloads/skips/...), used to
-- personalize the recommendation feed. One row per event; aggregated with
-- recency decay by engagement().
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,
    release_url TEXT,
    artist      TEXT,
    artist_url  TEXT,
    label_url   TEXT,
    genre_id    INTEGER,
    title       TEXT,
    completion  REAL,
    item_id     INTEGER,
    item_type   TEXT,
    band_id     INTEGER,
    tags        TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
"""

# Columns added to `events` for recommendation seeds (pre-3.1 tables lack
# them). Identifiers can't be bound as SQL parameters, so they come only from
# this fixed whitelist -- never from caller input.
_EVENT_COLS_V2 = (("item_id", "INTEGER"), ("item_type", "TEXT"),
                  ("band_id", "INTEGER"), ("tags", "TEXT"))


def _mig_v1(conn: sqlite3.Connection) -> None:
    # executescript() would COMMIT our transaction, so run statements one by
    # one (comment lines dropped first: they may contain ';').
    sql = "\n".join(ln for ln in _SCHEMA_V1.splitlines()
                    if not ln.lstrip().startswith("--"))
    for stmt in sql.split(";"):
        if stmt.strip():
            conn.execute(stmt)


def _mig_v2(conn: sqlite3.Connection) -> None:
    have = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
    for col, typ in _EVENT_COLS_V2:
        if col not in have:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col} {typ}")
    conn.execute("DROP TABLE IF EXISTS library")   # in-app downloading was removed


def _mig_v3(conn: sqlite3.Connection) -> None:
    # list_tags() counts and tracks_with_tag() joins track_tags by tag_id; the
    # (track_key, tag_id) primary key can't serve tag_id-first lookups.
    conn.execute("CREATE INDEX IF NOT EXISTS ix_track_tags_tag ON track_tags(tag_id)")
    # played_releases() filters on kind and reads release_url (covering index).
    conn.execute("CREATE INDEX IF NOT EXISTS ix_events_kind_rel "
                 "ON events(kind, release_url)")


def _mig_v4(conn: sqlite3.Connection) -> None:
    # Releases the user has actually SEEN in Free Finds (a row on screen ~1 s), so
    # a new visit serves new releases instead of replaying the same first page.
    conn.execute("CREATE TABLE IF NOT EXISTS ff_seen ("
                 "url TEXT PRIMARY KEY, first REAL NOT NULL, last REAL NOT NULL, n INTEGER NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_ff_seen_last ON ff_seen(last)")


_MIGRATIONS = (_mig_v1, _mig_v2, _mig_v3, _mig_v4)
SCHEMA_VERSION = len(_MIGRATIONS)


def _prune(conn: sqlite3.Connection, now: Optional[float] = None) -> None:
    """Drop expired rows: events past the retention window and tagged_items
    whose last tag was removed (orphans). Caller holds a transaction."""
    ts = float(now) if now is not None else time.time()
    conn.execute("DELETE FROM events WHERE ts < ?", (ts - _EVENT_PRUNE_S,))
    conn.execute("DELETE FROM tagged_items WHERE track_key NOT IN "
                 "(SELECT track_key FROM track_tags)")
    try:   # "seen" memory for Free Finds: forget after the same retention window
        conn.execute("DELETE FROM ff_seen WHERE last < ?", (ts - _EVENT_PRUNE_S,))
    except sqlite3.Error:
        pass   # table not created yet (pre-v4 schema mid-migration)


@_locked
def init_db() -> sqlite3.Connection:
    """Create/upgrade all tables (versioned, idempotent); return the connection."""
    global _last_prune
    conn = connect()
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    for version, migrate in enumerate(_MIGRATIONS, start=1):
        if version <= current:
            continue
        with _tx() as c:
            migrate(c)
            # PRAGMA can't take bound parameters; `version` is a trusted int.
            c.execute(f"PRAGMA user_version = {int(version)}")
        log.info("store: migrated schema to v%d", version)
    global _played_memo
    with _tx() as c:
        _prune(c)
    _played_memo = None
    _last_prune = time.time()
    return conn


# --------------------------------------------------------------------------- #
# Stable track identity
# --------------------------------------------------------------------------- #
def track_key(track: dict) -> str:
    """Derive a stable id for a track dict.

    Frontend track dicts carry ``releaseUrl`` + ``title``; collection ("liked")
    items use ``url`` instead. We prefer ``releaseUrl|url`` + '#' + title, and
    fall back to the stream URL when neither release URL nor title is present.
    """
    rel = track.get("releaseUrl") or track.get("url") or ""
    title = track.get("title") or ""
    if rel or title:
        return f"{rel}#{title}"
    return track.get("stream") or ""


# --------------------------------------------------------------------------- #
# Tags
# --------------------------------------------------------------------------- #
@_locked
def list_tags() -> list[dict]:
    """All tags with a ``count`` of tagged tracks, alphabetical."""
    rows = connect().execute(
        """SELECT t.id, t.name,
                  (SELECT COUNT(*) FROM track_tags tt WHERE tt.tag_id = t.id) AS count
           FROM tags t ORDER BY t.name COLLATE NOCASE"""
    ).fetchall()
    return [dict(r) for r in rows]


def _tag_id(conn: sqlite3.Connection, name: str) -> int:
    """Get-or-create a tag id for ``name``."""
    conn.execute("INSERT OR IGNORE INTO tags(name) VALUES (?)", (name,))
    return int(conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()[0])


@_locked
def tag_track(track: dict, tag_name: str) -> None:
    """Attach a tag (created on demand) to a track, persisting the track JSON.

    Accepts the full track DICT so the tagged track can later be listed back as
    a playable item (see ``tracks_with_tag``). The track's JSON is upserted into
    ``tagged_items`` keyed by its ``track_key``.
    """
    key = track_key(track)
    with _tx() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO tagged_items(track_key, track_json, added)
               VALUES (?,?,?)""",
            (key, json.dumps(track), _now()),
        )
        tid = _tag_id(conn, tag_name)
        conn.execute(
            "INSERT OR IGNORE INTO track_tags(track_key, tag_id) VALUES (?,?)",
            (key, tid),
        )


@_locked
def untag_track(track_key: str, tag_name: str) -> None:
    """Detach a tag from a track (the tag itself is left in place).

    If the track has no remaining tags afterwards, its persisted JSON in
    ``tagged_items`` is cleaned up too.
    """
    with _tx() as conn:
        conn.execute(
            """DELETE FROM track_tags
               WHERE track_key = ?
                 AND tag_id = (SELECT id FROM tags WHERE name = ?)""",
            (track_key, tag_name),
        )
        remaining = conn.execute(
            "SELECT 1 FROM track_tags WHERE track_key = ? LIMIT 1", (track_key,)
        ).fetchone()
        if remaining is None:
            conn.execute("DELETE FROM tagged_items WHERE track_key = ?", (track_key,))


@_locked
def tags_for(track_key: str) -> list[str]:
    """Tag names attached to a track, alphabetical."""
    rows = connect().execute(
        """SELECT t.name FROM tags t
           JOIN track_tags tt ON tt.tag_id = t.id
           WHERE tt.track_key = ?
           ORDER BY t.name COLLATE NOCASE""",
        (track_key,),
    ).fetchall()
    return [r["name"] for r in rows]


@_locked
def tracks_with_tag(tag_name: str) -> list[dict]:
    """Full track dicts carrying a given tag, most-recently-tagged first.

    Joins ``track_tags`` -> ``tagged_items`` and decodes the stored JSON. Each
    dict gets a ``track_key`` injected so callers can address rows. Rows whose
    JSON fails to parse are skipped.
    """
    rows = connect().execute(
        """SELECT ti.track_key, ti.track_json,
                  COALESCE(ti.added, '') AS added
           FROM track_tags tt
           JOIN tags t ON t.id = tt.tag_id
           JOIN tagged_items ti ON ti.track_key = tt.track_key
           WHERE t.name = ?
           ORDER BY added DESC, ti.track_key""",
        (tag_name,),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        try:
            track = json.loads(r["track_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(track, dict):
            continue
        track["track_key"] = r["track_key"]
        out.append(track)
    return out


# --------------------------------------------------------------------------- #
# Engagement signals (feed personalization)
# --------------------------------------------------------------------------- #
# Per-event base weights. Positive = affinity, negative = aversion. A download
# (the clearest "I want to keep this") outweighs a like, which outweighs a play.
_EVENT_WEIGHTS = {
    "download": 3.0, "playlist": 2.0, "like": 1.5, "tag": 1.0,
    "complete": 1.0, "play": 0.3, "skip": -0.8, "dislike": -3.0, "unlike": -1.5,
}
# "Strong" events are the deliberate ones; their running count seeds the feed
# cache key so a new like/download/dislike invalidates the cached feed (plays,
# which are frequent, do not — they fold in on the next natural rebuild).
_STRONG_KINDS = ("download", "playlist", "like", "dislike")
_ENGAGE_HALFLIFE_DAYS = 30.0     # recency: a signal's weight halves every 30 days
_EVENT_PRUNE_S = 730 * 86400     # drop events older than ~2 years
_PRUNE_EVERY_S = 3600.0          # run the retention DELETE at most hourly
_last_prune = 0.0


@_locked
def record_event(kind: str, track: dict, completion=None, now=None) -> None:
    """Record one in-app engagement event. Best-effort and defensive: unknown
    kinds or non-dict tracks are ignored, never raising into request handlers."""
    if kind not in _EVENT_WEIGHTS or not isinstance(track, dict):
        return
    ts = float(now) if now is not None else time.time()
    rel = track.get("releaseUrl") or track.get("url") or ""
    artist = track.get("artist") or track.get("band_name") or ""
    artist_url = track.get("artistUrl") or track.get("artist_url") or ""
    label_url = track.get("label_url") or track.get("labelUrl") or ""
    gid = track.get("genre_id")
    try:
        gid = int(gid) if gid is not None else None
    except (TypeError, ValueError):
        gid = None
    comp = None
    if completion is not None:
        try:
            comp = max(0.0, min(1.0, float(completion)))
        except (TypeError, ValueError):
            comp = None
    def _int(v):
        try:
            return int(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None
    tags = track.get("tags")
    tags = ",".join(str(t) for t in tags[:12]) if isinstance(tags, list) else None
    global _last_prune
    with _tx() as conn:
        conn.execute(
            "INSERT INTO events(ts,kind,release_url,artist,artist_url,label_url,"
            "genre_id,title,completion,item_id,item_type,band_id,tags)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, kind, rel, artist, artist_url, label_url, gid,
             track.get("title") or "", comp, _int(track.get("item_id")),
             (str(track.get("item_type") or "")[:1] or None),
             _int(track.get("band_id")), tags),
        )
        # Retention pruning is throttled: a DELETE per play is wasted work.
        wall = time.time()
        pruned = False
        if wall - _last_prune >= _PRUNE_EVERY_S:
            pruned = conn.execute("DELETE FROM events WHERE ts < ?",
                                  (ts - _EVENT_PRUNE_S,)).rowcount > 0
            _last_prune = wall
    # Keep the played_releases() memo in step (after the commit succeeded).
    global _played_memo
    if pruned:
        _played_memo = None
    elif _played_memo is not None and kind in _HEARD_KINDS and rel:
        _played_memo[1].add(rel)


@_locked
def engagement(now=None, half_life_days: float = _ENGAGE_HALFLIFE_DAYS) -> dict:
    """Aggregate recorded events into recency-decayed affinity by genre and
    artist, plus the set of downloaded releases and a ``strong_n`` change-token.

    Returns ``{"genre": {genre_id: score}, "artist": {artist_lower: score},
    "tag": {tag: score}, "downloaded": [release_url, ...], "played": [...],
    "seeds": [{item_id, item_type, band_id, release_url, artist, score}, ...],
    "skip": {artist_lower: recency-decayed count of quick skips},
    "n": int, "strong_n": int}``. ``seeds`` are releases with a clearly
    positive net signal (download/like/playlist/complete) that carry a Bandcamp
    id — the recommender uses them like collection items. Scores may be
    negative (skips/dislikes). Never raises — a DB error yields empty maps.
    """
    ts_now = float(now) if now is not None else time.time()
    hl = (half_life_days or 0.0) * 86400.0
    genre: dict = {}
    artist: dict = {}
    downloaded: list = []
    seen_dl: set = set()
    played: set = set()   # releases the user has already heard (any play/skip)
    tag: dict = {}
    skip: dict = {}       # artist -> decayed number of quick skips
    rel_score: dict = {}  # release_url -> [score, item_id, item_type, band_id, artist]
    strong_n = 0
    n = 0
    weights = _EVENT_WEIGHTS
    strong = frozenset(_STRONG_KINDS)
    heard_kinds = frozenset(("play", "complete", "skip"))
    try:
        # Plain tuples (no sqlite3.Row) streamed from the cursor: this scans
        # every retained event, so skip the per-row Row objects and the
        # fetchall() list (~100k rows for a heavy user).
        cur = connect().cursor()
        cur.row_factory = None
        cur.execute(
            "SELECT ts, kind, release_url, artist, genre_id, item_id, item_type,"
            " band_id, tags FROM events"
        )
    except sqlite3.Error as e:
        log.warning("store: engagement query failed: %s", e)
        cur = ()
    try:
        for ts, kind, ru, a, gid, item_id, item_type, band_id, tags in cur:
            n += 1
            w = weights.get(kind, 0.0)
            if not w:
                continue
            decay = (0.5 ** ((ts_now - ts) / hl)) if hl > 0 else 1.0
            val = w * decay
            if gid is not None:
                genre[gid] = genre.get(gid, 0.0) + val
            a_disp = a.strip() if isinstance(a, str) else ""
            if a_disp:
                al = a_disp.lower()
                artist[al] = artist.get(al, 0.0) + val
                if kind == "skip":
                    skip[al] = skip.get(al, 0.0) + decay
            if tags:
                for tg in tags.split(","):
                    if tg:
                        tag[tg] = tag.get(tg, 0.0) + val
            if ru and kind != "play":
                rs = rel_score.get(ru)
                if rs is None:
                    rs = rel_score[ru] = [0.0, None, None, None, None]
                rs[0] += val
                if item_id:
                    rs[1], rs[2] = item_id, item_type or rs[2] or "a"
                    rs[3] = band_id or rs[3]
                if a_disp and not rs[4]:
                    rs[4] = a_disp
            if kind in strong:
                strong_n += 1
            if ru:
                if kind == "download" and ru not in seen_dl:
                    seen_dl.add(ru)
                    downloaded.append(ru)
                elif kind in heard_kinds:
                    played.add(ru)
    except sqlite3.Error as e:   # e.g. the DB file vanished mid-scan
        log.warning("store: engagement scan failed: %s", e)
    finally:
        if cur:
            cur.close()
    seeds = sorted(
        ({"release_url": u, "score": v[0], "item_id": v[1], "item_type": v[2],
          "band_id": v[3], "artist": v[4]}
         for u, v in rel_score.items() if v[0] >= 0.9 and v[1]),
        key=lambda d: d["score"], reverse=True)
    return {"genre": genre, "artist": artist, "tag": tag, "downloaded": downloaded,
            "played": list(played), "seeds": seeds, "skip": skip, "n": n,
            "strong_n": strong_n}


@_locked
def strong_count() -> int:
    """Number of deliberate ("strong") events — the same value as
    ``engagement()["strong_n"]`` but from one indexed COUNT instead of a full
    scan, so callers can build a cache key without aggregating everything."""
    try:
        row = connect().execute(
            "SELECT COUNT(*) FROM events WHERE kind IN (%s)"
            % ",".join("?" * len(_STRONG_KINDS)), _STRONG_KINDS).fetchone()
    except sqlite3.Error as e:
        log.warning("store: strong_count query failed: %s", e)
        return 0
    return int(row[0]) if row else 0


# played_releases() memo: (connection it was read from, set of URLs). Kept
# current incrementally by record_event; dropped whenever rows are deleted
# (retention prune) or the connection changes. Saves a DISTINCT scan (~20 ms
# per 30k plays on a Mac, several times that on a phone) per search request.
_played_memo: Optional[tuple] = None
_HEARD_KINDS = ("play", "complete", "skip")


@_locked
@_locked
def mark_ff_seen(urls, now: Optional[float] = None) -> int:
    """Record that these Free Finds releases were on screen. Returns rows written."""
    ts = float(now) if now is not None else time.time()
    clean = list(dict.fromkeys(u for u in (urls or []) if isinstance(u, str)
                               and u.startswith(("http://", "https://")) and len(u) <= 2048))[:500]
    if not clean:
        return 0
    connect()
    with _tx() as c:
        c.executemany("INSERT INTO ff_seen(url, first, last, n) VALUES (?, ?, ?, 1) "
                      "ON CONFLICT(url) DO UPDATE SET last = excluded.last, n = n + 1",
                      [(u, ts, ts) for u in clean])
    return len(clean)


def ff_seen_urls(before: Optional[float] = None) -> set:
    """Free Finds releases seen (optionally only those last seen before `before`)."""
    conn = connect()
    try:
        if before is None:
            rows = conn.execute("SELECT url FROM ff_seen").fetchall()
        else:
            rows = conn.execute("SELECT url FROM ff_seen WHERE last < ?", (float(before),)).fetchall()
    except sqlite3.Error as e:
        log.warning("store: ff_seen query failed: %s", e)
        return set()
    return {r[0] for r in rows}


def played_releases() -> list:
    """Distinct release URLs the user has already heard (any play/skip). Light
    query used to seed the UI's 'don't replay' filter on startup."""
    global _played_memo
    conn = connect()
    if _played_memo is not None and _played_memo[0] is conn:
        return list(_played_memo[1])
    try:
        rows = conn.execute(
            "SELECT DISTINCT release_url FROM events "
            "WHERE kind IN ('play','complete','skip') AND release_url <> ''"
        ).fetchall()
    except sqlite3.Error as e:
        log.warning("store: played_releases query failed: %s", e)
        return []
    urls = [r[0] for r in rows if r[0]]
    _played_memo = (conn, set(urls))
    return urls
