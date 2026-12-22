package com.pneooma.bandcampdigger

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Rect
import android.graphics.RectF
import android.graphics.Shader
import android.util.Log

private const val TAG = "BcdMedia"

/**
 * Notification cover with the track's waveform laid exactly under the system media
 * card's seek bar, mirrored around the seek line, so the moving dot shows where you are
 * in the track — the same picture Mobile Digger's notification uses (ported from its
 * WaveformShare.render). With a cover, the cover is the background (square-cropped and
 * darkened, most of all around the seek line); without one, a dark gradient.
 *
 * The page sends the bars (C6 `wave`); the composed bitmap is memoized for the current
 * (cover, waveform) pair, so it's rendered once per track / artwork change.
 */
object WaveArt {
    private const val SIZE = 768
    // Where the Android 13+ media card's seek bar lands on the picture (the card scales the
    // art to its width W and centres it vertically). The track itself sits at FIXED
    // pixel offsets from the card edges, whatever W is — measured on the Pixel 10 with
    // this app's 5-action layout: starts 130 px from the left edge, ends 341 px from the
    // right edge (Like / Not-for-me sit there), 124 px below the card's centre line.
    // So the picture can only line up for one card width. W varies with how many other
    // players peek in the carousel beside ours: ~1008 px with none (where Mobile
    // Digger's 13.0% / 66.1% / 62.5% come from), 882 px in the fully expanded panel
    // with one peeking, 757 px in the half-pulled shade with two. Aligned for the fully
    // expanded panel, where the player is normally looked at.
    private const val CARD_W = 882f
    private const val SEEK_START = 130f / CARD_W
    private const val SEEK_END = 1f - 341f / CARD_W
    private const val SEEK_Y = 0.5f + 124f / CARD_W
    // Half-height of the tallest bar: clear of the artist line above and the card edge below.
    private const val MAX_HALF = 0.056f

    private var key: Any? = null
    private var out: Bitmap? = null

    /** Cover with the waveform drawn in, the plain cover if there's no waveform yet, or
     *  null if there's neither. Main thread. */
    fun get(np: NowPlaying): Bitmap? {
        val cover = ArtCache.get(np.artUrl)
        if (np.wave.isEmpty()) return cover
        val k = listOf(np.artUrl, cover?.let { System.identityHashCode(it) }, np.wave.contentHashCode())
        if (k == key) return out
        val bmp = try { render(np.wave, cover) } catch (e: Throwable) {
            Log.w(TAG, "waveform art failed: ${e.message}"); cover
        }
        key = k; out = bmp
        return bmp
    }

    private fun render(samples: IntArray, cover: Bitmap?, size: Int = SIZE): Bitmap {
        val bmp = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
        val c = Canvas(bmp)
        val s = size.toFloat()
        if (cover != null && cover.width > 0 && cover.height > 0) {
            val side = minOf(cover.width, cover.height)
            val src = Rect((cover.width - side) / 2, (cover.height - side) / 2,
                (cover.width + side) / 2, (cover.height + side) / 2)
            c.drawBitmap(cover, src, RectF(0f, 0f, s, s), Paint(Paint.FILTER_BITMAP_FLAG))
            // Darken a little everywhere and a lot in the band around the seek line, so the
            // bars (and the card's own text) stay readable on any cover.
            val bandTop = SEEK_Y - MAX_HALF * 2.2f
            val bandBot = SEEK_Y + MAX_HALF * 2.2f
            c.drawPaint(Paint().apply { color = 0x59000000 })
            c.drawRect(0f, 0f, s, s, Paint().apply {
                shader = LinearGradient(0f, 0f, 0f, s,
                    intArrayOf(0x00000000, 0x00000000, 0x99000000.toInt(), 0x99000000.toInt(), 0x00000000),
                    floatArrayOf(0f, bandTop - 0.08f, bandTop, bandBot, (bandBot + 0.08f).coerceAtMost(1f)),
                    Shader.TileMode.CLAMP)
            })
        } else {
            c.drawPaint(Paint().apply {
                shader = LinearGradient(0f, 0f, 0f, s, 0xFF111827.toInt(), 0xFF0B1020.toInt(), Shader.TileMode.CLAMP)
            })
        }
        if (samples.isEmpty()) return bmp

        val x0 = s * SEEK_START
        val x1 = s * SEEK_END
        val mid = s * SEEK_Y
        val maxH = s * MAX_HALF
        val bars = minOf(150, samples.size)
        val step = (x1 - x0) / bars
        val barW = step * 0.6f
        val peak = (samples.maxOrNull() ?: 1).coerceAtLeast(1)
        // Mastered club tracks sit near full level everywhere: stretch from the quiet parts
        // (5th percentile, softened) to the peak so breakdowns and drops stand out.
        val lo = (samples.sorted()[samples.size / 20] * 0.6f).coerceAtMost(peak * 0.8f)
        val span = (peak - lo).coerceAtLeast(1f)
        val paint = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            shader = LinearGradient(x0, 0f, x1, 0f, 0xFF22C55E.toInt(), 0xFF22D3EE.toInt(), Shader.TileMode.CLAMP)
        }
        val r = RectF()
        for (i in 0 until bars) {
            val a = i * samples.size / bars
            val b = ((i + 1) * samples.size / bars).coerceAtLeast(a + 1).coerceAtMost(samples.size)
            var v = 0
            for (j in a until b) if (samples[j] > v) v = samples[j]
            val h = (maxH * (0.08f + 0.92f * ((v - lo) / span).coerceIn(0f, 1f))).coerceAtLeast(s * 0.003f)
            // Bar centred on its time slot, so bar i sits under the seek dot at that moment.
            val x = x0 + i * step + (step - barW) / 2
            r.set(x, mid - h, x + barW, mid + h)
            c.drawRoundRect(r, barW / 2, barW / 2, paint)
        }
        return bmp
    }
}
