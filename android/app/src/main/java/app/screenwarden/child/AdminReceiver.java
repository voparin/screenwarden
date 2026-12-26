package app.screenwarden.child;

import android.app.admin.DeviceAdminReceiver;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;

public class AdminReceiver extends DeviceAdminReceiver {
    static ComponentName name(Context context) {
        return new ComponentName(context, AdminReceiver.class);
    }

    @Override
    public CharSequence onDisableRequested(Context context, Intent intent) {
        return "Ezzel a ScreenWarden eltávolíthatóvá válik. Kérd meg a szülődet, mielőtt folytatod.";
    }
}
