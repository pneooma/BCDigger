plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("com.chaquo.python")
}

// The Python backend lives in backend/ (backend/app/*.py, backend/app/web,
// backend/bandcamp_bot.py). It is synced into build/generated/bcd-python, which
// Chaquopy packages as an extra source dir. Tests are left out.
val repoRoot = rootProject.projectDir.resolve("backend")
val bcdPythonDir = layout.buildDirectory.dir("generated/bcd-python")

val syncBcdPython by tasks.registering(Sync::class) {
    into(bcdPythonDir)
    from(repoRoot) { include("bandcamp_bot.py") }
    from(File(repoRoot, "app")) {
        into("app")
        include("*.py", "web/**")
        exclude("native.py", "**/__pycache__/**", "**/*.pyc", "web/AppIcon.icns", "web/icon-1024.png", "web/DESIGN.md")
    }
    doLast {
        // make `app` a regular package so Chaquopy's extractPackages can unpack it
        val init = bcdPythonDir.get().asFile.resolve("app/__init__.py")
        if (!init.exists()) init.writeText("")
    }
}

android {
    namespace = "com.pneooma.bandcampdigger"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.pneooma.bandcampdigger"
        minSdk = 31
        targetSdk = 36
        versionCode = 1
        versionName = "3.2.1-android"
        ndk { abiFilters += listOf("arm64-v8a") }
    }
    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions { jvmTarget = "17" }
}

chaquopy {
    defaultConfig {
        version = "3.12"
        buildPython("/opt/homebrew/bin/python3.12")
        extractPackages("app")
    }
    sourceSets {
        getByName("main") {
            srcDir(bcdPythonDir)
        }
    }
}

// Run the sync before Chaquopy gathers the Python sources
tasks.configureEach {
    if (name.contains("PythonSources", ignoreCase = true) ||
        (name.contains("Python", ignoreCase = true) && name.startsWith("merge"))) {
        dependsOn(syncBcdPython)
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.13.1")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("androidx.activity:activity-ktx:1.9.3")
    // MediaSessionCompat + NotificationCompat.MediaStyle for the playback notification
    implementation("androidx.media:media:1.7.0")
}
