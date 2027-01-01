package app.screenwarden.child;

import android.os.SystemClock;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;

/** Uses the server's time once known, so changing the phone's date gives no new day. */
final class Clock {
    private static volatile long offset;
    private static volatile boolean known;

    static void onServerTime(long millis) {
        if (millis <= 0) return;
        offset = millis - SystemClock.elapsedRealtime();
        known = true;
    }

    static long now() {
        return known ? offset + SystemClock.elapsedRealtime() : System.currentTimeMillis();
    }

    static String today() {
        return new SimpleDateFormat("yyyy-MM-dd", Locale.US).format(new Date(now()));
    }
}
