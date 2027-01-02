package app.screenwarden.child;

import android.os.SystemClock;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.Map;

final class Api {
    static volatile String baseUrl = "https://screenwarden-cloud.onrender.com";

    // The free server sleeps when idle and needs up to a minute to wake. It hands
    // out extra time only once, so giving up early would lose it.
    private static final int READ_TIMEOUT_MS = 90_000;
    private static final long DOWNLOAD_LIMIT_MS = 180_000;

    static final class HttpError extends IOException {
        final int code;

        HttpError(int code) {
            super("HTTP " + code);
            this.code = code;
        }
    }

    static String register(String code, String deviceName) throws IOException, JSONException {
        JSONObject body = new JSONObject().put("pairing_code", code).put("device_name", deviceName);
        return post("/devices/register", null, body).getString("device_token");
    }

    static JSONObject sync(String token, String child, String day, long seconds, Map<String, Long> acks,
                           JSONArray apps, String currentApp)
            throws IOException, JSONException {
        JSONObject entry = new JSONObject().put("username", child).put("date", day)
                .put("total_seconds", seconds).put("last_sync_at", day);
        // Without usage access there is nothing to tell
        if (apps != null) entry.put("apps", apps).put("current_app", currentApp);
        JSONArray confirmed = new JSONArray();
        for (Map.Entry<String, Long> ack : acks.entrySet()) {
            confirmed.put(new JSONObject().put("id", ack.getKey()).put("applied_at", ack.getValue()));
        }
        return post("/sync", token, new JSONObject().put("users", new JSONArray().put(entry))
                .put("acks", confirmed));
    }

    static void download(String path, File to) throws IOException {
        long deadline = SystemClock.elapsedRealtime() + DOWNLOAD_LIMIT_MS;
        HttpURLConnection c = (HttpURLConnection) new URL(baseUrl + path).openConnection();
        try {
            c.setConnectTimeout(20_000);
            c.setReadTimeout(READ_TIMEOUT_MS);
            int code = c.getResponseCode();
            if (code != 200) throw new HttpError(code);
            try (InputStream in = c.getInputStream(); OutputStream out = new FileOutputStream(to)) {
                byte[] chunk = new byte[16384];
                for (int n; (n = in.read(chunk)) > 0; ) {
                    if (SystemClock.elapsedRealtime() > deadline) throw new IOException("The download is too slow");
                    out.write(chunk, 0, n);
                }
            }
        } finally {
            c.disconnect();
        }
    }

    private static JSONObject post(String path, String token, JSONObject body)
            throws IOException, JSONException {
        HttpURLConnection c = (HttpURLConnection) new URL(baseUrl + path).openConnection();
        try {
            c.setConnectTimeout(20_000);
            c.setReadTimeout(READ_TIMEOUT_MS);
            c.setRequestMethod("POST");
            c.setDoOutput(true);
            c.setRequestProperty("Content-Type", "application/json");
            if (token != null) c.setRequestProperty("X-Device-Token", token);
            byte[] bytes = body.toString().getBytes("UTF-8");
            // Without this, the platform may silently send a POST twice.
            c.setFixedLengthStreamingMode(bytes.length);
            try (OutputStream out = c.getOutputStream()) {
                out.write(bytes);
            }
            int code = c.getResponseCode();
            if (code != 200) throw new HttpError(code);
            Clock.onServerTime(c.getDate());
            ByteArrayOutputStream buffer = new ByteArrayOutputStream();
            try (InputStream in = c.getInputStream()) {
                byte[] chunk = new byte[4096];
                for (int n; (n = in.read(chunk)) > 0; ) buffer.write(chunk, 0, n);
            }
            return new JSONObject(buffer.toString("UTF-8"));
        } finally {
            c.disconnect();
        }
    }
}
