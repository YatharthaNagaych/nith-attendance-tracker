package in.ac.nith.attendance;

import android.app.AlarmManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.Calendar;
import java.util.HashMap;
import java.util.Map;

/**
 * Registers exact AlarmManager wakeups for [start_time - grace_min] of every weekly class slot.
 * Works even if the app is completely closed or the phone screen is off (Doze mode safe).
 */
public final class ClassAlarmScheduler {
    private static final String TAG = "ClassAlarmScheduler";
    private static final Map<String, Integer> DAY_MAP = new HashMap<>();

    static {
        DAY_MAP.put("sunday", Calendar.SUNDAY);
        DAY_MAP.put("monday", Calendar.MONDAY);
        DAY_MAP.put("tuesday", Calendar.TUESDAY);
        DAY_MAP.put("wednesday", Calendar.WEDNESDAY);
        DAY_MAP.put("thursday", Calendar.THURSDAY);
        DAY_MAP.put("friday", Calendar.FRIDAY);
        DAY_MAP.put("saturday", Calendar.SATURDAY);
    }

    private ClassAlarmScheduler() {}

    public static int scheduleAll(Context ctx) {
        SharedPreferences p = Prefs.get(ctx);
        String json = p.getString(Prefs.KEY_SCHEDULE_JSON, "[]");
        int graceMin = p.getInt(Prefs.KEY_GRACE_MIN, 5);
        int scheduled = 0;

        try {
            JSONArray arr = new JSONArray(json);
            for (int i = 0; i < arr.length(); i++) {
                JSONObject c = arr.getJSONObject(i);
                if (scheduleOne(ctx, c, graceMin, false)) {
                    scheduled++;
                }
            }
        } catch (Exception e) {
            Log.e(TAG, "Failed to schedule alarms", e);
        }
        Log.i(TAG, "Scheduled " + scheduled + " exact class-window alarms.");
        return scheduled;
    }

    public static boolean scheduleOne(Context ctx, JSONObject c, int graceMin, boolean forceNextWeek) {
        try {
            int schedId = c.getInt("id");
            String dayStr = c.optString("day", "").trim().toLowerCase();
            Integer calDay = DAY_MAP.get(dayStr);
            if (calDay == null) return false;

            String startTime = c.optString("start_time", "09:00");
            String endTime = c.optString("end_time", "10:00");
            String[] sp = startTime.split(":");
            String[] ep = endTime.split(":");
            int sh = Integer.parseInt(sp[0].trim());
            int sm = Integer.parseInt(sp[1].trim());
            int eh = Integer.parseInt(ep[0].trim());
            int em = Integer.parseInt(ep[1].trim());

            Calendar now = Calendar.getInstance();
            Calendar trigger = Calendar.getInstance();
            trigger.set(Calendar.DAY_OF_WEEK, calDay);
            trigger.set(Calendar.HOUR_OF_DAY, sh);
            trigger.set(Calendar.MINUTE, sm);
            trigger.set(Calendar.SECOND, 0);
            trigger.set(Calendar.MILLISECOND, 0);
            trigger.add(Calendar.MINUTE, -graceMin);

            Calendar endCal = Calendar.getInstance();
            endCal.set(Calendar.DAY_OF_WEEK, calDay);
            endCal.set(Calendar.HOUR_OF_DAY, eh);
            endCal.set(Calendar.MINUTE, em);
            endCal.set(Calendar.SECOND, 0);
            endCal.set(Calendar.MILLISECOND, 0);
            endCal.add(Calendar.MINUTE, graceMin);

            if (forceNextWeek || endCal.before(now)) {
                trigger.add(Calendar.WEEK_OF_YEAR, 1);
                endCal.add(Calendar.WEEK_OF_YEAR, 1);
            } else if (trigger.before(now)) {
                // Currently inside this class window! Trigger in 3 seconds.
                trigger.setTimeInMillis(now.getTimeInMillis() + 3000L);
            }

            Intent intent = new Intent(ctx, ClassStartReceiver.class);
            intent.putExtra("schedule_id", schedId);
            intent.putExtra("subject_code", c.optString("subject_code", "CLASS"));
            intent.putExtra("subject_name", c.optString("subject_name", ""));
            intent.putExtra("room", c.optString("room", "LH"));
            intent.putExtra("end_epoch_ms", endCal.getTimeInMillis());
            intent.putExtra("schedule_json", c.toString());

            PendingIntent pi = PendingIntent.getBroadcast(
                ctx,
                10000 + schedId,
                intent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
            );

            AlarmManager am = (AlarmManager) ctx.getSystemService(Context.ALARM_SERVICE);
            if (am == null) return false;

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && !am.canScheduleExactAlarms()) {
                am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, trigger.getTimeInMillis(), pi);
            } else {
                am.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, trigger.getTimeInMillis(), pi);
            }
            return true;
        } catch (Exception e) {
            Log.e(TAG, "Error scheduling class alarm", e);
            return false;
        }
    }
}
