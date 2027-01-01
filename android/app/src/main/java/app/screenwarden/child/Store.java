package app.screenwarden.child;

import android.content.Context;
import android.content.SharedPreferences;

import java.util.HashSet;
import java.util.Set;

/** Everything the app remembers. Written from the main thread only. */
final class Store {
    private static final int KEPT_DAYS = 14;
    private final SharedPreferences prefs;

    Store(Context context) {
        prefs = context.getSharedPreferences("screenwarden", Context.MODE_PRIVATE);
    }

    String token() { return prefs.getString("token", null); }

    String child() { return prefs.getString("child", ""); }

    void pair(String token, String child) {
        prefs.edit().putString("token", token).putString("child", child).commit();
    }

    /** The parent disconnected the phone. The limits stay in force. */
    void forgetToken() { prefs.edit().remove("token").commit(); }

    Policy policy() {
        return new Policy(prefs.getInt("limit", Policy.NO_LIMIT),
                prefs.getInt("warning", 5), prefs.getInt("grace", 5));
    }

    void setPolicy(int limit, int warning, int grace) {
        prefs.edit().putInt("limit", limit).putInt("warning", warning).putInt("grace", grace).commit();
    }

    long used(String day) { return prefs.getLong("used_" + day, 0); }

    void setUsed(String day, long seconds) {
        prefs.edit().putLong("used_" + day, seconds).apply();
    }

    long extra(String day) { return prefs.getLong("extra_" + day, 0); }

    /** Both in one step, so that a grant is never kept without its id or the other way round. */
    void addExtra(String day, long seconds, Set<String> ids) {
        Set<String> all = acks();
        all.addAll(ids);
        prefs.edit().putLong("extra_" + day, extra(day) + seconds).putStringSet("acks", all).commit();
    }

    /** Commands carried out, which the server does not know yet. */
    Set<String> acks() { return new HashSet<>(prefs.getStringSet("acks", new HashSet<>())); }

    void confirmed(Set<String> ids) {
        if (ids.isEmpty()) return;
        Set<String> left = acks();
        left.removeAll(ids);
        prefs.edit().putStringSet("acks", left).commit();
    }

    void markSynced(String day, long seconds) {
        prefs.edit().putLong("synced_" + day, seconds).apply();
    }

    /** The oldest finished day whose total has not reached the server, or null. */
    String unsyncedDayBefore(String today) {
        String oldest = null;
        for (String key : prefs.getAll().keySet()) {
            if (!key.startsWith("used_")) continue;
            String day = key.substring(5);
            if (day.compareTo(today) < 0 && used(day) != prefs.getLong("synced_" + day, -1)
                    && (oldest == null || day.compareTo(oldest) < 0)) {
                oldest = day;
            }
        }
        return oldest;
    }

    void prune() {
        java.util.TreeSet<String> days = new java.util.TreeSet<>();
        for (String key : prefs.getAll().keySet()) {
            if (key.startsWith("used_")) days.add(key.substring(5));
        }
        SharedPreferences.Editor edit = prefs.edit();
        while (days.size() > KEPT_DAYS) {
            String day = days.pollFirst();
            edit.remove("used_" + day).remove("extra_" + day).remove("synced_" + day);
        }
        edit.apply();
    }

    void clear() { prefs.edit().clear().commit(); }
}
