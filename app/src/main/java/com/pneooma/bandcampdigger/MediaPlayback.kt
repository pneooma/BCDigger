package com.pneooma.bandcampdigger

import android.app.Notification
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.support.v4.media.MediaMetadataCompat
import android.support.v4.media.session.MediaSessionCompat
import android.support.v4.media.session.PlaybackStateCompat
import android.util.Log
import android.view.KeyEvent
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.core.content.IntentCompat
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/** C6: what the page reports as loaded in its player. [at] is when the position was
 *  sampled (elapsedRealtime), so the position can be extrapolated while playing. */
data class NowPlaying(
    val title: String,
    val artist: String,
    val album: String,
    val artUrl: String,
    val durationMs: Long,
    val positionMs: Long,
    val playing: Boolean,
    val liked: Boolean,
    val canNext: Boolean,
    val canPrev: Boolean,
    /** Waveform for the notification cover: up to 150 bars, 0..100 (empty = none yet). */
    val wave: IntArray = IntArray(0),
    val at: Long = SystemClock.elapsedRealtime(),
) {
    fun positionNow(): Long {
        val p = if (playing) positionMs + (SystemClock.elapsedRealtime() - at) else positionMs
        return if (durationMs > 0) p.coerceIn(0, durationMs) else p.coerceAtLeast(0)
    }

    fun sameTrack(o: NowPlaying?) =
        o != null && title == o.title && artist == o.artist && album == o.album && artUrl == o.artUrl

    companion object {
        fun parse(json: String): NowPlaying? = try {
            val o = JSONObject(json)
            fun str(k: String, max: Int = 300) = if (o.isNull(k)) "" else o.optString(k).trim().take(max)
            fun ms(k: String): Long {
                val d = o.optDouble(k, 0.0)
                return if (d.isNaN() || d.isInfinite() || d < 0) 0L else d.toLong()
            }
            NowPlaying(
                title = str("title"), artist = str("artist"), album = str("album"),
                artUrl = str("artUrl", 2048).takeIf { it.startsWith("https://") } ?: "",
                durationMs = ms("durationMs"), positionMs = ms("positionMs"),
                playing = o.optBoolean("playing"), liked = o.optBoolean("liked"),
                canNext = o.optBoolean("canNext", true), canPrev = o.optBoolean("canPrev", true),
                wave = str("wave", 4096).split(',').mapNotNull { it.trim().toIntOrNull()?.coerceIn(0, 100) }
                    .take(600).toIntArray(),
            )
        } catch (e: Exception) {
            Log.w("BcdMedia", "bad setNowPlaying payload: ${e.message}"); null
        }
    }
}

/** Cover art for the notification: fetched off the main thread, scaled to
 *  ~[MAX_PX], and only the last one is kept. */
object ArtCache {
    private const val MAX_PX = 512
    private const val MAX_BYTES = 8 * 1024 * 1024
    private val exec = Executors.newSingleThreadExecutor { r -> Thread(r, "bcd-art").apply { isDaemon = true } }
    private val main = Handler(Looper.getMainLooper())
    private var url: String? = null
    private var bmp: Bitmap? = null
    @Volatile private var pending: String? = null
    @Volatile private var failed: String? = null

    @Synchronized fun get(u: String): Bitmap? = if (u.isNotEmpty() && u == url) bmp else null

    /** Load [u] unless it is cached / loading / already failed; [done] runs on the
     *  main thread once the bitmap is available. */
    fun request(u: String, done: () -> Unit) {
        if (!u.startsWith("https://") || u == pending || u == failed || get(u) != null) return
        pending = u
        exec.execute {
            if (pending != u) return@execute // superseded by a newer track
            val b = fetch(u)
            if (pending == u) pending = null
            if (b == null) { failed = u; return@execute }
            synchronized(this) { url = u; bmp = b }
            main.post(done)
        }
    }

    private fun fetch(u: String): Bitmap? = try {
        val c = URL(u).openConnection() as HttpURLConnection
        c.connectTimeout = 8_000; c.readTimeout = 10_000
        c.setRequestProperty("User-Agent", "Mozilla/5.0 (Linux; Android) BandcampDigger")
        try {
            if (c.responseCode !in 200..299) null
            else c.inputStream.use { readCapped(it) }?.let { decode(it) }
        } finally { c.disconnect() }
    } catch (e: Exception) {
        Log.w("BcdMedia", "artwork failed: ${e.message}"); null
    }

    private fun readCapped(input: InputStream): ByteArray? {
        val out = ByteArrayOutputStream()
        val buf = ByteArray(16 * 1024)
        while (true) {
            val n = input.read(buf)
            if (n < 0) break
            out.write(buf, 0, n)
            if (out.size() > MAX_BYTES) return null
        }
        return out.toByteArray()
    }

    private fun decode(bytes: ByteArray): Bitmap? {
        val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, o)
        if (o.outWidth <= 0 || o.outHeight <= 0) return null
        var sample = 1
        while (o.outWidth / (sample * 2) >= MAX_PX && o.outHeight / (sample * 2) >= MAX_PX) sample *= 2
        val b = BitmapFactory.decodeByteArray(bytes, 0, bytes.size,
            BitmapFactory.Options().apply { inSampleSize = sample }) ?: return null
        val big = maxOf(b.width, b.height)
        if (big <= MAX_PX) return b
        val f = MAX_PX.toFloat() / big
        return Bitmap.createScaledBitmap(b, (b.width * f).toInt().coerceAtLeast(1),
            (b.height * f).toInt().coerceAtLeast(1), true).also { if (it !== b) b.recycle() }
    }
}

/**
 * MediaSession + MediaStyle notification, modelled on Mobile Digger's MusicService:
 * Prev · Like · Play/Pause · Dislike · Next (compact: Prev, Play/Pause, Next), like /
 * dislike also as session custom actions (Android 13+ media controls), seek bar from
 * PlaybackState + duration metadata, headset / lock-screen buttons via the session.
 * Owned by [BackendService]; every user action comes back through [onAction]
 * ("play" | "pause" | "toggle" | "next" | "prev" | "seek" | "like" | "dislike" |
 * "stop", plus the internal "dismissed" when the notification is swiped away).
 * Main thread only.
 */
class MediaNotifier(
    private val svc: Service,
    private val channel: String,
    private val contentIntent: PendingIntent,
    private val onAction: (String, Long?) -> Unit,
) {
    private val pkg = svc.packageName

    /** Notification buttons and inactive-session media buttons arrive as service
     *  starts (see [pi]), routed here from BackendService.onStartCommand. A service
     *  PendingIntent — unlike a broadcast to a runtime receiver — is delivered even
     *  when the system has frozen our cached process (Android 14+ defers those
     *  broadcasts), and a notification tap lets us re-enter the foreground.
     *  Returns false if the intent isn't a media one. */
    fun handle(i: Intent?): Boolean {
        val a = i?.action ?: return false
        if (a == ACT_MEDIA_BUTTON) {
            IntentCompat.getParcelableExtra(i, Intent.EXTRA_KEY_EVENT, KeyEvent::class.java)
                ?.let { runCatching { session.controller.dispatchMediaButtonEvent(it) } }
            return true
        }
        if (!a.startsWith(PREFIX)) return false
        onAction(a.removePrefix(PREFIX), null)
        return true
    }

    private fun serviceIntent(action: String) =
        Intent(action).setClass(svc, svc.javaClass).setPackage(pkg)

    val session: MediaSessionCompat = MediaSessionCompat(svc, "BandcampDigger", null,
        // Media buttons while the session is inactive (e.g. "resume" from a headset).
        // Must be mutable: the system fills in the KeyEvent.
        PendingIntent.getService(svc, 30, serviceIntent(ACT_MEDIA_BUTTON),
            PendingIntent.FLAG_MUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    ).apply {
        setCallback(object : MediaSessionCompat.Callback() {
            override fun onPlay() = onAction("play", null)
            override fun onPause() = onAction("pause", null)
            // Stop (e.g. dismissing the Quick Settings player) must never start music.
            override fun onStop() = onAction("stop", null)
            override fun onSkipToNext() = onAction("next", null)
            override fun onSkipToPrevious() = onAction("prev", null)
            override fun onSeekTo(pos: Long) = onAction("seek", pos.coerceAtLeast(0))
            override fun onCustomAction(action: String?, extras: android.os.Bundle?) {
                when (action) { CA_LIKE -> onAction("like", null); CA_DISLIKE -> onAction("dislike", null) }
            }
        })
        setSessionActivity(contentIntent)
    }

    private var metaKey: Any? = null

    /** Push [np] into the session (metadata only when it changed). */
    fun update(np: NowPlaying?, active: Boolean) {
        if (np == null) {
            runCatching {
                session.setPlaybackState(PlaybackStateCompat.Builder()
                    .setState(PlaybackStateCompat.STATE_NONE, 0, 0f).build())
                session.isActive = false
            }
            metaKey = null
            return
        }
        val art = WaveArt.get(np)
        val key = listOf(np.title, np.artist, np.album, np.durationMs, art)
        if (key != metaKey) {
            val b = MediaMetadataCompat.Builder()
                .putString(MediaMetadataCompat.METADATA_KEY_TITLE, np.title)
                .putString(MediaMetadataCompat.METADATA_KEY_DISPLAY_TITLE, np.title)
                .putString(MediaMetadataCompat.METADATA_KEY_ARTIST, np.artist)
                .putString(MediaMetadataCompat.METADATA_KEY_DISPLAY_SUBTITLE, np.artist)
                .putString(MediaMetadataCompat.METADATA_KEY_ALBUM, np.album)
                .putLong(MediaMetadataCompat.METADATA_KEY_DURATION, if (np.durationMs > 0) np.durationMs else -1L)
            art?.let { b.putBitmap(MediaMetadataCompat.METADATA_KEY_ALBUM_ART, it) }
            runCatching { session.setMetadata(b.build()) }
            metaKey = key
        }
        var actions = PlaybackStateCompat.ACTION_PLAY or PlaybackStateCompat.ACTION_PAUSE or
            PlaybackStateCompat.ACTION_PLAY_PAUSE or PlaybackStateCompat.ACTION_STOP or
            PlaybackStateCompat.ACTION_SEEK_TO
        if (np.canNext) actions = actions or PlaybackStateCompat.ACTION_SKIP_TO_NEXT
        if (np.canPrev) actions = actions or PlaybackStateCompat.ACTION_SKIP_TO_PREVIOUS
        val state = PlaybackStateCompat.Builder()
            .setActions(actions)
            .setState(if (np.playing) PlaybackStateCompat.STATE_PLAYING else PlaybackStateCompat.STATE_PAUSED,
                np.positionNow(), if (np.playing) 1f else 0f, SystemClock.elapsedRealtime())
            .addCustomAction(PlaybackStateCompat.CustomAction.Builder(CA_LIKE,
                if (np.liked) "Unlike" else "Like",
                if (np.liked) R.drawable.ic_like_pill_on else R.drawable.ic_like_pill).build())
            .addCustomAction(PlaybackStateCompat.CustomAction.Builder(CA_DISLIKE, "Not for me",
                R.drawable.ic_dislike_pill).build())
            .build()
        runCatching {
            session.setPlaybackState(state)
            session.isActive = active
        }
    }

    fun setActive(a: Boolean) { runCatching { session.isActive = a } }

    private fun pi(code: Int, action: String): PendingIntent =
        PendingIntent.getService(svc, code, serviceIntent(PREFIX + action),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    fun build(np: NowPlaying, subText: String?, ongoing: Boolean): Notification {
        val playing = np.playing
        val b = NotificationCompat.Builder(svc, channel)
            .setSmallIcon(R.drawable.ic_stat)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setContentTitle(np.title.ifEmpty { svc.getString(R.string.app_name) })
            .setContentText(np.artist.ifEmpty { np.album })
            .setSubText(subText)
            .setLargeIcon(WaveArt.get(np))
            .setContentIntent(contentIntent)
            // Swipe (only possible while it isn't ongoing, i.e. paused): stop the session.
            .setDeleteIntent(pi(10, "dismissed"))
            .setOngoing(ongoing)
            .setAutoCancel(false)
            .setShowWhen(false)
            .setOnlyAlertOnce(true)
            .setSilent(true)
            .setCategory(NotificationCompat.CATEGORY_TRANSPORT)
            .setColor(ContextCompat.getColor(svc, R.color.bcd_brand))
        // Prev · Like · Play/Pause · Dislike · Next. Play and Pause are explicit (not a
        // toggle), so a stale button never does the opposite of what it shows.
        b.addAction(R.drawable.ic_media_prev, "Previous", pi(1, "prev"))
        b.addAction(if (np.liked) R.drawable.ic_like_pill_on else R.drawable.ic_like_pill,
            if (np.liked) "Unlike" else "Like", pi(6, "like"))
        if (playing) b.addAction(R.drawable.ic_media_pause, "Pause", pi(2, "pause"))
        else b.addAction(R.drawable.ic_media_play, "Play", pi(4, "play"))
        b.addAction(R.drawable.ic_dislike_pill, "Not for me", pi(7, "dislike"))
        b.addAction(R.drawable.ic_media_next, "Next", pi(3, "next"))
        b.setStyle(androidx.media.app.NotificationCompat.MediaStyle()
            .setMediaSession(session.sessionToken)
            .setShowActionsInCompactView(0, 2, 4))
        return b.build()
    }

    fun release() {
        runCatching { session.isActive = false; session.release() }
    }

    companion object {
        private const val PREFIX = "com.pneooma.bandcampdigger.media."
        private const val ACT_MEDIA_BUTTON = PREFIX + "BUTTON"
        private const val CA_LIKE = "bcd.like"
        private const val CA_DISLIKE = "bcd.dislike"
        private val ACTIONS = listOf("prev", "next", "play", "pause", "like", "dislike", "dismissed")
    }
}
