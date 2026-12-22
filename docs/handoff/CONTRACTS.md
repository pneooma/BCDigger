# Cross-layer contracts (round 2) — all agents must implement exactly this

## C1. Playback state: JS -> native
- JS calls `window.BcdNative.setPlaying(true|false)` whenever the <audio> element starts playing
  (event 'playing') or stops (events 'pause', 'ended', 'error', 'emptied').
- Always guard: `if (window.BcdNative && typeof window.BcdNative.setPlaying === 'function')`.
- Dedupe on the JS side: only call when the boolean actually changes.

## C2. App lifecycle: native -> JS
- Kotlin calls `window.__bcdLifecycle && window.__bcdLifecycle('background')` in Activity.onStop
  and `... ('foreground')` in onStart (via evaluateJavascript, only once the page is loaded).
- JS ALSO listens to `document.visibilitychange` (works in desktop browsers); both feed the
  same internal handler, which must be idempotent.
- In background, JS pauses periodic timers (Fan Feed check, My Feed badge, download polling
  when no downloads are active, any other setInterval) and resumes them on foreground,
  running an immediate catch-up check if the interval elapsed while hidden.
  Audio playback must NOT be paused.

## C3. Downloads busy state: Python -> native
- `bcd_android.busy()` (Android agent writes it in app/src/main/python/bcd_android.py) returns a
  JSON string `{"downloading": bool}`. It reads the downloader's in-memory job state via a
  public, cheap, thread-safe accessor `downloader.active_count() -> int` (the backend-features
  agent adds this module-level function to backend/app/downloader.py; it returns the number of
  queued + running jobs, 0 when the downloader isn't initialised).

## C4. Interrupted search: server -> JS
- `bot.search_page(...)` keeps returning `(releases, next_cursor)` but, when the scan stops
  because of a network/HTTP error, it now raises nothing and instead returns the cursor to
  RETRY FROM (not None), and sets the error on a third channel: it returns a
  `SearchResult`-free design is required, so instead use: `search_page(..., errors=None)` —
  if the caller passes a list as `errors`, the error message string is appended to it.
- `/api/search` response, when interrupted: `{"ok": true, "count": N, "results": [...],
  "cursor": "<retry cursor>", "error": "<message>", "retry": true}`.
  When not interrupted, the response is unchanged (no "error"/"retry" keys).
- JS: when `d.retry` is true, do NOT mark the config exhausted; keep `cfg.cursor = d.cursor`;
  show an inline, unobtrusive "Couldn't load more — Retry" row/toast (retry re-runs the same
  load). Auto-fill loops (that keep fetching until N items) must stop on `d.retry` rather
  than spin.

# Round 3 contracts (C1–C4 above are implemented; keep them working)

## C5. Discovery seeded by likes & playlists: server -> JS
- `GET /api/smartfeed` gains optional params:
  - `seed=all` (default; current behaviour but now ALSO seeded by in-app likes and the tracks
    in the user's playlists, weighted appropriately), `seed=likes` (only liked tracks/releases
    as seeds), `seed=playlist&playlist=<playlist id as used by /api/playlists>`.
  - The seed params go into the cache key.
- Response shape is unchanged (`{"ok", "tracks":[...], "cached", ...}`); each track MAY carry
  a `why` string (short human reason, e.g. "Because you liked <Artist>" / "Fans of <Artist>
  in “<Playlist>” also bought this") — reuse the existing `why` field name if one exists.
- If a seed set is empty (no likes / empty playlist), return `{"ok": true, "tracks": [],
  "empty_reason": "<message>"}`.

## C6. Media notification (Mobile-Digger style): JS <-> native
- JS -> native: `BcdNative.setNowPlaying(jsonString)` where json is
  `{"title","artist","album","artUrl" (absolute https URL or ""),"durationMs","positionMs",
    "playing":bool,"liked":bool,"canNext":bool,"canPrev":bool}`.
  Call on: track change, play/pause, seek, like-state change, duration becoming known.
  NOT periodically (native extrapolates position while playing). Guard with typeof check.
  Keep calling `setPlaying` (C1) too — it drives the foreground-service type.
- native -> JS: `window.__bcdMedia(action, arg)` with action in
  'play' | 'pause' | 'toggle' | 'next' | 'prev' | 'seek' (arg = ms) | 'like' (toggle like
  on current track) | 'dislike' (same as the app's "Not for me" on the current release, then
  skip to next) | 'stop' (pause). Must be idempotent / safe when nothing is loaded.
- Native shows ONE notification: MediaStyle with MediaSession (artwork, title/artist,
  seek bar, buttons Prev · Like · Play/Pause · Dislike · Next, compact view Prev/PlayPause/Next),
  like/dislike also as session custom actions. When downloads are active it shows
  "Downloading N…" as subtext; when not playing but downloading, a plain downloading
  notification. Lock-screen and headset buttons route through the session.

# Round 5 contracts — multiple carts + buying a cart on Bandcamp

## C7. Multiple in-app carts: server <-> JS  (owner: carts agent)
- Server state `STATE["carts"] = [{"id": str, "name": str, "items": [item...], "created": int}]`.
  Migration: the old single `STATE["cart"]` (config key "cart") becomes the cart
  `{"id":"default","name":"Cart"}`; there is always at least one cart.
- Item shape is unchanged from today's cart items (url, title, artist, art_id, item_id,
  item_type, band_id, track, track_url, price, currency, nyp, release, key, added).
- `GET /api/cart` -> `{"ok":true, "carts":[...], "cart":[items of the first cart]}` ("cart" kept
  for compatibility).
- `POST /api/cart` actions (all return `{"ok":true,"carts":[...], ...}`):
  - `add` `{carts:[ids], items:[...]}` (also accepts legacy `cart:id` or none -> first cart)
  - `remove` / `bought` `{cart:id, key}`
  - `toggle` `{cart:id, items:[one item]}` -> removes it if that cart has the key, else adds;
    response adds `"in": bool`
  - `update` `{cart:id, key, ...}`; `clear` `{cart:id}`
  - `create` `{name, items?:[...]}` -> response adds `"id"`; `rename` `{cart:id, name}`;
    `delete` `{cart:id}` (deleting the last cart leaves an empty default cart)

## C8. Buy a cart on Bandcamp  (owner: bandcamp-checkout agent)
- JS entry point: the carts agent's UI "Buy on Bandcamp" button on a cart calls
  `buyCartOnBandcamp(cart)` where `cart` is the C7 cart object. The checkout agent does NOT
  edit app.js; the carts agent implements `buyCartOnBandcamp` as:
  1. if `window.BcdNative && typeof BcdNative.buyOnBandcamp==='function'`:
     `BcdNative.buyOnBandcamp(JSON.stringify({name: cart.name, items: cart.items}))` and
     toast "Opening your Bandcamp cart…";
  2. else `POST /api/cart/bandcamp {cart: cart.id}` -> `{ok, url, added, failed:[{title,error}]}`;
     open `url` with openExt(); toast how many were added / failed.
- The checkout agent implements the native method (Android) and the server endpoint, and
  decides HOW the items end up in the user's real Bandcamp cart (researched from Bandcamp's
  own page JS), so that after the call the user sees all items in Bandcamp's cart and can
  check out.
