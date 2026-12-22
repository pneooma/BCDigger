"""Chaquopy bootstrap: configure env, install Android hooks, start the backend."""
import os
import sys
import threading
import traceback

from java import jclass

_Native = jclass("com.pneooma.bandcampdigger.NativeBridge")

SUPPORT_DIR = os.path.join(str(_Native.filesDir()), "BandcampBot")
# The public Download/ folder of *this* user (/storage/emulated/0 for the owner,
# /storage/emulated/10 etc. for secondary users / work profiles).
try:
    _DL_ROOT = str(_Native.downloadsDir()) or "/storage/emulated/0/Download"
except Exception:  # noqa: BLE001
    _DL_ROOT = "/storage/emulated/0/Download"
DOWNLOAD_DIR = os.path.join(_DL_ROOT, "BandcampDigger downloads")
OLD_DOWNLOAD_DIR = os.path.join(_DL_ROOT, "Bandcamp Digger")


def _migrate_download_dir():
    """One-time: move downloads from the old folder name and repoint saved paths."""
    import json
    # Android won't rename a top-level folder in Download/, so move file by file
    # (rename, else copy + delete) and drop the old folders once they're empty.
    import shutil
    if os.path.isdir(OLD_DOWNLOAD_DIR):
        for root, _dirs, files in os.walk(OLD_DOWNLOAD_DIR):
            dest_root = os.path.join(DOWNLOAD_DIR, os.path.relpath(root, OLD_DOWNLOAD_DIR))
            try:
                os.makedirs(dest_root, exist_ok=True)
            except OSError as e:
                print("[bcd_android] couldn't create", dest_root, e, file=sys.stderr)
                continue
            for n in files:
                src, dst = os.path.join(root, n), os.path.join(dest_root, n)
                if n.endswith(".part") or os.path.exists(dst):
                    continue
                try:
                    os.rename(src, dst)
                except OSError:
                    try:
                        shutil.copyfile(src, dst)
                        os.remove(src)
                    except OSError as e:
                        print("[bcd_android] couldn't move", src, e, file=sys.stderr)
        for root, _dirs, _files in os.walk(OLD_DOWNLOAD_DIR, topdown=False):
            try:
                os.rmdir(root)
            except OSError:
                pass
    cfg_path = os.path.join(SUPPORT_DIR, "config.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return
    changed = False
    d = cfg.get("downloads") or {}
    if d.get("folder") in (OLD_DOWNLOAD_DIR, OLD_DOWNLOAD_DIR + "/"):
        d["folder"] = DOWNLOAD_DIR
        cfg["downloads"] = d
        changed = True
    for key in ("download_history", "download_jobs"):
        for h in cfg.get(key) or []:
            fp = h.get("file") if isinstance(h, dict) else None
            if fp and fp.startswith(OLD_DOWNLOAD_DIR + "/"):
                nf = DOWNLOAD_DIR + fp[len(OLD_DOWNLOAD_DIR):]
                if os.path.exists(nf):           # it's in the new folder now
                    h["file"] = nf
                    changed = True
    if changed:
        tmp = cfg_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        os.replace(tmp, cfg_path)

os.environ["BCD_PLATFORM"] = "android"
os.environ["BCD_SUPPORT_DIR"] = SUPPORT_DIR
os.environ["BCD_DOWNLOAD_DIR"] = DOWNLOAD_DIR
os.makedirs(SUPPORT_DIR, exist_ok=True)

_started = False
_bound = None
# Re-entrant: start() holds it while calling _load(); set_session()/account()
# (login thread) must not run _load() concurrently with the service's start().
_lock = threading.RLock()
_entry = None


def _download_dir_ok():
    try:
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        probe = os.path.join(DOWNLOAD_DIR, ".bcd_probe")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError as e:
        print("[bcd_android] Download dir not writable:", e, file=sys.stderr)
        return False


def _load():
    with _lock:
        return _load_locked()


def _load_locked():
    global _entry
    if _entry is None:
        _migrate_download_dir()
        if not _download_dir_ok():
            fallback = str(_Native.musicDir()) + "/Bandcamp Digger"
            os.environ["BCD_DOWNLOAD_DIR"] = fallback
            print("[bcd_android] falling back to", fallback, file=sys.stderr)
        # android_entry puts backend/ and backend/app on sys.path, so the hooks
        # below are the same top-level `platform_hooks` module the server uses.
        _entry = __import__("app.android_entry", fromlist=["x"])
        import platform_hooks
        platform_hooks.install(
            open_url=lambda url: _Native.openUrl(url),
            reveal=lambda p: bool(_Native.openFolder(os.path.dirname(p) or p)),
            open_folder=lambda p: bool(_Native.openFolder(p)),
            copy_text=lambda t: bool(_Native.copyText(t)),
            media_scan=lambda p: _Native.scanFile(p),
            # session.json / secrets.json are sealed with an Android Keystore key
            seal=lambda t: _Native.seal(t),
            unseal=lambda b: _Native.unseal(b),
        )
    return _entry


def prewarm():
    """Process start (background thread): import the backend so start() is quick.
    Failures are left for start() to report."""
    try:
        _load()
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def start(port=8777):
    global _started, _bound
    with _lock:
        if _started:
            return _bound or port
        entry = _load()
        try:
            bound = entry.start(port)
        except Exception:
            traceback.print_exc()
            raise
        _started = True
        _bound = bound
        print("[bcd_android] backend on port", bound, file=sys.stderr)
        return bound


def web_cookie():
    """The per-launch API secret as a cookie string for the WebView (switches the
    server to strict mode: GET / stops handing it out). See SECURITY-CONTRACT.md."""
    return _load().web_cookie()


def set_session(cookie_header):
    import json
    return json.dumps(_load().set_session(cookie_header))


def logout():
    import json
    return json.dumps(_load().logout())


def account():
    import json
    return json.dumps(_load().account())


def busy():
    """C3: {"downloading": bool, "count": int} for the Android service (polled every
    ~15 s). Cheap and side-effect free: it only looks at the downloader if the
    backend already imported it, and tolerates an older downloader without
    active_count()."""
    import json
    n = 0
    try:
        dl = sys.modules.get("downloader") or sys.modules.get("app.downloader")
        fn = getattr(dl, "active_count", None) if dl is not None else None
        if fn is not None:
            n = int(fn() or 0)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        n = 0
    return json.dumps({"downloading": n > 0, "count": n})


def bccart_prepare(payload):
    """C8: resolve the in-app cart items (JSON {"name","items"}) into exact Bandcamp
    cart entries {"ok","items":[{item_type,item_id,band_id,unit_price,...}],
    "failed":[{title,error}]} for BandcampCartActivity. Network-bound (one page
    fetch per item, rate-limited): call off the main thread."""
    _load()   # puts backend/ and backend/app on sys.path
    import bccart
    return bccart.prepare_json(str(payload))
