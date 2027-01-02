package app.screenwarden.child;

import android.app.KeyguardManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.app.admin.DevicePolicyManager;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.media.AudioManager;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.Log;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.text.DateFormat;
import java.util.Date;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Counts screen time, talks to the server and shows the lock screen. */
public class GuardService extends Service {
    private static final String TAG = "ScreenWarden";
    private static final int STATUS_ID = 1;
    private static final int ALERT_ID = 2;
    private static final int UPDATE_ID = 3;
    private static final long TICK_MS = 1000;
    private static final long SYNC_MS = 30_000;
    private static final long FIRST_APP_MS = 10_000;
    private static final long SAVE_SECONDS = 10;
    // A longer gap means the phone slept or the app was stopped, not that it was used
    private static final long MAX_GAP_MS = 5000;
    // Only without usage access, when we cannot see whether the dialer is still in front
    private static final long BLIND_DIAL_MS = 30_000;

    /** How the last talk with the server went, for the app's screen. Main thread only. */
    static String syncStatus = "";

    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService network = Executors.newSingleThreadExecutor();
    private Store store;
    private Foreground foreground;
    private LockOverlay overlay;
    private PowerManager power;
    private KeyguardManager keyguard;
    private AudioManager audio;
    private NotificationManager notifications;

    private String day;
    private long usedMs;
    private Apps apps;
    private String currentApp;
    private boolean toldApp;
    private long savedSeconds;
    private long lastTick;
    private long lastSync;
    private long blindDialUntil;
    private boolean syncing;
    private boolean checkingUpdate;
    private Policy.State state;
    private String statusText = "";

    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            try {
                tick();
            } catch (RuntimeException e) {
                Log.e(TAG, "Tick failed", e);
            }
            // Asleep, nothing is counted; the screen-on broadcast starts it again
            if (power.isInteractive()) main.postDelayed(this, TICK_MS);
        }
    };

    private final BroadcastReceiver screen = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            main.removeCallbacks(tick);
            main.post(tick);
        }
    };

    static void start(Context context) {
        Intent intent = new Intent(context, GuardService.class);
        if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent);
        else context.startService(intent);
    }

    @Override
    public void onCreate() {
        super.onCreate();
        store = new Store(this);
        foreground = new Foreground(this);
        overlay = new LockOverlay(this, () -> {
            blindDialUntil = SystemClock.elapsedRealtime() + BLIND_DIAL_MS;
            if (!Foreground.allowed(this)) this.overlay.hide();
        });
        power = (PowerManager) getSystemService(POWER_SERVICE);
        keyguard = (KeyguardManager) getSystemService(KEYGUARD_SERVICE);
        audio = (AudioManager) getSystemService(AUDIO_SERVICE);
        notifications = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26) {
            notifications.createNotificationChannel(new NotificationChannel(
                    "status", "Mai idő", NotificationManager.IMPORTANCE_LOW));
            notifications.createNotificationChannel(new NotificationChannel(
                    "alert", "Figyelmeztetés", NotificationManager.IMPORTANCE_HIGH));
        }
        startForeground(STATUS_ID, notification("status", "Fut", false));
        IntentFilter filter = new IntentFilter(Intent.ACTION_SCREEN_ON);
        filter.addAction(Intent.ACTION_SCREEN_OFF);
        registerReceiver(screen, filter);
        loadDay(Clock.today());
        lastTick = SystemClock.elapsedRealtime();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        lastSync = 0;
        main.removeCallbacks(tick);
        main.post(tick);
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        main.removeCallbacksAndMessages(null);
        unregisterReceiver(screen);
        overlay.hide();
        save();
        network.shutdown();
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) { return null; }

    private void loadDay(String today) {
        day = today;
        savedSeconds = store.used(today);
        usedMs = savedSeconds * 1000;
        apps = store.apps(today);
    }

    private void save() {
        if (usedMs / 1000 != savedSeconds) {
            savedSeconds = usedMs / 1000;
            store.setUsed(day, savedSeconds, apps);
        }
    }

    private void tick() {
        long now = SystemClock.elapsedRealtime();
        long gap = now - lastTick;
        lastTick = now;

        String today = Clock.today();
        if (!today.equals(day)) {
            save();
            loadDay(today);
            store.prune();
        }

        boolean interactive = power.isInteractive();
        int mode = audio.getMode();
        boolean calling = mode == AudioManager.MODE_IN_CALL || mode == AudioManager.MODE_RINGTONE;
        // The keyguard has to stay free too: it has the emergency call button
        boolean inUse = interactive && !keyguard.isKeyguardLocked() && !calling;

        Policy policy = store.policy();
        long extra = store.extra(day);
        if (inUse && policy.state(usedMs / 1000, extra) != Policy.State.LOCKED) {
            long counted = gap <= MAX_GAP_MS ? gap : 0;
            usedMs += counted;
            countApp(counted);
        } else {
            currentApp = null;
        }
        long used = usedMs / 1000;
        if (!interactive || used - savedSeconds >= SAVE_SECONDS) save();

        Policy.State next = policy.state(used, extra);
        if (next != state) {
            announce(state, next, policy, used, extra);
            state = next;
        }

        if (next == Policy.State.LOCKED && inUse) lock(now);
        else overlay.hide();

        updateStatus(policy, used, extra);
        // The first sync after the screen comes on usually still sees the keyguard
        long wait = currentApp != null && !toldApp ? FIRST_APP_MS : SYNC_MS;
        if (interactive && !syncing && store.token() != null && (lastSync == 0 || now - lastSync >= wait)) {
            sync(now);
        }
        if (interactive && !checkingUpdate && Updater.due()) checkUpdate();
    }

    private void countApp(long gap) {
        // Unpaired, there is nobody to keep it for
        String pkg = store.token() != null && Foreground.allowed(this) ? foreground.app() : null;
        if (pkg == null) {
            currentApp = null;
            return;
        }
        apps.add(pkg, apps.knows(pkg) ? null : foreground.name(pkg), gap);
        currentApp = apps.name(pkg);
    }

    private void checkUpdate() {
        checkingUpdate = true;
        // Not on the network thread: a slow download must not hold up extra time
        new Thread(() -> {
            try {
                Updater.check(this);
            } catch (Exception e) {
                Log.w(TAG, "Update check failed: " + e);
            }
            main.post(() -> {
                checkingUpdate = false;
                if (Updater.ready == null) {
                    notifications.cancel(UPDATE_ID);
                    return;
                }
                Notification n = notification("status", "Új verzió érhető el (" + Updater.ready
                        + "). Koppints ide a telepítéshez.", false);
                n.flags = n.flags & ~Notification.FLAG_ONGOING_EVENT | Notification.FLAG_AUTO_CANCEL;
                notifications.notify(UPDATE_ID, n);
            });
        }).start();
    }

    private void lock(long now) {
        boolean canSee = Foreground.allowed(this);
        if (canSee ? foreground.isAlwaysAllowedApp() : now < blindDialUntil) {
            overlay.hide();
            return;
        }
        if (overlay.show()) return;
        // The overlay permission is missing, so at least turn the screen off
        DevicePolicyManager admin = (DevicePolicyManager) getSystemService(DEVICE_POLICY_SERVICE);
        if (admin.isAdminActive(AdminReceiver.name(this))) admin.lockNow();
    }

    private void announce(Policy.State from, Policy.State to, Policy policy, long used, long extra) {
        String text;
        if (to == Policy.State.WARNING) {
            text = "Még " + Policy.minutes(policy.remaining(used, extra)) + " van mára.";
        } else if (to == Policy.State.GRACE) {
            text = "Lejárt az időd. A telefon " + Policy.minutes(policy.untilLock(used, extra))
                    + " múlva zárol, fejezd be, amit csinálsz.";
        } else {
            notifications.cancel(ALERT_ID);
            return;
        }
        notifications.notify(ALERT_ID, notification("alert", text, true));
        Toast.makeText(this, text, Toast.LENGTH_LONG).show();
    }

    private void updateStatus(Policy policy, long used, long extra) {
        String text;
        if (store.token() == null) text = "Nincs párosítva";
        else if (policy.limitMinutes == Policy.NO_LIMIT) text = "Ma eddig: " + Policy.minutes(used);
        else text = "Mára maradt: " + Policy.minutes(policy.remaining(used, extra));
        if (text.equals(statusText)) return;
        statusText = text;
        notifications.notify(STATUS_ID, notification("status", text, false));
    }

    @SuppressWarnings("deprecation")
    private Notification notification(String channel, String text, boolean alert) {
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(this, channel) : new Notification.Builder(this);
        b.setSmallIcon(R.drawable.icon_small).setContentTitle("ScreenWarden").setContentText(text)
                .setStyle(new Notification.BigTextStyle().bigText(text))
                .setContentIntent(PendingIntent.getActivity(this, 0,
                        new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE));
        if (alert) b.setPriority(Notification.PRIORITY_HIGH).setDefaults(Notification.DEFAULT_ALL).setAutoCancel(true);
        else b.setPriority(Notification.PRIORITY_LOW).setOngoing(true);
        return b.build();
    }

    private void sync(long now) {
        lastSync = now;
        syncing = true;
        save();
        String token = store.token();
        String child = store.child();
        // One day per request, so finish yesterday's total first
        String old = store.unsyncedDayBefore(day);
        String sentDay = old != null ? old : day;
        long seconds = store.used(sentDay);
        Map<String, Long> acks = store.acks();
        JSONArray report = null;
        try {
            report = store.apps(sentDay).report();
            // Without usage access, no apps means that we do not know
            if (report.length() == 0 && !Foreground.allowed(this)) report = null;
        } catch (JSONException e) {
            Log.e(TAG, "No app list", e);
        }
        JSONArray sentApps = report;
        String app = currentApp;
        toldApp = app != null;
        network.execute(() -> {
            JSONObject reply = null;
            boolean revoked = false;
            String problem = "Most nem érem el a szervert, hamarosan újra próbálom.";
            try {
                reply = Api.sync(token, child, sentDay, seconds, acks, sentApps, app);
            } catch (Api.HttpError e) {
                revoked = e.code == 401;
                problem = e.code == 429 ? "Túl sok frissítés egymás után, várj egy percet."
                        : "A szerver hibát jelzett (" + e.code + "), hamarosan újra próbálom.";
                Log.w(TAG, "Sync refused: " + e.getMessage());
            } catch (Exception e) {
                Log.w(TAG, "Sync failed: " + e);
            }
            JSONObject result = reply;
            boolean disconnected = revoked;
            String failure = problem;
            main.post(() -> {
                syncing = false;
                // An answer for an earlier pairing says nothing about this one
                boolean current = token.equals(store.token());
                if (disconnected && current) {
                    store.forgetToken();
                    apps = new Apps();
                }
                if (current) syncStatus = disconnected || result != null ? "" : failure;
                if (result == null) return;
                store.markSynced(sentDay, seconds);
                store.confirmed(acks.keySet());
                try {
                    apply(result, child);
                    if (current) syncStatus = "Frissítve: " + DateFormat.getTimeInstance().format(new Date());
                } catch (JSONException e) {
                    Log.e(TAG, "Unexpected sync reply", e);
                    if (current) syncStatus = "Hibás választ kaptam a szervertől, hamarosan újra próbálom.";
                }
            });
        });
    }

    private void apply(JSONObject reply, String child) throws JSONException {
        JSONArray commands = reply.getJSONArray("commands");
        long granted = 0;
        Set<String> done = store.acks().keySet();
        Set<String> ids = new HashSet<>();
        for (int i = 0; i < commands.length(); i++) {
            JSONObject command = commands.getJSONObject(i);
            String id = command.getString("id");
            if (done.contains(id) || !ids.add(id)) continue;
            if ("grant".equals(command.getString("type"))) {
                granted += command.getJSONObject("payload").getLong("extra_seconds");
            }
        }
        if (!ids.isEmpty()) {
            store.addExtra(Clock.today(), granted, ids);
            lastSync = 0; // Confirm it at once
        }
        if (granted > 0) {
            Toast.makeText(this, "Kaptál még " + Policy.minutes(granted) + " időt.", Toast.LENGTH_LONG).show();
        }
        JSONObject config = reply.getJSONObject("config").optJSONObject(child);
        if (config != null) {
            store.setPolicy(config.getInt("daily_limit_minutes"),
                    config.getInt("warning_minutes"), config.getInt("grace_minutes"));
        }
    }
}
