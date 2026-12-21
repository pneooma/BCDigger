"""Chaquopy bootstrap: configure env, install Android hooks, start the backend."""
import os
import sys
import threading
import traceback

from java import jclass

_Native = jclass("com.pneooma.bandcampdigger.NativeBridge")

SUPPORT_DIR = os.path.join(str(_Native.filesDir()), "BandcampBot")
DOWNLOAD_DIR = "/storage/emulated/0/Download/BandcampDigger downloads"
OLD_DOWNLOAD_DIR = "/storage/emulated/0/Download/Bandcamp Digger"


def _migrate_download_dir():
    """One-time: move downloads from the old folder name and repoint saved paths."""
    import json
    # Android won't rename a top-level folder in Download/, so move file by file
    # (rename, else copy + delete) and drop the old folders once they're empty.
    import shutil
    if os.path.isdir(OLD_DOWNLOAD_DIR):
        for root, dirs, files in os.walk(OLD_DOWNLOAD_DIR):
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
        for root, dirs, files in os.walk(OLD_DOWNLOAD_DIR, topdown=False):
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
_lock = threading.Lock()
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
    global _entry
    if _entry is None:
        _migrate_download_dir()
        if not _download_dir_ok():
            fallback = str(_Native.musicDir()) + "/Bandcamp Digger"
            os.environ["BCD_DOWNLOAD_DIR"] = fallback
            print("[bcd_android] falling back to", fallback, file=sys.stderr)
        import app.platform_hooks as ph  # noqa: F401  (same module as top-level `platform_hooks`?)
        _entry = __import__("app.android_entry", fromlist=["x"])
        import platform_hooks
        platform_hooks.install(
            open_url=lambda url: _Native.openUrl(url),
            reveal=lambda p: bool(_Native.openFolder(os.path.dirname(p) or p)),
            open_folder=lambda p: bool(_Native.openFolder(p)),
            copy_text=lambda t: bool(_Native.copyText(t)),
            media_scan=lambda p: _Native.scanFile(p),
        )
    return _entry


def start(port=8777):
    global _started
    with _lock:
        if _started:
            return port
        entry = _load()
        try:
            bound = entry.start(port)
        except Exception:
            traceback.print_exc()
            raise
        _started = True
        print("[bcd_android] backend on port", bound, file=sys.stderr)
        return bound


def set_session(cookie_header):
    import json
    return json.dumps(_load().set_session(cookie_header))


def logout():
    import json
    return json.dumps(_load().logout())


def account():
    import json
    return json.dumps(_load().account())
