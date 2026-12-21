"""Offline tests for app/downloader.py (fabricated Bandcamp pages, fake HTTP)."""
from __future__ import annotations

import html
import io
import json
import os
import tempfile
import threading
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
        cfg = {"downloads": {"email": "me@example.com"}}

        def save(k, v):
            cfg[k] = json.loads(json.dumps(v))       # like writing config.json

        def mk():
            return D.Downloader(lambda: cfg, save, lambda: None, http=FakeHttp(),
                                kc_get=lambda a: "", kc_set=lambda a, p: True)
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
            open(zp, "wb").write(zip_bytes(["01 one.wav", "02 two.wav", "cover.jpg"]))
            out = D.unzip_release(zp, d)
            self.assertTrue(os.path.isdir(out))
            self.assertFalse(os.path.exists(zp))
            zp = os.path.join(d, "A - Single.zip")
            open(zp, "wb").write(zip_bytes(["only.wav", "cover.jpg"]))
            out = D.unzip_release(zp, d)
            self.assertEqual(out, os.path.join(d, "only.wav"))
            self.assertFalse(os.path.exists(os.path.join(d, "A - Single")))
            zp = os.path.join(d, "evil.zip")
            open(zp, "wb").write(zip_bytes(["../escaped.wav", "ok.wav"]))
            D.unzip_release(zp, d)
            self.assertFalse(os.path.exists(os.path.join(os.path.dirname(d), "escaped.wav")))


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
        self.assertEqual(open(j["file"], "rb").read(), b"RIFFdata")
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
        self.assertEqual([f for f in os.listdir(self.tmp.name) if f.endswith(".part")], [])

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
        data = open(j["file"], "rb").read()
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


if __name__ == "__main__":
    unittest.main()
