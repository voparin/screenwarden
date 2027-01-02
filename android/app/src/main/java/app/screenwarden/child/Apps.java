package app.screenwarden.child;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/** How long each app was in front on one day: names and times, nothing else. */
final class Apps {
    private static final int SENT = 100;

    static final class App {
        final String name;
        long ms;

        App(String name, long ms) {
            this.name = name;
            this.ms = ms;
        }
    }

    private final Map<String, App> byPackage = new HashMap<>();

    static Apps parse(String json) {
        Apps apps = new Apps();
        try {
            JSONArray kept = new JSONArray(json);
            for (int i = 0; i < kept.length(); i++) {
                JSONObject app = kept.getJSONObject(i);
                apps.byPackage.put(app.getString("package"), new App(app.getString("name"), app.getLong("ms")));
            }
        } catch (JSONException e) {
            throw new IllegalStateException(e);
        }
        return apps;
    }

    boolean knows(String pkg) { return byPackage.containsKey(pkg); }

    String name(String pkg) { return byPackage.get(pkg).name; }

    void add(String pkg, String name, long ms) {
        App app = byPackage.get(pkg);
        if (app == null) byPackage.put(pkg, new App(name, ms));
        else app.ms += ms;
    }

    /** The longest first. */
    List<App> sorted() {
        List<App> all = new ArrayList<>(byPackage.values());
        Collections.sort(all, (a, b) -> Long.compare(b.ms, a.ms));
        return all;
    }

    /** What the phone keeps. */
    String json() {
        JSONArray out = new JSONArray();
        try {
            for (Map.Entry<String, App> e : byPackage.entrySet()) {
                out.put(new JSONObject().put("package", e.getKey()).put("name", e.getValue().name)
                        .put("ms", e.getValue().ms));
            }
        } catch (JSONException e) {
            throw new IllegalStateException(e);
        }
        return out.toString();
    }

    /** What the parent gets to see. */
    JSONArray report() throws JSONException {
        JSONArray out = new JSONArray();
        for (App app : sorted()) {
            if (out.length() == SENT || app.ms < 1000) break;
            out.put(new JSONObject().put("name", app.name).put("seconds", app.ms / 1000));
        }
        return out;
    }
}
