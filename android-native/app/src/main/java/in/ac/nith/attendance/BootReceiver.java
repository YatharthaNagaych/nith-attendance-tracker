package in.ac.nith.attendance;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Re-registers all weekly class-window GPS alarms automatically after phone reboot. */
public class BootReceiver extends BroadcastReceiver {
    @Override
    public void onReceive(Context ctx, Intent intent) {
        ClassAlarmScheduler.scheduleAll(ctx);
    }
}
