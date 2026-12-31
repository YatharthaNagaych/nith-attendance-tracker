# NITH Attendance Tracker (Privacy-First Backend + Android APK Project)

Geofenced attendance tracker for **NIT Hamirpur** using real OpenStreetMap building footprints (Vivekananda LH, CE, CSE, ECE, EE, ME, CHE, AR, CC, NCC, CB, Auditorium, Library, Nescafe, hostels).

## Key Features
1. **Strict Class-Time-Only GPS Privacy:**
   - Explicit consent required before any GPS access.
   - Server enforces `[start_time - 5m, end_time + 5m]` on the scheduled day — any live GPS ping outside class hours returns **`403 OUTSIDE_CLASS_WINDOW`** and stores **zero location data**.
   - Auto-stops GPS immediately once attendance hits **50% (early-leave safe)**, class ends, or class is marked **Cancelled** / **Proxy**.
   - Android APK manifest explicitly strips `ACCESS_BACKGROUND_LOCATION` (foreground-only GPS).
2. **Proxy & Class Cancelled Options:**
   - **🤝 Log Proxy:** Records `Present (Proxy)` in the student's personal 75% tracker (with optional note, distinctly tagged `Manual (Proxy)` separately from GPS-verified attendance).
   - **🚫 Class Cancelled:** Completely **excluded from the denominator** (`total_classes`) so a cancelled lecture never drops your attendance %.
   - **↩️ Undo:** One-tap removal on any class card or history row.
3. **Backend Server (`server.py` + SQLite):**
   - Stores each student's profile, branch/roll/section, consent timestamp, attendance logs, and privacy rules.
   - Roster endpoint (`GET /api/students`) shows stats & consent only — **never exposes student GPS coordinates**.
   - CORS-enabled for Android APK connectivity + `Dockerfile` & `render.yaml` for free deployment.

## Run Locally
```bash
python3 server.py
```
Open **http://localhost:8787**.

## Deploy Backend Server (Free — Render / Docker)
Push this folder to a GitHub repo and deploy on **Render** using `render.yaml` / `Dockerfile`. Paste the resulting `https://...onrender.com` URL into the app's **Server, Upload & Admin → Backend API URL** box.

## Build the Android APK (GitHub Actions — Zero Android Studio Needed)
This project includes a ready-to-build Capacitor Android wrapper (`android-apk/`) and workflow (`.github/workflows/build-apk.yml`):
1. Push `nith-attendance-tracker/` to a GitHub repository (`main` branch).
2. Open the repo's **Actions** tab → click **Build NITH Attendance Android APK** (auto-runs on push).
3. Download **`NITH-Attendance-Tracker-debug-apk`** (`app-debug.apk`) and install on any Android phone!
