package com.pneooma.bandcampdigger

import android.app.Application
import android.util.Log

class BcdApp : Application() {
    override fun onCreate() {
        super.onCreate()
        NativeBridge.app = this
        // Cold start: bring up Python and import the backend modules in parallel with
        // the activity inflating its views, instead of on the main thread.
        Thread({
            try { NativeBridge.py().callAttr("prewarm") }
            catch (e: Throwable) { Log.w(TAG, "Python prewarm failed: ${e.message}") }
        }, "bcd-py-warm").apply { priority = Thread.NORM_PRIORITY + 1 }.start()
    }

    private companion object {
        const val TAG = "BcdApp"
    }
}
