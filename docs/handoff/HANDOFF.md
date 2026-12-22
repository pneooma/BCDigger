# Bandcamp Digger — handoff notes (Dec 2026)

Read this first, then `README.md`, `backend/app/web/DESIGN.md` and `backend/tests/README.md`.
All work lives on the git branch **`improvements-dec-2026`** (18 commits on top of `main`,
pushed to `origin`). `main` is the original import and has not been touched.

## 1. What the app is
An Android app (Pixel-class phone, minSdk 31, targetSdk 36) for digging Bandcamp:
- **Kotlin shell** (`app/src/main/java/com/pneooma/bandcampdigger/`): a WebView that shows the
  web UI, a foreground service, a MediaSession notification player, login and checkout
  WebViews.
- **Python backend on the phone** via Chaquopy: `backend/` is synced into the APK at build time
  (`app/build.gradle.kts`). `bcd_android.py` (in `app/src/main/python/`) boots it.
  `backend/app/server.py` serves the UI and a JSON API on `http://127.0.0.1:8777`.
- **Web UI**: `backend/app/web/` (`app.js` ~5.8k lines, `styles.css`, `index.html`, icons).
- The same backend also runs on macOS (desktop mode): `cd backend && python3 app/server.py --no-open`.

### Main features (all implemented and phone-tested)
Free Finds (free and name-your-price releases, never-ending: it digs back in time by
release date, never shows releases already listened to, keeps pools on disk for 12 h),
For You (seeded by likes and playlists, a "why" on every pick), My Feed, Fan Feed, Following
(discographies, folders, follow and unfollow), search (artists, tracks, albums, fans, tags),
multiple carts with "Buy on Bandcamp" (fills the real Bandcamp cart in an in-app WebView),
per-track likes with a Wishlist / Playlist / Both chooser (plus HQ/LQ download and cart),
"Not for me" = ban the artist everywhere (with Undo), downloads (free/NYP full quality, paid
releases as 128 kbps "[LQ]" previews, emailed-link inbox), media notification with waveform
art, background playback.

## 2. How to work on it (the user's preferences — important)
- **Test on the real phone, not in simulations.** The user said so explicitly. Build, install
  over wireless adb, drive the WebView through Chrome DevTools Protocol (see §4).
- **Before installing, check whether the app is playing music**
  (`adb shell dumpsys media_session | grep -A8 bandcampdigger`). If it is, **ask first**:
  installing restarts the app and stops the music. Never install over the user's listening
  without asking.
- **Undo every change to the user's real data after a test**: likes (they also write the
  Bandcamp wishlist), exclusions, carts, follows (a download auto-follows the artist in the
  app — remove those), "seen" marks, settings toggled (skim, filters, packs). Prefer opening
  pickers or chooser cards without confirming them.
- **Privacy**: don't keep screenshots that show other apps' notifications or the home screen;
  crop to the app. Never put the user's personal details in requests to outside services.
- **Commit to the branch and push** after each verified change (the user says "update git").
  Rebuild `BandcampDigger-3.2.1-test.apk` in the project root after changes (it's git-ignored;
  the user sends it to friends).
- **Answer style**: short, plain language, tell what was verified on the phone vs not.
- Parallel sub-agents worked well, but only with **strict file ownership** (two agents editing
  `app.js` at once once wiped a block). Give each agent disjoint files/functions and tell it to
  use small targeted edits.

## 3. Build, test, install
```bash
# backend tests (offline, temp data dir, no network): ~435 tests
cd backend && python3 -m unittest discover tests
node --check backend/app/web/app.js        # quick JS syntax check
./gradlew :app:assembleDebug               # JDK 17 + Android SDK (local.properties: sdk.dir)
adb devices                                 # wireless: adb connect $(adb mdns services | awk '/tls-connect/{print $3; exit}')
adb -s <serial> install -r app/build/outputs/apk/debug/app-debug.apk
adb -s <serial> shell am start -n com.pneooma.bandcampdigger/.MainActivity
cp app/build/outputs/apk/debug/app-debug.apk BandcampDigger-3.2.1-test.apk
```
Release builds: R8 on, `app/proguard-rules.pro` keeps the JS bridge and `NativeBridge`.
There's no release signing config yet (debug-signed APK is what the user shares).

## 4. Driving the app on the phone (test harness)
Debug builds expose the WebView to DevTools:
```bash
P=$(adb -s <serial> shell pidof com.pneooma.bandcampdigger)
adb -s <serial> forward tcp:9877 localabstract:webview_devtools_remote_$P
node docs/handoff/tools/phone-cdp.mjs "view.type"            # evaluate JS in the page
node docs/handoff/tools/phone-cdp.mjs @some-test.js          # or run a file (an async IIFE)
```
Useful page globals: `view`, `Q.list`, `PQ`, `audio`, `curTrack()`, `play(i)`,
`playFromRow(i)`, `navTo(fn)`, `openFreeFinds()`, `openForYou()`, `openFollowing()`,
`openCart()`, `doTextSearch(q)`, `jget(url)`, `jpost(url,body)`, `EXCL`, `CARTS`, `FF`,
`likeChooser(anchor,t)`, `cartPicker(anchor,o)`, `closeMenu()`.
- **Never use local port 9333 for your own headless Chrome** while a phone forward exists, or
  your browser automation can drive the real phone.
- Real taps: `adb shell input tap X Y` — CSS→screen: `x*devicePixelRatio`,
  `y*devicePixelRatio + top inset` (≈173 px on the user's Pixel; measure from a known element).
- `docs/handoff/tools/frame-timing-browse.js`: rAF frame-timing harness (jank per action).
- `docs/handoff/tools/demo-recorder.mjs` + `demo-postprocess.py`: the scripted demo video
  (scrcpy with audio, captions, tap rings, cuts). `DPR`/`OFF` constants are device-specific.
- **Bandcamp request meter**: `GET /api/debug/net?window=600` (needs the per-launch token,
  so call it from the page with `jget`). Shows requests by endpoint and by cause, limiter state,
  Free Finds caps. Last measured idle 3 min on Free Finds: 44 requests (was 118).

## 5. Architecture notes and contracts
- `docs/handoff/CONTRACTS.md`: JS ↔ native ↔ Python contracts (C1 setPlaying, C2 lifecycle,
  C3 downloads busy, C4 interrupted search, C5 smartfeed seeds, C6 media notification
  `setNowPlaying` / `__bcdMedia`, C7 carts, C8 Buy on Bandcamp).
- `docs/handoff/SECURITY-CONTRACT.md`: the per-launch API secret (HttpOnly cookie `bcd_k`,
  installed by the Kotlin shell into its own WebView; strict mode — other apps get 401).
- Kotlin hooks the page must keep stable: `window.__bcdBack`, `__bcdOpen`, `__bcdLifecycle`,
  `__bcdMedia`; bridge `BcdNative.*` (`setPlaying`, `setNowPlaying`, `buyOnBandcamp`, `share`,
  `notify`, …).
- Rate limiting: one shared limiter in `backend/bandcamp_bot.py` (2 req/s, background priority,
  per-minute/hour background budgets, 429/403 cool-downs). **Background/automatic work is
  capped; anything the user tapped must never come back empty** (Free Finds digs up to 40
  requests for a user's request when < 5 fresh releases are at hand, bounded by a hard
  per-pool ceiling).
- Persistent caches: `backend/app/netcache.py` (`netcache.sqlite` in the support dir): Free
  Finds pools 12 h, prices 3 days, tracklists ~1 h, feeds.
- Secrets at rest: `session.json` / `secrets.json` are sealed with an Android Keystore AES-GCM
  key (`NativeBridge.seal/unseal`). Installing an *older* build on top can't read them (user
  must sign in again).
- Artists' custom domains (e.g. `snazzytrax.com`) are allowed for **reading release pages**
  only (`bandcamp_bot.release_url_ok`, public addresses only); the session cookie only ever
  goes to https Bandcamp (`cookie_host_ok`).

## 6. UI conventions decided with the user
- One release row template everywhere (Free Finds layout): cover, title, artist · album ·
  N tracks · release length, badges (type, year, age), #genre tags, price badge (NYP / Free
  badge, never the words "name your price"), heart + ⋯, drop-down arrow.
- **Playing row (phone)**: title/artist in full, auto-shrunk to fit ≤ 2 lines; 2×3 button grid
  (Like | Not for me, Pause | Supporters, More | Add to playlist); price under the cover with
  length centred below; then the action-icon row (Skim, cart, download, playlist, artist,
  supporters, tag, share, copy, Bandcamp, ⓘ) spanning the full width; then the waveform with
  the bold tracklist arrow at its right end. The release's tracklist is **hidden by default**
  (one track plays); tapping the arrow opens it below, and then the waveform sits on the
  playing track's line inside it and the arrow moves to the end of the action row.
- After "Not for me", the next track plays and is scrolled into view with a pulse.
- Icon-only controls everywhere with ⓘ legends and long-press tips.
- Free Finds is the start page. Back-to-top button after ~3 screens.
- Notification player: MediaStyle, Prev · Like · Play/Pause · Not for me · Next, waveform drawn
  into the artwork under the system seek bar. **The system seek bar can't be hidden or styled;**
  the artwork scales with the card width while the bar sits at fixed px offsets (130 px from
  the left, 341 px from the right, 124.5 px below centre), so the picture is aligned for the
  full-width card (1008 px: no other apps' players in the carousel). The user chose this.

## 7. Open items / known limitations
- Notification waveform is off when other apps' players narrow the media card (unavoidable).
- Free Finds in genres the user has nearly exhausted (Tech House) is slow: discover is ~3 %
  free when digging back in time; each page can take 5–20 s.
- First play of a track downloads the mp3 twice (audio + waveform via `/api/stream_proxy`);
  replays use cached peaks.
- Sign-out path (token re-install after `removeAllCookies`) is covered by tests but was not
  exercised on the phone (it would sign the user out).
- Security leftovers: slow-loris style connection exhaustion by another local app; the JS
  bridge trusts all frames (none exist). See the audit notes in the git log (`1657f3f`).
- Release signing config and a Play-Store-ready build are not set up.
- The user's phone-specific notes (device serial, insets) are not in this repo; discover
  them with `adb devices` and a screenshot.
