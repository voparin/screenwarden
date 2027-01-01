package app.screenwarden.child;

import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.SystemClock;

import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;

/**
 * Fetches the app from our server and, if it is newer, hands it to Android's installer.
 * Android itself refuses a file that is not signed with the same key as this app.
 */
final class Updater {
    private static final long CHECK_MS = 12 * 3600_000L;
    private static final long RETRY_MS = 3600_000L;

    /** The name of the newer version waiting to be installed, or null. */
    static volatile String ready;
    private static volatile long nextCheck;

    static boolean due() { return SystemClock.elapsedRealtime() >= nextCheck; }

    static void checkSoon() { nextCheck = 0; }

    /** Blocks on the network. */
    static void check(Context context) throws IOException {
        nextCheck = SystemClock.elapsedRealtime() + RETRY_MS;
        File part = new File(context.getCacheDir(), "update.part");
        try {
            Api.download("/app", part);
            PackageInfo found = context.getPackageManager().getPackageArchiveInfo(part.getPath(), 0);
            if (found == null || !context.getPackageName().equals(found.packageName)) {
                throw new IOException("The server sent something else than this app");
            }
            if (found.versionCode > installed(context).versionCode) {
                if (!part.renameTo(file(context))) throw new IOException("Could not keep the update");
                ready = found.versionName;
            } else {
                ready = null;
            }
            nextCheck = SystemClock.elapsedRealtime() + CHECK_MS;
        } finally {
            part.delete();
        }
    }

    /** Android asks the user before it installs; InstallReceiver opens that question. */
    static void install(Context context) throws IOException {
        PackageInstaller installer = context.getPackageManager().getPackageInstaller();
        // Left over when an earlier question was never answered
        for (PackageInstaller.SessionInfo old : installer.getMySessions()) {
            try {
                installer.abandonSession(old.getSessionId());
            } catch (SecurityException e) {
                // It ended in the meantime
            }
        }
        PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(
                PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        params.setAppPackageName(context.getPackageName());
        File apk = file(context);
        try (InputStream in = new FileInputStream(apk);
                PackageInstaller.Session session = installer.openSession(installer.createSession(params))) {
            try (OutputStream out = session.openWrite("app", 0, apk.length())) {
                byte[] chunk = new byte[16384];
                for (int n; (n = in.read(chunk)) > 0; ) out.write(chunk, 0, n);
                session.fsync(out);
            }
            // The installer adds its answer to the intent, so it has to be mutable
            int flags = PendingIntent.FLAG_UPDATE_CURRENT
                    | (Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0);
            session.commit(PendingIntent.getBroadcast(context, 0,
                    new Intent(context, InstallReceiver.class), flags).getIntentSender());
        }
    }

    static PackageInfo installed(Context context) {
        try {
            return context.getPackageManager().getPackageInfo(context.getPackageName(), 0);
        } catch (PackageManager.NameNotFoundException e) {
            throw new IllegalStateException(e);
        }
    }

    private static File file(Context context) { return new File(context.getCacheDir(), "update.apk"); }
}
