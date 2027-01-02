package app.screenwarden.child;

import android.app.Activity;
import android.app.admin.DevicePolicyManager;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.text.InputType;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import java.util.Locale;
import java.util.Objects;

/** Setup for the parent, then today's numbers for the child. Has no way to switch off. */
public class MainActivity extends Activity {
    private final Handler main = new Handler(Looper.getMainLooper());
    private Store store;
    private LinearLayout box;
    private String nameDraft = "";
    private String codeDraft = "";
    private EditText name;
    private EditText code;
    private TextView used;
    private TextView left;
    private TextView synced;
    private TextView apps;
    private String offered;

    private final Runnable refresh = new Runnable() {
        @Override
        public void run() {
            // The parent disconnected the phone while this was open
            if (used != null && (store.token() == null || !Objects.equals(offered, Updater.ready))) render();
            if (used != null) showToday();
            main.postDelayed(this, 1000);
        }
    };

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        store = new Store(this);
        nameDraft = saved != null ? saved.getString("name", "") : store.child();
        codeDraft = saved != null ? saved.getString("code", "") : "";
        box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (20 * getResources().getDisplayMetrics().density);
        box.setPadding(pad, pad, pad, pad);
        ScrollView scroll = new ScrollView(this);
        scroll.addView(box);
        setContentView(scroll);
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        keepDrafts();
        out.putString("name", nameDraft);
        out.putString("code", codeDraft);
    }

    @Override
    protected void onResume() {
        super.onResume();
        GuardService.start(this);
        render();
        main.postDelayed(refresh, 1000);
    }

    @Override
    protected void onPause() {
        main.removeCallbacks(refresh);
        keepDrafts();
        super.onPause();
    }

    private void keepDrafts() {
        if (name == null) return;
        nameDraft = name.getText().toString();
        codeDraft = code.getText().toString();
    }

    private void render() {
        box.removeAllViews();
        name = null;
        code = null;
        used = null;
        offered = Updater.ready;
        if (offered != null) renderUpdate();
        boolean admin = ((DevicePolicyManager) getSystemService(DEVICE_POLICY_SERVICE))
                .isAdminActive(AdminReceiver.name(this));
        boolean ready = Settings.canDrawOverlays(this) && Foreground.allowed(this) && admin;
        if (!ready) {
            text("Engedélyek", 22);
            text("Mindhárom kell. Engedélyezés után a Vissza gombbal gyere vissza ide.", 15);
            step("1. Megjelenítés más appok felett", Settings.canDrawOverlays(this), new Intent(
                    Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:" + getPackageName())));
            step("2. Használati adatok elérése", Foreground.allowed(this),
                    new Intent(Settings.ACTION_USAGE_ACCESS_SETTINGS));
            step("3. Eszközkezelő", admin, new Intent(DevicePolicyManager.ACTION_ADD_DEVICE_ADMIN)
                    .putExtra(DevicePolicyManager.EXTRA_DEVICE_ADMIN, AdminReceiver.name(this))
                    .putExtra(DevicePolicyManager.EXTRA_ADD_EXPLANATION,
                            "Így a ScreenWardent nem lehet egy mozdulattal törölni."));
        }
        if (store.token() == null) renderPairing();
        else renderToday();
        text("Verzió: " + Updater.installed(this).versionName, 12);
    }

    private void renderUpdate() {
        Button install = new Button(this);
        install.setAllCaps(false);
        install.setText("Új verzió telepítése (" + offered + ")");
        install.setOnClickListener(v -> {
            install.setEnabled(false);
            main.postDelayed(() -> install.setEnabled(true), 5000);
            new Thread(() -> {
                try {
                    Updater.install(getApplicationContext());
                } catch (Exception e) {
                    // The phone may have cleared the downloaded file, so fetch it again
                    Updater.checkSoon();
                    main.post(() -> toast("Nem sikerült elindítani a telepítést. Próbáld újra egy perc múlva."));
                }
            }).start();
        });
        box.addView(install);
    }

    private void renderPairing() {
        text("Párosítás", 22);
        text("A kódot a szülői oldalon az Eszköz hozzáadása gomb adja.", 15);
        name = field("A gyerek neve", nameDraft, InputType.TYPE_TEXT_FLAG_CAP_WORDS);
        code = field("Kód (SW-…)", codeDraft, InputType.TYPE_TEXT_FLAG_CAP_CHARACTERS);
        Button pair = new Button(this);
        pair.setText("Párosítás indítása");
        pair.setOnClickListener(v -> pair(pair));
        box.addView(pair);
    }

    private void pair(Button button) {
        String child = name.getText().toString().trim();
        String pairing = code.getText().toString().trim().toUpperCase(Locale.ROOT);
        if (child.isEmpty() || pairing.isEmpty()) {
            toast("Add meg a nevet és a kódot is.");
            return;
        }
        button.setEnabled(false);
        button.setText("Párosítás… (akár egy perc)");
        new Thread(() -> {
            String token = null;
            String error = null;
            try {
                token = Api.register(pairing, Build.MANUFACTURER + " " + Build.MODEL);
            } catch (Api.HttpError e) {
                error = e.code == 404 ? "Nincs ilyen kód. Nézd meg, jól írtad-e be."
                        : e.code == 410 ? "Ez a kód lejárt, vagy már felhasználtad. Kérj újat."
                        : "A szerver hibát jelzett (" + e.code + "). Próbáld újra.";
            } catch (Exception e) {
                error = "Nem érem el a szervert: " + e.getMessage();
            }
            String newToken = token;
            String message = error;
            main.post(() -> {
                if (newToken != null) {
                    store.pair(newToken, child);
                    GuardService.syncStatus = "";
                    GuardService.start(this);
                }
                if (isDestroyed()) return;
                toast(newToken != null ? "Kész, a telefon párosítva van." : message);
                keepDrafts();
                render();
            });
        }).start();
    }

    private void renderToday() {
        text("Szia, " + store.child() + "!", 22);
        used = text("", 18);
        left = text("", 18);
        Button now = new Button(this);
        now.setText("Frissítés");
        now.setOnClickListener(v -> {
            GuardService.syncStatus = "Frissítés…";
            Updater.checkSoon();
            GuardService.start(this);
            showToday();
            // The server takes only so many requests a minute
            now.setEnabled(false);
            main.postDelayed(() -> now.setEnabled(true), 10_000);
        });
        box.addView(now);
        synced = text("", 14);
        apps = text("", 15);
        showToday();
    }

    private void showToday() {
        Policy policy = store.policy();
        String day = Clock.today();
        long seconds = store.used(day);
        used.setText("Ma eddig: " + Policy.minutes(seconds));
        left.setText(policy.limitMinutes == Policy.NO_LIMIT ? "Még nincs beállítva napi limit."
                : "Mára maradt: " + Policy.minutes(policy.remaining(seconds, store.extra(day))));
        synced.setText(GuardService.syncStatus);
        StringBuilder list = new StringBuilder();
        for (Apps.App app : store.apps(day).sorted()) {
            if (app.ms < 60_000) break;
            list.append('\n').append(app.name).append(": ").append(app.ms / 60_000).append(" perc");
        }
        apps.setText(list.length() == 0 ? "" : "Mai alkalmazásaid (a szülőd is látja):" + list);
    }

    private void step(String label, boolean done, Intent intent) {
        Button b = new Button(this);
        b.setAllCaps(false);
        b.setText(done ? label + "  ✓" : label);
        b.setEnabled(!done);
        b.setOnClickListener(v -> {
            try {
                startActivity(intent);
            } catch (ActivityNotFoundException e) {
                toast("Ezt a beállítást kézzel kell megkeresned a Beállításokban.");
            }
        });
        box.addView(b);
    }

    private EditText field(String hint, String value, int flags) {
        EditText e = new EditText(this);
        e.setHint(hint);
        e.setText(value);
        e.setSingleLine();
        e.setInputType(InputType.TYPE_CLASS_TEXT | flags);
        box.addView(e);
        return e;
    }

    private TextView text(String value, int sp) {
        TextView t = new TextView(this);
        t.setText(value);
        t.setTextSize(sp);
        t.setPadding(0, 12, 0, 12);
        box.addView(t);
        return t;
    }

    private void toast(String text) { Toast.makeText(this, text, Toast.LENGTH_LONG).show(); }
}
