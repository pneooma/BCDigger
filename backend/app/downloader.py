"""Automatic downloads of free and $0 name-your-price Bandcamp releases.

One background worker processes a queue of releases, one at a time:

* ``freeDownloadPage`` present  -> open the download page, pick the preferred
  format, stream the file into the download folder (albums are unzipped).
* already in your collection    -> fetch the re-download link from your
  collection and download it the same way.
* $0 minimum (name-your-price, or a free download behind an email gate)
  -> POST ``/email_download`` with the email / country / postcode the user saved
  once; Bandcamp emails a download link. If an inbox is connected (IMAP, password
  in the macOS Keychain) the link is picked up and downloaded automatically;
  otherwise the user pastes the link into the app.
* anything with a price         -> refused as "paid"; the UI opens Bandcamp.

It never bypasses payment and uses the user's real email address (the artist
opted into collecting it). Standard library only.
"""
from __future__ import annotations

import collections
import contextlib
import email
import email.header
import email.utils
import html
import hashlib
import http.client
import imaplib
import json
import os
import re
import sys
import threading
import time
import uuid
import shutil
import ssl
import struct
import weakref
import zipfile
import urllib.error
import urllib.parse
import urllib.request

import platform_hooks
import bandcamp_bot as bot

FORMATS = [("wav", "WAV"), ("aiff-lossless", "AIFF"), ("flac", "FLAC"),
           ("alac", "ALAC"), ("mp3-320", "MP3 320"), ("mp3-v0", "MP3 V0"),
           ("aac-hi", "AAC"), ("vorbis", "Ogg Vorbis")]
FORMAT_KEYS = [k for k, _ in FORMATS]
DEFAULTS = {
    "email": "", "country": "", "postcode": "",
    "folder": platform_hooks.default_download_dir(), "format": "wav", "unzip": True,
    "imap_host": "", "imap_user": "", "configured": False,
}
_NO_REVEAL = ("Open your Download/Bandcamp Digger folder in the Files app"
              if platform_hooks.IS_ANDROID
              else "Can't open the file manager on this platform")
AUDIO_EXTS = {".wav", ".flac", ".mp3", ".aiff", ".aif", ".m4a", ".alac",
              ".ogg", ".aac"}
HISTORY_MAX = 2000
CACHE_DIR = os.path.join(platform_hooks.support_dir(), "release-cache")
CACHE_MAX_AGE_S = 3 * 86400  # a release zip kept for single-track downloads lives 3 days
EMAIL_WAIT_S = 30 * 60      # give up waiting for Bandcamp's email after 30 min
POLL_S = 20                 # first inbox poll interval while emails are pending...
POLL_MAX_S = 180            # ...growing x1.5 per empty poll up to this (reset by a new request)
MSG_MAX_TRIES = 3           # an emailed link that keeps failing is given up after this many tries
MAIL_SKEW_S = 600           # emails dated this long before the request still count (clock skew)
CHUNK = 256 * 1024          # read/write block for downloads and zip extraction
PROGRESS_EVERY_S = 0.25     # progress counters are refreshed at most this often
WORKER_IDLE_S = 120         # the worker thread exits after this long with nothing queued
SEEN_MSGS_MAX = 1000        # inbox messages remembered as handled (oldest forgotten)
TEMP_GRACE_S = 10 * 60      # leftover temp files younger than this are never swept
SWEEP_DEPTH = 2             # download folder + release subfolders (+ one more level)

_BLOB_RE = re.compile(r'data-blob="(.*?)"', re.S)
_BAND_RE = re.compile(r'data-band="(.*?)"', re.S)
_COLLECT_RE = re.compile(r'data-tralbum-collect-info="(.*?)"', re.S)
_LD_RE = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_RETRY_RE = re.compile(r'"(?:retry_url|download_url)"\s*:\s*"([^"]+)"')
_LINK_RE = re.compile(r'https?://(?:[a-z0-9-]+\.)?bandcamp\.com/download\?[^"\'<>\s]+', re.I)
_IMAP_HOSTS = {
    "gmail.com": "imap.gmail.com", "googlemail.com": "imap.gmail.com",
    "icloud.com": "imap.mail.me.com", "me.com": "imap.mail.me.com",
    "mac.com": "imap.mail.me.com", "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com", "live.com": "outlook.office365.com",
    "yahoo.com": "imap.mail.yahoo.com", "fastmail.com": "imap.fastmail.com",
    "proton.me": "127.0.0.1", "protonmail.com": "127.0.0.1",
}


class DownloadError(Exception):
    pass


class Cancelled(Exception):
    pass


class _NotReady(Exception):
    """The file URL answered with a page/JSON instead of audio (still preparing
    or expired) — fall back to the statdownload endpoint."""


def _log(msg: str) -> None:
    try:
        sys.stderr.write("[downloader] %s\n" % msg)
    except (OSError, ValueError):
        pass


# --------------------------------------------------------------------------- #
# Temporary files. Everything the downloader writes before it is complete has
# a name only the downloader produces, so a sweep after a crash / kill can
# never touch a user's own files:
#   ".<final name, cut to 80 chars>.<8 hex>.bcd-part"   a file being written
#   ".<release name>.<8 hex>.bcd-unzip"                  an album being extracted
# The leading dot also keeps half-written files out of Android's media scanner.
# --------------------------------------------------------------------------- #
_TEMP_RE = re.compile(r"^\..+\.[0-9a-f]{8}\.bcd-(part|unzip)$", re.S)
# What older versions wrote ("<final>.part"): only swept when the final file it
# was meant to become doesn't exist (a browser's paused "x.zip.part" sits next
# to its "x.zip" placeholder) and it has a download-ish extension.
_LEGACY_PART_RE = re.compile(
    r"^[^.].*\.(?:wav|flac|mp3|aiff?|m4a|alac|ogg|aac|zip)\.part$", re.I | re.S)
_ACTIVE_TEMP: set = set()          # abs paths of temp files/dirs in use right now
_ACTIVE_LOCK = threading.Lock()


def temp_path(final: str, kind: str = "part") -> str:
    """A fresh temp name next to `final` (see the pattern above)."""
    d, n = os.path.split(final)
    return os.path.join(d, f".{n[:80]}.{uuid.uuid4().hex[:8]}.bcd-{kind}")


@contextlib.contextmanager
def _claim(path: str):
    """Mark a temp path as in use so a concurrent sweep leaves it alone."""
    key = os.path.abspath(path)
    with _ACTIVE_LOCK:
        _ACTIVE_TEMP.add(key)
    try:
        yield path
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE_TEMP.discard(key)


def _remove_quiet(path: str) -> None:
    try:
        if os.path.lexists(path):
            os.remove(path)
    except OSError:
        pass


def _newest_mtime(path: str, is_dir: bool) -> float:
    """Latest modification time of a file, or of a directory and anything in it."""
    try:
        newest = os.lstat(path).st_mtime
    except OSError:
        return time.time()               # vanished / unreadable: treat as fresh
    if is_dir:
        for r, ds, fs in os.walk(path):
            for n in ds + fs:
                try:
                    newest = max(newest, os.lstat(os.path.join(r, n)).st_mtime)
                except OSError:
                    pass
    return newest


def sweep_temp(folder: str, grace: float = TEMP_GRACE_S, depth: int = SWEEP_DEPTH,
               now: float | None = None) -> int:
    """Delete temp files / half-extracted folders an interrupted download left
    in `folder` (and its subfolders, `depth` levels down). Only names the
    downloader itself produces are touched, never one in use by this process,
    and never one modified in the last `grace` seconds (another instance of the
    app may be writing it). Symlinks are not followed. Returns how many were
    removed."""
    now = time.time() if now is None else now
    with _ACTIVE_LOCK:
        active = set(_ACTIVE_TEMP)
    removed = 0
    todo = [(folder, 0)]
    while todo:
        d, lvl = todo.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except OSError:
            continue
        for e in entries:
            try:
                is_dir = e.is_dir(follow_symlinks=False)
                is_file = e.is_file(follow_symlinks=False)
            except OSError:
                continue
            m = _TEMP_RE.match(e.name)
            if m:
                ours = (is_dir if m.group(1) == "unzip" else is_file)
            else:
                ours = is_file and bool(_LEGACY_PART_RE.match(e.name)) \
                    and not os.path.lexists(e.path[:-len(".part")])
            if not ours:
                if is_dir and lvl < depth and not e.name.startswith("."):
                    todo.append((e.path, lvl + 1))
                continue
            if os.path.abspath(e.path) in active or \
                    now - _newest_mtime(e.path, is_dir) < grace:
                continue
            try:
                if is_dir:
                    shutil.rmtree(e.path)
                else:
                    os.remove(e.path)
                removed += 1
            except OSError as err:
                _log(f"couldn't remove leftover {e.path}: {err}")
    return removed


def host_ok(url: str) -> bool:
    """Only Bandcamp / bcbits URLs are ever fetched with the session cookie."""
    try:
        p = urllib.parse.urlparse(url or "")
        h = (p.hostname or "").lower()
    except ValueError:
        return False
    if p.scheme in ("http", "https") and bool(h) and (
            h == "bandcamp.com" or h.endswith(".bandcamp.com")
            or h == "bcbits.com" or h.endswith(".bcbits.com")):
        return True
    # an artist's custom-domain release page (read without the session cookie)
    return bot.release_url_ok(url)


def inbox_error(e: Exception, host: str) -> str:
    """A readable reason for a failed IMAP sign-in."""
    msg = e.args[0] if getattr(e, "args", None) else e
    if isinstance(msg, bytes):
        msg = msg.decode("utf-8", "replace")
    msg = str(msg)
    low = msg.lower()
    if ("authenticationfailed" in low or "invalid credentials" in low
            or "application-specific password" in low or "web login required" in low):
        if "gmail" in (host or ""):
            return ("Gmail refused the password. Gmail needs an app password (16 letters from "
                    "myaccount.google.com/apppasswords, with 2-Step Verification on), not your "
                    "normal Google password.")
        if "me.com" in (host or ""):
            return ("iCloud refused the password. Use an app-specific password from "
                    "appleid.apple.com, not your Apple ID password.")
        return "The mail server refused the address or password (most providers need an app password)."
    if isinstance(e, (OSError, TimeoutError)):
        return f"Couldn't reach {host}: {msg}"
    return f"Couldn't sign in to the inbox: {msg}"


def guess_imap_host(addr: str) -> str:
    dom = (addr or "").rsplit("@", 1)[-1].strip().lower()
    return _IMAP_HOSTS.get(dom, ("imap." + dom) if dom and "." in dom else "")


# --------------------------------------------------------------------------- #
# Parsing (pure functions — unit tested offline)
# --------------------------------------------------------------------------- #
def _dict(v) -> dict:
    """`v` if it's a dict, else {} — embedded JSON can be null / a list / a string."""
    return v if isinstance(v, dict) else {}


def parse_release(page: str) -> dict:
    """The fields of a release page that decide how it can be downloaded."""
    m = bot._TRALBUM_RE.search(page or "")
    if not m:
        raise DownloadError("no release data on the page")
    try:
        j = json.loads(html.unescape(m.group(1)))
    except ValueError:
        raise DownloadError("could not parse the release data")
    if not isinstance(j, dict):
        raise DownloadError("could not parse the release data")
    cur = j.get("current") if isinstance(j.get("current"), dict) else {}
    raw_type = str(cur.get("type") or j.get("item_type") or "album").lower()
    info = {
        "title": cur.get("title") or "",
        "artist": j.get("artist") or "",
        "item_id": cur.get("id") or j.get("id"),
        "item_type": "track" if raw_type.startswith("t") else "album",
        "free_page": j.get("freeDownloadPage") or None,
        "purchased": bool(j.get("is_purchased")),
        "min_price": cur.get("minimum_price"),
        "require_email": bool(cur.get("require_email")),
        "art_id": j.get("art_id"),
        "has_audio": j.get("hasAudio", True) is not False,
        "fan_id": None,
        "offer_price": None,
        "label": cur.get("label") or j.get("label") or "",
        "release_date": str(cur.get("release_date") or j.get("album_release_date") or ""),
        "about": cur.get("about") or "",
        "credits": cur.get("credits") or "",
        "upc": cur.get("upc") or "",
        "isrc": cur.get("isrc") or "",
        "tags": [],
        "page_url": j.get("url") or "",
        # Every track's 128 kbps preview stream (what the player plays) + its details.
        "tracks": [{"num": t.get("track_num"), "title": t.get("title") or "",
                    "artist": t.get("artist") or "", "duration": t.get("duration"),
                    "lyrics": t.get("lyrics") or "", "link": t.get("title_link") or "",
                    "stream": _dict(t.get("file")).get("mp3-128")}
                   for t in (j.get("trackinfo") or []) if isinstance(t, dict)],
    }
    mb = _BAND_RE.search(page)
    if mb:
        try:
            info["band_name"] = _dict(json.loads(html.unescape(mb.group(1)))).get("name") or ""
        except ValueError:
            pass
    mc = _COLLECT_RE.search(page)
    if mc:
        try:
            info["fan_id"] = _dict(json.loads(html.unescape(mc.group(1)))).get("fan_id")
        except ValueError:
            pass
    ml = _LD_RE.search(page)
    if ml:
        try:
            ld = json.loads(ml.group(1))
            info["tags"] = [str(k).strip() for k in (ld.get("keywords") or []) if k][:12] \
                if isinstance(ld.get("keywords"), list) else []
            info["label"] = info["label"] or ((ld.get("publisher") or {}).get("name") or "")
            rel = (ld.get("inAlbum") or ld).get("albumRelease") or []
            for r in rel if isinstance(rel, list) else [rel]:
                off = (r or {}).get("offers")
                if isinstance(off, dict) and off.get("price") is not None and \
                        (r.get("@id") in (None, ld.get("@id"))):
                    info["offer_price"] = float(off["price"])
                    break
        except (ValueError, TypeError, AttributeError):
            pass
    return info


def classify(info: dict) -> str:
    """'free' | 'owned' | 'email' | 'paid' — how this release can be fetched."""
    if info.get("free_page"):
        return "free"
    if info.get("purchased"):
        return "owned"
    mp = info.get("min_price")
    price = mp if mp is not None else info.get("offer_price")
    try:
        if price is not None and float(price) == 0.0:
            return "email"
    except (TypeError, ValueError):
        pass
    return "paid"


def parse_download_page(page: str) -> dict:
    m = _BLOB_RE.search(page or "")
    if not m:
        raise DownloadError("the download page had no data (the link may have expired)")
    try:
        blob = json.loads(html.unescape(m.group(1)))
    except ValueError:
        raise DownloadError("could not parse the download page")
    blob = _dict(blob)
    items = blob.get("digital_items") or blob.get("download_items") or []
    if not isinstance(items, list) or not items:
        raise DownloadError("nothing downloadable on the page")
    it = _dict(items[0])
    dls = {}
    for k, v in _dict(it.get("downloads")).items():
        if isinstance(v, dict) and v.get("url"):
            dls[k] = v["url"]
    if not dls:
        raise DownloadError("no download formats offered")
    return {"item_id": it.get("item_id"), "type": it.get("type"),
            "title": it.get("title") or "", "artist": it.get("artist") or "",
            "downloads": dls}


def pick_format(downloads: dict, pref: str) -> str:
    if pref in downloads:
        return pref
    for k in FORMAT_KEYS:
        if k in downloads:
            return k
    return next(iter(downloads))


# Characters Android's shared storage (and FAT/exFAT USB sticks, CDJs) refuse in a
# file name — writing one fails with "Operation not permitted". Swap for look-alikes.
_UNSAFE_CHARS = {'"': "'", "*": "-", "<": "(", ">": ")", "?": "", "|": "-", ":": "-",
                 "/": "-", "\\": "-"}


def safe_name(name: str, fallback: str = "download") -> str:
    name = "".join(_UNSAFE_CHARS.get(c, c) for c in (name or ""))
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = re.sub(r"\s+", " ", name).strip().lstrip(".").rstrip(". ")
    return name[:200] or fallback


def filename_from_disposition(cd: str | None, url: str) -> str:
    cd = cd or ""
    m = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", cd, re.I)
    if m:
        try:
            return safe_name(urllib.parse.unquote(m.group(2).strip().strip('"'),
                                                  encoding=m.group(1) or "utf-8"))
        except LookupError:
            pass
    m = re.search(r'filename\s*=\s*"([^"]+)"', cd, re.I) or \
        re.search(r"filename\s*=\s*([^;]+)", cd, re.I)
    if m:
        raw = m.group(1).strip()
        try:   # Bandcamp sends UTF-8 bytes in a latin-1 header
            raw = raw.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        return safe_name(raw)
    return safe_name(urllib.parse.urlparse(url).path.rsplit("/", 1)[-1])


def _inside(path: str, root: str) -> bool:
    """True if `path` is `root` or anywhere below it (symlinks resolved)."""
    try:
        p, r = os.path.realpath(path), os.path.realpath(root)
    except (OSError, ValueError):
        return False
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{base} ({n}){ext}"):
        n += 1
    return f"{base} ({n}){ext}"


def unzip_release(zip_path: str, folder: str, name: str | None = None) -> str:
    """Extract an album zip into `folder` and delete the zip. `name` is the
    zip's real file name when `zip_path` is still a temp file. A one-track zip
    is flattened into `folder`. Members escaping the target dir are skipped.
    Extraction happens in a hidden temp folder that is renamed into place only
    once complete; if it fails (corrupt zip, disk full) the temp folder is
    removed and the zip is kept, so nothing partial is left looking complete."""
    base = safe_name(os.path.splitext(name or os.path.basename(zip_path))[0], "release")
    work = temp_path(os.path.join(folder, base), "unzip")
    with _claim(work):
        os.makedirs(work)
        root = os.path.realpath(work)
        try:
            with zipfile.ZipFile(zip_path) as z:
                for mem in z.infolist():
                    # every path part cleaned (quotes, ?, * … break Android / USB storage)
                    parts = [safe_name(p, "_") for p in mem.filename.replace("\\", "/").split("/")
                             if p not in ("", ".", "..")]
                    if not parts:
                        continue
                    target = os.path.realpath(os.path.join(work, *parts))
                    if target == root or not target.startswith(root + os.sep):
                        continue   # zip-slip guard
                    if mem.is_dir():
                        os.makedirs(target, exist_ok=True)
                        continue
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with z.open(mem) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst, CHUNK)
            audio = [os.path.join(r, n) for r, _d, fs in os.walk(work) for n in fs
                     if os.path.splitext(n)[1].lower() in AUDIO_EXTS]
            if len(audio) == 1:
                final = unique_path(os.path.join(folder, os.path.basename(audio[0])))
                os.replace(audio[0], final)
                shutil.rmtree(work, ignore_errors=True)
            else:
                final = unique_path(os.path.join(folder, base))
                os.rename(work, final)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
    os.remove(zip_path)
    return final


_NUM_RE = re.compile(r"(?:^|\s-\s)(\d{1,3})\s")
_ALNUM = lambda x: re.sub(r"[^0-9a-z]+", "", (x or "").lower())   # noqa: E731


def find_track_member(names: list, track: dict):
    """The zip member for one track of a release. Bandcamp names them
    "Artist - Release - 01 Title.ext"; match the track number first, then the
    title. Returns None when nothing matches."""
    audio = [n for n in names if not n.endswith("/")
             and os.path.splitext(n)[1].lower() in AUDIO_EXTS]
    num = track.get("num")
    try:
        num = int(num) if num is not None else None
    except (TypeError, ValueError):
        num = None
    if num is not None:
        hits = []
        for n in audio:
            m = _NUM_RE.findall(os.path.splitext(os.path.basename(n))[0])
            if m and int(m[-1]) == num:
                hits.append(n)
        if len(hits) == 1:
            return hits[0]
        audio = hits or audio
    want = _ALNUM(safe_name(track.get("title") or ""))
    if want:
        hits = [n for n in audio if want in _ALNUM(os.path.basename(n))]
        if len(hits) == 1:
            return hits[0]
        if hits:
            return min(hits, key=lambda n: len(os.path.basename(n)))
    return None


def extract_track(zip_path: str, folder: str, track: dict) -> str:
    """Pull one track out of a release zip into "<folder>/<release>/" (the same
    folder later tracks of that release land in). Returns the file path."""
    base = os.path.splitext(os.path.basename(zip_path))[0]
    base = re.sub(r"^[0-9a-f]{16}-", "", base)        # cache-file prefix
    dest = os.path.join(folder, safe_name(base, "release"))
    with zipfile.ZipFile(zip_path) as z:
        mem = find_track_member(z.namelist(), track)
        if not mem:
            raise DownloadError(f"couldn't find “{track.get('title') or track.get('num')}” in the release")
        os.makedirs(dest, exist_ok=True)
        out = os.path.join(dest, safe_name(os.path.basename(mem), "track"))
        if os.path.exists(out):
            return out                                  # already kept earlier
        tmp = temp_path(out)
        with _claim(tmp):
            try:
                with z.open(mem) as src, open(tmp, "wb") as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
                os.replace(tmp, out)
            finally:
                _remove_quiet(tmp)
    return out


# --------------------------------------------------------------------------- #
# LQ previews: the 128 kbps stream of a release you haven't bought, saved with
# an "[LQ] " prefix so it's obvious in a DJ library what still needs buying.
# --------------------------------------------------------------------------- #
LQ_PREFIX = "[LQ] "


def _id3_frame(fid: str, data: bytes) -> bytes:
    return fid.encode("ascii") + struct.pack(">I", len(data)) + b"\x00\x00" + data


def _u16(text: str) -> bytes:
    return str(text).encode("utf-16")


def id3_tag(text: dict, comments=(), urls=None, txxx=None, lyrics: str = "",
            cover: bytes | None = None) -> bytes:
    """An ID3v2.3 tag: UTF-16 text frames, comments (description, text), URL
    frames, TXXX user fields, lyrics and the cover. Bandcamp's preview streams
    come with no tags at all."""
    frames = b""
    for fid, val in text.items():
        if val:
            frames += _id3_frame(fid, b"\x01" + _u16(val))
    for desc, val in comments:
        if val:
            frames += _id3_frame("COMM", b"\x01eng" + _u16(desc) + b"\x00\x00" + _u16(val))
    for desc, val in (txxx or {}).items():
        if val:
            frames += _id3_frame("TXXX", b"\x01" + _u16(desc) + b"\x00\x00" + _u16(val))
    if lyrics:
        frames += _id3_frame("USLT", b"\x01eng" + _u16("") + b"\x00\x00" + _u16(lyrics))
    for fid, val in (urls or {}).items():
        try:
            if val:
                frames += _id3_frame(fid, val.encode("latin-1"))
        except UnicodeEncodeError:
            pass
    if cover:
        mime = b"image/png" if cover[:4] == b"\x89PNG" else b"image/jpeg"
        frames += _id3_frame("APIC", b"\x00" + mime + b"\x00\x03\x00" + cover)
    n = len(frames)
    size = bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F, (n >> 7) & 0x7F, n & 0x7F])
    return b"ID3\x03\x00\x00" + size + frames


def _skip_id3(head: bytes) -> int:
    """Length of an ID3v2 tag at the start of `head` (0 when there's none)."""
    if len(head) >= 10 and head[:3] == b"ID3":
        b = head[6:10]
        return 10 + ((b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3])
    return 0


def lq_pick(tracks: list, want: dict | None) -> list:
    """The streamable tracks to save: all of them, or the one `want` names."""
    tracks = [t for t in tracks or [] if t.get("stream")]
    if not want:
        return tracks
    num = want.get("num")
    if num is not None:
        hit = [t for t in tracks if str(t.get("num")) == str(num)]
        if hit:
            return hit[:1]
    w = _ALNUM(want.get("title"))
    hit = [t for t in tracks if w and _ALNUM(t.get("title")) == w] or \
          [t for t in tracks if w and w in _ALNUM(t.get("title"))]
    return hit[:1]


def extract_links(msg_bytes: bytes) -> list:
    """Bandcamp download links in a raw email (all text parts, HTML unescaped)."""
    try:
        msg = email.message_from_bytes(msg_bytes)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() != "text":
            continue
        try:
            body = part.get_payload(decode=True) or b""
            text = body.decode(part.get_content_charset() or "utf-8", errors="replace")
        except (LookupError, AttributeError):
            continue
        for u in _LINK_RE.findall(html.unescape(text)):
            if u not in out:
                out.append(u)
    return out


# --------------------------------------------------------------------------- #
# Keychain (macOS `security`) — the inbox password never touches config.json
# --------------------------------------------------------------------------- #
def keychain_get(account: str) -> str:
    return platform_hooks.secret_get(account)


def keychain_set(account: str, password: str) -> bool:
    return platform_hooks.secret_set(account, password)


def _imap_connect(host: str):
    """IMAP over TLS *with* certificate + hostname verification. (imaplib's
    default context, ssl._create_stdlib_context, verifies nothing — anyone on
    the network path could pose as the mail server and collect the app
    password.)"""
    return imaplib.IMAP4_SSL(host, timeout=30, ssl_context=ssl.create_default_context())


# --------------------------------------------------------------------------- #
# HTTP (Bandcamp / bcbits only, redirects included)
# --------------------------------------------------------------------------- #
def _cookie_for(url: str, cookie):
    """The session cookie only ever travels over https (Python's sockets don't
    go through Android's network security config, so nothing else stops a
    cleartext http:// link from leaking it)."""
    # ...and only to Bandcamp itself (never to an artist's custom domain).
    return cookie if (url or "").lower().startswith("https://") and bot.cookie_host_ok(url) else None


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not host_ok(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect off Bandcamp refused",
                                         headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not newurl.lower().startswith("https://"):
            for k in [k for k in new.headers if k.lower() == "cookie"]:
                del new.headers[k]          # https -> http downgrade: drop the session
        return new


class Http:
    def __init__(self):
        self._op = urllib.request.build_opener(_SafeRedirect, bot.NET_METER)

    def get_text(self, url: str, cookie: str | None) -> str:
        if not host_ok(url):
            raise DownloadError("refused a non-Bandcamp URL")
        return bot._get_text(url, cookie=_cookie_for(url, cookie))

    def post(self, url: str, data: bytes, ctype: str, cookie: str | None,
             referer: str = "") -> str:
        if not host_ok(url):
            raise DownloadError("refused a non-Bandcamp URL")
        hdr = {"Content-Type": ctype, "X-Requested-With": "XMLHttpRequest"}
        if referer:
            hdr["Referer"] = referer
            p = urllib.parse.urlparse(referer)
            hdr["Origin"] = f"{p.scheme}://{p.netloc}"
        req = urllib.request.Request(url, data=data, headers=bot._headers(_cookie_for(url, cookie), hdr))
        with self._op.open(req, timeout=30) as r:
            return r.read().decode("utf-8", errors="replace")

    def open(self, url: str, cookie: str | None):
        if not host_ok(url):
            raise DownloadError("refused a non-Bandcamp URL")
        return self._op.open(urllib.request.Request(url, headers=bot._headers(_cookie_for(url, cookie))),
                             timeout=60)


# --------------------------------------------------------------------------- #
# The download manager
# --------------------------------------------------------------------------- #
_CURRENT = None     # weakref to the live Downloader (set by its constructor)


def active_count() -> int:
    """Queued + running downloads of the live Downloader; 0 before one exists.
    Cheap and thread-safe (contract C3: Android's busy() polls it)."""
    ref = _CURRENT
    dl = ref() if ref is not None else None
    if dl is None:
        return 0
    try:
        return dl.active_count()
    except Exception:  # noqa: BLE001 — a status probe must never raise
        return 0


def _track_ref(t):
    """{"num": int|None, "title": str} from a request's `track`, or None."""
    if not isinstance(t, dict):
        return None
    try:
        num = int(t.get("num")) if t.get("num") not in (None, "") else None
    except (TypeError, ValueError):
        num = None
    title = str(t.get("title") or "")[:300]
    return {"num": num, "title": title} if (num is not None or title) else None


class Downloader:
    """Queue + worker + inbox poller. `load_cfg()` returns the app config dict,
    `save_key(key, value)` persists one key, `cookie()` returns the session
    Cookie header (or None)."""

    def __init__(self, load_cfg, save_key, cookie, http=None,
                 kc_get=keychain_get, kc_set=keychain_set, imap_factory=None,
                 cache_dir=None):
        self._load, self._save, self._cookie = load_cfg, save_key, cookie
        self.cache_dir = cache_dir or CACHE_DIR
        self.http = http or Http()
        self._kc_get, self._kc_set = kc_get, kc_set
        self._imap_factory = imap_factory or _imap_connect
        self._lock = threading.RLock()
        self._jobs: list = []
        self._queue: collections.deque = collections.deque()
        self._wake = threading.Event()
        self._worker = None
        self._poller = None
        self._seen_msgs: dict = {}     # insertion-ordered set, capped at SEEN_MSGS_MAX
        self._seen_loaded = False
        self._msg_tries: dict = {}     # message -> transient failures so far
        self._poll_wake = threading.Event()
        self._poll_interval = POLL_S
        self._swept = False
        global _CURRENT
        _CURRENT = weakref.ref(self)    # what the module-level active_count() reads

    # ---- settings ----------------------------------------------------------
    def settings(self) -> dict:
        s = dict(DEFAULTS)
        s.update({k: v for k, v in (self._load().get("downloads") or {}).items()
                  if k in DEFAULTS})
        return s

    def public_settings(self) -> dict:
        s = self.settings()
        s["has_inbox_password"] = bool(s["imap_user"] and self._kc_get(s["imap_user"]))
        s["folder_abs"] = os.path.expanduser(s["folder"])
        s["formats"] = [{"id": k, "label": v} for k, v in FORMATS]
        return s

    def save_settings(self, body: dict) -> dict:
        s = self.settings()
        old_host, old_user = s["imap_host"], s["imap_user"]
        for k in ("email", "country", "postcode", "folder", "imap_host", "imap_user"):
            if k in body:
                s[k] = str(body.get(k) or "").strip()[:300]
        if body.get("format") in FORMAT_KEYS:
            s["format"] = body["format"]
        if "unzip" in body:
            s["unzip"] = bool(body["unzip"])
        if s["email"] and "@" not in s["email"]:
            raise DownloadError("that email address doesn't look right")
        if not s["folder"]:
            s["folder"] = DEFAULTS["folder"]
        if s["imap_user"] and not s["imap_host"]:
            s["imap_host"] = guess_imap_host(s["imap_user"])
        if _inside(os.path.expanduser(s["folder"]), platform_hooks.support_dir()):
            raise DownloadError("downloads can't go into the app's private data folder")
        pw = re.sub(r"\s+", "", str(body.get("imap_password") or ""))   # app passwords are shown in groups of 4
        # The saved password is only ever sent to the server it was entered for:
        # pointing the same address at another server needs it typed again.
        if (not pw and s["imap_user"] and s["imap_user"] == old_user
                and s["imap_host"].lower() != (old_host or "").lower()
                and old_host and self._kc_get(s["imap_user"])):
            raise DownloadError("enter the app password again to change the inbox server")
        if pw and s["imap_user"]:
            if not self._kc_set(s["imap_user"], str(pw)):
                raise DownloadError("couldn't save the inbox password to the Keychain")
        s["configured"] = True
        self._save("downloads", s)
        self._wake.set()
        if pw and self._waiting():
            self._ensure_poller()   # new inbox password: resume picking up emailed links
        return self.public_settings()

    def inbox_configured(self) -> bool:
        s = self.settings()
        return bool(s["imap_host"] and s["imap_user"] and self._kc_get(s["imap_user"]))

    def test_inbox(self) -> dict:
        s = self.settings()
        if not (s["imap_host"] and s["imap_user"]):
            return {"ok": False, "error": "add the inbox address first"}
        pw = self._kc_get(s["imap_user"])
        if not pw:
            return {"ok": False, "error": "no inbox password saved"}
        try:
            M = self._imap_factory(s["imap_host"])
            try:
                M.login(s["imap_user"], pw)
                M.select("INBOX", readonly=True)
            finally:
                try:
                    M.logout()
                except Exception:  # noqa: BLE001
                    pass
            return {"ok": True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": inbox_error(e, s["imap_host"])}

    # ---- history -----------------------------------------------------------
    def _history(self) -> list:
        return list(self._load().get("download_history") or [])

    def _history_index(self) -> dict:
        """{history url: (position, file)} — one config read, O(1) lookups."""
        idx: dict = {}
        for i, h in enumerate(self._history()):
            u = h.get("url") if isinstance(h, dict) else None
            if isinstance(u, str) and u not in idx:
                idx[u] = (i, h.get("file"))
        return idx

    @staticmethod
    def _hist_hit(idx: dict, url: str):
        """The newest history entry for `url` or (for a track) its whole release."""
        rel = url.split("#t", 1)[0]
        hits = [idx[k] for k in {url, rel} if k in idx]
        return min(hits, key=lambda h: h[0]) if hits else None

    def downloaded(self, url: str) -> bool:
        """True for a release (or "<release>#t<n>" track) already on disk; a fully
        downloaded release also covers each of its tracks."""
        return self._hist_hit(self._history_index(), url) is not None

    def local_hq_file(self, url: str, num=None, title: str = ""):
        """The full-quality file of one track, if it was downloaded (never an [LQ]
        copy): a single-track download, or the matching track in a release folder."""
        try:
            num = int(num) if num not in (None, "") else None
        except (TypeError, ValueError):
            num = None
        want = {"num": num, "title": title or ""}
        for h in self._history():
            key, path = str(h.get("url") or ""), h.get("file")
            if not path or key.endswith("#lq") or not os.path.exists(path):
                continue
            rel = key.split("#t", 1)[0]
            if rel != url:
                continue
            if os.path.isfile(path):
                if os.path.splitext(path)[1].lower() not in AUDIO_EXTS:
                    continue
                if "#t" in key:      # one track kept from the release: is it this one?
                    tag = key.split("#t", 1)[1]
                    want_t = _ALNUM(title)
                    if (num is not None and tag == str(num)) or \
                            (want_t and (want_t in _ALNUM(os.path.basename(path)) or tag == want_t)):
                        return path
                    continue
                return path          # a single-track release
            names = [os.path.relpath(os.path.join(r, n), path) for r, _d, fs in os.walk(path) for n in fs]
            mem = find_track_member(names, want)
            if mem:
                return os.path.join(path, mem)
        return None

    def _remember(self, job: dict, suffix: str = "") -> None:
        # LQ previews are remembered as "<key>#lq": they never count as downloaded,
        # so buying the release later still fetches the real files.
        key = (job.get("key") or job["url"]) + suffix
        hist = [h for h in self._history() if h.get("url") != key]
        hist.insert(0, {"url": key, "title": job.get("title"),
                        "artist": job.get("artist"), "file": job.get("file"),
                        "ts": int(time.time())})
        self._save("download_history", hist[:HISTORY_MAX])

    # ---- jobs --------------------------------------------------------------
    def jobs(self) -> list:
        with self._lock:
            return [{k: v for k, v in j.items() if not k.startswith("_")}
                    for j in self._jobs]

    def _find(self, jid: str):
        return next((j for j in self._jobs if j["id"] == jid), None)

    def active_count(self) -> int:
        """Queued + running jobs. Lock-free (a list copy is atomic in CPython),
        so a native caller polling it never waits behind a busy worker."""
        return sum(1 for j in list(self._jobs) if j.get("state") in self.ACTIVE)

    def _set(self, job: dict, **kw) -> None:
        with self._lock:
            job.update(kw)
            job["updated"] = time.time()
        if kw.get("state") == "done" and job.get("file") and job.get("note") != "already downloaded":
            # Android: make the new file show up in music / DJ apps right away.
            threading.Thread(target=platform_hooks.media_scan, args=(job["file"],), daemon=True).start()
        if "state" in kw:
            self._persist_jobs()

    # ---- survive restarts --------------------------------------------------
    _KEEP_PRIVATE = ("_item_id", "_link", "_emailed_at", "_asked_at", "_force")
    ACTIVE = ("queued", "resolving", "downloading", "unzipping")

    def _persist_jobs(self) -> None:
        """Save the job list (config `download_jobs`) so an app restart picks the
        queue back up. Progress counters aren't worth a disk write; states are."""
        with self._lock:
            out = []
            # Every unfinished job survives (a 500-release enqueue must not lose
            # its tail on restart); finished ones only as recent history.
            pending = self.ACTIVE + ("emailed",)
            done_kept = 0
            for j in self._jobs:
                if j.get("state") not in pending:
                    if done_kept >= 100:
                        continue
                    done_kept += 1
                d = {k: v for k, v in j.items() if not k.startswith("_")}
                d.update({k: j[k] for k in self._KEEP_PRIVATE if k in j})
                out.append(d)
        try:
            self._save("download_jobs", out)
        except Exception as e:  # noqa: BLE001 — never break a download over this
            _log(f"saving the download list failed: {e!r}")

    def restore(self) -> int:
        """Reload the saved job list after a restart: unfinished downloads go back
        in the queue (they start again from the beginning), downloads waiting for
        Bandcamp's email keep waiting, finished ones are shown as they were.
        Returns how many were re-queued."""
        saved = self._load().get("download_jobs") or []
        requeued = 0
        with self._lock:
            have = {j["id"] for j in self._jobs}
            for d in saved:
                if not isinstance(d, dict) or not d.get("id") or d["id"] in have \
                        or not host_ok(str(d.get("url") or "")):
                    continue
                job = dict(d)
                job["_cancel"] = False
                if job.get("state") in self.ACTIVE:
                    job.update(state="queued", progress=0, received=0, total=0,
                               note="Picked up again after the app restarted")
                    self._queue.append(job["id"])
                    requeued += 1
                elif job.get("state") == "emailed":
                    # when the email was asked for (only mail newer than that can be
                    # the answer), then a fresh wait window
                    job["_asked_at"] = job.get("_asked_at") or job.get("_emailed_at") \
                        or job.get("created") or time.time()
                    job["_emailed_at"] = time.time()
                self._jobs.append(job)
            self._trim_jobs()
        if requeued:
            self._ensure_worker()
            self._wake.set()
        if any(j.get("state") == "emailed" for j in self._jobs) and self.inbox_configured():
            self._ensure_poller()
        self._start_sweep()
        return requeued

    # ---- leftovers of a killed app -----------------------------------------
    def _start_sweep(self) -> None:
        """Once per run, off the calling (startup) thread: remove temp files an
        interrupted download left behind (see sweep_temp)."""
        with self._lock:
            if self._swept:
                return
            self._swept = True
        threading.Thread(target=self.sweep_leftovers, name="dl-sweep", daemon=True).start()

    def sweep_leftovers(self) -> int:
        try:
            folder = os.path.expanduser(self.settings()["folder"])
            n = sweep_temp(folder) + sweep_temp(self.cache_dir, depth=0)
        except Exception as e:  # noqa: BLE001 — housekeeping never breaks startup
            _log(f"sweeping leftovers failed: {e!r}")
            return 0
        if n:
            _log(f"removed {n} leftover temp file(s) from interrupted downloads")
        return n

    def enqueue(self, releases: list, force: bool = False) -> list:
        out = []
        hist = None                    # history index, read once per call (not per release)
        with self._lock:
            pending = self.ACTIVE + ("emailed",)
            active_by_key = {}         # newest unfinished job per key
            for j in reversed(self._jobs):
                if j["state"] in pending:
                    active_by_key[j.get("key") or j["url"]] = j
            for rel in releases or []:
                if not isinstance(rel, dict):
                    continue
                url = str(rel.get("url") or "").strip()
                if not host_ok(url):
                    continue
                track = _track_ref(rel.get("track"))
                key = f"{url}#t{track['num'] or _ALNUM(track['title'])}" if track else url
                want_lq = bool(rel.get("lq"))      # user asked for the 128 kbps preview explicitly
                if want_lq:
                    key += "#lq"
                active = active_by_key.get(key)
                if active:
                    out.append(active["id"])
                    continue
                job = {"id": uuid.uuid4().hex[:10], "url": url,
                       "title": str(rel.get("title") or "")[:300],
                       "artist": str(rel.get("artist") or "")[:300],
                       "art_id": rel.get("art_id"), "state": "queued", "kind": None,
                       "progress": 0, "received": 0, "total": 0, "file": None,
                       "error": None, "note": None, "created": time.time(),
                       "updated": time.time(), "_cancel": False}
                if want_lq:
                    job["lq_only"] = True
                if track:
                    job.update(key=key, track=track, release=job["title"],
                               title=(track["title"] or f"Track {track['num']}")[:300])
                if not force and hist is None:
                    hist = self._history_index()
                hit = None if force else self._hist_hit(hist, key)
                if hit is not None:
                    job.update(state="done", note="already downloaded", file=hit[1])
                else:
                    self._queue.append(job["id"])
                    active_by_key[key] = job
                self._jobs.insert(0, job)
                out.append(job["id"])
            self._trim_jobs()
        self._persist_jobs()
        self._ensure_worker()
        self._wake.set()
        return out

    def _trim_jobs(self, cap: int = 300) -> None:
        """Keep the job list bounded by dropping the OLDEST FINISHED jobs. A plain
        `del jobs[300:]` dropped still-queued downloads of a big batch, which
        the worker then silently skipped."""
        with self._lock:
            excess = len(self._jobs) - cap
            if excess <= 0:
                return
            pending = self.ACTIVE + ("emailed",)
            keep = []
            for j in reversed(self._jobs):            # oldest first
                if excess > 0 and j.get("state") not in pending:
                    excess -= 1
                    continue
                keep.append(j)
            self._jobs = keep[::-1]

    def action(self, action: str, jid: str = "") -> dict:
        with self._lock:
            job = self._find(jid) if jid else None
            if action == "clear":
                self._jobs = [j for j in self._jobs if j["state"] in
                              ("queued", "resolving", "downloading", "unzipping", "emailed")]
                self._persist_jobs()
                return {"ok": True}
            if not job:
                return {"ok": False, "error": "no such download"}
            if action == "cancel":
                job["_cancel"] = True
                if jid in self._queue:
                    self._queue.remove(jid)
                if job["state"] in ("queued", "emailed"):
                    self._set(job, state="canceled", note=None)
                return {"ok": True}
            if action == "retry":
                if job["state"] in ("error", "canceled", "paid", "email_timeout", "done"):
                    self._set(job, state="queued", error=None, note=None, progress=0,
                              _cancel=False, _force=True)
                    self._queue.append(jid)
                    self._ensure_worker()
                    self._wake.set()
                return {"ok": True}
            if action == "remove":
                if job["state"] in ("downloading", "resolving", "unzipping"):
                    job["_cancel"] = True
                if jid in self._queue:
                    self._queue.remove(jid)
                self._jobs.remove(job)
                self._persist_jobs()
                return {"ok": True}
            if action == "reveal":
                path = job.get("file")
                if path and os.path.exists(path):
                    if platform_hooks.reveal(path):
                        return {"ok": True}
                    return {"ok": False, "error": _NO_REVEAL}
                return {"ok": False, "error": "the file isn't there any more"}
        return {"ok": False, "error": "unknown action"}

    def open_folder(self) -> dict:
        folder = os.path.expanduser(self.settings()["folder"])
        os.makedirs(folder, exist_ok=True)
        if platform_hooks.open_folder(folder):
            return {"ok": True}
        return {"ok": False, "error": _NO_REVEAL}

    # ---- worker ------------------------------------------------------------
    def _ensure_worker(self) -> None:
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run, name="downloader",
                                                daemon=True)
                self._worker.start()

    def _run(self) -> None:
        idle_since = None
        while True:
            with self._lock:
                jid = self._queue.popleft() if self._queue else None
                job = self._find(jid) if jid else None
                if not jid and idle_since is not None \
                        and time.monotonic() - idle_since >= WORKER_IDLE_S:
                    # Nothing to do for a while: exit. Decided under the lock and
                    # the handle cleared there, so a racing enqueue either sees
                    # its job picked up here or starts a fresh worker.
                    if self._worker is threading.current_thread():
                        self._worker = None
                    return
            if not jid:
                if idle_since is None:
                    idle_since = time.monotonic()
                self._wake.wait(WORKER_IDLE_S)
                self._wake.clear()
                continue
            idle_since = None
            if not job or job.get("_cancel"):
                continue
            try:
                self.process(job)
            except Cancelled:
                self._set(job, state="canceled", note=None)
            except DownloadError as e:
                self._set(job, state="error", error=str(e))
            except urllib.error.HTTPError as e:
                self._set(job, state="error", error=f"Bandcamp answered HTTP {e.code}")
            except Exception as e:  # noqa: BLE001
                _log(f"{job['url']}: {e!r}")
                self._set(job, state="error", error=str(e) or e.__class__.__name__)

    def process(self, job: dict) -> None:
        """Resolve one release and download it (or request the email link)."""
        cookie = self._cookie()
        if job.get("track") and self._from_cache(job):
            return                      # this release's zip is already here — just keep the track
        if job.get("_link"):            # a download link from Bandcamp's email
            self._download_page(job, job["_link"], cookie)
            return
        self._set(job, state="resolving", error=None, note=None)
        info = parse_release(self.http.get_text(job["url"], cookie))
        if not job["title"]:
            self._set(job, title=info["title"], artist=info["artist"])
        if not job.get("art_id") and info.get("art_id"):
            self._set(job, art_id=info["art_id"])
        kind = classify(info)
        self._set(job, kind=kind, _item_id=str(info.get("item_id") or ""))
        self._check_cancel(job)         # canceled while resolving: no email / download
        if job.get("lq_only"):          # explicit [LQ]: the 128 kbps preview, whatever the price
            self._download_lq(job, info, cookie)
        elif kind == "free":
            self._download_page(job, info["free_page"], cookie)
        elif kind == "owned":
            self._download_owned(job, info, cookie)
        elif kind == "email":
            self._request_email(job, info, cookie)
        else:
            # Not free: save the 128 kbps preview as "[LQ] …" to try out before buying.
            self._download_lq(job, info, cookie)

    def _download_lq(self, job: dict, info: dict, cookie) -> None:
        picked = lq_pick(info.get("tracks"), job.get("track"))
        if not picked:
            self._set(job, state="paid",
                      note="Not free and there's no preview to save — open it on Bandcamp to buy it.")
            return
        folder = os.path.expanduser(self.settings()["folder"])
        rel_title = info.get("title") or job.get("release") or job.get("title") or "release"
        album_artist = info.get("artist") or job.get("artist") or ""
        whole = len(picked) > 1
        if whole:
            folder = os.path.join(folder, safe_name(f"{LQ_PREFIX}{album_artist} - {rel_title}", "[LQ] release"))
        os.makedirs(folder, exist_ok=True)
        cover = None
        if info.get("art_id"):
            try:
                with self.http.open(f"https://f4.bcbits.com/img/a{info['art_id']}_10.jpg", cookie) as r:
                    cover = r.read(4 * 1024 * 1024)
            except Exception:  # noqa: BLE001 — a missing cover never stops the download
                cover = None
        self._set(job, state="downloading", format="LQ", progress=0, lq=True,
                  note="saving the 128 kbps preview")
        n_all = len(info.get("tracks") or [])
        paths = []
        for i, t in enumerate(picked):
            self._check_cancel(job)
            artist = t.get("artist") or album_artist
            num = t.get("num")
            if whole:
                name = f"{LQ_PREFIX}{artist} - {rel_title} - {int(num or i + 1):02d} {t['title']}.mp3"
            else:
                name = f"{LQ_PREFIX}{artist} - {t['title']}.mp3"
            out = os.path.join(folder, safe_name(name, "[LQ] track.mp3"))
            if not out.endswith(".mp3"):
                out += ".mp3"
            if not os.path.exists(out):
                tag = self._lq_tag(job, info, t, artist, album_artist, rel_title, cover)
                tmp = temp_path(out)
                n_pick = len(picked)
                with _claim(tmp):
                    try:
                        with self.http.open(t["stream"], cookie) as r, open(tmp, "wb") as f:
                            total = int(r.headers.get("Content-Length") or 0)
                            f.write(tag)
                            got, first, last = 0, True, 0.0
                            while True:
                                self._check_cancel(job)
                                chunk = r.read(CHUNK)
                                if not chunk:
                                    break
                                got += len(chunk)
                                if first:                  # drop any tag the stream had
                                    chunk, first = chunk[_skip_id3(chunk):], False
                                f.write(chunk)
                                now = time.monotonic()
                                if now - last >= PROGRESS_EVERY_S:
                                    last = now
                                    frac = got / total if total else 0
                                    self._set(job, received=got, total=total,
                                              progress=int((i + frac) * 100 / n_pick))
                        self._set(job, received=got, total=total,
                                  progress=int((i + 1) * 100 / n_pick))
                        if total and got < total:
                            raise DownloadError("the preview was cut off — retry")
                        os.replace(tmp, out)
                    finally:
                        _remove_quiet(tmp)
            paths.append(out)
        miss = (len(lq_pick(info.get("tracks"), None)) < n_all) and whole
        self._set(job, state="done", file=folder if whole else paths[0], progress=100, lq=True,
                  note="LQ preview (128 kbps) — not bought yet"
                       + (" · some tracks have no preview" if miss else ""))
        self._remember(job, suffix="#lq")

    @staticmethod
    def _lq_tag(job, info, t, artist, album_artist, rel_title, cover) -> bytes:
        """Everything Bandcamp tells us about the track, as ID3 tags."""
        n_all = len(info.get("tracks") or [])
        num = t.get("num")
        date = info.get("release_date") or ""
        dm = re.search(r"(\d{1,2}) (\w{3}) (\d{4})", date)
        months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
        year = dm.group(3) if dm else ""
        tdat = f"{int(dm.group(1)):02d}{months.index(dm.group(2)) + 1:02d}" \
            if dm and dm.group(2) in months else ""
        iso = f"{year}-{tdat[2:]}-{tdat[:2]}" if tdat else year
        rel_url = info.get("page_url") or job["url"]
        base = re.match(r"https?://[^/]+", rel_url)
        track_url = (base.group(0) + t["link"]) if base and t.get("link") else rel_url
        label = info.get("label") or ""
        if not label and info.get("band_name") and info["band_name"] != album_artist:
            label = info["band_name"]          # released on a label's page
        dur = t.get("duration")
        return id3_tag(
            {"TIT2": LQ_PREFIX + (t.get("title") or ""), "TPE1": artist,
             "TPE2": album_artist, "TALB": rel_title,
             "TRCK": f"{num}/{n_all}" if num and n_all else (str(num) if num else ""),
             "TYER": year, "TDAT": tdat, "TORY": year, "TRDA": iso,
             "TPUB": label, "TCON": ", ".join(info.get("tags") or []),
             "TLEN": str(int(float(dur) * 1000)) if dur else "",
             "TSRC": info.get("isrc") if n_all == 1 else "",
             "TFLT": "MPG/3", "TENC": "Bandcamp Digger (LQ preview)"},
            comments=[("", "[LQ] 128 kbps Bandcamp preview, not bought yet: " + track_url),
                      ("Description", info.get("about") or ""),
                      ("Credits", info.get("credits") or "")],
            txxx={"QUALITY": "LQ 128 kbps preview", "BANDCAMP_URL": track_url,
                  "BANDCAMP_RELEASE_URL": rel_url, "BARCODE": info.get("upc") or "",
                  "LABEL": label, "RELEASEDATE": iso},
            urls={"WOAF": track_url, "WOAS": rel_url,
                  "WOAR": base.group(0) if base else ""},
            lyrics=t.get("lyrics") or "", cover=cover)

    def _check_cancel(self, job: dict) -> None:
        if job.get("_cancel"):
            raise Cancelled()

    def _download_page(self, job: dict, page_url: str, cookie) -> None:
        s = self.settings()
        self._check_cancel(job)
        dp = parse_download_page(self.http.get_text(page_url, cookie))
        fmt = pick_format(dp["downloads"], s["format"])
        folder = os.path.expanduser(s["folder"])
        os.makedirs(folder, exist_ok=True)
        self._set(job, state="downloading", format=fmt, progress=0)
        # A release zip that only gets unpacked (or cached for one track) keeps
        # its temp name until that's done, so an app killed in between leaves
        # only sweepable temp files behind — never a stray zip / half folder.
        consume_zip = bool(job.get("track")) or bool(s.get("unzip", True))
        if job.get("track"):
            # Stream straight into the cache: the zip is parked there anyway, and
            # on Android the cache (app storage) and the music folder (shared
            # storage) are different filesystems, where a rename can't work.
            os.makedirs(self.cache_dir, exist_ok=True)
        tmp_dir = self.cache_dir if job.get("track") else folder
        with contextlib.ExitStack() as hold:
            self._fetch_release(job, dp["downloads"][fmt], folder, tmp_dir, cookie,
                                consume_zip, hold)

    def _fetch_release(self, job, url, folder, tmp_dir, cookie, consume_zip, hold) -> None:
        path = name = None
        for attempt in range(8):
            self._check_cancel(job)
            try:
                path, name = self._stream(job, url, folder, cookie, hold,
                                          keep_zip=consume_zip, tmp_dir=tmp_dir)
                break
            except (_NotReady, urllib.error.HTTPError) as e:
                stat = url.replace("/download/", "/statdownload/", 1)
                if "/statdownload/" not in stat:
                    raise DownloadError(f"download failed: {e}")
                txt = self.http.get_text(stat + ("&" if "?" in stat else "?") + ".vrs=1", cookie)
                m = _RETRY_RE.search(txt)
                if m:
                    url = m.group(1).replace("\\/", "/")
                    if not host_ok(url):
                        raise DownloadError("Bandcamp sent a link off Bandcamp")
                elif '"result":"err"' in txt or "expired" in txt.lower():
                    raise DownloadError("the download link expired — retry to get a new one")
                self._set(job, note="Bandcamp is preparing the file…")
                time.sleep(min(15, 3 + attempt * 2))
        if not path:
            raise DownloadError("Bandcamp didn't hand over the file — try again later")
        temp_zip = consume_zip and name.lower().endswith(".zip")
        if job.get("track") and temp_zip:
            # Got the whole release for one track: park the zip in the cache (the
            # next track from it needs no new download) and keep just this one.
            cached = self._cache_path(job["url"], name)
            os.makedirs(os.path.dirname(cached), exist_ok=True)
            shutil.move(path, cached)
            self._prune_cache(keep=cached)
            self._set(job, state="unzipping", note=None)
            path = extract_track(cached, folder, job["track"])
            self._set(job, state="done", file=path, progress=100, note="kept this track from the release")
            self._remember(job)
            return
        if temp_zip:
            self._set(job, state="unzipping", note=None)
            try:
                path = unzip_release(path, folder, name=name)
            except BaseException:
                # Keep the download itself, under its real name.
                try:
                    shutil.move(path, unique_path(os.path.join(folder, name)))
                except OSError:
                    pass
                raise
        self._set(job, state="done", file=path, progress=100, note=None)
        self._remember(job)

    # ---- release-zip cache for single-track downloads ------------------------
    def _cache_prefix(self, url: str) -> str:
        fmt = self.settings().get("format") or ""
        return hashlib.sha1(f"{url}|{fmt}".encode()).hexdigest()[:16]

    def _cache_path(self, url: str, name: str) -> str:
        return os.path.join(self.cache_dir, f"{self._cache_prefix(url)}-{safe_name(name, 'release.zip')}")

    def _cached_zip(self, url: str):
        pre = self._cache_prefix(url) + "-"
        try:
            for n in os.listdir(self.cache_dir):
                p = os.path.join(self.cache_dir, n)
                if n.startswith(pre) and n.endswith(".zip") and \
                        time.time() - os.path.getmtime(p) < CACHE_MAX_AGE_S:
                    return p
        except OSError:
            pass
        return None

    def _prune_cache(self, keep: str = "") -> None:
        try:
            for n in os.listdir(self.cache_dir):
                p = os.path.join(self.cache_dir, n)
                if p != keep and time.time() - os.path.getmtime(p) >= CACHE_MAX_AGE_S:
                    os.remove(p)
        except OSError:
            pass

    def _from_cache(self, job: dict) -> bool:
        z = self._cached_zip(job["url"])
        if not z:
            return False
        folder = os.path.expanduser(self.settings()["folder"])
        os.makedirs(folder, exist_ok=True)
        self._set(job, state="unzipping", error=None, note="from the release downloaded earlier")
        try:
            path = extract_track(z, folder, job["track"])
        except (zipfile.BadZipFile, OSError) as e:
            _log(f"cached release zip unusable ({e!r}) — downloading again")
            try:
                os.remove(z)       # a corrupt cache file would be picked up every time
            except OSError:
                pass
            return False
        os.utime(z)                    # still in use — keep it around a bit longer
        self._set(job, state="done", file=path, progress=100, note="kept this track from the release")
        self._remember(job)
        return True

    def _stream(self, job: dict, url: str, folder: str, cookie, hold,
                keep_zip: bool = False, tmp_dir: str | None = None):
        """Download `url` to a temp file in `tmp_dir` (default `folder`), then
        move it to its final name in `folder`. Returns (path, file name). With
        `keep_zip` a zip stays under its temp name (claimed via `hold`, an
        ExitStack the caller closes once it has consumed the zip)."""
        with self.http.open(url, cookie) as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            if ctype.startswith("text/") or "json" in ctype:
                raise _NotReady(ctype)
            total = int(r.headers.get("Content-Length") or 0)
            name = filename_from_disposition(r.headers.get("Content-Disposition"), url)
            if "." not in name:
                name += ".zip" if "zip" in ctype else ""
            tmp = temp_path(os.path.join(tmp_dir or folder, name))
            hold.enter_context(_claim(tmp))
            got, last, keep = 0, 0.0, False
            try:
                with open(tmp, "wb") as f:
                    while True:
                        if job.get("_cancel"):
                            raise Cancelled()
                        chunk = r.read(CHUNK)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        now = time.monotonic()
                        if now - last >= PROGRESS_EVERY_S:   # not one lock per chunk
                            last = now
                            self._set(job, received=got, total=total,
                                      progress=int(got * 100 / total) if total else 0)
                self._set(job, received=got, total=total,
                          progress=int(got * 100 / total) if total else 0)
                if total and got < total:
                    raise DownloadError("the download was cut off — retry")
                if keep_zip and name.lower().endswith(".zip"):
                    keep = True
                    return tmp, name
                final = unique_path(os.path.join(folder, name))
                shutil.move(tmp, final)
                return final, name
            finally:
                if not keep:
                    _remove_quiet(tmp)

    def _download_owned(self, job: dict, info: dict, cookie) -> None:
        if not (cookie and info.get("fan_id")):
            raise DownloadError("sign in to download releases you own")
        body = json.dumps({"fan_id": info["fan_id"], "search_key": info["title"],
                           "search_type": "collection"}).encode()
        res = json.loads(self.http.post("https://bandcamp.com/api/fancollection/1/search_items",
                                        body, "application/json", cookie) or "{}")
        want = f"{info['item_type'][0]}:{info['item_id']}"
        hit = next((t for t in res.get("tralbums") or []
                    if f"{t.get('tralbum_type')}:{t.get('tralbum_id')}" == want), None)
        if not hit:
            raise DownloadError("couldn't find this release in your collection")
        link = (res.get("redownload_urls") or {}).get(
            f"{hit.get('sale_item_type')}{hit.get('sale_item_id')}")
        if not link:
            raise DownloadError("your collection has no download link for this release")
        self._download_page(job, link, cookie)

    def _request_email(self, job: dict, info: dict, cookie) -> None:
        s = self.settings()
        if not s["email"]:
            self._set(job, state="needs_setup",
                      note="Bandcamp asks for an email for this one — add yours in download settings.")
            return
        iid = str(info.get("item_id") or "")
        with self._lock:
            pending = next((j for j in self._jobs if j is not job and j["state"] == "emailed"
                            and iid and j.get("_item_id") == iid), None)
        if pending:   # another track of this release already asked — one email covers both
            self._set(job, state="emailed", _emailed_at=time.time(),
                      _asked_at=pending.get("_asked_at") or pending.get("_emailed_at") or time.time(),
                      note="waiting for the same Bandcamp email as the other track from this release")
            return
        url = urllib.parse.urljoin(job["url"], "/email_download")
        data = urllib.parse.urlencode({
            "encoding_name": "none", "item_id": info["item_id"],
            "item_type": info["item_type"], "address": s["email"],
            "country": s["country"] or "United States",
            "postcode": s["postcode"] or "00000"}).encode()
        txt = self.http.post(url, data, "application/x-www-form-urlencoded", cookie,
                             referer=job["url"])
        try:
            ok = bool(json.loads(txt).get("ok"))
        except ValueError:
            ok = False
        if not ok:
            raise DownloadError("Bandcamp didn't accept the email request")
        auto = self.inbox_configured()
        self._set(job, state="emailed", _emailed_at=time.time(), _asked_at=time.time(),
                  note=(f"Bandcamp emailed the link to {s['email']} — "
                        + ("the app will pick it up from your inbox." if auto
                           else "paste the link here when it arrives.")))
        if auto:
            self._poll_soon()
            self._ensure_poller()

    # ---- emailed links -----------------------------------------------------
    def add_link(self, link: str, match_only: bool = False) -> dict:
        """A download-page link (pasted, or found in the inbox). Matches it to a
        waiting job by item id; otherwise (unless `match_only`, used for links
        found in the inbox) downloads it as a new job."""
        link = (link or "").strip()
        m = _LINK_RE.search(link)
        if not m or not host_ok(m.group(0)):
            return {"ok": False, "error": "that isn't a Bandcamp download link"}
        link = m.group(0)
        if match_only and not self._waiting(("emailed", "email_timeout")):
            # From the inbox and nothing is waiting for an email: don't even open it
            # (each open is a bandcamp.com/download request).
            return {"ok": False, "error": "no download is waiting for this link"}
        cookie = self._cookie()
        try:
            dp = parse_download_page(self.http.get_text(link, cookie))
        except DownloadError as e:
            return {"ok": False, "error": str(e)}
        except urllib.error.HTTPError as e:
            # 429 / 5xx: worth another try later; any other 4xx (an expired or
            # foreign link) never gets better — retrying it every poll was a loop.
            retry = e.code == 429 or e.code >= 500
            return {"ok": False, "retry": retry,
                    "error": f"couldn't open the download link (HTTP {e.code})"
                             + (" — try again" if retry else "")}
        except (OSError, http.client.HTTPException) as e:
            # URLError / HTTPError / timeouts: transient — the caller may retry
            # (the inbox poller keeps the email unhandled so it's seen again).
            return {"ok": False, "retry": True,
                    "error": f"couldn't open the download link ({e}) — try again"}
        iid = str(dp.get("item_id") or "")
        with self._lock:
            waiting = [j for j in self._jobs if j["state"] in ("emailed", "email_timeout")
                       and j.get("_item_id") == iid]
            for other in waiting[1:]:       # other tracks waiting on the same release
                self._set(other, state="queued", _link=link, _cancel=False,
                          note="got the link from Bandcamp")
                if other["id"] not in self._queue:
                    self._queue.append(other["id"])
            job = waiting[0] if waiting else None
            if not job and match_only:
                return {"ok": False, "error": "no download is waiting for this link"}
            if not job:
                job = {"id": uuid.uuid4().hex[:10], "url": link, "title": dp["title"],
                       "artist": dp["artist"], "art_id": None, "state": "queued",
                       "kind": "email", "progress": 0, "received": 0, "total": 0,
                       "file": None, "error": None, "note": None, "created": time.time(),
                       "updated": time.time(), "_cancel": False, "_item_id": iid}
                self._jobs.insert(0, job)
                self._trim_jobs()
            self._set(job, state="queued", _link=link, _cancel=False,
                      note="got the link from Bandcamp")
            if job["id"] not in self._queue:
                self._queue.append(job["id"])   # one download at a time, like everything else
        self._ensure_worker()
        self._wake.set()
        return {"ok": True, "id": job["id"]}

    def _ensure_poller(self) -> None:
        with self._lock:
            if self._poller is None or not self._poller.is_alive():
                self._poller = threading.Thread(target=self._poll_loop, name="inbox",
                                                daemon=True)
                self._poller.start()

    def _waiting(self, states=("emailed",)) -> list:
        with self._lock:
            return [j for j in self._jobs if j["state"] in states]

    def _poll_soon(self) -> None:
        """A new email was asked for: poll at the short interval again."""
        self._poll_interval = POLL_S
        self._poll_wake.set()

    def _poller_exit(self) -> bool:
        """Stop the poller iff nothing waits — decided under the lock, and the
        thread handle cleared there too, so an email request racing with the
        exit always gets a fresh poller from _ensure_poller (is_alive() is still
        True for a thread that has decided to quit)."""
        with self._lock:
            if self._waiting():
                return False
            if self._poller is threading.current_thread():
                self._poller = None
            return True

    def _poll_loop(self) -> None:
        self._poll_interval = POLL_S
        while True:
            waiting = self._waiting()
            if not waiting and self._poller_exit():
                return
            now = time.time()
            for j in waiting:
                if now - j.get("_emailed_at", now) > EMAIL_WAIT_S:
                    self._set(j, state="email_timeout",
                              note="No email from Bandcamp yet — paste the link when it arrives.")
            found = 0
            try:
                found = self.poll_inbox()
            except Exception as e:  # noqa: BLE001
                _log(f"inbox poll: {e!r}")
                why = inbox_error(e, self.settings()["imap_host"])
                for j in self._waiting():
                    self._set(j, note=why + " Paste the link from Bandcamp's email here instead.")
                if "refused" in why:
                    with self._lock:
                        if self._poller is threading.current_thread():
                            self._poller = None
                    return      # wrong password: stop retrying until the settings change
            # Back off while nothing turns up (20 s, 30 s, 45 s … 3 min); a new email
            # request wakes the loop and resets the interval.
            wait = self._poll_interval
            self._poll_interval = POLL_S if found else min(POLL_MAX_S, wait * 1.5)
            self._poll_wake.wait(wait)
            self._poll_wake.clear()

    def poll_inbox(self) -> int:
        """One pass over the inbox: download links from Bandcamp's emails of the
        last two days that we haven't handled yet. Returns links handed off."""
        s = self.settings()
        pw = self._kc_get(s["imap_user"]) if s["imap_user"] else ""
        if not (s["imap_host"] and pw):
            return 0
        self._load_seen()
        # Only mail sent after the oldest pending request can carry its link.
        asked = [j.get("_asked_at") or j.get("_emailed_at") or 0
                 for j in self._waiting(("emailed", "email_timeout"))]
        newer_than = (min(asked) - MAIL_SKEW_S) if asked and all(asked) else 0
        n_seen = len(self._seen_msgs)
        M = self._imap_factory(s["imap_host"])
        found = 0
        try:
            M.login(s["imap_user"], pw)
            M.select("INBOX", readonly=True)
            since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - 2 * 86400))
            typ, data = M.search(None, "FROM", '"bandcamp.com"', "SINCE", since)
            ids = (data[0] or b"").split() if typ == "OK" and data else []
            for mid in ids[-40:]:
                # Headers first: every 20 s poll re-lists the last two days of
                # Bandcamp mail, and handled ones needn't be downloaded again.
                typ, hdr = M.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE)])")
                key = None
                sent = None
                if typ == "OK" and hdr and isinstance(hdr[0], tuple):
                    h = email.message_from_bytes(hdr[0][1])
                    key = h.get("Message-ID")
                    try:
                        sent = email.utils.parsedate_to_datetime(h.get("Date")).timestamp() \
                            if h.get("Date") else None
                    except (TypeError, ValueError, OverflowError):
                        sent = None
                if key and key in self._seen_msgs:
                    continue
                if key and sent is not None and newer_than and sent < newer_than:
                    self._mark_seen(key)        # older than any request: can't be an answer
                    continue
                typ, msg = M.fetch(mid, "(BODY.PEEK[])")
                if typ != "OK" or not msg or not isinstance(msg[0], tuple):
                    continue
                raw = msg[0][1]
                key = key or email.message_from_bytes(raw).get("Message-ID") or mid.decode()
                if key in self._seen_msgs:
                    continue
                transient = False
                for link in extract_links(raw):
                    res = self.add_link(link, match_only=True)
                    if res.get("ok"):
                        found += 1
                    elif res.get("retry"):
                        transient = True
                tries = self._msg_tries.get(key, 0) + 1 if transient else 0
                if transient and tries < MSG_MAX_TRIES:
                    self._msg_tries[key] = tries   # a network hiccup must not lose the link...
                else:                              # ...but a link failing every time is dropped
                    self._msg_tries.pop(key, None)
                    self._mark_seen(key)
        finally:
            try:
                M.logout()
            except Exception:  # noqa: BLE001
                pass
            if len(self._seen_msgs) != n_seen:
                self._save_seen()
        return found

    def _mark_seen(self, key) -> None:
        self._seen_msgs[key] = None
        while len(self._seen_msgs) > SEEN_MSGS_MAX:
            del self._seen_msgs[next(iter(self._seen_msgs))]

    def _load_seen(self) -> None:
        """Handled inbox messages survive a restart (config `inbox_seen`): without
        this, every launch re-opened every Bandcamp download link of the last two
        days' mail."""
        if self._seen_loaded:
            return
        self._seen_loaded = True
        try:
            saved = self._load().get("inbox_seen") or []
        except Exception:  # noqa: BLE001
            saved = []
        for k in saved[-SEEN_MSGS_MAX:]:
            if isinstance(k, str) and k not in self._seen_msgs:
                self._seen_msgs[k] = None

    def _save_seen(self) -> None:
        try:
            self._save("inbox_seen", list(self._seen_msgs)[-SEEN_MSGS_MAX:])
        except Exception as e:  # noqa: BLE001
            _log(f"saving handled inbox messages failed: {e!r}")
