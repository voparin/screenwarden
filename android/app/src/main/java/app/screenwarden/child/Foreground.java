package app.screenwarden.child;

import android.app.AppOpsManager;
import android.app.usage.UsageEvents;
import android.app.usage.UsageStatsManager;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Process;
import android.provider.AlarmClock;
import android.telecom.TelecomManager;

import java.util.HashSet;
import java.util.Set;

/** Knows which app is in front, and which ones stay usable after time is up. */
final class Foreground {
    private static final long FIRST_LOOK_BACK_MS = 6 * 3600_000L;
    private final Context context;
    private final UsageStatsManager stats;
    private long lastQuery;
    private String current;

    Foreground(Context context) {
        this.context = context;
        stats = (UsageStatsManager) context.getSystemService(Context.USAGE_STATS_SERVICE);
    }

    @SuppressWarnings("deprecation")
    static boolean allowed(Context context) {
        AppOpsManager ops = (AppOpsManager) context.getSystemService(Context.APP_OPS_SERVICE);
        return ops.checkOpNoThrow(AppOpsManager.OPSTR_GET_USAGE_STATS, Process.myUid(),
                context.getPackageName()) == AppOpsManager.MODE_ALLOWED;
    }

    /** The phone app must stay reachable, and a ringing alarm must be possible to stop. */
    boolean isAlwaysAllowedApp() {
        String app = app();
        return app != null && alwaysAllowed().contains(app);
    }

    /** What the child sees as the app's name. */
    String name(String pkg) {
        ComponentName home = new Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME)
                .resolveActivity(context.getPackageManager());
        if (home != null && home.getPackageName().equals(pkg)) return "Kezdőképernyő";
        PackageManager packages = context.getPackageManager();
        try {
            return packages.getApplicationInfo(pkg, 0).loadLabel(packages).toString();
        } catch (PackageManager.NameNotFoundException e) {
            return pkg;
        }
    }

    /** The package in front, or null if that is not known. */
    @SuppressWarnings("deprecation")
    String app() {
        long now = System.currentTimeMillis();
        // Also covers the phone's clock being set back
        long from = lastQuery == 0 || lastQuery > now ? now - FIRST_LOOK_BACK_MS : lastQuery - 3000;
        UsageEvents events = stats.queryEvents(from, now);
        lastQuery = now;
        UsageEvents.Event event = new UsageEvents.Event();
        while (events != null && events.getNextEvent(event)) {
            if (event.getEventType() == UsageEvents.Event.MOVE_TO_FOREGROUND) {
                current = event.getPackageName();
            }
        }
        return current;
    }

    private Set<String> alwaysAllowed() {
        Set<String> apps = new HashSet<>();
        TelecomManager telecom = (TelecomManager) context.getSystemService(Context.TELECOM_SERVICE);
        if (telecom != null) apps.add(telecom.getDefaultDialerPackage());
        addHandler(apps, new Intent(Intent.ACTION_DIAL));
        addHandler(apps, new Intent(AlarmClock.ACTION_SHOW_ALARMS));
        apps.remove(null);
        // What resolves when several apps could answer: the system's chooser
        apps.remove("android");
        return apps;
    }

    private void addHandler(Set<String> apps, Intent intent) {
        ComponentName name = intent.resolveActivity(context.getPackageManager());
        if (name != null) apps.add(name.getPackageName());
    }
}
