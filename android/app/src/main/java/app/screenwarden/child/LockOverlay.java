package app.screenwarden.child;

import android.content.Context;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.media.AudioManager;
import android.os.Build;
import android.provider.Settings;
import android.view.Gravity;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/** The full-screen "time is up" window, above every app and the status bar. */
final class LockOverlay {
    private final Context context;
    private final WindowManager windows;
    private final AudioManager audio;
    private final Runnable onDial;
    private final AudioManager.OnAudioFocusChangeListener focus = change -> { };
    private View view;

    LockOverlay(Context context, Runnable onDial) {
        this.context = context;
        this.onDial = onDial;
        windows = (WindowManager) context.getSystemService(Context.WINDOW_SERVICE);
        audio = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
    }

    /** False if the permission for it is missing. */
    @SuppressWarnings("deprecation")
    boolean show() {
        if (view != null) return true;
        if (!Settings.canDrawOverlays(context)) return false;
        int type = Build.VERSION.SDK_INT >= 26
                ? WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                : WindowManager.LayoutParams.TYPE_SYSTEM_ERROR;
        WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                WindowManager.LayoutParams.MATCH_PARENT, WindowManager.LayoutParams.MATCH_PARENT,
                type, WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN, PixelFormat.OPAQUE);
        View content = build();
        try {
            windows.addView(content, params);
        } catch (RuntimeException e) {
            return false;
        }
        view = content;
        // Pauses music and video under the lock screen
        audio.requestAudioFocus(focus, AudioManager.STREAM_MUSIC, AudioManager.AUDIOFOCUS_GAIN);
        return true;
    }

    @SuppressWarnings("deprecation")
    void hide() {
        if (view == null) return;
        windows.removeView(view);
        view = null;
        audio.abandonAudioFocus(focus);
    }

    private View build() {
        int pad = (int) (32 * context.getResources().getDisplayMetrics().density);
        LinearLayout box = new LinearLayout(context);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setGravity(Gravity.CENTER);
        box.setPadding(pad, pad, pad, pad);
        box.setBackgroundColor(Color.rgb(20, 40, 80));
        box.addView(text("Lejárt a mai időd", 30));
        box.addView(text("Ha még szükséged van a telefonra, kérj extra időt a szülődtől. "
                + "Amint megadta, ez a képernyő magától eltűnik.", 17));
        Button dial = new Button(context);
        dial.setText("Telefonálás");
        dial.setOnClickListener(v -> {
            onDial.run();
            context.startActivity(new Intent(Intent.ACTION_DIAL).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        });
        box.addView(dial, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT));
        return box;
    }

    private TextView text(String value, int sp) {
        TextView t = new TextView(context);
        t.setText(value);
        t.setTextSize(sp);
        t.setTextColor(Color.WHITE);
        t.setGravity(Gravity.CENTER);
        t.setPadding(0, 0, 0, (int) (24 * context.getResources().getDisplayMetrics().density));
        return t;
    }
}
