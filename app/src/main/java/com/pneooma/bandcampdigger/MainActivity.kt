package com.pneooma.bandcampdigger

import android.Manifest
import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Message
import android.os.SystemClock
import android.util.Log
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.ViewTreeObserver
import android.view.WindowManager
import android.webkit.*
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.WebSettingsCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : ComponentActivity() {
    private lateinit var root: FrameLayout
    private lateinit var web: WebView
    private lateinit var bridge: JsBridge
    private lateinit var overlay: LinearLayout
    private lateinit var status: TextView
    private lateinit var spinner: ProgressBar
    private lateinit var retry: Button
    private var safe = intArrayOf(0, 0, 0, 0) // css px: top, right, bottom, left
    @Volatile private var alive = true
    /** Bumped on every (re)start of the readiness poll so an older poller stops. */
    @Volatile private var bootGen = 0
    private var port = BackendService.DEFAULT_PORT
    private val home get() = "http://127.0.0.1:$port/"
    private val origin get() = "http://127.0.0.1:$port"
    private var shimOrigin: String? = null
    private var mainFrameFailed = false
    /** Our page finished loading in the main frame (gates C2 lifecycle calls). */
    private var pageLoaded = false
    /** Holds the system splash screen until the UI is up (or SPLASH_MAX_MS). */
    private var keepSplash = true
    private val notifPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    private fun isLocal(u: Uri?) = u != null && u.scheme == "http" && u.host == "127.0.0.1" && u.port == port
    private fun isLocal(url: String?) = url != null && isLocal(Uri.parse(url))

    @SuppressLint("SetJavaScriptEnabled", "JavascriptInterface")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Cold start: get the backend going before building any views. Python itself
        // was already warmed on a background thread by BcdApp.
        current = java.lang.ref.WeakReference(this)
        val serviceStarted = startService()
        holdSplash()
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = false; isAppearanceLightNavigationBars = false
        }
        @Suppress("DEPRECATION") run {
            window.statusBarColor = Color.TRANSPARENT
            window.navigationBarColor = Color.TRANSPARENT
        }

        val bg = getColor(R.color.bcd_bg)
        root = FrameLayout(this).apply { setBackgroundColor(bg) }
        web = WebView(this).apply {
            setBackgroundColor(bg)
            // Background playback: the page (and its <audio>) lives in the WebView's
            // renderer process. By default its priority drops when the app isn't
            // visible, so under memory pressure it's the first thing killed — music
            // stops. Keep it as important as our (foreground-service) process.
            setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, false)
        }
        root.addView(web, ViewGroup.LayoutParams(-1, -1))
        root.addView(buildOverlay(bg), ViewGroup.LayoutParams(-1, -1))
        setContentView(root)

        ViewCompat.setOnApplyWindowInsetsListener(root) { v, ins ->
            val bars = ins.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            val ime = ins.getInsets(WindowInsetsCompat.Type.ime())
            // Keep the page clear of the status bar (clock/battery), camera cutout and
            // gesture bar natively — so the web UI never draws under them, whatever its
            // CSS does. The page then sees zero insets (--safe-* = 0, no double padding).
            v.setPadding(bars.left, bars.top, bars.right, maxOf(bars.bottom, ime.bottom))
            safe = intArrayOf(0, 0, 0, 0)
            pushInsets()
            // Consumed here: don't let the WebView also report them as env(safe-area-*).
            WindowInsetsCompat.CONSUMED
        }

        val s = web.settings
        s.javaScriptEnabled = true
        s.domStorageEnabled = true
        s.cacheMode = WebSettings.LOAD_DEFAULT // the backend sends cache headers for static assets
        s.mediaPlaybackRequiresUserGesture = false
        s.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
        s.allowFileAccess = false
        s.allowContentAccess = false
        s.setSupportMultipleWindows(true)
        s.javaScriptCanOpenWindowsAutomatically = true
        s.setGeolocationEnabled(false)
        // Rendering stays on the hardware-accelerated path (on by default for the app);
        // no extra LAYER_TYPE_HARDWARE on the WebView, which would only add an
        // offscreen copy of every frame. Pre-rastering is toggled in onStart/onStop.

        bridge = JsBridge(this, web)
        web.addJavascriptInterface(bridge, "BcdNative")

        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                // Sub-frames load in place; only top-level navigations leave the app.
                if (!req.isForMainFrame) return false
                if (isLocal(req.url)) return false
                NativeBridge.openUrl(req.url.toString()); return true
            }
            override fun onPageStarted(view: WebView, url: String?, f: android.graphics.Bitmap?) {
                mainFrameFailed = false
                pageLoaded = false
                // A (re)load drops the page's player: nothing is loaded any more (C6).
                BackendService.setNowPlaying(null)
                bridge.trusted = isLocal(url)
                if (bridge.trusted && shimOrigin == null)
                    view.evaluateJavascript(JsBridge.SHIM, null)
            }
            override fun onPageFinished(view: WebView, url: String?) {
                pushInsets()
                if (isLocal(url) && !mainFrameFailed) {
                    pageLoaded = true
                    keepSplash = false
                    hideOverlay()
                    openFromIntent(intent)
                    askNotificationsOnce()
                }
            }
            override fun onReceivedError(view: WebView, req: WebResourceRequest, err: WebResourceError) {
                if (!req.isForMainFrame) return
                mainFrameFailed = true
                // Backend went away (crash / killed): offer to try again.
                showError("Lost connection to the backend.\n${err.description}")
            }
            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                // Default (false) kills the whole app. Rebuild the activity instead.
                Log.w(TAG, "WebView renderer gone (crash=${detail.didCrash()})")
                destroyWeb()
                if (!isFinishing) recreate()
                return true
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onCreateWindow(view: WebView, isDialog: Boolean, isUserGesture: Boolean, resultMsg: Message): Boolean {
                // window.open / target=_blank: hand the URL to the browser, never show it in-app.
                val tmp = WebView(this@MainActivity)
                tmp.webViewClient = object : WebViewClient() {
                    private var handled = false
                    private fun hand(v: WebView, url: String) {
                        if (handled) return; handled = true
                        NativeBridge.openUrl(url)
                        v.post { v.stopLoading(); v.destroy() }
                    }
                    override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest): Boolean {
                        hand(v, r.url.toString()); return true
                    }
                    override fun onPageStarted(v: WebView, url: String?, f: android.graphics.Bitmap?) {
                        if (url != null && url != "about:blank") hand(v, url)
                    }
                }
                (resultMsg.obj as WebView.WebViewTransport).webView = tmp
                resultMsg.sendToTarget(); return true
            }
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (overlay.visibility == View.VISIBLE) { moveTaskToBack(true); return }
                // Let the web UI close its dialogs / sheets / in-app history first.
                web.evaluateJavascript("(function(){try{return !!(window.__bcdBack&&window.__bcdBack())}catch(e){return false}})()") { r ->
                    if (r == "true") return@evaluateJavascript
                    if (web.canGoBack()) web.goBack() else moveTaskToBack(true)
                }
            }
        })

        // Re-launch from Recents re-delivers the original intent: don't re-open the Fan Feed.
        if (intent.flags and Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY != 0) intent.removeExtra("open")

        showStarting()
        if (serviceStarted) waitForServerThenLoad() else showError(serviceError ?: "")
    }

    /** Keep the system splash (icon on the app background) up while the backend boots,
     *  for at most SPLASH_MAX_MS; after that the in-app "starting…" overlay takes over.
     *  The splash then fades out instead of cutting. */
    private fun holdSplash() {
        val t0 = SystemClock.uptimeMillis()
        val content = findViewById<View>(android.R.id.content)
        content.viewTreeObserver.addOnPreDrawListener(object : ViewTreeObserver.OnPreDrawListener {
            override fun onPreDraw(): Boolean {
                if (keepSplash && alive && SystemClock.uptimeMillis() - t0 < SPLASH_MAX_MS) return false
                content.viewTreeObserver.removeOnPreDrawListener(this)
                return true
            }
        })
        splashScreen.setOnExitAnimationListener { v ->
            v.animate().alpha(0f).setDuration(FADE_MS).withEndAction { v.remove() }.start()
        }
    }

    /** POST_NOTIFICATIONS (Android 13+): asked once, after the UI is up, never again. */
    private fun askNotificationsOnce() {
        if (Build.VERSION.SDK_INT < 33) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) return
        val prefs = getSharedPreferences("bcd_shell", MODE_PRIVATE)
        if (prefs.getBoolean("asked_notifications", false)) return
        prefs.edit().putBoolean("asked_notifications", true).apply()
        notifPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
    }

    private fun hideOverlay() {
        if (overlay.visibility != View.VISIBLE) return
        overlay.animate().cancel()
        overlay.animate().alpha(0f).setDuration(FADE_MS).withEndAction {
            overlay.visibility = View.GONE; overlay.alpha = 1f
        }.start()
    }

    override fun onStart() {
        super.onStart()
        BackendService.setUiVisible(true)
        if (!webDestroyed) {
            if (WebViewFeature.isFeatureSupported(WebViewFeature.OFF_SCREEN_PRERASTER))
                WebSettingsCompat.setOffscreenPreRaster(web.settings, true)
            lifecycleToPage("foreground")
        }
    }

    override fun onStop() {
        // Deliberately no web.onPause()/pauseTimers(): audio must keep playing in the
        // background. The page pauses its own timers on 'background' (C2).
        if (!webDestroyed) {
            lifecycleToPage("background")
            if (WebViewFeature.isFeatureSupported(WebViewFeature.OFF_SCREEN_PRERASTER))
                WebSettingsCompat.setOffscreenPreRaster(web.settings, false)
        }
        BackendService.setUiVisible(false)
        super.onStop()
    }

    /** C2: tell the page whether the app is visible (only once our page is loaded). */
    private fun lifecycleToPage(state: String) {
        if (!pageLoaded || !bridge.trusted) return
        web.evaluateJavascript("window.__bcdLifecycle && window.__bcdLifecycle('$state')", null)
    }

    private fun buildOverlay(bg: Int): View {
        val fg = Color.parseColor("#9aa3b2")
        overlay = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL; gravity = Gravity.CENTER; setBackgroundColor(bg)
            isClickable = true // swallow touches meant for the WebView underneath
        }
        val title = TextView(this).apply {
            text = getString(R.string.app_name); setTextColor(Color.WHITE); textSize = 20f; gravity = Gravity.CENTER
        }
        status = TextView(this).apply { setTextColor(fg); textSize = 15f; gravity = Gravity.CENTER; setPadding(48, 24, 48, 24) }
        spinner = ProgressBar(this).apply { isIndeterminate = true }
        retry = Button(this).apply {
            text = "Retry"; visibility = View.GONE
            setOnClickListener { startBackend() }
        }
        val wrap = ViewGroup.LayoutParams.WRAP_CONTENT
        overlay.addView(title, LinearLayout.LayoutParams(wrap, wrap))
        overlay.addView(status, LinearLayout.LayoutParams(wrap, wrap))
        overlay.addView(spinner, LinearLayout.LayoutParams(wrap, wrap))
        overlay.addView(retry, LinearLayout.LayoutParams(wrap, wrap))
        return overlay
    }

    private fun showStarting() {
        overlay.animate().cancel(); overlay.alpha = 1f
        overlay.visibility = View.VISIBLE
        status.text = "starting…"
        spinner.visibility = View.VISIBLE
        retry.visibility = View.GONE
    }

    private fun showError(msg: String) {
        if (!alive) return
        keepSplash = false
        overlay.animate().cancel(); overlay.alpha = 1f
        overlay.visibility = View.VISIBLE
        status.text = msg
        spinner.visibility = View.GONE
        retry.visibility = View.VISIBLE
    }

    /** Retry: (re)start the backend service and load the UI once it answers. */
    private fun startBackend() {
        showStarting()
        if (startService()) waitForServerThenLoad()
    }

    /** A plain started service: it promotes itself to the foreground only while
     *  something plays or downloads (see BackendService). We're visible here, so
     *  background-start limits don't apply. Error UI is deferred until views exist. */
    private var serviceError: String? = null
    private fun startService(): Boolean {
        if (BackendService.port == 0) BackendService.error = null
        return try {
            startService(Intent(this, BackendService::class.java)); serviceError = null; true
        } catch (e: Exception) {
            Log.e(TAG, "couldn't start backend service", e)
            serviceError = "Couldn't start the backend service.\n${e.message ?: ""}"
            if (::overlay.isInitialized) showError(serviceError!!)
            false
        }
    }

    // A notification tap (e.g. Fan Feed) asks the page to open that view.
    private var pendingOpen: String? = null
    private fun openFromIntent(i: Intent?) {
        val what = i?.getStringExtra("open") ?: pendingOpen ?: return
        i?.removeExtra("open"); pendingOpen = null
        web.evaluateJavascript("setTimeout(function(){window.__bcdOpen&&window.__bcdOpen(${org.json.JSONObject.quote(what)})},600)", null)
    }
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent); setIntent(intent)
        if (isLocal(web.url) && overlay.visibility != View.VISIBLE) openFromIntent(intent)
        else intent.getStringExtra("open")?.let { pendingOpen = it }
    }

    private fun pushInsets() {
        val js = "(function(){var r=document.documentElement;if(!r)return;" +
            "r.style.setProperty('--safe-top','${safe[0]}px');r.style.setProperty('--safe-right','${safe[1]}px');" +
            "r.style.setProperty('--safe-bottom','${safe[2]}px');r.style.setProperty('--safe-left','${safe[3]}px');})()"
        web.evaluateJavascript(js, null)
    }

    private fun waitForServerThenLoad() {
        val gen = ++bootGen
        val t0 = SystemClock.elapsedRealtime()
        Thread({
            fun current() = alive && gen == bootGen
            while (current()) {
                BackendService.error?.let { e ->
                    runOnUiThread { if (current()) showError("The backend failed to start.\n$e") }
                    return@Thread
                }
                if (SystemClock.elapsedRealtime() - t0 > BOOT_TIMEOUT_MS) {
                    runOnUiThread { if (current()) showError("The backend is taking too long to start.") }
                    return@Thread
                }
                // Only poll the port our own service reports, so we never load some
                // other app's server that happens to sit on 8777.
                val p = BackendService.port
                if (p > 0 && ping(p)) {
                    runOnUiThread { if (current()) loadHome(p) }
                    return@Thread
                }
                try { Thread.sleep(200) } catch (_: InterruptedException) { return@Thread }
            }
        }, "bcd-wait-backend").start()
    }

    private fun ping(p: Int): Boolean = try {
        val c = URL("http://127.0.0.1:$p/").openConnection() as HttpURLConnection
        c.connectTimeout = 500; c.readTimeout = 1500; c.useCaches = false
        try { c.responseCode in 200..399 } finally { c.disconnect() }
    } catch (_: Exception) { false }

    private fun loadHome(p: Int) {
        port = p
        // The bridge shim (window.pywebview.api) only goes to our own origin.
        if (shimOrigin != origin && WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            WebViewCompat.addDocumentStartJavaScript(web, JsBridge.SHIM, setOf(origin))
            shimOrigin = origin
        }
        // The local API only answers requests carrying this launch's secret; hand it to
        // OUR WebView as a cookie (never to other apps) before the first page load.
        NativeBridge.installWebToken(origin)
        web.loadUrl(home)
    }

    override fun onDestroy() {
        alive = false
        bootGen++ // stop a readiness poller still holding this activity
        // The WebView (and any audio in it) dies with us.
        BackendService.setPlaying(false, immediate = true)
        BackendService.setNowPlaying(null)
        if (current?.get() === this) current = null
        if (::overlay.isInitialized) overlay.animate().cancel()
        destroyWeb()
        super.onDestroy()
    }

    /** C6: forward a media-notification action to the page. False if there is no
     *  page to receive it (the caller then just keeps its own state). */
    private fun sendMedia(action: String, arg: Long?): Boolean {
        if (!alive || webDestroyed || !pageLoaded || !bridge.trusted) return false
        val js = "window.__bcdMedia && window.__bcdMedia(${org.json.JSONObject.quote(action)}, ${arg ?: "null"})"
        return try { web.evaluateJavascript(js, null); true } catch (e: Exception) { false }
    }

    private var webDestroyed = false
    private fun destroyWeb() {
        if (webDestroyed) return
        webDestroyed = true
        bridge.trusted = false
        (web.parent as? ViewGroup)?.removeView(web)
        web.destroy()
    }

    companion object {
        private const val TAG = "BcdMain"
        private var current: java.lang.ref.WeakReference<MainActivity>? = null

        /** Main thread. Delivers window.__bcdMedia(action, arg) if our page is up. */
        fun dispatchMedia(action: String, arg: Long?): Boolean = current?.get()?.sendMedia(action, arg) ?: false

        /** First launch unpacks the Python app, which can take a while on slow phones. */
        private const val BOOT_TIMEOUT_MS = 90_000L
        private const val SPLASH_MAX_MS = 1_500L
        private const val FADE_MS = 220L
    }
}
