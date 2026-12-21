# Bandcamp Digger — Android

Standalone Android app. A Kotlin shell (WebView) runs the Python backend on the
device through Chaquopy; the UI is the same web app the Mac version uses, served
from `http://127.0.0.1:8777`. No Mac app needed.

## Layout

```
app/                         Android module (Kotlin + Chaquopy)
  src/main/java/…/           MainActivity, LoginActivity, BackendService, JsBridge, NativeBridge
  src/main/python/           bcd_android.py — Android bootstrap (paths, hooks, starts the server)
backend/                     Python backend + web UI (packaged into the APK at build time)
  bandcamp_bot.py
  app/                       server.py, api.py, downloader.py, platform_hooks.py, … + web/
  tests/                     offline unit tests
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

## Backend on the desktop (UI work in a browser)

```bash
cd backend
python3 app/server.py --no-open          # http://127.0.0.1:8777
python3 -m unittest discover tests        # offline tests
```

Use `BCD_SUPPORT_DIR=/tmp/x BCD_DOWNLOAD_DIR=/tmp/y` to keep test runs away
from your real data. Phone layout kicks in below 760 px width.

Talk to the backend on the phone: `adb forward tcp:18777 tcp:8777`.
