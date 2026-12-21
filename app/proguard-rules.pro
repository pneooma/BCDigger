# JS bridge: methods called by name from the WebView.
-keepclassmembers class * {
    @android.webkit.JavascriptInterface <methods>;
}

# Called from Python through Chaquopy (jclass + reflection): keep names and members.
-keep class com.pneooma.bandcampdigger.NativeBridge { *; }
