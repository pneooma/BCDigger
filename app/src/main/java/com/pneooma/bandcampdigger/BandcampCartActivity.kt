package com.pneooma.bandcampdigger

import android.app.AlertDialog
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener

/**
 * C8: fills the user's real Bandcamp cart with an in-app cart, then shows it so
 * they can check out.
 *
 * Bandcamp has one cart per browser (HttpOnly cookie `cart_client_id` on
 * .bandcamp.com) spanning every artist subdomain; items go in with a same-origin
 * form POST to `/cart/cb` (req=add, item_type, item_id, unit_price, band_id,
 * sync_num, …) — exactly what the page's own Sidecart.request() sends. This
 * WebView shares the app's CookieManager (the session LoginActivity signed in),
 * so the cart we fill IS the user's cart, and checkout happens right here.
 *
 *  1. Python (bccart.prepare_json) reads every item's page: exact ids, band id
 *     and the minimum/fixed price; unbuyable ones are reported.
 *  2. Meanwhile a *.bandcamp.com page loads (the first item's page); ADD_JS then
 *     posts each item from inside that page (skipping ones already in the cart,
 *     following `resync`), keeping its progress in window.__bcdCart, polled here.
 *  3. https://bandcamp.com/cart → Bandcamp redirects to an item page with
 *     ?cart_redirected=1, which opens the cart; the user taps "Check out".
 */
class BandcampCartActivity : ComponentActivity() {
    private lateinit var web: WebView
    private lateinit var status: TextView
    private lateinit var progress: ProgressBar
    private val handler = Handler(Looper.getMainLooper())

    private var phase = PREPARING
    private var prepared: JSONArray? = null
    private var prepFailed = JSONArray()
    private var pageReady = false
    private var fellBack = false
    private var injectedAt = 0L
    private var deadline = 0L
    private var revealPending = false
    private var destroyed = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val payload = intent.getStringExtra(EXTRA_PAYLOAD) ?: "{}"
        WindowCompat.setDecorFitsSystemWindows(window, false)
        val dp = { v: Int -> TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v.toFloat(), resources.displayMetrics).toInt() }
        val root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setBackgroundColor(Color.parseColor("#0c0e12")) }
        val bar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(12), dp(4), dp(4), dp(4))
        }
        status = TextView(this).apply { setTextColor(Color.parseColor("#e8eaed")); textSize = 14f; text = "Checking prices…" }
        val close = Button(this).apply { text = "Close"; setOnClickListener { finish() } }
        bar.addView(status, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        bar.addView(close, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        progress = ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply { isIndeterminate = true }
        web = WebView(this)
        root.addView(bar, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        root.addView(progress, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(4)))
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
            setSupportMultipleWindows(false)   // payment pop-ups open in this view
        }
        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, true)
        web.webChromeClient = WebChromeClient()
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                val u = req.url
                if (u.scheme == "http" || u.scheme == "https") return false
                openOutside(u.toString()); return true
            }
            override fun onPageStarted(view: WebView, url: String?, f: android.graphics.Bitmap?) { pageReady = false }
            override fun onPageFinished(view: WebView, url: String?) { pageFinished(url) }
            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                destroyWeb(); finish(); return true
            }
        }
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() { if (phase == VIEWING && web.canGoBack()) web.goBack() else finish() }
        })

        // Load a Bandcamp page right away (cookies + the page's cart context) while
        // Python checks the prices in parallel.
        web.loadUrl(startUrl(payload))
        Thread {
            val r = try { NativeBridge.pyJson("bccart_prepare", payload) } catch (e: Throwable) {
                Log.w(TAG, "prepare failed", e); null
            }
            handler.post { if (!destroyed) onPrepared(r) }
        }.start()
    }

    private fun startUrl(payload: String): String {
        val first = try {
            JSONObject(payload).optJSONArray("items")?.optJSONObject(0)?.let {
                it.optString("track_url").ifBlank { it.optString("url") }
            }
        } catch (_: Exception) { null }
        return if (first != null && isBandcamp(first)) first else HOME
    }

    private fun onPrepared(json: String?) {
        val o = try { json?.let { JSONObject(it) } } catch (_: Exception) { null }
        if (o == null || !o.optBoolean("ok")) {
            status.text = "Couldn't read the items' Bandcamp pages."
            progress.visibility = View.GONE
            phase = VIEWING
            return
        }
        prepFailed = o.optJSONArray("failed") ?: JSONArray()
        val items = o.optJSONArray("items") ?: JSONArray()
        if (items.length() == 0) { complete(null); return }
        prepared = items
        phase = ADDING
        deadline = SystemClock.elapsedRealtime() + 30_000L + 4_000L * items.length()
        status.text = "Adding ${items.length()} to your Bandcamp cart…"
        progress.isIndeterminate = false; progress.max = items.length(); progress.progress = 0
        maybeInject()
        handler.postDelayed(poll, POLL_MS)
    }

    private fun pageFinished(url: String?) {
        if (destroyed) return
        pageReady = url != null && isBandcamp(url)
        when (phase) {
            PREPARING, ADDING -> if (!pageReady && !fellBack) {
                // e.g. the item redirected to an artist's custom domain: the cart
                // cookie only reaches *.bandcamp.com, so work from bandcamp.com.
                fellBack = true; web.loadUrl(HOME)
            } else maybeInject()
            // First page after loading /cart (Bandcamp's redirect to an item page):
            // on the phone layout the cart panel stays folded, so unfold it.
            VIEWING -> if (pageReady && revealPending) {
                revealPending = false
                web.evaluateJavascript(REVEAL_JS, null)
            }
        }
    }

    private fun maybeInject() {
        val items = prepared ?: return
        if (phase != ADDING || !pageReady) return
        // Only ever into a *.bandcamp.com page (the one that just finished loading).
        if (web.url?.let { isBandcamp(it) } != true) return
        injectedAt = SystemClock.elapsedRealtime()
        web.evaluateJavascript(ADD_JS.replace("__ITEMS__", items.toString()), null)
    }

    private val poll = object : Runnable {
        override fun run() {
            if (destroyed || phase != ADDING) return
            web.evaluateJavascript(STATE_JS) { raw ->
                if (destroyed || phase != ADDING) return@evaluateJavascript
                val st = try {
                    (JSONTokener(raw ?: "null").nextValue() as? String)?.let { if (it == "null") null else JSONObject(it) }
                } catch (_: Exception) { null }
                val now = SystemClock.elapsedRealtime()
                when {
                    st != null && st.optBoolean("done") -> { complete(st); return@evaluateJavascript }
                    now > deadline -> { complete(st, timedOut = true); return@evaluateJavascript }
                    st != null -> {
                        val i = st.optInt("i"); val n = st.optInt("n")
                        progress.progress = i
                        status.text = "Adding to your Bandcamp cart… ${minOf(i + 1, n)}/$n"
                    }
                    // The page navigated away mid-run (state gone): start again on the
                    // new page — items already in the cart are skipped.
                    pageReady && now - injectedAt > 2_000L -> maybeInject()
                }
                handler.postDelayed(this, POLL_MS)
            }
        }
    }

    private fun complete(st: JSONObject?, timedOut: Boolean = false) {
        phase = VIEWING
        handler.removeCallbacks(poll)
        progress.visibility = View.GONE
        val added = st?.optJSONArray("added")?.length() ?: 0
        val already = st?.optJSONArray("skipped")?.length() ?: 0
        val failed = JSONArray()
        for (i in 0 until prepFailed.length()) failed.put(prepFailed.get(i))
        st?.optJSONArray("failed")?.let { for (i in 0 until it.length()) failed.put(it.get(i)) }
        if (timedOut) {
            val done = added + already + (st?.optJSONArray("failed")?.length() ?: 0)
            val items = prepared
            if (items != null) for (i in done until items.length()) {
                failed.put(JSONObject().put("title", items.optJSONObject(i)?.optString("title") ?: "item").put("error", "timed out"))
            }
        }
        val parts = mutableListOf<String>()
        if (added > 0) parts += "$added added"
        if (already > 0) parts += "$already already there"
        if (failed.length() > 0) parts += "${failed.length()} couldn't be added"
        status.text = if (added + already > 0) "Bandcamp cart: ${parts.joinToString(" · ")}. Tap Check out to pay."
                      else "Nothing was added to your Bandcamp cart."
        Toast.makeText(this, status.text, Toast.LENGTH_LONG).show()
        if (added + already > 0) { revealPending = true; web.loadUrl(CART) }
        if (failed.length() > 0) showFailures(failed)
    }

    private fun showFailures(failed: JSONArray) {
        val sb = StringBuilder()
        for (i in 0 until minOf(failed.length(), 30)) {
            val f = failed.optJSONObject(i) ?: continue
            sb.append("• ").append(f.optString("title")).append(" — ").append(f.optString("error")).append('\n')
        }
        if (failed.length() > 30) sb.append("…and ${failed.length() - 30} more\n")
        if (isFinishing || isDestroyed) return
        AlertDialog.Builder(this)
            .setTitle("Couldn't add ${failed.length()} item${if (failed.length() == 1) "" else "s"}")
            .setMessage(sb.toString().trim())
            .setPositiveButton("OK", null)
            .show()
    }

    private fun openOutside(url: String) {
        try {
            val i = if (url.startsWith("intent:")) Intent.parseUri(url, Intent.URI_INTENT_SCHEME).apply {
                component = null; selector = null; addCategory(Intent.CATEGORY_BROWSABLE)
            } else Intent(Intent.ACTION_VIEW, Uri.parse(url))
            startActivity(i)
        } catch (e: Exception) { Log.d(TAG, "can't open a ${Uri.parse(url).scheme}: link: ${e.javaClass.simpleName}") }
    }

    private fun destroyWeb() {
        if (destroyed) return
        destroyed = true
        handler.removeCallbacksAndMessages(null)
        (web.parent as? ViewGroup)?.removeView(web)
        web.destroy()
    }

    override fun onDestroy() {
        CookieManager.getInstance().flush()
        destroyWeb()
        super.onDestroy()
    }

    companion object {
        private const val TAG = "BcdCart"
        const val EXTRA_PAYLOAD = "payload"
        private const val PREPARING = 0
        private const val ADDING = 1
        private const val VIEWING = 2
        private const val POLL_MS = 400L
        private const val HOME = "https://bandcamp.com/"
        private const val CART = "https://bandcamp.com/cart"

        fun isBandcamp(url: String): Boolean = try {
            val u = Uri.parse(url); val h = (u.host ?: "").lowercase()
            u.scheme == "https" && (h == "bandcamp.com" || h.endsWith(".bandcamp.com"))
        } catch (_: Exception) { false }

        private const val STATE_JS =
            "(function(){try{return JSON.stringify(window.__bcdCart||null)}catch(e){return 'null'}})()"

        /** Opens the cart panel on the phone layout if the page didn't (it should,
         *  thanks to ?cart_redirected=1). Page globals, all optional. */
        private const val REVEAL_JS = """setTimeout(function(){try{
  var sc=document.getElementById('sidecart');
  if(window.Sidecart&&Sidecart.show_cart_phone&&window.MediaView&&MediaView.mode==='phone'&&sc&&!sc.classList.contains('expanded'))Sidecart.show_cart_phone();
}catch(e){}},1200);"""

        /** Runs inside a *.bandcamp.com page: adds the items to the cart exactly like
         *  Sidecart.request() does (form POST to /cart/cb). __ITEMS__ is replaced with
         *  the JSON array from bccart.prepare. Idempotent while a run is in flight. */
        private val ADD_JS = """
(function(items){
  if (window.__bcdCart && !window.__bcdCart.done) return;
  var S = window.__bcdCart = {done:false, i:0, n:items.length, added:[], failed:[], skipped:[]};
  var sync = 1, have = {}, len = 0;
  function key(t, id){ return t + ':' + id; }
  function absorb(cd){
    if (!cd) return;
    if (cd.sync_num) sync = cd.sync_num;
    have = {}; len = 0;
    (cd.items || []).forEach(function(x){ have[key(x.item_type, x.item_id)] = 1; len++; });
  }
  try { var el = document.querySelector('[data-cart]'); if (el) absorb(JSON.parse(el.getAttribute('data-cart'))); } catch(e) {}
  try { if (window.Sidecart && Sidecart.sync_num > sync) sync = Sidecart.sync_num; } catch(e) {}
  var terr = '';
  try { var pd = document.getElementById('pagedata'); terr = (JSON.parse(pd.getAttribute('data-blob')) || {}).user_territory || ''; } catch(e) {}
  var fan = null; try { fan = window.FanControls && FanControls.fan_id; } catch(e) {}
  var cid = null; try { cid = window.ClientID || null; } catch(e) {}
  function floor(it){
    try { var c = window.CurrencyData && CurrencyData.info && CurrencyData.info[it.currency];
          var v = c && (it.item_type === 't' ? c.small_min_price : c.medium_min_price); if (v > 0) return v; } catch(e) {}
    return it.item_type === 't' ? 1 : 5;
  }
  function post(p){
    return fetch('/cart/cb', {method:'POST', credentials:'same-origin',
      headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8','X-Requested-With':'XMLHttpRequest'},
      body:new URLSearchParams(p).toString()})
      .then(function(r){ if (!r.ok) throw new Error('Bandcamp answered HTTP ' + r.status); return r.json(); });
  }
  function wait(ms){ return new Promise(function(r){ setTimeout(r, ms); }); }
  (async function(){
    for (var k = 0; k < items.length; k++) {
      S.i = k;
      var it = items[k], kk = key(it.item_type, it.item_id), title = it.title + (it.artist ? ' — ' + it.artist : '');
      if (have[kk]) { S.skipped.push({title:title}); continue; }
      var price = +it.unit_price > 0 ? +it.unit_price : floor(it);
      var p = {req:'add', local_id:'' + Math.random(), item_type:it.item_type, item_id:String(it.item_id),
               unit_price:String(price), quantity:'1', band_id:String(it.band_id), cart_length:String(len),
               sync_num:String(sync), req_id:'' + Math.random()};
      if (terr) p.ip_country_code = terr;
      if (fan) p.fan_id = String(fan);
      if (cid) p.client_id = String(cid);
      try {
        var d = await post(p);
        // A stale sync_num still applies the add and returns the whole cart.
        if (d.resync) absorb(d.cart_data); else if (d.sync_num) sync = d.sync_num;
        if (d.unexpected_error || d.error) throw new Error(d.error_message || 'Bandcamp refused it');
        if (d.id || have[kk]) { if (!have[kk]) { have[kk] = 1; len++; } S.added.push({title:title, price:price}); }
        else throw new Error('Bandcamp didn\'t confirm it');
      } catch (e) { S.failed.push({title:title, error:String(e && e.message || e)}); }
      await wait(250);
    }
    S.i = items.length; S.done = true;
  })();
})(__ITEMS__);
"""
    }
}
