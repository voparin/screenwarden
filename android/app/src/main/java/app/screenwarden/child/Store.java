package app.screenwarden.child;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.HashMap;
import java.util.Iterator;
import java.util.Map;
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
    void forgetToken() {
        SharedPreferences.Editor edit = prefs.edit().remove("token");
        // Whoever pairs the phone next must not get to see them
        for (String key : prefs.getAll().keySet()) {
            if (key.startsWith("apps_")) edit.remove(key);
        }
        edit.commit();
    }

    Policy policy() {
        return new Policy(prefs.getInt("limit", Policy.NO_LIMIT),
                prefs.getInt("warning", 5), prefs.getInt("grace", 5));
    }

    void setPolicy(int limit, int warning, int grace) {
        prefs.edit().putInt("limit", limit).putInt("warning", warning).putInt("grace", grace).commit();
    }

    long used(String day) { return prefs.getLong("used_" + day, 0); }

    void setUsed(String day, long seconds, Apps apps) {
        prefs.edit().putLong("used_" + day, seconds).putString("apps_" + day, apps.json()).apply();
    }

    Apps apps(String day) { return Apps.parse(prefs.getString("apps_" + day, "[]")); }

    long extra(String day) { return prefs.getLong("extra_" + day, 0); }

    /** Both in one step, so that a grant is never kept without its id or the other way round. */
    void addExtra(String day, long seconds, Set<String> ids) {
        Map<String, Long> all = acks();
        for (String id : ids) all.put(id, Clock.now() / 1000);
        prefs.edit().putLong("extra_" + day, extra(day) + seconds)
                .putString("acks", new JSONObject(all).toString()).commit();
    }

    /** Commands carried out, which the server does not know yet, with their Unix times. */
    Map<String, Long> acks() {
        Map<String, Long> acks = new HashMap<>();
        try {
            JSONObject kept = new JSONObject(prefs.getString("acks", "{}"));
            for (Iterator<String> ids = kept.keys(); ids.hasNext(); ) {
                String id = ids.next();
                acks.put(id, kept.getLong(id));
            }
        } catch (JSONException e) {
            throw new IllegalStateException(e);
        }
        return acks;
    }

    void confirmed(Set<String> ids) {
        if (ids.isEmpty()) return;
        Map<String, Long> left = acks();
        left.keySet().removeAll(ids);
        prefs.edit().putString("acks", new JSONObject(left).toString()).commit();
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
            edit.remove("used_" + day).remove("extra_" + day).remove("synced_" + day)
                    .remove("apps_" + day);
        }
        edit.apply();
    }

    void clear() { prefs.edit().clear().commit(); }
}
