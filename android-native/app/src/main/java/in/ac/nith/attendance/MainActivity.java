package in.ac.nith.attendance;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.PowerManager;
import android.provider.Settings;
import android.webkit.JavascriptInterface;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.HashSet;
import java.util.Locale;
import java.util.Set;

/**
 * Hosts the interactive student UI in a WebView and exposes window.NithNative so one-time
 * setup automatically arms native AlarmManager wakeups for every class — zero need to reopen app.
 */
public class MainActivity extends AppCompatActivity {
    private static final int REQ_FG = 101;
    private static final int REQ_BG = 102;
    private WebView webView;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        webView = new WebView(this);
        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setGeolocationEnabled(true);
        ws.setAllowFileAccess(true);
        webView.setWebViewClient(new WebViewClient());
        webView.addJavascriptInterface(new NativeBridge(), "NithNative");
        webView.loadUrl("file:///android_asset/index.html");
        setContentView(webView);
    }

    private void requestOneTimePerms() {
        Set<String> needed = new HashSet<>();
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.ACCESS_FINE_LOCATION);
            needed.add(Manifest.permission.ACCESS_COARSE_LOCATION);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        if (!needed.isEmpty()) {
            ActivityCompat.requestPermissions(this, needed.toArray(new String[0]), REQ_FG);
        } else {
            maybeRequestBackgroundAndBattery();
        }
    }

    private void maybeRequestBackgroundAndBattery() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_BACKGROUND_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.ACCESS_BACKGROUND_LOCATION}, REQ_BG);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
            if (pm != null && !pm.isIgnoringBatteryOptimizations(getPackageName())) {
                try {
                    Intent i = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
                    i.setData(Uri.parse("package:" + getPackageName()));
                    startActivity(i);
                } catch (Exception ignored) {}
            }
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_FG) {
            maybeRequestBackgroundAndBattery();
        }
    }

    public class NativeBridge {
        @JavascriptInterface
        public void syncAndSchedule(String apiBase, String rollNo, String branch, String section, int graceMin, String scheduleJson) {
            SharedPreferences.Editor ed = Prefs.get(MainActivity.this).edit();
            String resolvedApi = (apiBase != null && !apiBase.trim().isEmpty())
                ? apiBase.trim().replaceAll("/+$", "")
                : Prefs.DEFAULT_API_BASE;
            ed.putString(Prefs.KEY_API_BASE, resolvedApi);
            ed.putString(Prefs.KEY_ROLL, rollNo != null ? rollNo : "");
            ed.putString(Prefs.KEY_BRANCH, branch != null ? branch : "");
            ed.putString(Prefs.KEY_SECTION, section != null ? section : "A");
            ed.putInt(Prefs.KEY_GRACE_MIN, graceMin);
            if (scheduleJson != null && !scheduleJson.isEmpty()) {
                ed.putString(Prefs.KEY_SCHEDULE_JSON, scheduleJson);
            }
            ed.apply();
            ClassAlarmScheduler.scheduleAll(MainActivity.this);
        }

        @JavascriptInterface
        public void requestOneTimePermissions() {
            runOnUiThread(MainActivity.this::requestOneTimePerms);
        }

        @JavascriptInterface
        public void markClassSkippedToday(int schedId) {
            String today = new SimpleDateFormat("yyyy-MM-dd", Locale.US).format(new Date());
            SharedPreferences p = Prefs.get(MainActivity.this);
            Set<String> skips = new HashSet<>(p.getStringSet(Prefs.KEY_SKIP_SET, new HashSet<>()));
            skips.add(Prefs.skipKey(today, schedId));
            p.edit().putStringSet(Prefs.KEY_SKIP_SET, skips).apply();
        }

        @JavascriptInterface
        public void clearClassSkipToday(int schedId) {
            String today = new SimpleDateFormat("yyyy-MM-dd", Locale.US).format(new Date());
            SharedPreferences p = Prefs.get(MainActivity.this);
            Set<String> skips = new HashSet<>(p.getStringSet(Prefs.KEY_SKIP_SET, new HashSet<>()));
            skips.remove(Prefs.skipKey(today, schedId));
            p.edit().putStringSet(Prefs.KEY_SKIP_SET, skips).apply();
        }

        @JavascriptInterface
        public boolean isNativeApk() {
            return true;
        }
    }
}
