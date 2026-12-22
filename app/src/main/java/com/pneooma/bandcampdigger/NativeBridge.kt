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

    /** Opens a web link in another app. Only http(s)/mailto, and only activities
     *  that declare themselves BROWSABLE (what a browser link could open anyway):
     *  a URL from the page or a Bandcamp response can't reach file:/content:
     *  URIs or arbitrary non-browsable components. */
    @JvmStatic fun openUrl(url: String) {
        val uri = try { Uri.parse(url) } catch (_: Exception) { null }
        val scheme = uri?.scheme?.lowercase()
        if (uri == null || scheme !in OPENABLE_SCHEMES) { Log.w(TAG, "openUrl refused a $scheme: link"); return }
        try {
            app.startActivity(Intent(Intent.ACTION_VIEW, uri)
                .addCategory(Intent.CATEGORY_BROWSABLE)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (e: Exception) { Log.w(TAG, "openUrl failed: ${e.javaClass.simpleName}") }
    }
    private val OPENABLE_SCHEMES = setOf("http", "https", "mailto")

    /** At-rest protection for the Bandcamp session and the inbox app password
     *  (Python: platform_hooks.seal/unseal). AES-256-GCM with a key that lives in
     *  the Android Keystore and never leaves it, so a copy of the app's files
     *  (backup, device transfer, forensic image) is useless without this device.
     *  Returns "k1:" + base64(iv | ciphertext+tag), or null on any failure (the
     *  caller then keeps its old behaviour). */
    @JvmStatic fun seal(plain: String): String? = try {
        val c = javax.crypto.Cipher.getInstance(AES_MODE)
        c.init(javax.crypto.Cipher.ENCRYPT_MODE, secretKey())
        val ct = c.doFinal(plain.toByteArray(Charsets.UTF_8))
        SEAL_PREFIX + android.util.Base64.encodeToString(c.iv + ct, android.util.Base64.NO_WRAP)
    } catch (e: Exception) { Log.w(TAG, "seal failed: ${e.javaClass.simpleName}"); null }

    /** Inverse of [seal]; null if the blob is malformed, tampered with, or the
     *  Keystore key is gone (e.g. the data was restored onto another device). */
    @JvmStatic fun unseal(blob: String): String? = try {
        require(blob.startsWith(SEAL_PREFIX))
        val raw = android.util.Base64.decode(blob.substring(SEAL_PREFIX.length), android.util.Base64.NO_WRAP)
        require(raw.size > GCM_IV_LEN)
        val c = javax.crypto.Cipher.getInstance(AES_MODE)
        c.init(javax.crypto.Cipher.DECRYPT_MODE, secretKey(),
            javax.crypto.spec.GCMParameterSpec(128, raw, 0, GCM_IV_LEN))
        String(c.doFinal(raw, GCM_IV_LEN, raw.size - GCM_IV_LEN), Charsets.UTF_8)
    } catch (e: Exception) { Log.w(TAG, "unseal failed: ${e.javaClass.simpleName}"); null }

    private const val KEY_ALIAS = "bcd_secrets_v1"
    private const val SEAL_PREFIX = "k1:"
    private const val AES_MODE = "AES/GCM/NoPadding"
    private const val GCM_IV_LEN = 12
    private val keyLock = Any()

    private fun secretKey(): javax.crypto.SecretKey = synchronized(keyLock) {
        val ks = java.security.KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (ks.getKey(KEY_ALIAS, null) as? javax.crypto.SecretKey) ?: run {
            val gen = javax.crypto.KeyGenerator.getInstance(
                android.security.keystore.KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
            gen.init(android.security.keystore.KeyGenParameterSpec.Builder(KEY_ALIAS,
                    android.security.keystore.KeyProperties.PURPOSE_ENCRYPT or
                        android.security.keystore.KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(android.security.keystore.KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(android.security.keystore.KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .setRandomizedEncryptionRequired(true)
                .build())
            gen.generateKey()
        }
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

    /** Origin of the local web UI the API secret was last installed for. */
    @Volatile private var tokenOrigin: String? = null

    /** Put this launch's local-API secret into the WebView's cookie jar for [origin]
     *  (switches the server to strict mode). Never logged, never shared. */
    fun installWebToken(origin: String) {
        try {
            val ck = py().callAttr("web_cookie").toString()
            android.webkit.CookieManager.getInstance().apply { setCookie(origin, ck); flush() }
            tokenOrigin = origin
        } catch (e: Throwable) {
            Log.w(TAG, "could not install the local API secret: ${e.javaClass.simpleName}")
        }
    }

    fun logoutNative() {
        val r = py().callAttr("logout").toString()
        android.webkit.CookieManager.getInstance().apply {
            // removal is asynchronous: put the local-API secret back once it's done
            removeAllCookies { tokenOrigin?.let { installWebToken(it) } }; flush()
        }
        Log.i(TAG, "logout: $r")
    }
}

