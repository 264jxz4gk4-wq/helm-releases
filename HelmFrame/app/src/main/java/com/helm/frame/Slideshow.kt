package com.helm.frame

import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.util.TypedValue
import android.view.Gravity
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import java.io.File

/** Where Helm puts the photos (sent over adb from the Mac/Windows server). */
fun photoDir(): File =
    File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_PICTURES), "HelmFrame")

/** Slideshow settings, set by Helm through SettingsReceiver. */
class FrameSettings(context: Context) {
    private val prefs = context.getSharedPreferences("frame", Context.MODE_PRIVATE)
    val intervalSeconds: Int get() = prefs.getInt("interval", 15).coerceIn(3, 3600)
    val shuffle: Boolean get() = prefs.getBoolean("shuffle", true)
    val fill: Boolean get() = prefs.getString("fit", "fill") != "fit"
}

/**
 * Full-screen photo slideshow with a cross-fade, used by both the screensaver
 * and the preview activity. Images are decoded on a background thread and
 * scaled down to the screen size so even a 1 GB TV box doesn't run out of memory.
 */
class SlideshowView(context: Context) : FrameLayout(context) {
    private val settings = FrameSettings(context)
    private val views = arrayOf(ImageView(context), ImageView(context))
    private var front = 0
    private val main = Handler(Looper.getMainLooper())
    private var queue = ArrayDeque<File>()
    private var running = false
    private val empty = TextView(context).apply {
        setText(R.string.empty)
        setTextColor(Color.WHITE)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f)
        gravity = Gravity.CENTER
        visibility = GONE
    }

    init {
        setBackgroundColor(Color.BLACK)
        for (v in views) {
            v.scaleType = if (settings.fill) ImageView.ScaleType.CENTER_CROP else ImageView.ScaleType.FIT_CENTER
            v.alpha = 0f
            addView(v, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT))
        }
        addView(empty, LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT))
    }

    fun start() {
        if (running) return
        running = true
        next()
    }

    fun stop() {
        running = false
        main.removeCallbacksAndMessages(null)
    }

    private fun photos(): List<File> =
        (photoDir().listFiles() ?: emptyArray())
            .filter { it.isFile && it.name.lowercase().let { n -> n.endsWith(".jpg") || n.endsWith(".jpeg") || n.endsWith(".png") || n.endsWith(".webp") } }
            .sortedBy { it.name }

    private fun next() {
        if (!running) return
        if (queue.isEmpty()) {
            // Re-read the folder each round so newly sent photos show up.
            val all = photos()
            queue = ArrayDeque(if (settings.shuffle) all.shuffled() else all)
        }
        val file = queue.removeFirstOrNull()
        if (file == null) {
            empty.visibility = VISIBLE
            main.postDelayed({ next() }, 10_000)
            return
        }
        empty.visibility = GONE
        val w = width.takeIf { it > 0 } ?: resources.displayMetrics.widthPixels
        val h = height.takeIf { it > 0 } ?: resources.displayMetrics.heightPixels
        Thread {
            val bmp = decode(file, w, h)
            main.post {
                if (!running) return@post
                if (bmp == null) { next(); return@post }
                show(bmp)
                main.postDelayed({ next() }, settings.intervalSeconds * 1000L)
            }
        }.start()
    }

    private fun show(bmp: Bitmap) {
        val incoming = views[1 - front]
        val outgoing = views[front]
        incoming.setImageBitmap(bmp)
        incoming.animate().alpha(1f).setDuration(1200).start()
        outgoing.animate().alpha(0f).setDuration(1200).withEndAction {
            outgoing.setImageDrawable(null)
        }.start()
        front = 1 - front
    }

    private fun decode(file: File, reqW: Int, reqH: Int): Bitmap? = try {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.path, bounds)
        var sample = 1
        while (bounds.outWidth / (sample * 2) >= reqW && bounds.outHeight / (sample * 2) >= reqH) sample *= 2
        BitmapFactory.decodeFile(file.path, BitmapFactory.Options().apply { inSampleSize = sample })
    } catch (e: Throwable) {
        null
    }
}
