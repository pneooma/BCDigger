# Local API secret: the contract between the Python backend and the Android shell

## Why
`127.0.0.1:<port>` can be reached by every app on the phone and every page open
in the phone's browser. Before this change, a local app (which sends no Origin
header) could read the identity, the download/inbox settings and the library,
and could trigger logout, likes (written to the Bandcamp wishlist), follows,
downloads, `/api/open`, `/api/copy` and `/api/shutdown`.

## Server side (implemented in backend/app/server.py)
- At import, the server makes a per-launch secret: `server.API_TOKEN`
  (`secrets.token_urlsafe(32)`).
- Every `/api/*` request except `/api/cart/bandcamp/page` must carry it, either as
  - the cookie `bcd_k=<token>` (HttpOnly, SameSite=Strict, Path=/), or
  - the header `X-BCD-Token: <token>`.
  Without it the server answers `401 {"ok":false,"error":"unauthorized","reauth":true}`
  and closes the connection.
- POST requests must also send `Content-Type: application/json` (415 otherwise).
  The existing Host check (421) and Origin/Sec-Fetch checks (403) still apply.
- Bootstrap URL: `GET /?k=<token>` sets the cookie and answers `303` to `/`.
  A wrong `k` gets 403. `?k=` and `?t=` values are masked in the request log.
- Two modes:
  - **Legacy** (the default; used on desktop and by today's Android shell):
    `GET /` (or `/index.html`) sets the cookie when the load is direct or
    same-origin (`Sec-Fetch-Site` missing, `none` or `same-origin`, and no
    foreign Origin). This blocks browser pages (CSRF, DNS rebinding), but
    **another local app can still GET / and get the cookie**.
  - **Strict**: `GET /` never sets the cookie. It is switched on by
    `server.web_token()` / `android_entry.web_token()` / `android_entry.web_cookie()`,
    or by the env var `BCD_TOKEN_STRICT=1`.
- UI (app.js): on a `401` that has `reauth`, `jfetch` runs `fetch('/')` once and
  retries the call. In legacy mode this gets the cookie back after a sign-out
  wipes the WebView's cookies. In strict mode the retry fails unless the shell
  has already put the cookie back.

## Python entry points for the shell (backend/app/android_entry.py)
- `web_token() -> str`: returns the token and **switches the server to strict mode**.
- `web_cookie() -> str`: returns `"bcd_k=<token>; Path=/; HttpOnly; SameSite=Strict"`
  (also switches to strict mode).
  (`bcd_android.py` needs thin wrappers that forward these, for example
  `def web_cookie(): return android_entry.web_cookie()`.)

## What the Android shell must do (Kotlin, owned by the Android auditor)
1. After `start()` returns the port, and **before** `web.loadUrl(home)` in
   `MainActivity.loadHome`:
   ```kotlin
   val ck = NativeBridge.py().callAttr("web_cookie").toString()
   CookieManager.getInstance().setCookie("http://127.0.0.1:$port", ck)
   CookieManager.getInstance().flush()
   web.loadUrl(home)
   ```
   Alternative with no cookie call: `web.loadUrl("$home?k=" + token)`. The server
   sets the cookie and redirects to `/`, so the token does not stay in history.
   `isLocal()` accepts both URLs.
2. **After every `removeAllCookies`** (`NativeBridge.logoutNative`), set the
   cookie again. Use `removeAllCookies { CookieManager.getInstance().setCookie(origin, ck) }`,
   because the removal is asynchronous. Otherwise every API call after a
   sign-out returns 401 until the app restarts.
3. Once the shell calls `web_cookie()`/`web_token()`, the readiness `ping()` on
   `/` still works (200, just without a cookie).
4. Never log the token, and never pass it to another app (intents, share sheet,
   clipboard).
5. Optionally, make the cart helper / any `NativeBridge.openUrl` refuse
   `http://127.0.0.1` URLs other than `/api/cart/bandcamp/page`.

If the shell does nothing, the app keeps working in legacy mode: browser
attacks are blocked, but other local apps can still get the cookie (finding F1
stays partly OPEN).

## Desktop (macOS pywebview / `python3 server.py`)
No change needed: legacy mode. Per-user processes on macOS can read config.json
anyway. pywebview's `clear_cookies()` on logout is covered by the UI's reauth retry.
