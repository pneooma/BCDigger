"""Offline tests for app/downloader.py (fabricated Bandcamp pages, fake HTTP)."""
from __future__ import annotations

import html
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile

import _support  # noqa: F401 — paths + network kill-switch

import downloader as D


def release_page(free_page=None, min_price=0.0, purchased=False, item_type="album",
                 item_id=111, title="Dub Plates", artist="Some Artist", fan_id=None,
                 tracks=None):
    tralbum = {"trackinfo": tracks or [], "artist": artist, "art_id": 42, "hasAudio": True,
               "freeDownloadPage": free_page, "is_purchased": purchased,
               "item_type": item_type,
               "current": {"title": title, "id": item_id, "type": item_type,
                           "minimum_price": min_price, "require_email": False}}
    page = '<script data-tralbum="%s"></script>' % html.escape(json.dumps(tralbum))
    if fan_id:
        page += '<script data-tralbum-collect-info="%s"></script>' % html.escape(
            json.dumps({"fan_id": fan_id}))
    return page


def download_page(item_id=111, formats=("flac", "wav", "mp3-320")):
    blob = {"digital_items": [{"item_id": item_id, "type": "a", "title": "Dub Plates",
                               "artist": "Some Artist",
                               "downloads": {f: {"url": f"https://p4.bcbits.com/download/album?enc={f}&id={item_id}"}
                                             for f in formats}}]}
    return '<div id="pagedata" data-blob="%s"></div>' % html.escape(json.dumps(blob))


class FakeResp(io.BytesIO):
    def __init__(self, body: bytes, headers: dict):
        super().__init__(body)
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeHttp:
    def __init__(self, pages=None, files=None, posts=None):
        self.pages, self.files, self.posts = pages or {}, files or {}, posts or {}
        self.posted = []

    def get_text(self, url, cookie):
        for k, v in self.pages.items():
            if url.startswith(k):
                return v
        raise D.DownloadError("no fake page for " + url)

    def post(self, url, data, ctype, cookie, referer=""):
        self.posted.append((url, data))
        return self.posts.get(url, '{"ok": true}')

    def open(self, url, cookie):
        body, headers = self.files[url]
        return FakeResp(body, headers)


def read_bytes(path):
    with open(path, "rb") as f:
        return f.read()


def write_bytes(path, data):
    with open(path, "wb") as f:
        f.write(data)


def leftovers(folder):
    """Temp files / dirs (any naming the downloader ever used) under `folder`."""
    return [os.path.join(r, n) for r, ds, fs in os.walk(folder) for n in ds + fs
            if n.endswith(".part") or ".bcd-" in n]


def zip_bytes(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in names:
            z.writestr(n, b"RIFF....WAVE")
    return buf.getvalue()


class ParsingTests(unittest.TestCase):
    def test_classify_free_owned_email_paid(self):
        self.assertEqual(D.classify(D.parse_release(release_page(free_page="https://bandcamp.com/download?id=1"))), "free")
        self.assertEqual(D.classify(D.parse_release(release_page(purchased=True, min_price=7))), "owned")
        self.assertEqual(D.classify(D.parse_release(release_page(min_price=0.0))), "email")
        self.assertEqual(D.classify(D.parse_release(release_page(min_price=5.0))), "paid")
        self.assertEqual(D.classify(D.parse_release(release_page(min_price=None))), "paid")

    def test_parse_release_fields(self):
        info = D.parse_release(release_page(item_type="track", item_id=9, fan_id=77))
        self.assertEqual((info["item_type"], info["item_id"], info["fan_id"]), ("track", 9, 77))

    def test_no_data_raises(self):
        with self.assertRaises(D.DownloadError):
            D.parse_release("<html></html>")
        with self.assertRaises(D.DownloadError):
            D.parse_download_page("<html></html>")

    def test_pick_format(self):
        dl = {"flac": "a", "mp3-320": "b"}
        self.assertEqual(D.pick_format(dl, "flac"), "flac")
        self.assertEqual(D.pick_format(dl, "wav"), "flac")       # falls back in quality order
        self.assertEqual(D.pick_format({"vorbis": "x"}, "wav"), "vorbis")

    def test_filename(self):
        self.assertEqual(D.filename_from_disposition('attachment; filename="A - B.zip"', "u"), "A - B.zip")
        self.assertEqual(D.filename_from_disposition("attachment; filename*=UTF-8''Caf%C3%A9%20-%20X.wav", "u"), "Café - X.wav")
        self.assertNotIn("/", D.filename_from_disposition('filename="../../etc/x:y.wav"', "u"))
        self.assertFalse(D.filename_from_disposition('filename="../../etc/x:y.wav"', "u").startswith("."))
        self.assertNotIn("/", D.filename_from_disposition('filename="a/b.wav"', "u"))

    def test_host_ok(self):
        self.assertTrue(D.host_ok("https://p4.bcbits.com/download/x"))
        self.assertTrue(D.host_ok("https://artist.bandcamp.com/album/y"))
        self.assertFalse(D.host_ok("https://evilbandcamp.com/x"))
        self.assertFalse(D.host_ok("file:///etc/passwd"))

    def test_extract_links(self):
        raw = (b"From: noreply@bandcamp.com\r\nSubject: Your download\r\nContent-Type: text/html\r\n\r\n"
               b'<a href="https://bandcamp.com/download?from=email&amp;id=5&amp;payment_id=9&amp;sig=abc">Download</a>')
        self.assertEqual(D.extract_links(raw), ["https://bandcamp.com/download?from=email&id=5&payment_id=9&sig=abc"])

    def test_guess_imap(self):
        self.assertEqual(D.guess_imap_host("me@gmail.com"), "imap.gmail.com")
        self.assertEqual(D.guess_imap_host("me@icloud.com"), "imap.mail.me.com")
        self.assertEqual(D.guess_imap_host("me@example.ro"), "imap.example.ro")


class RestartTests(unittest.TestCase):
    def test_unfinished_downloads_survive_a_restart(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = {"downloads": {"email": "me@example.com", "folder": tmp.name}}

        def save(k, v):
            cfg[k] = json.loads(json.dumps(v))       # like writing config.json

        def mk():
            return D.Downloader(lambda: cfg, save, lambda: None, http=FakeHttp(),
                                kc_get=lambda a: "", kc_set=lambda a, p: True,
                                cache_dir=os.path.join(tmp.name, ".cache"))
        m = mk()
        m._ensure_worker = lambda: None               # keep everything in the queue
        ids = m.enqueue([{"url": "https://a.bandcamp.com/album/one", "title": "One"},
                         {"url": "https://a.bandcamp.com/album/two", "title": "Two"},
                         {"url": "https://a.bandcamp.com/album/three", "title": "Three"}])
        m._set(m._find(ids[0]), state="downloading", progress=40)
        m._set(m._find(ids[1]), state="emailed", _item_id="7", _emailed_at=1)
        m._set(m._find(ids[2]), state="done", file="/x/three.wav")
        self.assertEqual(len(cfg["download_jobs"]), 3)

        m2 = mk()                                     # "the app restarted"
        m2._ensure_worker = lambda: None
        self.assertEqual(m2.restore(), 1)
        j1, j2, j3 = (m2._find(i) for i in ids)
        self.assertEqual((j1["state"], j1["progress"]), ("queued", 0))
        self.assertIn(ids[0], m2._queue)
        self.assertEqual((j2["state"], j2["_item_id"]), ("emailed", "7"))
        self.assertGreater(j2["_emailed_at"], 1)      # gets a fresh wait window
        self.assertEqual((j3["state"], j3["file"]), ("done", "/x/three.wav"))
        self.assertEqual(m2.restore(), 0)             # idempotent


class UnzipTests(unittest.TestCase):
    def test_album_kept_single_flattened_and_zip_slip_blocked(self):
        with tempfile.TemporaryDirectory() as d:
            zp = os.path.join(d, "A - Album.zip")
            write_bytes(zp, zip_bytes(["01 one.wav", "02 two.wav", "cover.jpg"]))
            out = D.unzip_release(zp, d)
            self.assertTrue(os.path.isdir(out))
            self.assertFalse(os.path.exists(zp))
            zp = os.path.join(d, "A - Single.zip")
            write_bytes(zp, zip_bytes(["only.wav", "cover.jpg"]))
            out = D.unzip_release(zp, d)
            self.assertEqual(out, os.path.join(d, "only.wav"))
            self.assertFalse(os.path.exists(os.path.join(d, "A - Single")))
            zp = os.path.join(d, "evil.zip")
            write_bytes(zp, zip_bytes(["../escaped.wav", "ok.wav"]))
            D.unzip_release(zp, d)
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(d), "escaped.wav")))
            self.assertEqual(leftovers(d), [])


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {"downloads": {"folder": self.tmp.name, "format": "wav", "email": "me@example.com",
                                  "country": "Romania", "postcode": "010101"}}
        self.kc = {}

    def tearDown(self):
        self.tmp.cleanup()

    def mgr(self, http):
        def save(k, v):
            self.cfg[k] = v
        return D.Downloader(lambda: self.cfg, save, lambda: "identity=x", http=http,
                            kc_get=lambda a: self.kc.get(a, ""),
                            kc_set=lambda a, p: self.kc.__setitem__(a, p) or True,
                            cache_dir=os.path.join(self.tmp.name, ".cache"))

    def wait_done(self, j, timeout=5.0):
        import time
        end = time.time() + timeout
        while j["state"] not in ("done", "error") and time.time() < end:
            time.sleep(0.02)
        self.assertEqual(j["state"], "done", j.get("error"))

    def job(self, m, url="https://artist.bandcamp.com/album/dub"):
        jid = m.enqueue([{"url": url, "title": "", "artist": ""}])[0]
        with m._lock:
            m._queue.clear()          # run synchronously instead of in the worker
        return m._find(jid)

    def test_free_track_downloads_in_preferred_format(self):
        wav_url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={wav_url: (b"RIFFdata", {"Content-Type": "audio/wav", "Content-Length": "8",
                                                       "Content-Disposition": 'attachment; filename="Some Artist - Dub.wav"'})})
        m = self.mgr(http)
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["state"], "done")
        self.assertEqual(j["format"], "wav")
        self.assertTrue(j["file"].endswith("Some Artist - Dub.wav"))
        self.assertEqual(read_bytes(j["file"]), b"RIFFdata")
        self.assertTrue(m.downloaded("https://artist.bandcamp.com/album/dub"))
        again = m._find(m.enqueue([{"url": "https://artist.bandcamp.com/album/dub"}])[0])
        self.assertEqual((again["state"], again["note"]), ("done", "already downloaded"))

    def test_album_zip_is_unzipped(self):
        url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={url: (zip_bytes(["1.wav", "2.wav"]), {"Content-Type": "application/zip",
                                                                     "Content-Disposition": 'attachment; filename="Dub.zip"'})})
        m = self.mgr(http)
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["state"], "done")
        self.assertTrue(os.path.isdir(j["file"]))

    def test_single_track_keeps_only_that_track_and_reuses_the_release(self):
        url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        rel = "https://artist.bandcamp.com/album/dub"
        names = ["Some Artist - Dub - 01 Intro.wav", "Some Artist - Dub - 02 Deep Cut.wav",
                 "Some Artist - Dub - 03 Outro.wav", "cover.jpg"]
        http = FakeHttp(pages={rel: release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={url: (zip_bytes(names), {"Content-Type": "application/zip",
                                                        "Content-Disposition": 'attachment; filename="Some Artist - Dub.zip"'})})
        opened = []
        real_open = http.open
        http.open = lambda u, c: (opened.append(u), real_open(u, c))[1]
        m = self.mgr(http)

        def track_job(num, title):
            jid = m.enqueue([{"url": rel, "title": "Dub", "artist": "Some Artist",
                              "track": {"num": num, "title": title}}])[0]
            with m._lock:
                m._queue.clear()
            return m._find(jid)

        j = track_job(2, "Deep Cut")
        self.assertEqual(j["title"], "Deep Cut")
        m.process(j)
        self.assertEqual(j["state"], "done", j.get("error"))
        folder = os.path.join(self.tmp.name, "Some Artist - Dub")
        self.assertEqual(sorted(os.listdir(folder)), ["Some Artist - Dub - 02 Deep Cut.wav"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "Some Artist - Dub.zip")))
        # a second track of the same release comes from the cached zip — no new download
        j2 = track_job(3, "Outro")
        m.process(j2)
        self.assertEqual(j2["state"], "done", j2.get("error"))
        self.assertEqual(len(opened), 1)
        self.assertEqual(sorted(os.listdir(folder)), ["Some Artist - Dub - 02 Deep Cut.wav",
                                                      "Some Artist - Dub - 03 Outro.wav"])
        # each track is remembered on its own; the release as a whole is not
        self.assertTrue(m.downloaded(rel + "#t2"))
        self.assertFalse(m.downloaded(rel))
        again = m._find(m.enqueue([{"url": rel, "track": {"num": 2, "title": "Deep Cut"}}])[0])
        self.assertEqual(again["state"], "done")

    def test_find_track_member(self):
        names = ["A - R - 01 One.flac", "A - R - 02 Two.flac", "A - R - 10 Ten.flac", "cover.jpg"]
        self.assertEqual(D.find_track_member(names, {"num": 2, "title": "x"}), "A - R - 02 Two.flac")
        self.assertEqual(D.find_track_member(names, {"num": None, "title": "Ten"}), "A - R - 10 Ten.flac")
        self.assertIsNone(D.find_track_member(names, {"num": 7, "title": "Nope"}))

    def test_truncated_download_fails_and_leaves_no_part_file(self):
        url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={url: (b"abc", {"Content-Type": "audio/wav", "Content-Length": "999",
                                              "Content-Disposition": 'filename="x.wav"'})})
        m = self.mgr(http)
        j = self.job(m)
        with self.assertRaises(D.DownloadError):
            m.process(j)
        self.assertEqual(leftovers(self.tmp.name), [])

    def test_paid_is_refused(self):
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=8.0)})
        m = self.mgr(http)
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["state"], "paid")
        self.assertEqual(http.posted, [])

    def test_paid_saves_tagged_lq_preview(self):
        tracks = [{"track_num": 1, "title": "Intro", "file": {"mp3-128": "https://t4.bcbits.com/stream/1"}},
                  {"track_num": 2, "title": "Deep Cut", "duration": 400.5,
                   "file": {"mp3-128": "https://t4.bcbits.com/stream/2"}}]
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=8.0, tracks=tracks)},
                        files={"https://t4.bcbits.com/stream/2": (b"\xff\xfbAUDIO", {"Content-Type": "audio/mpeg",
                                                                                     "Content-Length": "7"})})
        m = self.mgr(http)
        jid = m.enqueue([{"url": "https://artist.bandcamp.com/album/dub", "title": "Dub Plates",
                          "artist": "Some Artist", "track": {"num": 2, "title": "Deep Cut"}}])[0]
        with m._lock:
            m._queue.clear()
        j = m._find(jid)
        m.process(j)
        self.assertEqual(j["state"], "done", j.get("error"))
        self.assertTrue(j["lq"])
        self.assertEqual(os.path.basename(j["file"]), "[LQ] Some Artist - Deep Cut.mp3")
        data = read_bytes(j["file"])
        self.assertTrue(data.startswith(b"ID3\x03"))
        self.assertTrue(data.endswith(b"\xff\xfbAUDIO"))
        self.assertIn("[LQ] Deep Cut".encode("utf-16-le"), data)
        self.assertIn(b"TLEN", data)
        # an LQ preview never counts as the real download
        self.assertFalse(m.downloaded("https://artist.bandcamp.com/album/dub#t2"))
        self.assertEqual(self.cfg["download_history"][0]["url"], "https://artist.bandcamp.com/album/dub#t2#lq")

    def test_safe_names_for_android_and_usb(self):
        self.assertEqual(D.safe_name('01 Costa Dedes"Zongo"(Original Mix).mp3'), "01 Costa Dedes'Zongo'(Original Mix).mp3")
        self.assertEqual(D.safe_name("What? *Live* <Edit> | A/B: C\\D. "), "What -Live- (Edit) - A-B- C-D")
        z = os.path.join(self.tmp.name, "Artist - Rel.zip")
        with zipfile.ZipFile(z, "w") as zz:
            zz.writestr('Artist - Rel - 01 Say "Hi"?.wav', b"RIFF")
            zz.writestr('Artist - Rel - 02 Two.wav', b"RIFF")
        out = D.unzip_release(z, self.tmp.name)
        self.assertEqual(sorted(os.listdir(out)), ["Artist - Rel - 01 Say 'Hi'.wav", "Artist - Rel - 02 Two.wav"])

    def test_lq_pick(self):
        ts = [{"num": 1, "title": "A", "stream": "s1"}, {"num": 2, "title": "B mix", "stream": "s2"},
              {"num": 3, "title": "C", "stream": None}]
        self.assertEqual(len(D.lq_pick(ts, None)), 2)
        self.assertEqual(D.lq_pick(ts, {"num": 2, "title": ""})[0]["stream"], "s2")
        self.assertEqual(D.lq_pick(ts, {"num": None, "title": "B Mix"})[0]["stream"], "s2")
        self.assertEqual(D.lq_pick(ts, {"num": 3, "title": "C"}), [])

    def test_nyp_posts_email_and_pasted_link_finishes(self):
        wav_url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        link = "https://bandcamp.com/download?from=email&id=111&sig=s"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0),
                               link: download_page()},
                        files={wav_url: (b"RIFF", {"Content-Type": "audio/wav", "Content-Length": "4",
                                                   "Content-Disposition": 'filename="Dub.wav"'})})
        m = self.mgr(http)
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["state"], "emailed")
        url, data = http.posted[0]
        self.assertEqual(url, "https://artist.bandcamp.com/email_download")
        self.assertIn(b"address=me%40example.com", data)
        self.assertIn(b"item_id=111", data)
        self.assertFalse(m.add_link("https://example.com/download?x")["ok"])
        res = m.add_link("here: " + link)
        self.assertTrue(res["ok"])
        self.assertEqual(res["id"], j["id"])            # matched to the waiting job
        self.wait_done(j)

    def test_email_needed_but_not_set(self):
        self.cfg["downloads"]["email"] = ""
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0)})
        m = self.mgr(http)
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["state"], "needs_setup")
        self.assertEqual(http.posted, [])

    def test_inbox_poll_only_matches_waiting_jobs(self):
        link = "https://bandcamp.com/download?from=email&id=111&sig=s"
        other = "https://bandcamp.com/download?from=email&id=999&sig=t"

        class FakeImap:
            def login(self, u, p): pass
            def select(self, *a, **k): pass
            def logout(self): pass
            def search(self, *a): return "OK", [b"1 2"]
            def fetch(self, mid, what):
                href = link if mid == b"1" else other
                raw = ("Message-ID: <%s>\r\nFrom: noreply@bandcamp.com\r\nContent-Type: text/html\r\n\r\n"
                       '<a href="%s">dl</a>' % (mid.decode(), href.replace("&", "&amp;"))).encode()
                return "OK", [(b"1", raw)]
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0),
                               link: download_page(111), other: download_page(999)},
                        files={"https://p4.bcbits.com/download/album?enc=wav&id=111":
                               (b"RIFF", {"Content-Type": "audio/wav", "Content-Disposition": 'filename="a.wav"'})})
        self.cfg["downloads"].update(imap_host="imap.example.com", imap_user="me@example.com")
        self.kc["me@example.com"] = "app-password"
        m = self.mgr(http)
        m._imap_factory = lambda host: FakeImap()
        j = self.job(m)
        m._ensure_poller = lambda: None
        m.process(j)
        self.assertEqual(m.poll_inbox(), 1)
        self.assertEqual(len(m.jobs()), 1)              # the unrelated link made no job
        self.wait_done(j)                               # the worker downloads it
        self.assertEqual(m.poll_inbox(), 0)             # messages are handled once

    def test_settings_validation_and_keychain(self):
        m = self.mgr(FakeHttp())
        with self.assertRaises(D.DownloadError):
            m.save_settings({"email": "nope"})
        s = m.save_settings({"email": "me@gmail.com", "imap_user": "me@gmail.com",
                             "imap_password": "secret", "format": "flac"})
        self.assertEqual(s["imap_host"], "imap.gmail.com")
        self.assertTrue(s["has_inbox_password"])
        self.assertNotIn("imap_password", json.dumps(self.cfg))   # never stored in config
        self.assertEqual(self.cfg["downloads"]["format"], "flac")
        m.save_settings({"imap_password": "abcd efgh ijkl mnop"})
        self.assertEqual(self.kc["me@gmail.com"], "abcdefghijklmnop")
        err = D.inbox_error(Exception(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)"), "imap.gmail.com")
        self.assertIn("app password", err)
        self.assertNotIn("b'", err)
        err = D.inbox_error(Exception(b"[ALERT] Application-specific password required: https://support.google.com/accounts/answer/185833 (Failure)"), "imap.gmail.com")
        self.assertIn("refused", err)


class RobustnessTests(unittest.TestCase):
    """Fixes from the backend review: partial files, wrong matches, lost links."""
    setUp, tearDown = ManagerTests.setUp, ManagerTests.tearDown
    mgr, job = ManagerTests.mgr, ManagerTests.job

    def test_corrupt_zip_leaves_no_half_extracted_folder(self):
        zp = os.path.join(self.tmp.name, "Broken.zip")
        good = zip_bytes(["01 a.wav", "02 b.wav"])
        i = good.rfind(b"RIFF....WAVE")              # corrupt the 2nd member: CRC error
        with open(zp, "wb") as f:                    # after the 1st was extracted
            f.write(good[:i] + b"XXXX" + good[i + 4:])
        with self.assertRaises(Exception):
            D.unzip_release(zp, self.tmp.name)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "Broken")))
        self.assertTrue(os.path.exists(zp))            # the download itself is kept
        self.assertEqual(leftovers(self.tmp.name), [])

    def test_local_hq_file_needs_a_real_title_match(self):
        rel = "https://artist.bandcamp.com/album/dub"
        f2 = os.path.join(self.tmp.name, "A - Dub - 02 Deep Cut.wav")
        with open(f2, "wb") as f:
            f.write(b"RIFF")
        self.cfg["download_history"] = [{"url": rel + "#t2", "file": f2}]
        m = self.mgr(FakeHttp())
        self.assertEqual(m.local_hq_file(rel, 2, ""), f2)
        self.assertEqual(m.local_hq_file(rel, None, "Deep Cut"), f2)
        # another track (no title given) must not be served track 2's file
        self.assertIsNone(m.local_hq_file(rel, 5, ""))

    def test_cancel_while_resolving_sends_no_email(self):
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0)})
        real = http.get_text
        m = self.mgr(http)
        j = self.job(m)

        def get_text(url, cookie):
            j["_cancel"] = True                       # user hits cancel mid-resolve
            return real(url, cookie)
        http.get_text = get_text
        with self.assertRaises(D.Cancelled):
            m.process(j)
        self.assertEqual(http.posted, [])

    def test_inbox_network_error_keeps_the_email_for_next_poll(self):
        link = "https://bandcamp.com/download?from=email&id=111&sig=s"

        class FakeImap:
            def login(self, u, p): pass
            def select(self, *a, **k): pass
            def logout(self): pass
            def search(self, *a): return "OK", [b"1"]
            def fetch(self, mid, what):
                raw = ("Message-ID: <m1>\r\nContent-Type: text/html\r\n\r\n"
                       '<a href="%s">dl</a>' % link.replace("&", "&amp;")).encode()
                return "OK", [(b"1", raw)]
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0),
                               link: download_page(111)})
        self.cfg["downloads"].update(imap_host="imap.example.com", imap_user="me@example.com")
        self.kc["me@example.com"] = "pw"
        m = self.mgr(http)
        m._imap_factory = lambda host: FakeImap()
        m._ensure_poller = lambda: None
        m._ensure_worker = lambda: None
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["state"], "emailed")
        real = http.get_text

        def flaky(url, cookie):
            if url == link:
                raise D.urllib.error.URLError("timed out")
            return real(url, cookie)
        http.get_text = flaky
        self.assertEqual(m.poll_inbox(), 0)            # network blip: not handled...
        http.get_text = real
        self.assertEqual(m.poll_inbox(), 1)            # ...so the next poll gets it
        self.assertEqual(j["state"], "queued")
        http.get_text = flaky                          # a pasted link, network down:
        res = m.add_link(link)                         # an error answer, not a crash
        self.assertEqual((res["ok"], res.get("retry")), (False, True))

    # ---- inbox politeness: what the 16-requests-in-3-min loop was ------------
    def _inbox_mgr(self, http, msgs):
        """msgs: [(message_id, link, date_header_or_None)]"""
        class FakeImap:
            def login(self, u, p): pass
            def select(self, *a, **k): pass
            def logout(self): pass
            def search(self, *a): return "OK", [" ".join(str(i + 1) for i in range(len(msgs))).encode()]
            def fetch(self, mid, what):
                key, href, date = msgs[int(mid) - 1]
                raw = ("Message-ID: <%s>\r\n%sContent-Type: text/html\r\n\r\n<a href=\"%s\">dl</a>"
                       % (key, f"Date: {date}\r\n" if date else "", href.replace("&", "&amp;"))).encode()
                return "OK", [(mid, raw)]
        self.cfg["downloads"].update(imap_host="imap.example.com", imap_user="me@example.com")
        self.kc["me@example.com"] = "pw"
        m = self.mgr(http)
        m._imap_factory = lambda host: FakeImap()
        m._ensure_poller = lambda: None
        m._ensure_worker = lambda: None
        return m

    def _counting(self, http):
        opened = []
        real = http.get_text

        def get_text(url, cookie):
            if "/download?" in url:
                opened.append(url)
            return real(url, cookie)
        http.get_text = get_text
        return opened

    def test_inbox_never_opens_links_while_nothing_waits(self):
        link = "https://bandcamp.com/download?from=email&id=111&sig=s"
        http = FakeHttp(pages={link: download_page(111)})
        opened = self._counting(http)
        m = self._inbox_mgr(http, [("a", link, None), ("b", link + "x", None)])
        for _ in range(5):
            m.poll_inbox()
        self.assertEqual(opened, [])

    def test_expired_link_is_opened_once_not_every_poll(self):
        link = "https://bandcamp.com/download?from=email&id=111&sig=old"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0)})
        opened = []

        def get_text(url, cookie, real=http.get_text):
            if "/download?" in url:
                opened.append(url)
                raise D.urllib.error.HTTPError(url, 410, "Gone", {}, None)
            return real(url, cookie)
        http.get_text = get_text
        m = self._inbox_mgr(http, [("old", link, None)])
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["state"], "emailed")
        for _ in range(6):                      # 2 minutes of 20 s polls
            m.poll_inbox()
        self.assertEqual(len(opened), 1)

    def test_transient_failures_give_up_after_max_tries(self):
        link = "https://bandcamp.com/download?from=email&id=111&sig=s"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0)})
        opened = []

        def get_text(url, cookie, real=http.get_text):
            if "/download?" in url:
                opened.append(url)
                raise D.urllib.error.URLError("timed out")
            return real(url, cookie)
        http.get_text = get_text
        m = self._inbox_mgr(http, [("m1", link, None)])
        j = self.job(m)
        m.process(j)
        for _ in range(10):
            m.poll_inbox()
        self.assertEqual(len(opened), D.MSG_MAX_TRIES)

    def test_mail_older_than_the_request_is_not_opened(self):
        import email.utils as eu
        link = "https://bandcamp.com/download?from=email&id=111&sig=s"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0),
                               link: download_page(111)})
        opened = self._counting(http)
        old = eu.formatdate(time.time() - 86400)
        m = self._inbox_mgr(http, [("yesterday", link, old)])
        j = self.job(m)
        m.process(j)
        m.poll_inbox()
        self.assertEqual(opened, [])
        self.assertIn("<yesterday>", m._seen_msgs)

    def test_handled_messages_survive_a_restart(self):
        link = "https://bandcamp.com/download?from=email&id=999&sig=s"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(min_price=0.0),
                               link: download_page(999)})
        opened = self._counting(http)
        m = self._inbox_mgr(http, [("x", link, None)])
        j = self.job(m)
        m.process(j)
        m.poll_inbox()                          # opened once: not this job's link
        self.assertEqual(len(opened), 1)
        m2 = self._inbox_mgr(http, [("x", link, None)])   # "the app restarted"
        m2.restore()
        m2.poll_inbox()
        self.assertEqual(len(opened), 1)

    def test_poll_interval_backs_off_and_stops(self):
        m = self.mgr(FakeHttp())
        waits = []
        polls = [0]
        job = {"id": "j", "url": "https://a.bandcamp.com/album/x", "state": "emailed",
               "_emailed_at": time.time(), "_asked_at": time.time()}
        m._jobs.append(job)

        def poll():
            polls[0] += 1
            if polls[0] >= 8:
                job["state"] = "done"
            return 0
        m.poll_inbox = poll

        class W:
            def wait(self, t): waits.append(t)
            def clear(self): pass
            def set(self): pass
        m._poll_wake = W()
        m._poller = threading.current_thread()
        m._poll_loop()
        self.assertEqual(polls[0], 8)           # stops once nothing waits
        self.assertEqual(waits[0], D.POLL_S)
        self.assertTrue(all(b >= a for a, b in zip(waits, waits[1:])))
        self.assertLessEqual(max(waits), D.POLL_MAX_S)
        self.assertGreater(waits[-1], D.POLL_S * 4)

    def test_big_batch_keeps_every_queued_job_and_survives_restart(self):
        m = self.mgr(FakeHttp())
        m._ensure_worker = lambda: None
        old = m.enqueue([{"url": f"https://a.bandcamp.com/album/old{i}"} for i in range(5)])
        for jid in old:
            m._set(m._find(jid), state="done")
        ids = m.enqueue([{"url": f"https://a.bandcamp.com/album/r{i}"} for i in range(350)])
        self.assertTrue(all(m._find(i) is not None for i in ids))   # none trimmed
        self.assertIsNone(m._find(old[0]))                           # finished go first
        saved = {d["id"] for d in self.cfg["download_jobs"]}
        self.assertTrue(set(ids) <= saved)                           # all restorable

    def test_poller_handle_cleared_on_exit(self):
        m = self.mgr(FakeHttp())
        t = threading.Thread(target=m._poll_loop)
        m._poller = t
        t.start()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertIsNone(m._poller)

    def test_corrupt_cached_zip_is_dropped(self):
        rel = "https://artist.bandcamp.com/album/dub"
        m = self.mgr(FakeHttp())
        os.makedirs(m.cache_dir, exist_ok=True)
        bad = m._cache_path(rel, "Some Artist - Dub.zip")
        with open(bad, "wb") as f:
            f.write(b"not a zip")
        jid = m.enqueue([{"url": rel, "track": {"num": 1, "title": "x"}}])[0]
        with m._lock:
            m._queue.clear()
        self.assertFalse(m._from_cache(m._find(jid)))
        self.assertFalse(os.path.exists(bad))

    def test_odd_embedded_json_does_not_crash_parsing(self):
        page = release_page() + '<script data-band="[1, 2]"></script>' \
            + '<script data-tralbum-collect-info="null"></script>'
        info = D.parse_release(page)
        self.assertIsNone(info["fan_id"])
        with self.assertRaises(D.DownloadError):
            D.parse_release('<script data-tralbum="[1]"></script>')
        bad_dl = '<div data-blob="%s"></div>' % html.escape(json.dumps(
            {"digital_items": [{"downloads": ["x"]}]}))
        with self.assertRaises(D.DownloadError):
            D.parse_download_page(bad_dl)


class LeftoverTests(unittest.TestCase):
    """Temp files of a killed app get swept; user files never do."""
    setUp, tearDown = ManagerTests.setUp, ManagerTests.tearDown
    mgr, job = ManagerTests.mgr, ManagerTests.job
    OLD = 3600                                   # an hour ago: past the grace period

    def put(self, rel, data=b"x", age=0, is_dir=False):
        p = os.path.join(self.tmp.name, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if is_dir:
            os.makedirs(p)
            write_bytes(os.path.join(p, "01 a.wav"), data)
        else:
            write_bytes(p, data)
        if age:
            import time
            t = time.time() - age
            for r, _ds, fs in os.walk(p) if is_dir else []:
                for n in fs:
                    os.utime(os.path.join(r, n), (t, t))
            os.utime(p, (t, t))
        return p

    def test_temp_names_are_recognisable(self):
        t = D.temp_path(os.path.join(self.tmp.name, "A - B.wav"))
        self.assertEqual(os.path.dirname(t), self.tmp.name)
        self.assertRegex(os.path.basename(t), D._TEMP_RE)
        self.assertNotRegex("A - B.wav", D._TEMP_RE)
        long = D.temp_path("x" * 250 + ".wav")
        self.assertLess(len(os.path.basename(long)), 110)   # fits a 255-byte name

    def test_sweep_removes_only_old_unclaimed_own_temp_files(self):
        gone = [self.put(".A - B.wav.0123abcd.bcd-part", age=self.OLD),
                self.put("Some Rel/.01 x.wav.89abcdef.bcd-part", age=self.OLD),
                self.put(".Some Rel.0a0b0c0d.bcd-unzip", age=self.OLD, is_dir=True),
                self.put("Old Name.zip.part", age=self.OLD)]          # older app version
        kept = [self.put(".C.wav.11112222.bcd-part"),                  # fresh: maybe in use
                self.put("song.wav", age=self.OLD),                    # user files ...
                self.put("notes.part", age=self.OLD),
                self.put(".hidden", age=self.OLD),
                self.put("Firefox.zip.part", age=self.OLD),            # a browser's, with
                self.put("Firefox.zip", age=self.OLD),                 # its placeholder
                self.put(".x.wav.33334444.bcd-part", age=self.OLD, is_dir=True),  # wrong type
                self.put("a/b/c/.deep.wav.55556666.bcd-part", age=self.OLD)]       # too deep
        claimed = self.put(".D.wav.77778888.bcd-part", age=self.OLD)
        kept.append(claimed)
        with D._claim(claimed):
            n = D.sweep_temp(self.tmp.name)
        self.assertEqual(n, len(gone))
        for p in gone:
            self.assertFalse(os.path.exists(p), p)
        for p in kept:
            self.assertTrue(os.path.exists(p), p)

    def test_sweep_does_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as other:
            victim = os.path.join(other, ".v.wav.0123abcd.bcd-part")
            write_bytes(victim, b"x")
            os.utime(victim, (1, 1))
            os.symlink(other, os.path.join(self.tmp.name, "link"))
            D.sweep_temp(self.tmp.name)
            self.assertTrue(os.path.exists(victim))

    def test_restore_sweeps_once_in_the_background(self):
        self.put(".A.wav.0123abcd.bcd-part", age=self.OLD)
        self.put(".cache/.R.zip.0123abcd.bcd-part", age=self.OLD)
        m = self.mgr(FakeHttp())
        done = threading.Event()
        calls = []
        real = m.sweep_leftovers

        def sweep():
            calls.append(threading.current_thread() is threading.main_thread())
            real()
            done.set()
        m.sweep_leftovers = sweep
        m.restore()
        m.restore()
        self.assertTrue(done.wait(5))
        self.assertEqual(calls, [False])               # once, and not on the caller
        self.assertEqual(leftovers(self.tmp.name), [])

    def test_album_download_leaves_only_the_final_folder(self):
        url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={url: (zip_bytes(["1.wav", "2.wav"]), {"Content-Type": "application/zip",
                                                                     "Content-Disposition": 'attachment; filename="Dub.zip"'})})
        m = self.mgr(http)
        j = self.job(m)
        m.process(j)
        self.assertEqual(j["file"], os.path.join(self.tmp.name, "Dub"))
        self.assertEqual(os.listdir(self.tmp.name), ["Dub"])     # no zip, no temp folder
        self.assertEqual(leftovers(self.tmp.name), [])
        self.assertEqual(D._ACTIVE_TEMP, set())

    def test_corrupt_album_zip_is_kept_under_its_real_name(self):
        url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        good = zip_bytes(["01 a.wav", "02 b.wav"])
        i = good.rfind(b"RIFF....WAVE")
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={url: (good[:i] + b"XXXX" + good[i + 4:],
                                     {"Content-Type": "application/zip",
                                      "Content-Disposition": 'attachment; filename="Dub.zip"'})})
        m = self.mgr(http)
        j = self.job(m)
        with self.assertRaises(Exception):
            m.process(j)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "Dub.zip")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "Dub")))
        self.assertEqual(leftovers(self.tmp.name), [])

    def test_progress_is_throttled_and_finishes_complete(self):
        url = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        body = b"R" * (D.CHUNK * 12 + 5)
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={url: (body, {"Content-Type": "audio/wav",
                                            "Content-Length": str(len(body)),
                                            "Content-Disposition": 'filename="x.wav"'})})
        m = self.mgr(http)
        j = self.job(m)
        updates = []
        real_set = m._set
        m._set = lambda job, **kw: (updates.append(kw) if "received" in kw else None,
                                    real_set(job, **kw))[1]
        m.process(j)
        self.assertEqual(j["state"], "done")
        self.assertLessEqual(len(updates), 3)          # not one per 256 KiB chunk
        self.assertEqual((j["received"], j["total"], j["progress"]),
                         (len(body), len(body), 100))


class ActiveCountTests(unittest.TestCase):
    setUp, tearDown = ManagerTests.setUp, ManagerTests.tearDown
    mgr = ManagerTests.mgr

    def test_zero_without_a_downloader(self):
        saved = D._CURRENT
        try:
            D._CURRENT = None
            self.assertEqual(D.active_count(), 0)
        finally:
            D._CURRENT = saved

    def test_counts_queued_and_running_only(self):
        m = self.mgr(FakeHttp())
        m._ensure_worker = lambda: None
        ids = m.enqueue([{"url": f"https://a.bandcamp.com/album/r{i}"} for i in range(4)])
        self.assertEqual(D.active_count(), 4)
        m._set(m._find(ids[0]), state="downloading")
        m._set(m._find(ids[1]), state="done")
        m._set(m._find(ids[2]), state="emailed")      # waiting on an email: not busy
        self.assertEqual(D.active_count(), 2)
        self.assertEqual(m.active_count(), 2)

    def test_dead_downloader_counts_zero(self):
        import gc
        m = self.mgr(FakeHttp())
        m._ensure_worker = lambda: None
        m.enqueue([{"url": "https://a.bandcamp.com/album/x"}])
        del m
        gc.collect()
        self.assertEqual(D.active_count(), 0)


class ResourceTests(unittest.TestCase):
    """Bounded memory / threads."""
    setUp, tearDown = ManagerTests.setUp, ManagerTests.tearDown
    mgr, job = ManagerTests.mgr, ManagerTests.job

    def test_idle_worker_exits_and_restarts_on_demand(self):
        import time
        from unittest import mock
        wav = "https://p4.bcbits.com/download/album?enc=wav&id=111"
        http = FakeHttp(pages={"https://artist.bandcamp.com/album/dub": release_page(free_page="https://bandcamp.com/download?id=111"),
                               "https://bandcamp.com/download?id=111": download_page()},
                        files={wav: (b"RIFF", {"Content-Type": "audio/wav", "Content-Length": "4",
                                               "Content-Disposition": 'filename="d.wav"'})})
        m = self.mgr(http)
        with mock.patch.object(D, "WORKER_IDLE_S", 0.05):
            m._ensure_worker()
            t = m._worker
            t.join(2)
            self.assertFalse(t.is_alive())
            self.assertIsNone(m._worker)
            jid = m.enqueue([{"url": "https://artist.bandcamp.com/album/dub"}])[0]
            j = m._find(jid)
            end = time.time() + 5
            while j["state"] != "done" and time.time() < end:
                time.sleep(0.02)
            self.assertEqual(j["state"], "done", j.get("error"))

    def test_seen_inbox_messages_are_capped_and_bodies_fetched_once(self):
        from unittest import mock
        fetched = []

        class FakeImap:
            def login(self, u, p): pass
            def select(self, *a, **k): pass
            def logout(self): pass
            def search(self, *a): return "OK", [b"1 2 3"]
            def fetch(self, mid, what):
                fetched.append((mid, "HEADER" in what))
                raw = ("Message-ID: <%s>\r\nContent-Type: text/plain\r\n\r\nno link" % mid.decode()).encode()
                return "OK", [(mid, raw)]
        self.cfg["downloads"].update(imap_host="imap.example.com", imap_user="me@example.com")
        self.kc["me@example.com"] = "pw"
        m = self.mgr(FakeHttp())
        m._imap_factory = lambda host: FakeImap()
        m.poll_inbox()
        self.assertEqual(sum(1 for _m, hdr in fetched if not hdr), 3)
        fetched.clear()
        m.poll_inbox()                                 # all handled: headers only
        self.assertEqual([hdr for _m, hdr in fetched], [True] * 3)
        with mock.patch.object(D, "SEEN_MSGS_MAX", 2):
            m._seen_msgs.clear()
            m.poll_inbox()
            self.assertEqual(list(m._seen_msgs), ["<2>", "<3>"])

    def test_enqueue_reads_the_history_once(self):
        loads = []
        self.cfg["download_history"] = [{"url": f"https://a.bandcamp.com/album/h{i}"}
                                        for i in range(500)]
        m = D.Downloader(lambda: loads.append(1) or self.cfg, lambda k, v: None,
                         lambda: None, http=FakeHttp(), cache_dir=self.tmp.name)
        m._ensure_worker = lambda: None
        ids = m.enqueue([{"url": f"https://a.bandcamp.com/album/h{i}"} for i in range(0, 400, 2)]
                        + [{"url": "https://a.bandcamp.com/album/new"}])
        self.assertLessEqual(len(loads), 2)
        states = [m._find(i)["state"] for i in ids]
        self.assertEqual(states.count("done"), 200)
        self.assertEqual(states[-1], "queued")

    def test_jobs_stay_bounded_on_restore(self):
        self.cfg["download_jobs"] = [{"id": f"j{i}", "url": f"https://a.bandcamp.com/album/{i}",
                                      "state": "done"} for i in range(500)]
        m = self.mgr(FakeHttp())
        m._start_sweep = lambda: None
        m.restore()
        self.assertLessEqual(len(m._jobs), 300)


class AccountTests(unittest.TestCase):
    """app/account.py (no test module of its own): write acknowledgement + crumbs."""

    def test_explicit_ok_false_is_a_failure(self):
        import account
        from unittest import mock

        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): self.close()
        for body, ok in (('{"ok": false}', False), ('{"success": false}', False),
                         ('{"ok": true}', True), ('{"is_following": true}', True),
                         ('{"error": true}', False)):
            with mock.patch.object(account.urllib.request, "urlopen",
                                   lambda *a, **k: R(body.encode())):
                self.assertEqual(account._post_cb("x_cb", {}, "c=1", "k")["ok"], ok, body)

    def test_crumbs_never_fetched_off_bandcamp(self):
        import account
        from unittest import mock
        seen = []
        with mock.patch.object(account.bot, "_get_text",
                               lambda url, cookie=None: seen.append(url) or ""):
            account.fetch_crumbs("identity=x", "https://evil.example.com/me")
        self.assertEqual(seen, ["https://bandcamp.com/"])

    def test_save_session_round_trip(self):
        import account
        from unittest import mock
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(account, "SUPPORT_DIR", d), \
                mock.patch.object(account, "SESSION_PATH", os.path.join(d, "session.json")):
            account.save_session("identity=x", "c", {"fan_id": 1})
            self.assertEqual(account.load_session()["identity"], {"fan_id": 1})
            self.assertEqual(os.stat(account.SESSION_PATH).st_mode & 0o777, 0o600)

if __name__ == "__main__":
    unittest.main()


class ExplicitLQ(unittest.TestCase):
    """`lq: true` asks for the 128 kbps preview even when the release is free."""
    setUp = ManagerTests.setUp
    tearDown = ManagerTests.tearDown
    mgr = ManagerTests.mgr

    def test_lq_flag_makes_a_separate_lq_only_job(self):
        from unittest import mock
        m = self.mgr(http=None)
        with mock.patch.object(m, "_ensure_worker", create=True), mock.patch.object(D.Downloader, "process", lambda *a, **k: None):
            url = "https://artist.bandcamp.com/album/dub"
            full = m.enqueue([{"url": url, "title": "Dub", "track": {"num": 1, "title": "One"}}])
            lq = m.enqueue([{"url": url, "title": "Dub", "track": {"num": 1, "title": "One"}, "lq": True}])
        jobs = {j["id"]: j for j in m.jobs()} if hasattr(m, "jobs") else {j["id"]: j for j in m._jobs}
        self.assertNotEqual(full[0], lq[0])                      # not merged with the full download
        self.assertTrue(jobs[lq[0]].get("lq_only"))
        self.assertFalse(jobs[full[0]].get("lq_only"))

    def test_process_routes_lq_only_to_the_preview(self):
        from unittest import mock
        m = self.mgr(http=None)
        job = {"id": "x", "url": "https://artist.bandcamp.com/album/dub", "title": "Dub", "artist": "A",
               "state": "queued", "lq_only": True, "_cancel": False}
        info = {"title": "Dub", "artist": "A", "tracks": [], "free_page": "https://x"}
        m.http = mock.Mock(); m.http.get_text.return_value = ""
        with mock.patch.object(D, "parse_release", return_value=info), \
             mock.patch.object(D, "classify", return_value="free"), \
             mock.patch.object(m, "_download_lq") as lq, mock.patch.object(m, "_download_page") as page, \
             mock.patch.object(m, "_set", lambda j, **kw: j.update(kw)), mock.patch.object(m, "_check_cancel", lambda j: None):
            m.process(job)
        lq.assert_called_once()
        page.assert_not_called()
