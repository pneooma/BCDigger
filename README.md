# Bandcamp Digger — Android

Standalone Android app. A Kotlin shell (WebView) runs the Python backend on the
device through Chaquopy; the UI is the same web app the Mac version uses, served
from `http://127.0.0.1:8777`. No Mac app needed.

## Features

- **Free Finds**: free / name-your-price dance releases by genre pack (several
  packs at once). It never runs dry: once the free-tag lanes are used up it pages
  the plain genre tags newest-first, back in time. Releases you already saw or
  played are skipped, and pages show up as soon as each one loads.
- **Discovery**: For You (seeded by your likes and playlists, with a "why" for
  each pick), My Feed (new releases from artists you follow), the fan feed,
  supporters and fan collections, supporter radio, and search across artists,
  releases, tracks, fans and tags.
- **One release row everywhere**: type badge, year, genre tags, price, length and
  a drop-down tracklist.
- **Per-track likes**: a like goes to the Bandcamp wishlist, a playlist, or both.
  The like card also offers an HQ (free / NYP) or LQ (128 kbps) download and
  Add to cart. "Not for me" hides an artist everywhere, with Undo.
- **Follow** artists and labels from their pages or discographies, sorted into
  folders. An artist can be in several folders.
- **Carts**: several in-app carts. **Buy on Bandcamp** fills your real Bandcamp
  cart inside the app (`BandcampCartActivity`) for checkout.
- **Playback**: a background media notification and lock-screen controls (Prev ·
  Like · Play/Pause · Not for me · Next), with the track's waveform drawn under
  the seek bar.
- **Downloads**: free / $0 NYP releases are downloaded automatically (the email
  link is read over IMAP) into `Download/BandcampDigger downloads`.

## Layout

```
app/                         Android module (Kotlin + Chaquopy)
  src/main/java/…/           MainActivity, LoginActivity, BandcampCartActivity,
                             BackendService (foreground service + MediaPlayback /
                             WaveArt notification), JsBridge, NativeBridge, BcdApp
  src/main/python/           bcd_android.py — Android bootstrap (paths, hooks, starts the server)
backend/                     Python backend + web UI (packaged into the APK at build time)
  bandcamp_bot.py            discover API, shared rate limiter, page parsing
  app/                       server.py (HTTP + JSON API), api.py, feed.py, dig.py,
                             freefinds.py, bccart.py, downloader.py, store.py,
                             account.py, platform_hooks.py, android_entry.py + web/
  tests/                     offline unit tests (see backend/tests/README.md)
```

`app/build.gradle.kts` syncs `backend/` into `app/build/generated/bcd-python`
before every build, so edit the backend in place.

## Requirements

- JDK 17 (`gradle.properties` → `org.gradle.java.home`)
- Android SDK (`local.properties` → `sdk.dir`)
- Python 3.12 on the build machine (`buildPython` in `app/build.gradle.kts`)

## Build & install

```bash
./gradlew :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n com.pneooma.bandcampdigger/.MainActivity
```

Wireless ADB: `adb connect $(adb mdns services | awk '/tls-connect/{print $3; exit}')`

Release builds use R8. `app/proguard-rules.pro` keeps the `@JavascriptInterface`
methods and `NativeBridge`, which Python calls by name.

## Backend on the desktop (UI work in a browser)

```bash
cd backend
python3 app/server.py --no-open          # http://127.0.0.1:8777
python3 -m unittest discover tests        # 344 offline tests, standard library only
```

Use `BCD_SUPPORT_DIR=/tmp/x BCD_DOWNLOAD_DIR=/tmp/y` to keep a manual run away
from your real data (the test suite does this on its own). The phone layout
starts below 760 px width.

Talk to the backend on the phone: `adb forward tcp:18777 tcp:8777`.
