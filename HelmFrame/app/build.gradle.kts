plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Helm Frame: the TV-side screensaver that shows photos sent from the Helm app.
// No dependencies at all - plain Android framework, so it stays tiny.
android {
    namespace = "com.helm.frame"
    compileSdk = 34

    defaultConfig {
        applicationId = "com.helm.frame"
        minSdk = 21
        targetSdk = 34
        versionCode = 1
        versionName = "1.0"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }

    // Copy the built APK next to the Helm server so the Mac/Windows builds
    // bundle it: ./gradlew assembleRelease  ->  ../HelmFrame.apk
    applicationVariants.all {
        val variant = this
        if (variant.buildType.name == "release") {
            variant.assembleProvider.get().doLast {
                variant.outputs.forEach { out ->
                    out.outputFile.copyTo(rootProject.file("../HelmFrame.apk"), overwrite = true)
                }
            }
        }
    }
}
