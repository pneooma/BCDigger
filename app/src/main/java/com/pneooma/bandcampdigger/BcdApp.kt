package com.pneooma.bandcampdigger

import android.app.Application
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform

class BcdApp : Application() {
    override fun onCreate() {
        super.onCreate()
        NativeBridge.app = this
        if (!Python.isStarted()) Python.start(AndroidPlatform(this))
    }
}
