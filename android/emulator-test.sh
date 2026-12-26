#!/usr/bin/env bash
# Runs the device tests on the connected emulator and collects the evidence.
cd "$(dirname "$0")" || exit 1
mkdir -p out
adb install -r app/build/outputs/apk/debug/app-debug.apk || exit 1
adb install -r app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk || exit 1
adb shell am instrument -w app.screenwarden.child.test/androidx.test.runner.AndroidJUnitRunner | tee out/result.txt
adb logcat -d > out/logcat.txt
for s in 1-setup 1b-admin 2-paired 3-locked 4-dialer; do
  adb pull "/data/local/tmp/$s.png" out/ || true
done
# am instrument exits with 0 even when tests fail
grep -q '^OK (2 tests)' out/result.txt
