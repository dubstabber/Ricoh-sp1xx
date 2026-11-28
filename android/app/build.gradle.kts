import java.util.Properties

plugins {
    id("com.android.application")
}

// Release signing: android/keystore.properties (never commit it or the key)
// with storeFile, storePassword, keyAlias and keyPassword. Without it,
// assembleRelease makes an unsigned APK.
val releaseSigning = Properties().apply {
    val f = rootProject.file("keystore.properties")
    if (f.exists()) f.inputStream().use { load(it) }
}

android {
    namespace = "sp1xx.app"
    compileSdk = 36
    ndkVersion = "28.2.13676358"

    defaultConfig {
        applicationId = "sp1xx.app"
        minSdk = 29
        targetSdk = 36
        versionCode = 1
        versionName = "0.1"
        ndk {
            abiFilters += listOf("arm64-v8a")
        }
    }

    externalNativeBuild {
        cmake {
            path = file("src/main/cpp/CMakeLists.txt")
            version = "3.31.6"
        }
    }

    signingConfigs {
        if (releaseSigning.getProperty("storeFile") != null) {
            create("release") {
                storeFile = rootProject.file(releaseSigning.getProperty("storeFile"))
                storePassword = releaseSigning.getProperty("storePassword")
                keyAlias = releaseSigning.getProperty("keyAlias")
                keyPassword = releaseSigning.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("release")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    testOptions {
        unitTests.all { test ->
            test.maxHeapSize = "256m" // about a phone's: the decryptor's memory limits must hold
            // -Psp1xx.pdfCorpus=DIR: also decrypt the cases in DIR/cases.tsv;
            // -Psp1xx.pdfOut=DIR: keep the decrypted copies there
            for (key in listOf("sp1xx.pdfCorpus", "sp1xx.pdfOut")) {
                project.findProperty(key)?.let { test.systemProperty(key, it.toString()) }
            }
        }
    }
}

dependencies {
    // host-side unit tests of the PDF decryptor (not in the app)
    testImplementation("junit:junit:4.13.2")
}
