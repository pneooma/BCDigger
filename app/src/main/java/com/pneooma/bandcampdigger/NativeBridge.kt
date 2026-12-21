package com.pneooma.bandcampdigger

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Environment
import android.provider.DocumentsContract
import android.util.Log
import com.chaquo.python.Python
import java.io.File

/** Static helpers called from Python (hooks) and from the JS bridge. */
object NativeBridge {
    private const val TAG = "BcdNative"
    @JvmStatic lateinit var app: android.app.Application

    @JvmStatic fun filesDir(): String = app.filesDir.absolutePath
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

    fun py() = Python.getInstance().getModule("bcd_android")

    /** Call a bcd_android function and return its result as real JSON (a Python
     *  dict's toString() is Python repr — 'logged_in': True — not JSON). */
    fun pyJson(name: String, vararg args: Any): String =
        Python.getInstance().getModule("json").callAttr("dumps", py().callAttr(name, *args)).toString()

    fun logoutNative() {
        val r = py().callAttr("logout").toString()
        android.webkit.CookieManager.getInstance().apply {
            removeAllCookies(null); flush()
        }
        return Unit.let { Log.i(TAG, "logout: $r") }
    }
}

