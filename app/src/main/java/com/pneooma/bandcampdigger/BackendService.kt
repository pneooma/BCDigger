package com.pneooma.bandcampdigger

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.SystemClock
import android.util.Log
import androidx.core.app.NotificationCompat
import org.json.JSONObject
import java.lang.ref.WeakReference

/**
 * Owns the on-device Python backend. It is a plain started service while the UI is
 * open and only becomes a *foreground* service while there is a reason to outlive
 * the UI:
 *  - audio is playing (C1, BcdNative.setPlaying)      -> type mediaPlayback
 *  - downloads are queued/running (C3, bcd_android.busy) -> type dataSync
 * The foreground type mask follows that reason set; with no reason the service
 * leaves the foreground but keeps the backend running.
 *
 * There is ONE notification (C6): the media player (MediaSession + MediaStyle, see
 * [MediaNotifier]) whenever the page has something loaded, with "Downloading N…" as
 * subtext while downloads run; a plain download notification when nothing is loaded.
 * When nothing keeps us in the foreground the media notification stays (detached,
 * swipeable); swiping it away while paused stops the session until the next track/play.
 *
 * Threading: all state lives on the main thread; Python is only called from the
 * private "bcd-svc" worker thread.
 */
class BackendService : Service() {
    private val main = Handler(Looper.getMainLooper())
    private lateinit var worker: HandlerThread
    private lateinit var bg: Handler
    private lateinit var nm: NotificationManager
    private lateinit var openApp: PendingIntent

    private var wake: PowerManager.WakeLock? = null
    private var wifi: WifiManager.WifiLock? = null

    /** Foreground type mask currently applied (0 = not in the foreground). */
    private var fgMask = 0
    /** Signature of the notification on screen (null = none of ours is shown). */
    private var shownKey: Any? = null
    private lateinit var media: MediaNotifier
    /** C6: what the page has loaded (null = nothing). */
    private var np: NowPlaying? = null
    /** The user swiped the paused player away; it returns with the next track or Play. */
    private var dismissed = false
    /** Effective playing flag (the "stopped" edge is debounced, see [onPlayingChanged]). */
    private var playing = false
    private var downloads = 0
    /** Android 15+: dataSync hit its daily time limit; don't ask for it again until
     *  the downloads drain or the user brings the app back. */
    private var dataSyncTimedOut = false

    override fun onCreate() {
        super.onCreate()
        instance = WeakReference(this)
        nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel(CH, "Playback & downloads", NotificationManager.IMPORTANCE_LOW).apply {
                setShowBadge(false)
                description = "Player controls, and progress while downloads run in the background"
                lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                setSound(null, null); enableVibration(false); enableLights(false)
            })
        openApp = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        worker = HandlerThread("bcd-svc").apply { start() }
        bg = Handler(worker.looper)
        playing = requestedPlaying
        media = MediaNotifier(this, CH, openApp) { a, arg -> onMediaAction(a, arg) }
        np = requestedNowPlaying
        media.update(np, active = np != null)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startBackend()
        // Notification / lock-screen / headset buttons (MediaNotifier.handle).
        if (!media.handle(intent)) applyState()
        // Not sticky: a restart from the background can't go foreground anyway
        // (Android 12+), and without the UI there is nothing to serve.
        return START_NOT_STICKY
    }

    private fun startBackend() {
        synchronized(Companion) {
            if (starting || port > 0) return
            starting = true; error = null
        }
        bg.post {
            try {
                val p = NativeBridge.py().callAttr("start", DEFAULT_PORT).toInt()
                Log.i(TAG, "backend started on $p")
                port = p
                bg.removeCallbacks(poll); bg.post(poll)
            } catch (e: Throwable) {
                Log.e(TAG, "backend failed", e)
                error = e.message?.lineSequence()?.lastOrNull { it.isNotBlank() } ?: e.javaClass.simpleName
                // Nothing to keep alive. A Retry in the UI starts the service again.
                main.post { stopSelf() }
            } finally {
                starting = false
            }
        }
    }

    // ---- download state (C3), polled on the worker thread --------------------------

    private val poll: Runnable = object : Runnable {
        override fun run() {
            val n = readBusy()
            main.post { onDownloads(n) }
            // Battery: frequent only while it matters; a backgrounded idle app is
            // usually frozen by the system anyway, and without a wake lock this
            // handler doesn't fire while the CPU sleeps.
            val delay = if (n > 0 || uiVisible) POLL_ACTIVE_MS else POLL_IDLE_MS
            bg.postDelayed(this, delay)
        }
    }

    /** Number of queued + running downloads (0 if unknown). Worker thread only. */
    private fun readBusy(): Int = try {
        val o = JSONObject(NativeBridge.pyJson("busy"))
        if (!o.optBoolean("downloading")) 0 else maxOf(1, o.optInt("count", 1))
    } catch (e: Throwable) {
        Log.w(TAG, "busy() failed: ${e.message}"); 0
    }

    private fun checkNow() {
        if (port == 0) return
        bg.removeCallbacks(poll); bg.post(poll)
    }

    private fun onDownloads(n: Int) {
        if (n == 0) dataSyncTimedOut = false
        downloads = n
        applyState()
    }

    // ---- playback state (C1) ---------------------------------------------------------

    private val playbackStopped = Runnable { playing = false; applyState() }

    private fun onPlayingChanged(p: Boolean, immediate: Boolean) {
        main.removeCallbacks(playbackStopped)
        if (p) { playing = true; applyState() }
        // Paused (or between tracks): stay in the foreground for a while. Leaving it
        // lets the system freeze the cached process — then "Play" from the
        // notification / lock screen / headset can't resume, and a promotion back
        // from the background is refused. Like other players we hold the
        // mediaPlayback foreground through ordinary pauses and only let go after
        // PLAY_GRACE_MS of silence.
        else if (immediate) playbackStopped.run()
        else main.postDelayed(playbackStopped, PLAY_GRACE_MS)
    }

    private fun onUiVisible(v: Boolean) {
        if (v) dataSyncTimedOut = false
        // Leaving the UI: look at the downloads right now, while a foreground
        // start is still allowed, instead of waiting for the next poll.
        checkNow()
    }

    // ---- now playing (C6) ---------------------------------------------------------------

    private fun onNowPlaying(n: NowPlaying?) {
        val old = np
        np = n
        if (n == null || n.playing || !n.sameTrack(old)) dismissed = false
        media.update(n, active = n != null && !dismissed)
        applyState()
    }

    /** A button in the notification / lock screen / headset / system media controls. */
    private fun onMediaAction(action: String, arg: Long?) {
        val cur = np
        if (action == "dismissed") {
            shownKey = null
            if (cur != null && cur.playing) { applyState(); return } // can't swipe a playing player
            dismissed = true
            media.setActive(false)
            applyState() // a running download still needs its (plain) notification
            return
        }
        val delivered = MainActivity.dispatchMedia(action, arg)
        if (cur == null) return
        // The page confirms through setNowPlaying; until then (or for good, if the
        // page is gone) keep the session coherent.
        val now = SystemClock.elapsedRealtime()
        val upd = when {
            action == "seek" && arg != null -> cur.copy(positionMs = arg, at = now)
            !delivered && (action == "pause" || action == "stop" || (action == "toggle" && cur.playing)) ->
                cur.copy(positionMs = cur.positionNow(), playing = false, at = now)
            else -> null
        }
        if (upd != null) { requestedNowPlaying = upd; onNowPlaying(upd) }
    }

    // ---- foreground + locks ----------------------------------------------------------

    private fun applyState() {
        var mask = 0
        if (playing) mask = mask or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        if (downloads > 0 && !dataSyncTimedOut) mask = mask or ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        setForegroundMask(mask)
        setLocks(downloads > 0 && !dataSyncTimedOut)
    }

    private fun setForegroundMask(mask: Int) {
        val n = np?.takeUnless { dismissed }
        val key = listOf(mask, downloads, n?.title, n?.artist, n?.album, n?.playing, n?.liked,
            n?.let { WaveArt.get(it) })
        if (mask == 0) {
            if (fgMask != 0) {
                // Paused with something loaded: keep the player, now swipeable.
                stopForeground(if (n != null) STOP_FOREGROUND_DETACH else STOP_FOREGROUND_REMOVE)
                fgMask = 0
                if (n == null) shownKey = null
            }
            if (n != null) { if (key != shownKey) { post(notification(mask, n)); shownKey = key } }
            else if (shownKey != null) { nm.cancel(NOTIF_ID); shownKey = null }
            return
        }
        if (mask == fgMask) {
            if (key != shownKey) { post(notification(mask, n)); shownKey = key }
            return
        }
        val notif = notification(mask, n)
        try {
            startForeground(NOTIF_ID, notif, mask)
            fgMask = mask; shownKey = key
        } catch (e: Exception) {
            // ForegroundServiceStartNotAllowedException (promoted from the background),
            // or a type whose time limit is exhausted. Keep running as we are, but
            // still show the player / progress.
            Log.w(TAG, "startForeground($mask) refused: ${e.message}")
            if (key != shownKey) { post(notif); shownKey = key }
        }
    }

    private fun post(n: Notification) {
        try { nm.notify(NOTIF_ID, n) } catch (e: Exception) { Log.w(TAG, "notify failed: ${e.message}") }
    }

    private fun notification(mask: Int, n: NowPlaying?): Notification =
        if (n != null) media.build(n, subText = if (downloads > 0) "Downloading $downloads…" else null, ongoing = mask != 0)
        else notification(describe(mask), mask)

    private fun describe(mask: Int): String {
        val dl = mask and ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC != 0
        val pl = mask and ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK != 0
        val d = if (downloads == 1) "Downloading 1 release…" else "Downloading $downloads releases…"
        return when {
            pl && dl -> "Playing · $d"
            dl -> d
            else -> "Playing"
        }
    }

    private fun notification(text: String, mask: Int): Notification {
        val dl = mask and ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC != 0
        return NotificationCompat.Builder(this, CH)
            .setSmallIcon(R.drawable.ic_stat)
            .setContentTitle(getString(R.string.app_name))
            .setContentText(text)
            .setContentIntent(openApp)
            .setColor(getColor(R.color.bcd_brand))
            .setCategory(if (dl) NotificationCompat.CATEGORY_PROGRESS else NotificationCompat.CATEGORY_TRANSPORT)
            .apply { if (dl) setProgress(0, 0, true) }
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setOngoing(true)
            .build()
    }

    /** Partial wake lock + Wi-Fi lock only while downloading. Playback needs neither:
     *  the mediaPlayback foreground service keeps the WebView's audio going. */
    private fun setLocks(on: Boolean) {
        if (!on) {
            wake?.takeIf { it.isHeld }?.release()
            wifi?.takeIf { it.isHeld }?.release()
            return
        }
        val w = wake ?: (getSystemService(Context.POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "bcd:downloads")
            .apply { setReferenceCounted(false) }.also { wake = it }
        // Bounded: re-armed by every poll while downloads are still running, so a
        // stuck backend can't hold the CPU awake forever.
        w.acquire(WAKE_TIMEOUT_MS)
        // WIFI_MODE_FULL_HIGH_PERF is a no-op from Android 14 (API 34), and
        // FULL_LOW_LATENCY only applies while the app is visible with the screen on —
        // useless for background downloads. So: a high-perf lock before 14, none after.
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            val f = wifi ?: run {
                @Suppress("DEPRECATION")
                (applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager)
                    .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "bcd:downloads")
                    .apply { setReferenceCounted(false) }.also { wifi = it }
            }
            if (!f.isHeld) f.acquire()
        }
    }

    /** Android 15+: a dataSync (or other time-limited) type ran out of time. Drop it
     *  within the few seconds allowed, keeping playback in the foreground if needed. */
    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "foreground timeout for type $fgsType")
        if (fgsType and ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC != 0) dataSyncTimedOut = true
        try {
            applyState()
        } catch (e: Exception) {
            Log.w(TAG, "applyState after timeout failed", e)
        }
        if (fgMask and fgsType != 0) {
            // Couldn't re-issue without the expired type: leave the foreground entirely.
            stopForeground(STOP_FOREGROUND_REMOVE); fgMask = 0; shownKey = null
            if (np != null && !dismissed) applyState() // put the (now detached) player back
        }
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        // The UI (and its audio) is gone. Keep going only for running downloads.
        requestedNowPlaying = null
        onNowPlaying(null)
        onPlayingChanged(false, immediate = true)
        if (downloads == 0) stopSelf()
    }

    override fun onDestroy() {
        if (instance?.get() === this) instance = null
        main.removeCallbacksAndMessages(null)
        bg.removeCallbacksAndMessages(null)
        worker.quitSafely()
        setLocks(false)
        media.release()
        nm.cancel(NOTIF_ID)
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        private const val TAG = "BcdService"
        private const val CH = "bcd_backend"
        private const val NOTIF_ID = 1
        const val DEFAULT_PORT = 8777
        private const val POLL_ACTIVE_MS = 15_000L
        private const val POLL_IDLE_MS = 60_000L
        private const val PLAY_GRACE_MS = 10 * 60_000L
        private const val WAKE_TIMEOUT_MS = 10 * 60_000L

        @Volatile private var starting = false
        /** Port the backend actually bound (0 until it is up). The Python side may
         *  pick another port if 8777 is taken, so the UI must use this one. */
        @Volatile var port = 0
            private set
        /** Last startup failure, or null. Cleared when a new start begins. */
        @Volatile var error: String? = null

        // Main-thread state shared with the UI. The instance is weak so nothing
        // static outlives the service.
        private var instance: WeakReference<BackendService>? = null
        private var requestedPlaying = false
        private var requestedNowPlaying: NowPlaying? = null
        @Volatile private var uiVisible = false
        private val mainHandler = Handler(Looper.getMainLooper())

        /** C1: the page's <audio> started/stopped. Any thread. */
        fun setPlaying(p: Boolean, immediate: Boolean = false) {
            mainHandler.post {
                requestedPlaying = p
                instance?.get()?.onPlayingChanged(p, immediate)
            }
        }

        /** C6: the page's player state (null = nothing loaded). Any thread. */
        fun setNowPlaying(n: NowPlaying?) {
            mainHandler.post {
                requestedNowPlaying = n
                instance?.get()?.onNowPlaying(n)
            }
        }

        /** Artwork for the current track arrived (ArtCache). Main thread. */
        fun artChanged() {
            val s = instance?.get() ?: return
            s.media.update(s.np, active = s.np != null && !s.dismissed)
            s.applyState()
        }

        /** MainActivity onStart/onStop. Main thread. */
        fun setUiVisible(v: Boolean) {
            uiVisible = v
            instance?.get()?.onUiVisible(v)
        }
    }
}
