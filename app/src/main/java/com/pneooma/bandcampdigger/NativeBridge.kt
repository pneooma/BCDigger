package com.pneooma.bandcampdigger

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Environment
import android.provider.DocumentsContract
import android.util.Log
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File

/** Static helpers called from Python (hooks) and from the JS bridge. Holds only
 *  the Application context — never an Activity or a View. */
object NativeBridge {
    private const val TAG = "BcdNative"
    @JvmStatic lateinit var app: android.app.Application
    private val pyLock = Any()

    /** Start Chaquopy on first use. Slow (unpacks/loads the interpreter), so keep it
     *  off the main thread: BcdApp warms it on a background thread at process start. */
    fun ensurePython() {
        if (Python.isStarted()) return
        synchronized(pyLock) { if (!Python.isStarted()) Python.start(AndroidPlatform(app)) }
    }

    @JvmStatic fun filesDir(): String = app.filesDir.absolutePath
    @Suppress("DEPRECATION")
    @JvmStatic fun downloadsDir(): String =
        Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS).absolutePath
    @JvmStatic fun musicDir(): String =
        (app.getExternalFilesDir(Environment.DIRECTORY_MUSIC) ?: app.filesDir).absolutePath

    @JvmStatic fun openUrl(url: String) {
        try {
            app.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (e: Exception) { Log.w(TAG, "openUrl failed", e) }
    }

    @JvmStatic fun copyText(text: String): Boolean = try {
        val cm = app.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
        cm.setPrimaryClip(ClipData.newPlainText("Bandcamp Digger", text)); true
    } catch (e: Exception) { Log.w(TAG, "copyText failed", e); false }

    /** Open the folder in the Files app (DocumentsUI). */
    @JvmStatic fun openFolder(path: String): Boolean {
        val root = Environment.getExternalStorageDirectory().absolutePath
        val rel = if (path.startsWith("$root/")) path.removePrefix("$root/") else "Download"
        val docId = "primary:$rel"
        val uri = DocumentsContract.buildDocumentUri("com.android.externalstorage.documents", docId)
        val base = Intent(Intent.ACTION_VIEW).setDataAndType(uri, DocumentsContract.Document.MIME_TYPE_DIR)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_GRANT_READ_URI_PERMISSION)
        for (pkg in listOf("com.google.android.documentsui", "com.android.documentsui", null)) {
            try {
                val i = Intent(base); if (pkg != null) i.setPackage(pkg)
                app.startActivity(i); return true
            } catch (e: Exception) { Log.d(TAG, "openFolder via $pkg failed: ${e.message}") }
        }
        return try {
            app.startActivity(Intent(android.app.DownloadManager.ACTION_VIEW_DOWNLOADS).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)); true
        } catch (e: Exception) { false }
    }

    @JvmStatic fun scanFile(path: String) {
        android.media.MediaScannerConnection.scanFile(app, arrayOf(path), null, null)
    }

    fun py(): PyObject { ensurePython(); return Python.getInstance().getModule("bcd_android") }

    /** Call a bcd_android function and return its result as real JSON. Those
     *  functions already return a json.dumps() string; a dict (whose toString() is
     *  Python repr — 'logged_in': True — not JSON) is serialised here. Never
     *  json.dumps a str again: that double-encodes it into a JSON string literal. */
    fun pyJson(name: String, vararg args: Any): String {
        val r = py().callAttr(name, *args)
        val py = Python.getInstance()
        val isStr = py.builtins.callAttr("isinstance", r, py.builtins["str"]).toBoolean()
        return if (isStr) r.toString() else py.getModule("json").callAttr("dumps", r).toString()
    }

    fun logoutNative() {
        val r = py().callAttr("logout").toString()
        android.webkit.CookieManager.getInstance().apply {
            removeAllCookies(null); flush()
        }
        return Unit.let { Log.i(TAG, "logout: $r") }
    }
}

