package in.ac.nith.attendance;

import android.content.Context;
import android.content.SharedPreferences;

public final class Prefs {
    public static final String FILE = "nith_attend_prefs";
    public static final String DEFAULT_API_BASE = "https://nith-attendance-tracker.vercel.app";
    public static final String KEY_API_BASE = "api_base";
    public static final String KEY_ROLL = "roll_no";
    public static final String KEY_BRANCH = "branch";
    public static final String KEY_SECTION = "section";
    public static final String KEY_GRACE_MIN = "grace_min";
    public static final String KEY_SCHEDULE_JSON = "cached_schedule_json";
    public static final String KEY_SKIP_SET = "skip_date_sched_keys";
    public static final String KEY_PENDING_PINGS = "pending_pings_json";

    private Prefs() {}

    public static SharedPreferences get(Context ctx) {
        return ctx.getSharedPreferences(FILE, Context.MODE_PRIVATE);
    }

    public static String skipKey(String dateIso, int schedId) {
        return dateIso + ":" + schedId;
    }
}
