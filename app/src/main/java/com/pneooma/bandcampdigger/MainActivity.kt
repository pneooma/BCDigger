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
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.*
import android.widget.FrameLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : ComponentActivity() {
    private lateinit var web: WebView
    private lateinit var splash: TextView
    private var safe = intArrayOf(0, 0, 0, 0) // css px: top, right, bottom, left
    @Volatile private var alive = true
    private val home = "http://127.0.0.1:8777/"

    @SuppressLint("SetJavaScriptEnabled", "JavascriptInterface")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = false; isAppearanceLightNavigationBars = false
        }
        window.statusBarColor = Color.TRANSPARENT
        window.navigationBarColor = Color.TRANSPARENT

        val bg = Color.parseColor("#0c0e12")
        val root = FrameLayout(this).apply { setBackgroundColor(bg) }
        web = WebView(this).apply { setBackgroundColor(bg) }
        splash = TextView(this).apply {
            text = "Bandcamp Digger\nstarting…"; setTextColor(Color.parseColor("#9aa3b2")); textSize = 18f
            gravity = Gravity.CENTER; setBackgroundColor(bg)
        }
        root.addView(web, ViewGroup.LayoutParams(-1, -1))
        root.addView(splash, ViewGroup.LayoutParams(-1, -1))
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
            ins
        }

        val s = web.settings
        s.javaScriptEnabled = true
        s.domStorageEnabled = true
        @Suppress("DEPRECATION") run { s.databaseEnabled = true }
        s.mediaPlaybackRequiresUserGesture = false
        s.mixedContentMode = WebSettings.MIXED_CONTENT_COMPATIBILITY_MODE
        s.allowFileAccess = false
        s.allowContentAccess = false
        s.setSupportMultipleWindows(true)
        s.javaScriptCanOpenWindowsAutomatically = true

        web.addJavascriptInterface(JsBridge(this, web), "BcdNative")
        if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            WebViewCompat.addDocumentStartJavaScript(web, JsBridge.SHIM, setOf("http://127.0.0.1:8777"))
        }

        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                val u = req.url
                if (u.host == "127.0.0.1" && u.port == 8777) return false
                NativeBridge.openUrl(u.toString()); return true
            }
            override fun onPageStarted(view: WebView, url: String?, f: android.graphics.Bitmap?) {
                if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT))
                    view.evaluateJavascript(JsBridge.SHIM, null)
            }
            override fun onPageFinished(view: WebView, url: String?) {
                pushInsets()
                if (url?.startsWith("http://127.0.0.1") == true) splash.visibility = View.GONE
                if (url?.startsWith("http://127.0.0.1") == true) openFromIntent(intent)
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onCreateWindow(view: WebView, isDialog: Boolean, isUserGesture: Boolean, resultMsg: Message): Boolean {
                val tmp = WebView(this@MainActivity)
                tmp.webViewClient = object : WebViewClient() {
                    override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest): Boolean {
                        NativeBridge.openUrl(r.url.toString()); v.destroy(); return true
                    }
                    override fun onPageStarted(v: WebView, url: String?, f: android.graphics.Bitmap?) {
                        if (url != null && url != "about:blank") { NativeBridge.openUrl(url); v.stopLoading() }
                    }
                }
                (resultMsg.obj as WebView.WebViewTransport).webView = tmp
                resultMsg.sendToTarget(); return true
            }
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                web.evaluateJavascript("(function(){try{return !!(window.__bcdBack&&window.__bcdBack())}catch(e){return false}})()") { r ->
                    if (r != "true") moveTaskToBack(true)
                }
            }
        })

        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)
            ActivityCompat.requestPermissions(this, arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)

        ContextCompat.startForegroundService(this, Intent(this, BackendService::class.java))
        waitForServerThenLoad()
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
        if (web.url?.startsWith("http://127.0.0.1") == true) openFromIntent(intent) else pendingOpen = intent.getStringExtra("open")
    }

    private fun pushInsets() {
        val js = "(function(){var r=document.documentElement;if(!r)return;" +
            "r.style.setProperty('--safe-top','${safe[0]}px');r.style.setProperty('--safe-right','${safe[1]}px');" +
            "r.style.setProperty('--safe-bottom','${safe[2]}px');r.style.setProperty('--safe-left','${safe[3]}px');})()"
        web.evaluateJavascript(js, null)
    }

    private fun waitForServerThenLoad() {
        Thread {
            while (alive) {
                try {
                    val c = URL(home).openConnection() as HttpURLConnection
                    c.connectTimeout = 400; c.readTimeout = 800
                    val ok = c.responseCode == 200; c.disconnect()
                    if (ok) { runOnUiThread { if (alive) web.loadUrl(home) }; return@Thread }
                } catch (_: Exception) {}
                Thread.sleep(150)
            }
        }.start()
    }

    // Deliberately no webView.onPause()/pauseTimers(): audio must keep playing in the background.
    override fun onDestroy() { alive = false; super.onDestroy() }
}
