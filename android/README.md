# NOCS for Android

A thin native app around the box's web client (docs/design.md §4.3.1): a WebView on
the box's pages, mDNS discovery of the boxes (`_nocs._tcp`), and a foreground service
that turns the box's notices (`/api/notices`) into notifications with the phone
locked. Kotlin, Android 10 (API 29) and later, no Compose: plain views and
AndroidX Preference.

```sh
# JDK 21 and the Android SDK (platform 36); ANDROID_HOME or local.properties
./gradlew lint testDebugUnitTest assembleDebug   # what CI runs
adb install -r app/build/outputs/apk/debug/app-debug.apk   # io.github.jorjazo.nocs.debug
```

In an emulator, the box on the computer is `10.0.2.2:8000` (Add by address);
mDNS does not cross the emulator's network, so discovery needs a real phone on the
box's network. To have a box offer an APK, start nocsd with `NOCS_ANDROID_APK=<apk>`.

The version is the box's (`server/pyproject.toml`); the version code counts the
repository's commits, so every build of main installs over the one before.

## Releases and the signing key

`android/release.sh` builds the release APK signed with the repository's key, as
`packaging/out/nocs-android-<version>.apk`. The Packages and Image workflows build it
(`.github/workflows/android.yml`) to put it in the nocs package and in the GitHub
release, from four repository secrets:

| Secret | |
|---|---|
| `ANDROID_KEYSTORE` | the keystore (PKCS12), base64 |
| `ANDROID_KEYSTORE_PASSWORD` | its password |
| `ANDROID_KEY_ALIAS` | `nocs` |
| `ANDROID_KEY_PASSWORD` | the key's password (PKCS12: the same) |

Every release must be signed with that same key: Android refuses an update signed
with another one, and the app would have to be uninstalled first (losing its
pairings). The maintainer keeps a copy outside GitHub; without the secrets, CI
builds the packages without the app.

To build a signed APK locally: `NOCS_ANDROID_KEYSTORE=<file> NOCS_ANDROID_KEYSTORE_PASSWORD=…
NOCS_ANDROID_KEY_ALIAS=nocs NOCS_ANDROID_KEY_PASSWORD=… android/release.sh`.
