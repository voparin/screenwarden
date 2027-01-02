#!/usr/bin/env bash
# Runs the device tests on the connected emulator and collects the evidence.
cd "$(dirname "$0")" || exit 1
mkdir -p out
adb install -r app/build/outputs/apk/debug/app-debug.apk || exit 1
adb install -r app/build/outputs/apk/androidTest/debug/app-debug-androidTest.apk || exit 1
adb shell am instrument -w -e class app.screenwarden.child.FlowTest app.screenwarden.child.test/androidx.test.runner.AndroidJUnitRunner | tee out/result.txt

# The app updates itself, which also ends the test run, so look at the result from here
adb push newer.apk /data/local/tmp/newer.apk
adb shell am instrument -w -e class app.screenwarden.child.UpdateTest app.screenwarden.child.test/androidx.test.runner.AndroidJUnitRunner | tee out/update.txt
sleep 5
{
  adb shell dumpsys package app.screenwarden.child | grep versionCode
  adb shell dumpsys activity services app.screenwarden.child | grep ServiceRecord
  adb shell run-as app.screenwarden.child cat shared_prefs/screenwarden.xml
} | tee out/updated.txt

adb logcat -d > out/logcat.txt
for s in 1-setup 1b-admin 2-paired 3-locked 4-dialer 5-update 6-installer; do
  adb pull "/data/local/tmp/$s.png" out/ || true
done
# am instrument exits with 0 even when tests fail
grep -q '^OK (2 tests)' out/result.txt || exit 1
grep -q 'versionCode=99' out/updated.txt || { echo "The update was not installed"; exit 1; }
grep -q 'GuardService' out/updated.txt || { echo "The app did not start again after the update"; exit 1; }
grep -q 'Teszt' out/updated.txt || { echo "The update lost the settings"; exit 1; }
