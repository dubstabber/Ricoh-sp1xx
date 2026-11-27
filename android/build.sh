#!/bin/sh
# Build the Android app: ./build.sh [gradle tasks...] (default: assembleDebug).
# For publishing: ./build.sh assembleRelease (see keystore.properties in
# app/build.gradle.kts); debug builds have test hooks and a debug key.
# Needs the Android SDK (ANDROID_HOME or ~/Android/Sdk) and a full JDK 17
# or 21: $JAVA_HOME if it has javac, otherwise ~/Android/jdk-21.
set -eu
cd "$(dirname "$0")"
if [ -z "${JAVA_HOME:-}" ] || [ ! -x "$JAVA_HOME/bin/javac" ]; then
  JAVA_HOME="$HOME/Android/jdk-21"
fi
export JAVA_HOME
SDK="${ANDROID_HOME:-$HOME/Android/Sdk}"
[ -f local.properties ] || echo "sdk.dir=$SDK" > local.properties
[ -f third_party/libusb-1.0.30/libusb/core.c ] || ./fetch-deps.sh
[ $# -gt 0 ] || set -- assembleDebug
exec ./gradlew "$@"
