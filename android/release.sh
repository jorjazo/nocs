#!/usr/bin/env bash
# Build the Android app's release APK, signed, as $OUT/nocs-android-<version>.apk.
#
#   android/release.sh            prints the APK's path on its last line
#
# The signing key comes from CI's secrets (or the maintainer's copy, see
# docs/user/android.md): NOCS_ANDROID_KEYSTORE_BASE64 (the keystore, base64),
# NOCS_ANDROID_KEYSTORE_PASSWORD, NOCS_ANDROID_KEY_ALIAS, NOCS_ANDROID_KEY_PASSWORD;
# or NOCS_ANDROID_KEYSTORE, the keystore's path. Without a key it builds nothing
# (a fork's CI): an unsigned APK does not install. Every release must be signed with
# the same key, or phones refuse it as an update.
#
# Environment: OUT [packaging/out]; JAVA_HOME and ANDROID_HOME as Gradle needs them.
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
out=${OUT:-$repo/packaging/out}
mkdir -p "$out"

if [[ -z ${NOCS_ANDROID_KEYSTORE:-} && -n ${NOCS_ANDROID_KEYSTORE_BASE64:-} ]]; then
    keystore=$(mktemp --suffix=.jks)
    trap 'rm -f "$keystore"' EXIT
    base64 -d <<<"$NOCS_ANDROID_KEYSTORE_BASE64" >"$keystore"
    export NOCS_ANDROID_KEYSTORE=$keystore
fi
if [[ -z ${NOCS_ANDROID_KEYSTORE:-} ]]; then
    echo "no signing key (NOCS_ANDROID_KEYSTORE_BASE64): no APK" >&2
    exit 0
fi

(cd "$repo/android" && ./gradlew --no-daemon --console=plain assembleRelease)
version=$(sed -n 's/^version = "\(.*\)"/\1/p' "$repo/server/pyproject.toml" | head -1)
apk=$out/nocs-android-$version.apk
cp "$repo/android/app/build/outputs/apk/release/app-release.apk" "$apk"
echo "$apk"
