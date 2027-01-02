package app.screenwarden.child;

import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.fail;

import android.content.Context;
import android.content.Intent;

import androidx.test.ext.junit.runners.AndroidJUnit4;
import androidx.test.platform.app.InstrumentationRegistry;
import androidx.test.uiautomator.By;
import androidx.test.uiautomator.UiDevice;
import androidx.test.uiautomator.UiObject2;
import androidx.test.uiautomator.Until;

import org.junit.Test;
import org.junit.runner.RunWith;

import java.io.DataInputStream;
import java.io.File;
import java.io.FileInputStream;

/**
 * Updates the app from inside itself. A successful update kills this test along with
 * the app, so emulator-test.sh runs it alone and checks the outcome from outside.
 */
@RunWith(AndroidJUnit4.class)
public class UpdateTest {
    private final Context context = InstrumentationRegistry.getInstrumentation().getTargetContext();
    private final UiDevice device = UiDevice.getInstance(InstrumentationRegistry.getInstrumentation());

    @Test
    public void installsTheNewerVersion() throws Exception {
        File newer = new File("/data/local/tmp/newer.apk");
        byte[] apk = new byte[(int) newer.length()];
        try (DataInputStream in = new DataInputStream(new FileInputStream(newer))) {
            in.readFully(apk);
        }
        FlowTest.FakeServer server = new FlowTest.FakeServer();
        server.apk = apk;
        Api.baseUrl = "http://127.0.0.1:" + server.port();
        Store store = new Store(context);
        store.clear();
        store.pair("abc", "Teszt");
        device.executeShellCommand("settings put secure install_non_market_apps 1");
        device.pressHome();
        context.startActivity(new Intent(context, MainActivity.class)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK));

        UiObject2 button = device.wait(Until.findObject(By.textStartsWith("Új verzió telepítése")), 30_000);
        assertNotNull("No update offered", button);
        FlowTest.screenshot("5-update");
        button.click();
        // "Next" until the whole question was shown, then "Install"
        for (int i = 0; i < 10; i++) {
            UiObject2 ok = device.wait(Until.findObject(By.res("com.android.packageinstaller", "ok_button")), 15_000);
            if (i == 0) {
                assertNotNull("Android did not ask", ok);
                FlowTest.screenshot("6-installer");
            }
            if (ok == null) break;
            ok.click();
            Thread.sleep(1000);
        }
        Thread.sleep(30_000);
        fail("Still the old version");
    }
}
