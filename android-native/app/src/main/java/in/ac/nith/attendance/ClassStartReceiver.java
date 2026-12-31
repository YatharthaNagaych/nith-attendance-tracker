package in.ac.nith.attendance;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;
import android.util.Log;

import org.json.JSONObject;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.HashSet;
import java.util.Locale;
import java.util.Set;

/**
 * Wakes up automatically right when a scheduled class window begins (even if app is killed).
 * Immediately re-arms next week's alarm and starts ClassAttendanceService for this class only.
 */
public class ClassStartReceiver extends BroadcastReceiver {
    private static final String TAG = "ClassStartReceiver";

    @Override
    public void onReceive(Context ctx, Intent intent) {
        int schedId = intent.getIntExtra("schedule_id", -1);
        String subjCode = intent.getStringExtra("subject_code");
        String room = intent.getStringExtra("room");
        long endEpochMs = intent.getLongExtra("end_epoch_ms", System.currentTimeMillis() + 3600_000L);
        String schedJson = intent.getStringExtra("schedule_json");

        if (schedId <= 0) return;

        SharedPreferences p = Prefs.get(ctx);
        int graceMin = p.getInt(Prefs.KEY_GRACE_MIN, 5);

        // Always re-schedule next week's wakeup for this slot
        if (schedJson != null) {
            try {
                ClassAlarmScheduler.scheduleOne(ctx, new JSONObject(schedJson), graceMin, true);
            } catch (Exception e) {
                Log.w(TAG, "Could not re-arm next week alarm", e);
            }
        }

        // Skip if student marked this class Cancelled / Proxy / already Present today
        String today = new SimpleDateFormat("yyyy-MM-dd", Locale.US).format(new Date());
        Set<String> skips = new HashSet<>(p.getStringSet(Prefs.KEY_SKIP_SET, new HashSet<>()));
        if (skips.contains(Prefs.skipKey(today, schedId))) {
            Log.i(TAG, "Skipping GPS service for " + subjCode + " (already marked/cancelled today).");
            return;
        }

        if (System.currentTimeMillis() > endEpochMs) {
            return;
        }

        String apiBase = p.getString(Prefs.KEY_API_BASE, Prefs.DEFAULT_API_BASE);
        if (apiBase == null || apiBase.trim().isEmpty()) {
            apiBase = Prefs.DEFAULT_API_BASE;
        }
        String roll = p.getString(Prefs.KEY_ROLL, "");
        if (roll.isEmpty()) {
            Log.w(TAG, "Roll number missing; skipping auto-tracking.");
            return;
        }

        Intent svc = new Intent(ctx, ClassAttendanceService.class);
        svc.putExtra("schedule_id", schedId);
        svc.putExtra("session_date", today);
        svc.putExtra("subject_code", subjCode != null ? subjCode : "CLASS");
        svc.putExtra("room", room != null ? room : "LH");
        svc.putExtra("end_epoch_ms", endEpochMs);

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            ctx.startForegroundService(svc);
        } else {
            ctx.startService(svc);
        }
    }
}
