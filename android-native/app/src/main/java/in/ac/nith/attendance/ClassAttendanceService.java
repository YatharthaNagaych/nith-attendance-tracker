package in.ac.nith.attendance;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.Log;

import androidx.annotation.Nullable;
import androidx.core.app.NotificationCompat;
import androidx.core.content.ContextCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.HashSet;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Native Foreground Location Service — active STRICTLY during one scheduled class window.
 * Never runs 24/7: shuts itself down the instant 50% Present locks in OR the class ends.
 */
public class ClassAttendanceService extends Service implements LocationListener {
    private static final String TAG = "ClassAttendanceSvc";
    private static final String CH_TRACK = "nith_attend_tracking";
    private static final String CH_RESULT = "nith_attend_result";
    private static final int NOTIF_ID_TRACK = 1001;
    private static final long PING_INTERVAL_MS = 30_000L;

    private LocationManager locMgr;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final ExecutorService ioExec = Executors.newSingleThreadExecutor();

    private int schedId;
    private String sessionDate = "";
    private String subjectCode = "CLASS";
    private String room = "LH";
    private long endEpochMs;
    private long lastPingMs = 0L;
    private Location lastLoc = null;
    private boolean finished = false;

    private final Runnable endCheckRunnable = new Runnable() {
        @Override
        public void run() {
            if (finished) return;
            if (System.currentTimeMillis() >= endEpochMs) {
                finishSession(true, "Class ended — finalizing attendance...");
                return;
            }
            if (lastLoc != null && System.currentTimeMillis() - lastPingMs >= PING_INTERVAL_MS) {
                dispatchPing(lastLoc, false);
            }
            handler.postDelayed(this, 15_000L);
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        createChannels();
        locMgr = (LocationManager) getSystemService(Context.LOCATION_SERVICE);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null) {
            stopSelf();
            return START_NOT_STICKY;
        }
        schedId = intent.getIntExtra("schedule_id", -1);
        sessionDate = intent.getStringExtra("session_date");
        subjectCode = intent.getStringExtra("subject_code");
        room = intent.getStringExtra("room");
        endEpochMs = intent.getLongExtra("end_epoch_ms", System.currentTimeMillis() + 3600_000L);
        finished = false;
        lastPingMs = System.currentTimeMillis();

        startForeground(NOTIF_ID_TRACK, buildTrackNotif("Checking " + subjectCode + " (" + room + ") — auto-stops at 50% or end."));

        if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            postResultNotif("NITH Attend", "Location permission missing — open app once to enable auto-attendance.");
            stopSelf();
            return START_NOT_STICKY;
        }

        try {
            if (locMgr.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                locMgr.requestLocationUpdates(LocationManager.GPS_PROVIDER, 20_000L, 5f, this, Looper.getMainLooper());
            }
            if (locMgr.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                locMgr.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 20_000L, 10f, this, Looper.getMainLooper());
            }
        } catch (Exception e) {
            Log.e(TAG, "Failed starting location listener", e);
        }

        handler.postDelayed(endCheckRunnable, 15_000L);
        return START_NOT_STICKY;
    }

    @Override
    public void onLocationChanged(Location loc) {
        if (finished || loc == null) return;
        lastLoc = loc;
        long now = System.currentTimeMillis();
        if (now - lastPingMs >= PING_INTERVAL_MS) {
            dispatchPing(loc, false);
        }
    }

    private void dispatchPing(Location loc, boolean finalize) {
        long now = System.currentTimeMillis();
        int elapsedS = (int) Math.max(5, Math.min(120, (now - lastPingMs) / 1000L));
        lastPingMs = now;

        SharedPreferences p = Prefs.get(this);
        String rawApiBase = p.getString(Prefs.KEY_API_BASE, Prefs.DEFAULT_API_BASE);
        final String apiBase = ((rawApiBase == null || rawApiBase.trim().isEmpty())
                ? Prefs.DEFAULT_API_BASE
                : rawApiBase).replaceAll("/+$", "");
        String roll = p.getString(Prefs.KEY_ROLL, "");
        if (roll.isEmpty()) return;

        double lat = loc != null ? loc.getLatitude() : 0.0;
        double lon = loc != null ? loc.getLongitude() : 0.0;
        float acc = loc != null ? loc.getAccuracy() : 999f;

        ioExec.execute(() -> {
            flushPendingQueue(apiBase);
            try {
                JSONObject payload = new JSONObject();
                payload.put("roll_no", roll);
                payload.put("schedule_id", schedId);
                payload.put("session_date", sessionDate);
                payload.put("lat", lat);
                payload.put("lon", lon);
                payload.put("accuracy_m", acc);
                payload.put("simulated", false);
                payload.put("dwell_add_s", elapsedS);
                payload.put("finalize", finalize);

                JSONObject resp = postJson(apiBase + "/api/attendance/ping", payload);
                if (resp == null) {
                    if (!finalize) enqueuePending(payload);
                    return;
                }
                JSONObject sess = resp.optJSONObject("session");
                boolean stopNow = resp.optBoolean("stop_gps_recommended", false);
                String status = sess != null ? sess.optString("status", "") : "";
                double pct = sess != null ? sess.optDouble("pct_in_zone", 0.0) : 0.0;

                if (stopNow || status.startsWith("Present")) {
                    markSkipToday();
                    postResultNotif(subjectCode + " — " + status + " ✓", "Auto-verified (" + pct + "% in " + room + "). GPS is now OFF.");
                    handler.post(() -> finishSession(false, null));
                } else if (finalize) {
                    markSkipToday();
                    postResultNotif(subjectCode + " — " + status, "Class finished (" + pct + "% in " + room + "). GPS is now OFF.");
                    handler.post(() -> finishSession(false, null));
                } else {
                    NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
                    if (nm != null) {
                        nm.notify(NOTIF_ID_TRACK, buildTrackNotif(subjectCode + " (" + room + "): " + pct + "% inside zone"));
                    }
                }
            } catch (Exception e) {
                Log.w(TAG, "Ping error", e);
            }
        });
    }

    private void finishSession(boolean sendFinalize, @Nullable String msg) {
        if (finished) return;
        finished = true;
        handler.removeCallbacksAndMessages(null);
        if (locMgr != null) {
            try { locMgr.removeUpdates(this); } catch (Exception ignored) {}
        }
        if (sendFinalize) {
            dispatchPing(lastLoc, true);
            // Allow IO call a brief moment before stopping service
            handler.postDelayed(() -> {
                stopForeground(STOP_FOREGROUND_REMOVE);
                stopSelf();
            }, 3500L);
            return;
        }
        stopForeground(STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    private void markSkipToday() {
        SharedPreferences p = Prefs.get(this);
        Set<String> skips = new HashSet<>(p.getStringSet(Prefs.KEY_SKIP_SET, new HashSet<>()));
        skips.add(Prefs.skipKey(sessionDate, schedId));
        p.edit().putStringSet(Prefs.KEY_SKIP_SET, skips).apply();
    }

    private void enqueuePending(JSONObject payload) {
        SharedPreferences p = Prefs.get(this);
        try {
            JSONArray q = new JSONArray(p.getString(Prefs.KEY_PENDING_PINGS, "[]"));
            if (q.length() < 120) {
                q.put(payload);
                p.edit().putString(Prefs.KEY_PENDING_PINGS, q.toString()).apply();
            }
        } catch (Exception ignored) {}
    }

    private void flushPendingQueue(String apiBase) {
        SharedPreferences p = Prefs.get(this);
        try {
            String raw = p.getString(Prefs.KEY_PENDING_PINGS, "[]");
            JSONArray q = new JSONArray(raw);
            if (q.length() == 0) return;
            JSONArray remaining = new JSONArray();
            for (int i = 0; i < q.length(); i++) {
                JSONObject item = q.getJSONObject(i);
                if (postJson(apiBase + "/api/attendance/ping", item) == null) {
                    remaining.put(item);
                }
            }
            p.edit().putString(Prefs.KEY_PENDING_PINGS, remaining.toString()).apply();
        } catch (Exception ignored) {}
    }

    @Nullable
    private JSONObject postJson(String urlStr, JSONObject body) {
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(urlStr).openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(10_000);
            conn.setReadTimeout(10_000);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json; charset=utf-8");
            byte[] bytes = body.toString().getBytes(StandardCharsets.UTF_8);
            try (OutputStream os = conn.getOutputStream()) {
                os.write(bytes);
            }
            int code = conn.getResponseCode();
            if (code == 403) {
                // Server Privacy Shield stopped this window (cancelled / already locked / outside hours)
                handler.post(() -> finishSession(false, null));
                return null;
            }
            if (code < 200 || code >= 300) return null;
            try (BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8))) {
                StringBuilder sb = new StringBuilder();
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
                return new JSONObject(sb.toString());
            }
        } catch (Exception e) {
            return null;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private Notification buildTrackNotif(String text) {
        return new NotificationCompat.Builder(this, CH_TRACK)
            .setSmallIcon(android.R.drawable.ic_menu_mylocation)
            .setContentTitle("NITH Attend • Class Active")
            .setContentText(text)
            .setOngoing(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build();
    }

    private void postResultNotif(String title, String text) {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm == null) return;
        Notification n = new NotificationCompat.Builder(this, CH_RESULT)
            .setSmallIcon(android.R.drawable.checkbox_on_background)
            .setContentTitle(title)
            .setContentText(text)
            .setAutoCancel(true)
            .build();
        nm.notify(2000 + schedId, n);
    }

    private void createChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
            if (nm == null) return;
            nm.createNotificationChannel(new NotificationChannel(CH_TRACK, "Active Class Tracking", NotificationManager.IMPORTANCE_LOW));
            nm.createNotificationChannel(new NotificationChannel(CH_RESULT, "Attendance Results", NotificationManager.IMPORTANCE_DEFAULT));
        }
    }

    @Override
    public void onDestroy() {
        super.onDestroy();
        handler.removeCallbacksAndMessages(null);
        if (locMgr != null) {
            try { locMgr.removeUpdates(this); } catch (Exception ignored) {}
        }
        ioExec.shutdownNow();
    }

    @Override public void onStatusChanged(String provider, int status, Bundle extras) {}
    @Override public void onProviderEnabled(String provider) {}
    @Override public void onProviderDisabled(String provider) {}

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
