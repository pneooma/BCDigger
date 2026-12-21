package com.pneooma.bandcampdigger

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

/** Exposed to the main WebView as `BcdNative`; a document-start shim builds window.pywebview.api on top. */
class JsBridge(private val ctx: Context, private val web: WebView) {
    private val main = Handler(Looper.getMainLooper())

    @JavascriptInterface fun platform(): String = "android"

    /** Fan Feed: a notification that opens the feed when tapped. */
    @JavascriptInterface fun notify(title: String, text: String) {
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
        main.post {
            val body = if (text.isNotBlank()) "$text\n$url" else url
            val send = Intent(Intent.ACTION_SEND).setType("text/plain")
                .putExtra(Intent.EXTRA_SUBJECT, title).putExtra(Intent.EXTRA_TEXT, body)
            ctx.startActivity(Intent.createChooser(send, "Share").addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        }
    }

    @JavascriptInterface fun call(method: String, id: String) {
        when (method) {
            "login" -> main.post {
                LoginActivity.listener = { json -> resolve(id, json) }
                ctx.startActivity(Intent(ctx, LoginActivity::class.java))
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
        main.post { web.evaluateJavascript(js, null) }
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
