"""Persistent cache of Bandcamp answers (survives an app restart).

The in-memory caches in server.py / api.py die with the process, and on Android
the process dies often (swiped away, killed in the background). Without this,
every launch re-asked Bandcamp for things it answered minutes ago: release
prices (one page fetch per row), My Feed (a walk over every follow), Fan Feed,
the Free Finds pools (dozens of discover calls). This keeps those answers in a
small SQLite file next to the app's other data, each with its own expiry.

Values are JSON. Errors never propagate: a broken / locked cache file just
means a miss (the caller fetches as before). Thread-safe (one connection, one
lock). Standard library only.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time

import platform_hooks

MAX_ROWS = 20000          # oldest rows dropped past this
PRUNE_EVERY_S = 600       # expired rows are swept at most this often

_LOCK = threading.RLock()
_conn: "sqlite3.Connection | None" = None
_conn_path: "str | None" = None
_last_prune = 0.0
enabled = True            # tests may switch the persistent layer off


def _path() -> str:
    return os.path.join(platform_hooks.support_dir(), "netcache.sqlite")


def _db():
    """The shared connection (reopened if the support dir changed, e.g. in tests)."""
    global _conn, _conn_path
    p = _path()
    if _conn is not None and _conn_path == p:
        return _conn
    if _conn is not None:
        try:
            _conn.close()
        except sqlite3.Error:
            pass
        _conn = None
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    c = sqlite3.connect(p, check_same_thread=False, isolation_level=None, timeout=3.0)
    for pragma in ("PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL",
                   "PRAGMA busy_timeout=3000"):
        try:
            c.execute(pragma)
        except sqlite3.Error:
            pass
    c.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, ts REAL NOT NULL, "
              "exp REAL NOT NULL, v TEXT NOT NULL)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_kv_exp ON kv(exp)")
    _conn, _conn_path = c, p
    return c


def _warn(what, e) -> None:
    print(f"[netcache] {what}: {e!r}", file=sys.stderr)


def get_entry(key: str, max_stale: float = 0.0):
    """(stored_at_epoch, value) for `key`, or None. An entry past its expiry is
    still returned for up to `max_stale` seconds (stale-while-revalidate)."""
    if not enabled:
        return None
    try:
        with _LOCK:
            row = _db().execute("SELECT ts, exp, v FROM kv WHERE k = ?", (key,)).fetchone()
        if not row:
            return None
        ts, exp, v = row
        if exp + max(0.0, max_stale) < time.time():
            return None
        return ts, json.loads(v)
    except (sqlite3.Error, ValueError, OSError) as e:
        _warn("get", e)
        return None


def get(key: str):
    """The fresh value for `key`, or None."""
    hit = get_entry(key)
    return hit[1] if hit else None


def put(key: str, value, ttl: float) -> None:
    """Store `value` (JSON-serializable) for `ttl` seconds."""
    global _last_prune
    if not enabled or ttl <= 0:
        return
    try:
        v = json.dumps(value, separators=(",", ":"), default=str)
        now = time.time()
        with _LOCK:
            c = _db()
            c.execute("INSERT OR REPLACE INTO kv(k, ts, exp, v) VALUES (?, ?, ?, ?)",
                      (key, now, now + float(ttl), v))
            if now - _last_prune > PRUNE_EVERY_S:
                _last_prune = now
                c.execute("DELETE FROM kv WHERE exp < ?", (now - 86400,))
                n = c.execute("SELECT COUNT(*) FROM kv").fetchone()[0]
                if n > MAX_ROWS:
                    c.execute("DELETE FROM kv WHERE k IN (SELECT k FROM kv ORDER BY ts "
                              "LIMIT ?)", (n - MAX_ROWS,))
    except (sqlite3.Error, TypeError, ValueError, OSError) as e:
        _warn("put", e)


def delete(key: str = "", prefix: str = "") -> None:
    """Forget one key, or every key starting with `prefix`."""
    if not enabled:
        return
    try:
        with _LOCK:
            if prefix:
                esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                _db().execute("DELETE FROM kv WHERE k LIKE ? ESCAPE '\\'", (esc + "%",))
            elif key:
                _db().execute("DELETE FROM kv WHERE k = ?", (key,))
    except (sqlite3.Error, OSError) as e:
        _warn("delete", e)


def clear() -> None:
    """Drop everything (tests; or after sign-out)."""
    try:
        with _LOCK:
            _db().execute("DELETE FROM kv")
    except (sqlite3.Error, OSError) as e:
        _warn("clear", e)
