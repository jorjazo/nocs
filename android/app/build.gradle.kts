plugins {
    id("com.android.application")
}

// The app's version is the box's (server/pyproject.toml); its code counts the
// repository's commits, so that every build of main installs over the last one.
val pyproject = rootDir.resolve("../server/pyproject.toml").readText()
val boxVersion = Regex("""(?m)^version = "(.+)"""").find(pyproject)!!.groupValues[1]
val commits = providers.exec {
    commandLine("git", "rev-list", "--count", "HEAD")
    isIgnoreExitValue = true
}.standardOutput.asText.map { it.trim().toIntOrNull() ?: 1 }

// Release builds are signed with the key in these variables (CI's secrets); without
// them the release APK is left unsigned.
val keystore = System.getenv("NOCS_ANDROID_KEYSTORE")?.takeIf { it.isNotBlank() }

android {
    namespace = "io.github.jorjazo.nocs"
    compileSdk = 36

    defaultConfig {
        applicationId = "io.github.jorjazo.nocs"
        minSdk = 29
        targetSdk = 36
        versionCode = commits.get()
        versionName = boxVersion
    }

    signingConfigs {
        if (keystore != null) {
            create("release") {
                storeFile = file(keystore)
                storePassword = System.getenv("NOCS_ANDROID_KEYSTORE_PASSWORD")
                keyAlias = System.getenv("NOCS_ANDROID_KEY_ALIAS")
                keyPassword = System.getenv("NOCS_ANDROID_KEY_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"), "proguard-rules.pro")
            if (keystore != null) signingConfig = signingConfigs.getByName("release")
        }
        debug {
            applicationIdSuffix = ".debug"
        }
    }

    buildFeatures {
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    lint {
        warningsAsErrors = false
        abortOnError = true
        // New versions of the libraries and of Android's APIs come with the next change
        // that needs them.
        disable += setOf("GradleDependency", "NewerVersionAvailable", "AndroidGradlePluginVersion", "OldTargetApi")
    }
}

dependencies {
    implementation("androidx.core:core-ktx:1.17.0")
    implementation("androidx.appcompat:appcompat:1.7.1")
    implementation("androidx.preference:preference-ktx:1.2.1")
    implementation("com.google.android.material:material:1.13.0")
    implementation("com.squareup.okhttp3:okhttp:5.4.0")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20250517")
}
