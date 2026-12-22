"""
Platform hooks: every OS-specific call the backend makes lives here, so the
Android build (Chaquopy) can swap in its own implementations via install().

Defaults reproduce the macOS behaviour (open / pbcopy / security / plutil);
on other platforms with no override they degrade safely. Stdlib only, and
importable before server.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

IS_ANDROID: bool = os.environ.get("BCD_PLATFORM", "").strip().lower() == "android"
_DARWIN = sys.platform == "darwin"

KEYCHAIN_SERVICE = "Bandcamp Digger inbox"
_MAC_SUPPORT = "~/Library/Application Support/BandcampBot"
_DEFAULT_FOLDER = "~/Music/Bandcamp Digger"

_CHROME_PATHS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]


def _log(msg: str) -> None:
    print(f"[platform_hooks] {msg}", file=sys.stderr)


def support_dir() -> str:
    d = os.environ.get("BCD_SUPPORT_DIR", "").strip()
    return os.path.expanduser(d) if d else os.path.expanduser(_MAC_SUPPORT)


def default_download_dir() -> str:
    d = os.environ.get("BCD_DOWNLOAD_DIR", "").strip()
    return d if d else _DEFAULT_FOLDER


# --------------------------------------------------------------------------- #
# Default implementations
# --------------------------------------------------------------------------- #
def _default_browser_bundle() -> str:
    """Bundle id of the macOS default http handler (lowercase), '' if unknown."""
    plist = os.path.expanduser(
        "~/Library/Preferences/com.apple.LaunchServices/"
        "com.apple.launchservices.secure.plist")
    try:
        out = subprocess.run(["plutil", "-convert", "json", "-o", "-", plist],
                             capture_output=True, text=True, timeout=5)
        data = json.loads(out.stdout or "{}")
        for h in data.get("LSHandlers", []):
            if h.get("LSHandlerURLScheme") == "http":
                return (h.get("LSHandlerRoleAll") or "").lower()
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as e:
        _log(f"default browser lookup failed: {e}")
    return "com.apple.safari"


def _chrome_binary():
    return next((p for p in _CHROME_PATHS if os.path.exists(p)), None)


def _open_url_default(url: str) -> None:
    """Open a URL in the user's real default browser, foregrounded. When Chrome
    is the default we launch its binary directly so the page lands in the
    user's normal profile window; otherwise `open` is fine."""
    if not _DARWIN:
        import webbrowser   # lazy: only the non-macOS fallback needs it
        webbrowser.open(url)
        return
    binary = _chrome_binary()
    if binary and "chrome" in _default_browser_bundle():
        try:
            subprocess.Popen([binary, url],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.Popen(["open", "-a", "Google Chrome"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except (OSError, subprocess.SubprocessError) as e:
            _log(f"chrome launch failed, falling back to open: {e}")
    subprocess.Popen(["/usr/bin/open", url],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _run_open(args: list) -> bool:
    """Run `open ...`; False (never raises) if it is missing, hangs or fails."""
    try:
        return subprocess.run(args, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"{' '.join(args[:2])} failed: {e}")
        return False


def _reveal_default(path: str) -> bool:
    if not _DARWIN:
        return False
    return _run_open(["open", "-R", path])


def _open_folder_default(path: str) -> bool:
    if not _DARWIN:
        return False
    return _run_open(["open", path])


def _copy_text_default(text: str) -> bool:
    if not _DARWIN:
        return False
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=5, check=True)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        _log(f"pbcopy failed: {e}")
        return False


# At-rest sealing ------------------------------------------------------------ #
# Android installs seal/unseal backed by an Android Keystore AES-GCM key
# (NativeBridge.seal/unseal), so session.json and secrets.json hold ciphertext
# that is useless off the device. Elsewhere (no hook) data is stored as before:
# macOS keeps the inbox password in the Keychain and the files are 0600.
SEALED_KEY = "sealed"


def _seal_default(text: str):
    return None          # no at-rest key on this platform: store as-is


def _unseal_default(blob: str):
    return None


def seal_json(obj) -> str:
    """Serialise `obj` for a file at rest: {"sealed": "<blob>"} when a sealing
    hook is installed (and works), else the plain JSON."""
    raw = json.dumps(obj)
    try:
        blob = _impl["seal"](raw)
    except Exception as e:  # noqa: BLE001 — a broken hook must not lose the data
        _log(f"seal failed: {type(e).__name__}")
        blob = None
    if blob:
        return json.dumps({SEALED_KEY: str(blob)})
    return raw


def unseal_json(data):
    """Inverse of seal_json for an already-parsed file. Returns (obj, was_sealed);
    obj is None when a sealed blob can't be opened (wrong device / tampered)."""
    if isinstance(data, dict) and set(data) == {SEALED_KEY} and isinstance(data[SEALED_KEY], str):
        try:
            raw = _impl["unseal"](data[SEALED_KEY])
        except Exception as e:  # noqa: BLE001
            _log(f"unseal failed: {type(e).__name__}")
            raw = None
        if not raw:
            return None, True
        try:
            return json.loads(str(raw)), True
        except ValueError:
            return None, True
    return data, False


def sealing_available() -> bool:
    return _impl["seal"] is not _seal_default


# File-based secret store (non-macOS fallback) ------------------------------ #
_SECRETS_LOCK = threading.Lock()
_secrets_migrated = False


def _secrets_path() -> str:
    return os.path.join(support_dir(), "secrets.json")


def _secrets_load() -> dict:
    try:
        with open(_secrets_path(), encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    d, was_sealed = unseal_json(d)
    if not isinstance(d, dict):
        return {}
    global _secrets_migrated
    if not was_sealed and d and sealing_available() and not _secrets_migrated:
        _secrets_migrated = True     # once per process, even if sealing fails
        _secrets_save(d)             # migrate a plaintext store to the sealed form
    return d


def _secrets_save(d: dict) -> bool:
    path = _secrets_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(seal_json(d))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError) as e:
        _log(f"secrets write failed: {e}")
        try:   # don't leave a half-written secrets file behind
            os.unlink(tmp)
        except OSError:
            pass
        return False


def _secret_get_default(account: str) -> str:
    if not account:
        return ""
    if _DARWIN:
        try:
            r = subprocess.run(["security", "find-generic-password", "-a", account,
                                "-s", KEYCHAIN_SERVICE, "-w"],
                               capture_output=True, text=True, timeout=10)
            return r.stdout.rstrip("\n") if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""
    with _SECRETS_LOCK:
        v = _secrets_load().get(account, "")
    return v if isinstance(v, str) else ""


def _security_quote(arg: str) -> str:
    """Quote one argument for `security -i`'s line parser (double quotes,
    backslash escapes). Raises ValueError for characters that would end the
    command line early (newline / CR / NUL) — a value carrying one could
    otherwise smuggle a second keychain command onto the next line."""
    if any(c in arg for c in "\n\r\0"):
        raise ValueError("control character in keychain argument")
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _secret_set_default(account: str, password: str) -> bool:
    if _DARWIN:
        # Never put the password on argv (`security ... -w <pw>` is visible to
        # every local process via ps). Instead run `security -i` and send the
        # command on stdin, with the password hex-encoded (-X) so no quoting
        # of its content is needed at all. security -i exits with the
        # command's status, so the return code check is unchanged.
        try:
            # (-X needs at least one byte; an empty password has nothing to hide.)
            pw_arg = ("-X " + password.encode("utf-8").hex()) if password else '-w ""'
            cmd = "add-generic-password -U -a %s -s %s %s\n" % (
                _security_quote(account), _security_quote(KEYCHAIN_SERVICE), pw_arg)
            r = subprocess.run(["security", "-i"], input=cmd,
                               capture_output=True, text=True, timeout=10)
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError, ValueError,
                AttributeError, UnicodeError):
            return False
    with _SECRETS_LOCK:
        d = _secrets_load()
        d[account] = password
        return _secrets_save(d)


def _secret_delete_default(account: str) -> None:
    if _DARWIN:
        try:
            subprocess.run(["security", "delete-generic-password", "-a", account,
                            "-s", KEYCHAIN_SERVICE], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        return
    with _SECRETS_LOCK:
        d = _secrets_load()
        if account in d:
            del d[account]
            _secrets_save(d)


def _media_scan_default(path: str) -> None:
    """Tell the OS media library about a new file (no-op on macOS)."""
    return None


_DEFAULTS = {
    "media_scan": _media_scan_default,
    "open_url": _open_url_default,
    "reveal": _reveal_default,
    "open_folder": _open_folder_default,
    "copy_text": _copy_text_default,
    "secret_get": _secret_get_default,
    "secret_set": _secret_set_default,
    "secret_delete": _secret_delete_default,
    "seal": _seal_default,
    "unseal": _unseal_default,
}
_impl = dict(_DEFAULTS)


def install(**overrides) -> None:
    """Replace hook implementations (Android calls this at startup). A value of
    None restores the default."""
    for name, fn in overrides.items():
        if name not in _DEFAULTS:
            raise TypeError(f"unknown hook: {name}")
        if fn is not None and not callable(fn):
            raise TypeError(f"hook {name} must be callable")
        _impl[name] = fn if fn is not None else _DEFAULTS[name]


# --------------------------------------------------------------------------- #
# Public API (always dispatches through the current implementation)
# --------------------------------------------------------------------------- #
def media_scan(path: str) -> None:
    """Index a finished download (a file, or every file in a folder) so music /
    DJ apps see it. Never raises."""
    try:
        if os.path.isdir(path):
            for root, _dirs, files in os.walk(path):
                for n in files:
                    _impl["media_scan"](os.path.join(root, n))
        elif os.path.exists(path):
            _impl["media_scan"](path)
    except Exception:  # noqa: BLE001 — indexing is best-effort
        pass


def open_url(url: str) -> None:
    _impl["open_url"](url)


def reveal(path: str) -> bool:
    return bool(_impl["reveal"](path))


def open_folder(path: str) -> bool:
    return bool(_impl["open_folder"](path))


def copy_text(text: str) -> bool:
    return bool(_impl["copy_text"](text))


def secret_get(account: str) -> str:
    return _impl["secret_get"](account) or ""


def secret_set(account: str, password: str) -> bool:
    return bool(_impl["secret_set"](account, password))


def secret_delete(account: str) -> None:
    _impl["secret_delete"](account)
