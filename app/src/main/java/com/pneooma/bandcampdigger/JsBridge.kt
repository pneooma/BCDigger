package com.pneooma.bandcampdigger

import android.app.Activity
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.webkit.JavascriptInterface
import android.webkit.WebView
import org.json.JSONObject
import java.lang.ref.WeakReference

/** Exposed to the main WebView as `BcdNative`; a document-start shim builds window.pywebview.api on top.
 *  Holds the activity and WebView only weakly: a pending login callback (static
 *  LoginActivity.listener) or a late Python thread must never keep them alive. */
class JsBridge(activity: Activity, web: WebView) {
    private val ctx: Context = activity.applicationContext
    private val activityRef = WeakReference(activity)
    private val webRef = WeakReference(web)
    private val main = Handler(Looper.getMainLooper())

    /** True only while the main frame shows our own backend page (set by MainActivity).
     *  addJavascriptInterface exposes this object to whatever is loaded, so every
     *  entry point refuses to act otherwise. */
    @Volatile var trusted = false

    @JavascriptInterface fun platform(): String = "android"

    /** C1: the page's <audio> started (true) or stopped (false). Decides whether the
     *  backend service stays in the foreground as a media-playback service. */
    @JavascriptInterface fun setPlaying(playing: Boolean) {
        if (!trusted) return
        BackendService.setPlaying(playing)
    }

    /** C6: the page's player state (track, position, playing, liked, …) for the media
     *  notification / lock screen. Called on events, not periodically. Artwork is
     *  fetched off the main thread (ArtCache keeps the last one). */
    @JavascriptInterface fun setNowPlaying(json: String) {
        if (!trusted) return
        val np = NowPlaying.parse(json) ?: return
        BackendService.setNowPlaying(np)
        ArtCache.request(np.artUrl) { BackendService.artChanged() }
    }

    /** Fan Feed: a notification that opens the feed when tapped. */
    @JavascriptInterface fun notify(title: String, text: String) {
        if (!trusted) return
        val nm = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.createNotificationChannel(NotificationChannel("fanfeed", "Fan Feed", NotificationManager.IMPORTANCE_DEFAULT)
            .apply { description = "New buys from your favourite supporters" })
        val open = Intent(ctx, MainActivity::class.java).putExtra("open", "fanfeed")
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        val pi = PendingIntent.getActivity(ctx, 7, open, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
        val n = android.app.Notification.Builder(ctx, "fanfeed")
            .setSmallIcon(R.drawable.ic_stat).setContentTitle(title).setContentText(text)
            .setContentIntent(pi).setAutoCancel(true).build()
        try { nm.notify(4242, n) } catch (e: SecurityException) { /* notifications not allowed */ }
    }

    /** Android share sheet for a track / release / artist link. */
    @JavascriptInterface fun share(title: String, text: String, url: String) {
        if (!trusted) return
        main.post {
            val body = if (text.isNotBlank()) "$text\n$url" else url
            val send = Intent(Intent.ACTION_SEND).setType("text/plain")
                .putExtra(Intent.EXTRA_SUBJECT, title).putExtra(Intent.EXTRA_TEXT, body)
            val chooser = Intent.createChooser(send, "Share")
            val a = activityRef.get()?.takeUnless { it.isFinishing || it.isDestroyed }
            if (a != null) a.startActivity(chooser)
            else ctx.startActivity(chooser.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        }
    }

    /** C8: put an in-app cart ({"name","items":[...]}) into the user's real Bandcamp
     *  cart and show it for checkout (BandcampCartActivity, which shares the
     *  signed-in CookieManager). Returns false when refused (untrusted page / too big). */
    @JavascriptInterface fun buyOnBandcamp(json: String): Boolean {
        if (!trusted || json.length > 400_000) return false
        main.post {
            val a = activityRef.get()?.takeUnless { it.isFinishing || it.isDestroyed }
            val i = Intent(a ?: ctx, BandcampCartActivity::class.java)
                .putExtra(BandcampCartActivity.EXTRA_PAYLOAD, json)
            if (a != null) a.startActivity(i) else ctx.startActivity(i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        }
        return true
    }

    @JavascriptInterface fun call(method: String, id: String) {
        if (!trusted) return
        when (method) {
            "login" -> main.post {
                // A second login() while one is open: settle the earlier promise.
                LoginActivity.listener?.invoke("{\"logged_in\":false}")
                LoginActivity.listener = { json -> resolve(id, json) }
                val a = activityRef.get()?.takeUnless { it.isFinishing || it.isDestroyed }
                if (a != null) a.startActivity(Intent(a, LoginActivity::class.java))
                else LoginActivity.listener?.let { LoginActivity.listener = null; it("{\"logged_in\":false}") }
            }
            "logout" -> Thread {
                val r = try { NativeBridge.logoutNative(); "{\"ok\":true}" } catch (e: Throwable) { "{\"ok\":false}" }
                resolve(id, r)
            }.start()
            "account" -> Thread {
                val r = try { NativeBridge.pyJson("account") } catch (e: Throwable) { "{\"logged_in\":false}" }
                resolve(id, r)
            }.start()
            else -> resolve(id, "null")
        }
    }

    fun resolve(id: String, json: String) {
        val js = "window.__bcdResolve && window.__bcdResolve(${JSONObject.quote(id)}, ${JSONObject.quote(json)})"
        main.post { if (trusted) webRef.get()?.evaluateJavascript(js, null) }
    }

    companion object {
        val SHIM = """
(function(){
  if (window.__bcdShim) return; window.__bcdShim = true;
  window.__bcdAndroid = true;
  var cbs = {}, n = 0;
  window.__bcdResolve = function(id, json){
    var c = cbs[id]; if(!c) return; delete cbs[id];
    try { c(JSON.parse(json)); } catch(e){ c(null); }
  };
  function call(m){ return new Promise(function(res){ var id = 'c' + (++n); cbs[id] = res; window.BcdNative.call(m, id); }); }
  window.pywebview = { api: {
    login: function(){ return call('login'); },
    logout: function(){ return call('logout'); },
    account: function(){ return call('account'); }
  }};
  window.dispatchEvent(new Event('pywebviewready'));
})();
"""
    }
}
