package app.screenwarden.child;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import android.content.Context;
import android.content.Intent;
import android.os.ParcelFileDescriptor;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import androidx.test.uiautomator.By;
import androidx.test.uiautomator.UiDevice;
import androidx.test.uiautomator.UiObject2;
import androidx.test.uiautomator.Until;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;
import org.junit.runner.RunWith;

import java.io.BufferedReader;
import java.io.File;
import java.io.InputStreamReader;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;

@RunWith(AndroidJUnit4.class)
public class FlowTest {
    private static final String LOCK_TITLE = "Lejárt a mai időd";
    private final Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
    private final UiDevice device = UiDevice.getInstance(InstrumentationRegistry.getInstrumentation());

    /** Android 6 has an old certificate store, so prove it accepts the real server. */
    @Test
    public void realServerIsReachable() throws Exception {
        try {
            Api.register("SW-NOSUCH", "ci");
            fail("A made-up code was accepted");
        } catch (Api.HttpError e) {
            assertEquals(404, e.code);
        }
    }

    @Test
    public void pairsLocksAllowsCallsAndUnlocks() throws Exception {
        String live = Api.baseUrl;
        try (FakeServer server = new FakeServer()) {
            Api.baseUrl = "http://127.0.0.1:" + server.port();
            new Store(context).clear();
            String pkg = context.getPackageName();
            device.executeShellCommand("appops set " + pkg + " SYSTEM_ALERT_WINDOW allow");
            device.executeShellCommand("appops set " + pkg + " GET_USAGE_STATS allow");
            device.pressHome();

            context.startActivity(new Intent(context, MainActivity.class)
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK));
            find("Párosítás");
            screenshot("1-setup");
            find("3. Eszközkezelő").click();
            assertNotNull("No device admin screen", device.wait(Until.findObject(
                    By.textStartsWith("Így a ScreenWardent")), 10_000));
            screenshot("1b-admin");
            device.pressBack();
            find("Párosítás");
            // Both at once: the keyboard covers the second one after typing in the first
            java.util.List<UiObject2> fields = device.findObjects(By.clazz("android.widget.EditText"));
            assertEquals(2, fields.size());
            fields.get(1).setText("sw-abc123");
            fields.get(0).setText("Teszt");
            if (!device.hasObject(By.text(java.util.regex.Pattern.compile("(?i)Párosítás indítása")))) device.pressBack();
            device.wait(Until.findObject(By.text(java.util.regex.Pattern.compile("(?i)Párosítás indítása"))), 5000).click();
            find("Szia, Teszt!");
            assertEquals("SW-ABC123", server.registered.getString("pairing_code"));
            // The limit arrives while the screen is open, and has to show up by itself
            find("Mára maradt: 1 perc");
            assertNotNull("No sync time", device.wait(Until.findObject(By.textStartsWith("Frissítve: ")), 10_000));
            int before = server.syncs;
            device.findObject(By.text(java.util.regex.Pattern.compile("(?i)Frissítés"))).click();
            for (int i = 0; i < 50 && server.syncs == before; i++) Thread.sleep(100);
            assertTrue("The button did not sync", server.syncs > before);
            screenshot("2-paired");

            // One minute of limit: counted for real, second by second
            device.pressHome();
            assertNotNull("Never locked", device.wait(Until.findObject(By.text(LOCK_TITLE)), 110_000));
            screenshot("3-locked");
            device.pressHome();
            device.pressBack();
            Thread.sleep(2500);
            assertTrue("Home or Back got past the lock", device.hasObject(By.text(LOCK_TITLE)));

            device.findObject(By.text(java.util.regex.Pattern.compile("(?i)Telefonálás"))).click();
            assertTrue("The dialer is covered", device.wait(Until.gone(By.text(LOCK_TITLE)), 10_000));
            Thread.sleep(3000);
            assertFalse(device.hasObject(By.text(LOCK_TITLE)));
            screenshot("4-dialer");
            device.pressHome();
            assertNotNull("Not locked again after the dialer",
                    device.wait(Until.findObject(By.text(LOCK_TITLE)), 10_000));

            server.grantSeconds = 600;
            assertTrue("Extra time did not unlock", device.wait(Until.gone(By.text(LOCK_TITLE)), 45_000));
            Store store = new Store(context);
            assertEquals(600, store.extra(Clock.today()));
            long inApps = 0;
            java.util.Set<String> names = new java.util.HashSet<>();
            for (int i = 0; i < server.lastApps.length(); i++) {
                names.add(server.lastApps.getJSONObject(i).getString("name"));
                inApps += server.lastApps.getJSONObject(i).getLong("seconds");
            }
            assertTrue("Apps: " + server.lastApps, names.contains("ScreenWarden") && names.contains("Kezdőképernyő"));
            // Apps are recorded from the pairing on
            long sincePairing = server.lastTotal - server.firstTotal;
            assertTrue(inApps + " of " + sincePairing + " seconds have an app: " + server.lastApps,
                    inApps <= server.lastTotal && inApps >= sincePairing - 10);
            assertTrue("No app in use was sent", server.sawCurrentApp);
            assertTrue("Counted " + server.lastTotal, server.lastTotal >= 55 && server.lastTotal <= 75);
            // The first confirmation gets an error, so it has to be sent again
            for (int i = 0; i < 450 && !(server.confirmed && store.acks().isEmpty()); i++) Thread.sleep(100);
            assertTrue("The grant was not confirmed", server.confirmed && store.acks().isEmpty());
            assertEquals(600, store.extra(Clock.today()));
        } finally {
            Api.baseUrl = live;
            context.stopService(new Intent(context, GuardService.class));
            new Store(context).clear();
        }
    }

    private UiObject2 find(String text) {
        UiObject2 found = device.wait(Until.findObject(By.text(text)), 20_000);
        assertNotNull("Not on screen: " + text, found);
        return found;
    }

    static void screenshot(String name) throws Exception {
        try (ParcelFileDescriptor out = InstrumentationRegistry.getInstrumentation().getUiAutomation()
                .executeShellCommand("screencap -p /data/local/tmp/" + name + ".png")) {
            new ParcelFileDescriptor.AutoCloseInputStream(out).read();
        }
    }

    /** Answers like the cloud backend: one minute of limit, no grace. */
    static final class FakeServer implements AutoCloseable {
        final ServerSocket socket = new ServerSocket(0, 10, InetAddress.getByName("127.0.0.1"));
        volatile JSONObject registered;
        volatile long grantSeconds;
        volatile long firstTotal = -1;
        volatile long lastTotal;
        volatile JSONArray lastApps = new JSONArray();
        volatile boolean sawCurrentApp;
        volatile int syncs;
        volatile byte[] apk;
        volatile boolean confirmed;
        private boolean refusedOnce;

        FakeServer() throws Exception {
            new Thread(() -> {
                while (!socket.isClosed()) {
                    try (Socket s = socket.accept()) {
                        serve(s);
                    } catch (Exception e) {
                        // Closed at the end of the test
                    }
                }
            }).start();
        }

        int port() { return socket.getLocalPort(); }

        private void serve(Socket s) throws Exception {
            BufferedReader in = new BufferedReader(new InputStreamReader(s.getInputStream(), "ISO-8859-1"));
            String path = in.readLine().split(" ")[1];
            int length = 0;
            for (String h; !(h = in.readLine()).isEmpty(); ) {
                if (h.toLowerCase().startsWith("content-length:")) length = Integer.parseInt(h.substring(15).trim());
            }
            if (path.equals("/app")) {
                byte[] file = apk;
                if (file == null) return;
                s.getOutputStream().write(("HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                        + file.length + "\r\n\r\n").getBytes("UTF-8"));
                s.getOutputStream().write(file);
                s.getOutputStream().flush();
                return;
            }
            char[] body = new char[length];
            for (int n = 0; n < length; ) n += in.read(body, n, length - n);
            JSONObject json = new JSONObject(new String(new String(body).getBytes("ISO-8859-1"), "UTF-8"));
            String reply;
            if (path.equals("/devices/register")) {
                registered = json;
                reply = "{\"device_token\":\"abc\"}";
            } else {
                syncs++;
                JSONObject user = json.getJSONArray("users").getJSONObject(0);
                lastTotal = user.getLong("total_seconds");
                if (firstTotal < 0) firstTotal = lastTotal;
                lastApps = user.getJSONArray("apps");
                sawCurrentApp |= user.has("current_app");
                JSONArray acks = json.getJSONArray("acks");
                if (acks.length() == 1 && acks.getJSONObject(0).getString("id").equals("1")
                        && Math.abs(acks.getJSONObject(0).getLong("applied_at") - System.currentTimeMillis() / 1000) < 120) {
                    if (!refusedOnce) {
                        refusedOnce = true;
                        s.getOutputStream().write("HTTP/1.1 500 Error\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                                .getBytes("UTF-8"));
                        return;
                    }
                    confirmed = true;
                    grantSeconds = 0;
                }
                String commands = grantSeconds == 0 ? "" : "{\"id\":\"1\",\"username\":\"Teszt\",\"type\":\"grant\","
                        + "\"payload\":{\"extra_seconds\":" + grantSeconds + ",\"reason\":null}}";
                reply = "{\"commands\":[" + commands + "],\"config\":{\"Teszt\":{\"daily_limit_minutes\":1,"
                        + "\"warning_minutes\":0,\"grace_minutes\":0}}}";
            }
            s.getOutputStream().write(("HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                    + reply.length() + "\r\n\r\n" + reply).getBytes("UTF-8"));
            s.getOutputStream().flush();
        }

        @Override
        public void close() throws Exception { socket.close(); }
    }
}
