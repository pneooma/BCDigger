package com.pneooma.bandcampdigger

import android.graphics.Color
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import androidx.activity.OnBackPressedCallback
import androidx.activity.ComponentActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat

class LoginActivity : ComponentActivity() {
    private lateinit var web: WebView
    private val handler = Handler(Looper.getMainLooper())
    private var checking = false
    private var done = false

    private val poll = object : Runnable {
        override fun run() {
            if (done) return
            val cookies = CookieManager.getInstance().getCookie("https://bandcamp.com") ?: ""
            if (!checking && cookies.contains("identity=")) {
                checking = true
                Thread {
                    val json = try { NativeBridge.pyJson("set_session", cookies) }
                    catch (e: Throwable) { "{\"logged_in\":false}" }
                    handler.post {
                        checking = false
                        if (loggedIn(json)) finishWith(json)
                    }
                }.start()
            }
            handler.postDelayed(this, 1500)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(Color.parseColor("#0c0e12")) }
        val bar = FrameLayout(this)
        val close = Button(this).apply { text = "Close"; setOnClickListener { closeChecked() } }
        bar.addView(close, FrameLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.END))
        web = WebView(this)
        root.addView(bar, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        root.addView(web, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
        setContentView(root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, ins ->
            val b = ins.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or WindowInsetsCompat.Type.ime())
            v.setPadding(b.left, b.top, b.right, b.bottom); ins
        }
        web.settings.apply {
            javaScriptEnabled = true; domStorageEnabled = true
            allowFileAccess = false; allowContentAccess = false
            setGeolocationEnabled(false)
            setSupportMultipleWindows(false)
        }
        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true)
        web.webViewClient = object : WebViewClient() {
            // The sign-in page stays on https Bandcamp: anything else (a link in
            // the footer, a help page, an odd scheme) opens in the user's browser,
            // so this chrome-less window can't be used to show some other site's
            // "Bandcamp" login form.
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                if (!req.isForMainFrame) return false
                if (BandcampCartActivity.isBandcamp(req.url.toString())) return false
                NativeBridge.openUrl(req.url.toString()); return true
            }
        }
        web.webChromeClient = WebChromeClient()
        web.loadUrl("https://bandcamp.com/login")
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() { if (web.canGoBack()) web.goBack() else closeChecked() }
        })
        handler.postDelayed(poll, 1500)
    }

    /** Close: if the user already signed in, hand that session over instead of "not signed in". */
    private fun closeChecked() {
        if (done) return
        val cookies = CookieManager.getInstance().getCookie("https://bandcamp.com") ?: ""
        Thread {
            val json = try {
                if (cookies.contains("identity=")) NativeBridge.pyJson("set_session", cookies)
                else NativeBridge.pyJson("account")
            } catch (e: Throwable) { "{\"logged_in\":false}" }
            handler.post { finishWith(json) }
        }.start()
    }

    private fun loggedIn(json: String) =
        try { org.json.JSONObject(json).optBoolean("logged_in") } catch (_: Exception) { false }

    private fun finishWith(json: String) {
        if (done) return
        done = true
        CookieManager.getInstance().flush()
        val l = listener; listener = null
        l?.invoke(json)
        finish()
    }

    override fun onDestroy() {
        handler.removeCallbacksAndMessages(null)
        if (!done) { done = true; val l = listener; listener = null; l?.invoke("{\"logged_in\":false}") }
        (web.parent as? ViewGroup)?.removeView(web)
        web.destroy()
        super.onDestroy()
    }

    /** Set by JsBridge for the login() in flight. The callback only holds weak
     *  references to the main activity/WebView, and is cleared once invoked. */
    companion object { @Volatile var listener: ((String) -> Unit)? = null }
}
