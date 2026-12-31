"""
NIT Hamirpur Smart Attendance Tracker — Production Backend (PostgreSQL + Local SQLite Fallback).

Built for 4,000+ concurrent students on Oracle Cloud Always Free (Docker + Postgres 16 + Caddy HTTPS):
  - Set DATABASE_URL=postgresql://... to enable pooled PostgreSQL (zero write-lock contention).
  - Leave DATABASE_URL unset to run locally on SQLite with zero pip dependencies.
  - AUTO PING PRUNING (ON by default): deletes raw 30s location_pings for a class immediately after
    that class locks Present (50% early-leave/full), finalizes, or is marked Cancelled/Proxy —
    shrinking a full 4,000-student semester DB from ~10 GB down to ~350 MB!
  - STRICT CLASS-WINDOW GPS GATE: real live GPS pings rejected (403) outside [start-grace, end+grace].
"""

from __future__ import annotations

import argparse
import csv
import datetime
import io
import json
import math
import mimetypes
import os
import re
import socket
import sqlite3
import ssl
import threading
import urllib.parse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
STATIC_DIR = ROOT / "static"
DB_PATH = DATA_DIR / "attendance.db"
BUILDINGS_JSON = DATA_DIR / "buildings.json"
SAMPLE_CSV = DATA_DIR / "sample_schedule.csv"

DATABASE_URL = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
IS_PG = DATABASE_URL.startswith("postgres://") or DATABASE_URL.startswith("postgresql://")
IS_VERCEL = bool(os.environ.get("VERCEL"))
AUTO_PRUNE_PINGS = os.environ.get("AUTO_PRUNE_PINGS", "1") != "0"

if IS_VERCEL and not IS_PG:
    DB_PATH = Path("/tmp/attendance.db")

_sqlite_lock = threading.RLock()
_pg_pool = None
_db_initialized = False
_init_lock = threading.Lock()
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


class _DBConn:
    """Thin dual-driver wrapper so queries use identical ? placeholders on SQLite & Postgres."""

    def __init__(self, raw: Any, is_pg: bool) -> None:
        self._raw = raw
        self.is_pg = is_pg

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.is_pg else sql

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        if self.is_pg:
            cur = self._raw.cursor()
            cur.execute(self._sql(sql), params)
            return cur
        return self._raw.execute(sql, params)

    def commit(self) -> None:
        self._raw.commit()


def _init_pg_pool() -> None:
    global _pg_pool
    if _pg_pool is not None:
        return
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    _pg_pool = ConnectionPool(
        conninfo=DATABASE_URL,
        min_size=1 if IS_VERCEL else 2,
        max_size=4 if IS_VERCEL else 24,
        kwargs={"row_factory": dict_row},
        open=True,
    )


@contextmanager
def db_session() -> Iterator[_DBConn]:
    if IS_PG:
        _init_pg_pool()
        with _pg_pool.connection() as raw:
            yield _DBConn(raw, True)
    else:
        with _sqlite_lock:
            raw = sqlite3.connect(str(DB_PATH), check_same_thread=False)
            raw.row_factory = sqlite3.Row
            try:
                yield _DBConn(raw, False)
            finally:
                raw.close()


def _ensure_sqlite_column(conn: _DBConn, table: str, col: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def ensure_init() -> None:
    global _db_initialized
    if _db_initialized:
        return
    with _init_lock:
        if not _db_initialized:
            init_db()
            _db_initialized = True


def init_db() -> None:
    if not IS_VERCEL:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    with db_session() as conn:
        if conn.is_pg:
            stmts = [
                """CREATE TABLE IF NOT EXISTS buildings (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT DEFAULT 'academic',
                    lat DOUBLE PRECISION NOT NULL, lon DOUBLE PRECISION NOT NULL,
                    radius_m DOUBLE PRECISION DEFAULT 25.0, buffer_m DOUBLE PRECISION DEFAULT 20.0,
                    aliases_json TEXT DEFAULT '[]', polygon_json TEXT DEFAULT '[]', is_custom INTEGER DEFAULT 0
                )""",
                """CREATE TABLE IF NOT EXISTS schedules (
                    id SERIAL PRIMARY KEY, branch TEXT NOT NULL, section TEXT DEFAULT 'A',
                    roll_pattern TEXT DEFAULT '*', day TEXT NOT NULL, start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL, subject_code TEXT NOT NULL, subject_name TEXT NOT NULL,
                    room TEXT NOT NULL, building_id TEXT, class_type TEXT DEFAULT 'Lecture',
                    professor TEXT DEFAULT '', is_sample INTEGER DEFAULT 0
                )""",
                """CREATE TABLE IF NOT EXISTS students (
                    roll_no TEXT PRIMARY KEY, name TEXT DEFAULT '', branch TEXT NOT NULL,
                    section TEXT DEFAULT 'A', consent_granted INTEGER DEFAULT 0, consent_at TEXT,
                    auto_threshold_pct DOUBLE PRECISION DEFAULT 50.0, target_pct DOUBLE PRECISION DEFAULT 75.0,
                    auto_stop_on_lock INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )""",
                """CREATE TABLE IF NOT EXISTS attendance_sessions (
                    id SERIAL PRIMARY KEY, roll_no TEXT NOT NULL, schedule_id INTEGER NOT NULL,
                    session_date TEXT NOT NULL, subject_code TEXT NOT NULL, subject_name TEXT NOT NULL,
                    room TEXT NOT NULL, building_id TEXT NOT NULL, class_duration_s INTEGER NOT NULL,
                    dwell_seconds INTEGER DEFAULT 0, threshold_pct DOUBLE PRECISION DEFAULT 50.0,
                    status TEXT DEFAULT 'In Progress', locked_present INTEGER DEFAULT 0,
                    early_leave_ok INTEGER DEFAULT 0, note TEXT DEFAULT '', source TEXT DEFAULT 'GPS Live',
                    first_entry_at TEXT, last_inside_at TEXT, last_ping_at TEXT, marked_at TEXT,
                    last_lat DOUBLE PRECISION, last_lon DOUBLE PRECISION,
                    last_dist_m DOUBLE PRECISION, last_accuracy_m DOUBLE PRECISION,
                    UNIQUE(roll_no, schedule_id, session_date)
                )""",
                """CREATE TABLE IF NOT EXISTS location_pings (
                    id BIGSERIAL PRIMARY KEY, roll_no TEXT NOT NULL, schedule_id INTEGER,
                    session_date TEXT, ts TEXT NOT NULL, lat DOUBLE PRECISION NOT NULL,
                    lon DOUBLE PRECISION NOT NULL, accuracy_m DOUBLE PRECISION,
                    inside_zone INTEGER, distance_m DOUBLE PRECISION, simulated INTEGER DEFAULT 0
                )""",
                "CREATE INDEX IF NOT EXISTS idx_sched_branch_day ON schedules (UPPER(branch), day)",
                "CREATE INDEX IF NOT EXISTS idx_sess_roll_date ON attendance_sessions (UPPER(roll_no), session_date)",
                "CREATE INDEX IF NOT EXISTS idx_pings_lookup ON location_pings (UPPER(roll_no), schedule_id, session_date)",
                "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
            ]
            for s in stmts:
                conn.execute(s)
        else:
            conn._raw.executescript(
                """
                CREATE TABLE IF NOT EXISTS buildings (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT DEFAULT 'academic',
                    lat REAL NOT NULL, lon REAL NOT NULL, radius_m REAL DEFAULT 25.0, buffer_m REAL DEFAULT 20.0,
                    aliases_json TEXT DEFAULT '[]', polygon_json TEXT DEFAULT '[]', is_custom INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, branch TEXT NOT NULL, section TEXT DEFAULT 'A',
                    roll_pattern TEXT DEFAULT '*', day TEXT NOT NULL, start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL, subject_code TEXT NOT NULL, subject_name TEXT NOT NULL,
                    room TEXT NOT NULL, building_id TEXT, class_type TEXT DEFAULT 'Lecture',
                    professor TEXT DEFAULT '', is_sample INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS students (
                    roll_no TEXT PRIMARY KEY, name TEXT DEFAULT '', branch TEXT NOT NULL,
                    section TEXT DEFAULT 'A', consent_granted INTEGER DEFAULT 0, consent_at TEXT,
                    auto_threshold_pct REAL DEFAULT 50.0, target_pct REAL DEFAULT 75.0,
                    auto_stop_on_lock INTEGER DEFAULT 1,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS attendance_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, roll_no TEXT NOT NULL, schedule_id INTEGER NOT NULL,
                    session_date TEXT NOT NULL, subject_code TEXT NOT NULL, subject_name TEXT NOT NULL,
                    room TEXT NOT NULL, building_id TEXT NOT NULL, class_duration_s INTEGER NOT NULL,
                    dwell_seconds INTEGER DEFAULT 0, threshold_pct REAL DEFAULT 50.0,
                    status TEXT DEFAULT 'In Progress', locked_present INTEGER DEFAULT 0,
                    early_leave_ok INTEGER DEFAULT 0, note TEXT DEFAULT '', source TEXT DEFAULT 'GPS Live',
                    first_entry_at TEXT, last_inside_at TEXT, last_ping_at TEXT, marked_at TEXT,
                    last_lat REAL, last_lon REAL, last_dist_m REAL, last_accuracy_m REAL,
                    UNIQUE(roll_no, schedule_id, session_date)
                );
                CREATE TABLE IF NOT EXISTS location_pings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, roll_no TEXT NOT NULL, schedule_id INTEGER,
                    session_date TEXT, ts TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
                    accuracy_m REAL, inside_zone INTEGER, distance_m REAL, simulated INTEGER DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                """
            )
            _ensure_sqlite_column(conn, "students", "auto_stop_on_lock", "INTEGER DEFAULT 1")
            _ensure_sqlite_column(conn, "attendance_sessions", "note", "TEXT DEFAULT ''")

        defaults = {
            "auto_threshold_pct": "50",
            "max_accuracy_m": "45",
            "default_buffer_m": "20",
            "window_grace_min": "5",
        }
        for k, v in defaults.items():
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING", (k, v))

        if BUILDINGS_JSON.exists():
            for b in json.loads(BUILDINGS_JSON.read_text(encoding="utf-8")):
                conn.execute(
                    """
                    INSERT INTO buildings (id, name, category, lat, lon, radius_m, buffer_m, aliases_json, polygon_json, is_custom)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT (id) DO UPDATE SET
                        name = EXCLUDED.name,
                        category = EXCLUDED.category,
                        lat = EXCLUDED.lat,
                        lon = EXCLUDED.lon,
                        radius_m = EXCLUDED.radius_m,
                        buffer_m = EXCLUDED.buffer_m,
                        aliases_json = EXCLUDED.aliases_json,
                        polygon_json = EXCLUDED.polygon_json
                    WHERE buildings.is_custom = 0
                    """,
                    (
                        b["id"], b["name"], b.get("category", "academic"),
                        float(b["lat"]), float(b["lon"]), float(b.get("radius_m", 25.0)),
                        float(b.get("buffer_m", 20.0)), json.dumps(b.get("aliases", [])),
                        json.dumps(b.get("polygon", [])),
                    ),
                )

        s_count = list(conn.execute("SELECT COUNT(*) AS cnt FROM schedules").fetchone().values())[0] if conn.is_pg else conn.execute("SELECT COUNT(*) FROM schedules").fetchone()[0]
        if s_count == 0 and SAMPLE_CSV.exists():
            _import_schedule_csv(conn, SAMPLE_CSV.read_text(encoding="utf-8"), replace=False, is_sample=1)
        conn.commit()


def _prune_session_pings(conn: _DBConn, roll_no: str, schedule_id: int, session_date: str) -> None:
    """Keep semester DB compact (~350 MB for 4,000 students) & protect privacy by dropping raw pings once settled."""
    if AUTO_PRUNE_PINGS:
        conn.execute(
            "DELETE FROM location_pings WHERE UPPER(roll_no) = ? AND schedule_id = ? AND session_date = ?",
            (roll_no.strip().upper(), schedule_id, session_date),
        )


def _row_dict(r: Any) -> dict[str, Any]:
    d = dict(r)
    for k in ("created_at", "updated_at"):
        if k in d and d[k] is not None and not isinstance(d[k], str):
            d[k] = str(d[k])
    return d


# ---------------------------------------------------------------------------
# Privacy Window Enforcement (Class-Time-Only GPS Access)
# ---------------------------------------------------------------------------
def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    h, m = [int(x) for x in hhmm.strip().split(":")[:2]]
    return h, m


def evaluate_class_window(
    sched: Any,
    now_dt: datetime.datetime | None = None,
    grace_min: int = 5,
) -> dict[str, Any]:
    now = now_dt or datetime.datetime.now()
    today_name = DAYS[now.weekday()]
    sched_day = str(sched["day"]).strip()

    sh, sm = _parse_hhmm(sched["start_time"])
    eh, em = _parse_hhmm(sched["end_time"])
    start_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0)
    open_dt = start_dt - datetime.timedelta(minutes=grace_min)
    close_dt = end_dt + datetime.timedelta(minutes=grace_min)

    is_today = sched_day.lower() == today_name.lower()
    in_window = is_today and (open_dt <= now <= close_dt)
    return {
        "in_window": in_window,
        "is_today": is_today,
        "sched_day": sched_day,
        "current_day": today_name,
        "window_open": open_dt.strftime("%H:%M"),
        "window_close": close_dt.strftime("%H:%M"),
        "class_start": sched["start_time"],
        "class_end": sched["end_time"],
        "grace_min": grace_min,
        "seconds_until_open": max(0, int((open_dt - now).total_seconds())) if is_today and now < open_dt else None,
        "seconds_until_close": max(0, int((close_dt - now).total_seconds())) if in_window else 0,
    }


def compute_privacy_status(
    conn: _DBConn, branch: str, roll_no: str, section: str = "", now_dt: datetime.datetime | None = None
) -> dict[str, Any]:
    now = now_dt or datetime.datetime.now()
    settings_map = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
    grace_min = int(float(settings_map.get("window_grace_min", "5")))
    scheds = get_student_schedule(conn, branch, roll_no, section)
    today_name = DAYS[now.weekday()]
    today_date = now.date().isoformat()

    active_classes, upcoming_today = [], []
    sess_rows = conn.execute(
        "SELECT schedule_id, status, locked_present FROM attendance_sessions WHERE UPPER(roll_no) = ? AND session_date = ?",
        ((roll_no or "").strip().upper(), today_date),
    ).fetchall()
    sess_map = {r["schedule_id"]: dict(r) for r in sess_rows}

    student = conn.execute(
        "SELECT auto_stop_on_lock FROM students WHERE UPPER(roll_no) = ?", ((roll_no or "").strip().upper(),)
    ).fetchone()
    auto_stop = bool(student["auto_stop_on_lock"]) if student else True

    for sc in scheds:
        if sc["day"].lower() != today_name.lower():
            continue
        sh, sm = _parse_hhmm(sc["start_time"])
        eh, em = _parse_hhmm(sc["end_time"])
        open_dt = now.replace(hour=sh, minute=sm, second=0, microsecond=0) - datetime.timedelta(minutes=grace_min)
        close_dt = now.replace(hour=eh, minute=em, second=0, microsecond=0) + datetime.timedelta(minutes=grace_min)
        sess_info = sess_map.get(sc["id"])
        cancelled = bool(sess_info and sess_info["status"] == "Cancelled")
        locked = bool(sess_info and sess_info["locked_present"])
        if open_dt <= now <= close_dt and not cancelled and not (auto_stop and locked):
            active_classes.append({
                "schedule_id": sc["id"], "subject_code": sc["subject_code"], "subject_name": sc["subject_name"],
                "room": sc["room"], "building_id": sc["building_id"],
                "window_open": open_dt.strftime("%H:%M"), "window_close": close_dt.strftime("%H:%M"),
                "seconds_left": max(0, int((close_dt - now).total_seconds())),
            })
        elif now < open_dt and not cancelled:
            upcoming_today.append({
                "schedule_id": sc["id"], "subject_code": sc["subject_code"], "subject_name": sc["subject_name"],
                "room": sc["room"], "window_open": open_dt.strftime("%H:%M"), "window_close": close_dt.strftime("%H:%M"),
                "seconds_until_open": int((open_dt - now).total_seconds()),
            })

    upcoming_today.sort(key=lambda x: x["seconds_until_open"])
    next_class = upcoming_today[0] if upcoming_today else None
    if not next_class and scheds:
        today_idx = now.weekday()
        best = None
        for sc in scheds:
            if sc["day"] not in DAYS:
                continue
            d_idx = DAYS.index(sc["day"])
            delta_days = (d_idx - today_idx) % 7 or 7
            cand = (delta_days, sc["start_time"], sc)
            if best is None or cand[:2] < best[:2]:
                best = cand
        if best:
            sc = best[2]
            next_class = {
                "schedule_id": sc["id"], "day": sc["day"], "subject_code": sc["subject_code"],
                "subject_name": sc["subject_name"], "room": sc["room"],
                "window_open": sc["start_time"], "window_close": sc["end_time"],
            }

    return {
        "gps_allowed_now": len(active_classes) > 0,
        "grace_min": grace_min,
        "auto_stop_on_lock": auto_stop,
        "current_day": today_name,
        "server_time": now.strftime("%H:%M:%S"),
        "active_classes": active_classes,
        "next_class": next_class,
    }


# ---------------------------------------------------------------------------
# Geospatial Math: Haversine + Point-in-Polygon + Edge Distance
# ---------------------------------------------------------------------------
def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi, dlam = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _to_local_xy(lat: float, lon: float, ref_lat: float, ref_lon: float) -> tuple[float, float]:
    return (lon - ref_lon) * 111320.0 * math.cos(math.radians(ref_lat)), (lat - ref_lat) * 111320.0


def point_in_polygon(lat: float, lon: float, polygon: list[list[float]]) -> bool:
    if len(polygon) < 3:
        return False
    inside, n, j = False, len(polygon), len(polygon) - 1
    for i in range(n):
        yi, xi = polygon[i][0], polygon[i][1]
        yj, xj = polygon[j][0], polygon[j][1]
        if ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / ((yj - yi) if abs(yj - yi) > 1e-12 else 1e-12) + xi
        ):
            inside = not inside
        j = i
    return inside


def distance_to_building_m(lat: float, lon: float, building: dict[str, Any]) -> tuple[float, bool]:
    poly = building.get("polygon") or []
    if len(poly) >= 3:
        if point_in_polygon(lat, lon, poly):
            return 0.0, True
        ref_lat, ref_lon = building["lat"], building["lon"]
        px, py = _to_local_xy(lat, lon, ref_lat, ref_lon)
        min_d, n = float("inf"), len(poly)
        for i in range(n):
            a, b = poly[i], poly[(i + 1) % n]
            ax, ay = _to_local_xy(a[0], a[1], ref_lat, ref_lon)
            bx, by = _to_local_xy(b[0], b[1], ref_lat, ref_lon)
            dx, dy = bx - ax, by - ay
            seg2 = dx * dx + dy * dy
            if seg2 < 1e-9:
                d = math.hypot(px - ax, py - ay)
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg2))
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d < min_d:
                min_d = d
        return round(min_d, 1), False
    center_d = haversine_m(lat, lon, building["lat"], building["lon"])
    radius = float(building.get("radius_m", 25.0))
    return (0.0, True) if center_d <= radius else (round(center_d - radius, 1), False)


def evaluate_geofence(
    lat: float, lon: float, accuracy_m: float, building: dict[str, Any], max_accuracy_m: float = 45.0
) -> dict[str, Any]:
    dist_edge_m, inside_poly = distance_to_building_m(lat, lon, building)
    buffer_m = float(building.get("buffer_m", 20.0))
    acc_allowance = min(12.0, max(0.0, accuracy_m * 0.35)) if accuracy_m <= max_accuracy_m else 0.0
    effective_buffer = buffer_m + acc_allowance
    poor_gps = accuracy_m > max_accuracy_m
    return {
        "inside": inside_poly or (not poor_gps and dist_edge_m <= effective_buffer),
        "inside_polygon": inside_poly,
        "distance_m": dist_edge_m,
        "effective_buffer_m": round(effective_buffer, 1),
        "poor_gps": poor_gps,
    }


# ---------------------------------------------------------------------------
# Building / Schedule / Summary Helpers
# ---------------------------------------------------------------------------
def _row_to_building(r: Any) -> dict[str, Any]:
    return {
        "id": r["id"], "name": r["name"], "category": r["category"],
        "lat": r["lat"], "lon": r["lon"], "radius_m": r["radius_m"], "buffer_m": r["buffer_m"],
        "aliases": json.loads(r["aliases_json"] or "[]"),
        "polygon": json.loads(r["polygon_json"] or "[]"),
        "is_custom": bool(r["is_custom"]),
    }


def resolve_building_id(conn: _DBConn, room: str) -> str:
    norm = re.sub(r"[^A-Z0-9]", "", (room or "").upper())
    if not norm:
        return "LH"
    rows = [_row_to_building(r) for r in conn.execute("SELECT * FROM buildings").fetchall()]
    for b in rows:
        if b["id"].upper() == norm:
            return b["id"]
        for al in b["aliases"]:
            if re.sub(r"[^A-Z0-9]", "", al.upper()) == norm:
                return b["id"]
    best_match, best_len = None, 0
    for b in rows:
        for cand in [b["id"], b["name"]] + b["aliases"]:
            cn = re.sub(r"[^A-Z0-9]", "", cand.upper())
            if cn and (norm.startswith(cn) or (len(cn) >= 3 and cn in norm)) and len(cn) > best_len:
                best_len, best_match = len(cn), b["id"]
    return best_match or "LH"


def match_roll_pattern(roll_no: str, pattern: str) -> bool:
    r, p = (roll_no or "").strip().upper(), (pattern or "*").strip().upper()
    if not p or p in {"*", "ALL"}:
        return True
    if "," in p:
        return any(match_roll_pattern(r, part) for part in p.split(","))
    if "-" in p and "*" not in p:
        parts = [x.strip() for x in p.split("-", 1)]
        if len(parts) == 2 and parts[0] and parts[1]:
            return parts[0] <= r <= parts[1]
    return bool(re.match("^" + re.escape(p).replace(r"\*", ".*").replace(r"\?", ".") + "$", r))


def class_duration_seconds(start_time: str, end_time: str) -> int:
    try:
        sh, sm = _parse_hhmm(start_time)
        eh, em = _parse_hhmm(end_time)
        return max(300, ((eh * 60 + em) - (sh * 60 + sm)) * 60)
    except Exception:
        return 3600


def _normalize_day(day: str) -> str:
    d = (day or "").strip().lower()
    mapping = {
        "mon": "Monday", "monday": "Monday", "tue": "Tuesday", "tues": "Tuesday", "tuesday": "Tuesday",
        "wed": "Wednesday", "wednesday": "Wednesday", "thu": "Thursday", "thur": "Thursday",
        "thurs": "Thursday", "thursday": "Thursday", "fri": "Friday", "friday": "Friday",
        "sat": "Saturday", "saturday": "Saturday", "sun": "Sunday", "sunday": "Sunday",
    }
    return mapping.get(d, day.strip().title())


def _import_schedule_records(conn: _DBConn, records: list[dict[str, Any]], replace: bool = True, is_sample: int = 0) -> int:
    if replace:
        conn.execute("DELETE FROM schedules")
    inserted = 0
    for rec in records:
        branch = str(rec.get("branch") or "").strip().upper()
        day = _normalize_day(str(rec.get("day") or ""))
        start_time = str(rec.get("start_time") or rec.get("start") or "").strip()
        end_time = str(rec.get("end_time") or rec.get("end") or "").strip()
        subject_code = str(rec.get("subject_code") or rec.get("code") or "").strip().upper()
        subject_name = str(rec.get("subject_name") or rec.get("subject") or subject_code).strip()
        room = str(rec.get("room") or rec.get("venue") or "LH").strip()
        if not (branch and day and start_time and end_time and subject_name):
            continue
        section = str(rec.get("section") or "A").strip().upper() or "A"
        roll_pattern = str(rec.get("roll_pattern") or "*").strip().upper() or "*"
        class_type = str(rec.get("type") or rec.get("class_type") or ("Lab" if "LAB" in room.upper() else "Lecture")).strip()
        professor = str(rec.get("professor") or rec.get("faculty") or "").strip()
        building_id = str(rec.get("building_id") or "").strip().upper() or resolve_building_id(conn, room)
        conn.execute(
            """INSERT INTO schedules
               (branch, section, roll_pattern, day, start_time, end_time, subject_code, subject_name,
                room, building_id, class_type, professor, is_sample)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (branch, section, roll_pattern, day, start_time, end_time,
             subject_code or subject_name[:8].upper(), subject_name, room, building_id, class_type, professor, is_sample),
        )
        inserted += 1
    return inserted


def _import_schedule_csv(conn: _DBConn, csv_text: str, replace: bool = True, is_sample: int = 0) -> int:
    reader = csv.DictReader(io.StringIO(csv_text.strip().lstrip("\ufeff")))
    records = [{(k or "").strip().lower(): (v or "").strip() for k, v in row.items()} for row in reader]
    return _import_schedule_records(conn, records, replace=replace, is_sample=is_sample)


def get_student_schedule(conn: _DBConn, branch: str, roll_no: str, section: str = "") -> list[dict[str, Any]]:
    br, sec = (branch or "").strip().upper(), (section or "").strip().upper()
    rows = conn.execute("SELECT * FROM schedules WHERE UPPER(branch) = ? ORDER BY day, start_time", (br,)).fetchall()
    buildings = {r["id"]: _row_to_building(r) for r in conn.execute("SELECT * FROM buildings").fetchall()}
    out = []
    for r in rows:
        if sec and r["section"] and r["section"].upper() not in {"ALL", "*", sec}:
            continue
        if roll_no and not match_roll_pattern(roll_no, r["roll_pattern"]):
            continue
        bid = r["building_id"] or resolve_building_id(conn, r["room"])
        b = buildings.get(bid)
        out.append({
            "id": r["id"], "branch": r["branch"], "section": r["section"], "roll_pattern": r["roll_pattern"],
            "day": r["day"], "start_time": r["start_time"], "end_time": r["end_time"],
            "duration_min": round(class_duration_seconds(r["start_time"], r["end_time"]) / 60),
            "subject_code": r["subject_code"], "subject_name": r["subject_name"], "room": r["room"],
            "building_id": bid, "building_name": b["name"] if b else bid,
            "type": r["class_type"], "professor": r["professor"], "is_sample": bool(r["is_sample"]),
        })
    out.sort(key=lambda x: (DAYS.index(x["day"]) if x["day"] in DAYS else 99, x["start_time"]))
    return out


def compute_attendance_summary(conn: _DBConn, roll_no: str, branch: str = "", target_pct: float = 75.0) -> dict[str, Any]:
    rn = (roll_no or "").strip().upper()
    rows = conn.execute(
        "SELECT * FROM attendance_sessions WHERE UPPER(roll_no) = ? ORDER BY session_date DESC, id DESC", (rn,)
    ).fetchall()

    subjects: dict[str, dict[str, Any]] = {}
    history = []
    total_classes = total_present = gps_verified_count = proxy_count = cancelled_count = 0

    for r in rows:
        sc, st = r["subject_code"], r["status"]
        is_cancelled, is_proxy, is_present = st == "Cancelled", st == "Present (Proxy)", st.startswith("Present")
        counts = st in {"Present", "Present (Early Leave)", "Present (Proxy)", "Present (Manual)", "Absent", "Partial"}
        if is_cancelled:
            cancelled_count += 1
        elif counts:
            total_classes += 1
            if is_present:
                total_present += 1
                if is_proxy:
                    proxy_count += 1
                elif r["source"] in {"GPS Live", "Simulated"}:
                    gps_verified_count += 1

        if sc not in subjects:
            subjects[sc] = {"subject_code": sc, "subject_name": r["subject_name"], "total": 0, "present": 0, "proxy": 0, "cancelled": 0, "absent": 0, "partial": 0}
        if is_cancelled:
            subjects[sc]["cancelled"] += 1
        elif counts:
            subjects[sc]["total"] += 1
            if is_present:
                subjects[sc]["present"] += 1
                if is_proxy:
                    subjects[sc]["proxy"] += 1
            elif st == "Partial":
                subjects[sc]["partial"] += 1
                subjects[sc]["absent"] += 1
            else:
                subjects[sc]["absent"] += 1

        dur = max(1, int(r["class_duration_s"]))
        history.append({
            "id": r["id"], "schedule_id": r["schedule_id"], "session_date": r["session_date"],
            "subject_code": sc, "subject_name": r["subject_name"], "room": r["room"], "building_id": r["building_id"],
            "duration_min": round(dur / 60, 1), "dwell_min": round(int(r["dwell_seconds"]) / 60, 1),
            "pct_in_zone": min(100.0, round((int(r["dwell_seconds"]) / dur) * 100.0, 1)),
            "threshold_pct": r["threshold_pct"], "status": st,
            "locked_present": bool(r["locked_present"]), "early_leave_ok": bool(r["early_leave_ok"]),
            "note": r["note"] or "", "source": r["source"],
            "first_entry_at": r["first_entry_at"], "last_inside_at": r["last_inside_at"], "marked_at": r["marked_at"],
        })

    def _adv(p: int, t: int, target: float) -> dict[str, Any]:
        req = target / 100.0
        pct = round((p / t) * 100.0, 1) if t > 0 else 0.0
        if t == 0:
            return {"pct": 0.0, "safe_to_skip": 0, "must_attend": 0}
        if p / t >= req:
            return {"pct": pct, "safe_to_skip": max(0, int(math.floor((p / req) - t))) if req > 0 else 0, "must_attend": 0}
        return {"pct": pct, "safe_to_skip": 0, "must_attend": max(1, int(math.ceil((req * t - p) / (1.0 - req)))) if req < 1.0 else 0}

    subj_list = sorted([{**s, **_adv(s["present"], s["total"], target_pct)} for s in subjects.values()], key=lambda x: x["subject_code"])
    overall = _adv(total_present, total_classes, target_pct)
    return {
        "roll_no": rn, "branch": branch, "target_pct": target_pct,
        "total_classes": total_classes, "total_present": total_present,
        "gps_verified_count": gps_verified_count, "proxy_count": proxy_count, "cancelled_count": cancelled_count,
        "overall_pct": overall["pct"], "safe_to_skip": overall["safe_to_skip"], "must_attend": overall["must_attend"],
        "subjects": subj_list, "history": history,
    }


# ---------------------------------------------------------------------------
# HTTP Request Handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _add_cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._add_cors()
        self.end_headers()

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self._add_cors()
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        fp = (STATIC_DIR / clean).resolve()
        if not str(fp).startswith(str(STATIC_DIR.resolve())) or not fp.is_file():
            fp = STATIC_DIR / "index.html"
        ctype = mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        data = fp.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._add_cors()
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path, qs = parsed.path, urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            return self._send_json({
                "ok": True,
                "service": "nith-attendance-tracker",
                "db": "postgres" if IS_PG else ("sqlite-ephemeral" if IS_VERCEL else "sqlite"),
                "db_configured": IS_PG or not IS_VERCEL,
                "auto_prune_pings": AUTO_PRUNE_PINGS,
            })

        if path == "/api/buildings":
            with db_session() as conn:
                rows = [_row_to_building(r) for r in conn.execute("SELECT * FROM buildings ORDER BY category, name").fetchall()]
            return self._send_json({"buildings": rows})

        if path == "/api/settings":
            with db_session() as conn:
                rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
            return self._send_json({"settings": rows})

        if path == "/api/privacy/status":
            with db_session() as conn:
                status = compute_privacy_status(conn, qs.get("branch", [""])[0], qs.get("roll", [""])[0], qs.get("section", [""])[0])
            return self._send_json(status)

        if path == "/api/students":
            with db_session() as conn:
                rows = conn.execute(
                    "SELECT roll_no, name, branch, section, consent_granted, consent_at, auto_threshold_pct, target_pct, updated_at FROM students ORDER BY branch, roll_no"
                ).fetchall()
                out = []
                for r in rows:
                    s = compute_attendance_summary(conn, r["roll_no"], r["branch"], float(r["target_pct"] or 75.0))
                    out.append({
                        **_row_dict(r), "consent_granted": bool(r["consent_granted"]),
                        "total_classes": s["total_classes"], "total_present": s["total_present"],
                        "proxy_count": s["proxy_count"], "cancelled_count": s["cancelled_count"], "overall_pct": s["overall_pct"],
                    })
            return self._send_json({"students": out})

        if path == "/api/schedule/template":
            data = SAMPLE_CSV.read_bytes() if SAMPLE_CSV.exists() else b"branch,section,roll_pattern,day,start_time,end_time,subject_code,subject_name,room,type,professor\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="nith_schedule_template.csv"')
            self.send_header("Content-Length", str(len(data)))
            self._add_cors()
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/schedule/all":
            with db_session() as conn:
                rows = [_row_dict(r) for r in conn.execute("SELECT * FROM schedules ORDER BY branch, section, day, start_time").fetchall()]
                branches = sorted({r["branch"] for r in rows})
            return self._send_json({"schedules": rows, "branches": branches})

        if path == "/api/schedule":
            with db_session() as conn:
                sched = get_student_schedule(conn, qs.get("branch", [""])[0], qs.get("roll", [""])[0], qs.get("section", [""])[0])
                branches = sorted({r["branch"] for r in conn.execute("SELECT DISTINCT branch FROM schedules").fetchall()})
            return self._send_json({"schedule": sched, "branches": branches})

        if path == "/api/student":
            roll = qs.get("roll", [""])[0].strip().upper()
            with db_session() as conn:
                row = conn.execute("SELECT * FROM students WHERE UPPER(roll_no) = ?", (roll,)).fetchone()
            return self._send_json({"student": _row_dict(row) if row else None})

        if path == "/api/attendance/summary":
            roll = qs.get("roll", [""])[0].strip().upper()
            branch = qs.get("branch", [""])[0].strip().upper()
            with db_session() as conn:
                st = conn.execute("SELECT * FROM students WHERE UPPER(roll_no) = ?", (roll,)).fetchone()
                target = float(st["target_pct"]) if st else 75.0
                summary = compute_attendance_summary(conn, roll, branch, target_pct=target)
            return self._send_json(summary)

        if path == "/api/attendance/export":
            roll = qs.get("roll", [""])[0].strip().upper()
            with db_session() as conn:
                if roll:
                    rows = conn.execute("SELECT * FROM attendance_sessions WHERE UPPER(roll_no) = ? ORDER BY session_date DESC", (roll,)).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM attendance_sessions ORDER BY roll_no, session_date DESC").fetchall()
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["roll_no", "date", "subject_code", "subject_name", "room", "building_id", "dwell_min", "class_min", "threshold_pct", "status", "early_leave_ok", "source", "note", "first_entry_at", "marked_at"])
            for r in rows:
                w.writerow([
                    r["roll_no"], r["session_date"], r["subject_code"], r["subject_name"], r["room"], r["building_id"],
                    round(r["dwell_seconds"] / 60, 1), round(r["class_duration_s"] / 60, 1), r["threshold_pct"],
                    r["status"], r["early_leave_ok"], r["source"], r["note"] or "", r["first_entry_at"] or "", r["marked_at"] or ""
                ])
            raw = buf.getvalue().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="nith_attendance_{roll or "all"}.csv"')
            self.send_header("Content-Length", str(len(raw)))
            self._add_cors()
            self.end_headers()
            self.wfile.write(raw)
            return

        if path.startswith("/api/"):
            return self._send_json({"error": "Not found"}, 404)
        return self._serve_static(path)

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._read_json()
        except Exception:
            return self._send_json({"error": "Invalid JSON"}, 400)

        if path == "/api/settings":
            with db_session() as conn:
                for k, v in body.items():
                    if k in {"auto_threshold_pct", "max_accuracy_m", "default_buffer_m", "window_grace_min"}:
                        conn.execute(
                            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                            (k, str(v)),
                        )
                conn.commit()
                rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
            return self._send_json({"settings": rows})

        if path == "/api/student":
            roll = str(body.get("roll_no") or "").strip().upper()
            branch = str(body.get("branch") or "").strip().upper()
            if not roll or not branch:
                return self._send_json({"error": "roll_no and branch are required"}, 400)
            name = str(body.get("name") or "").strip()
            section = str(body.get("section") or "A").strip().upper() or "A"
            consent = 1 if body.get("consent_granted") else 0
            consent_at = datetime.datetime.now().isoformat(timespec="seconds") if consent else None
            auto_thr = max(10.0, min(100.0, float(body.get("auto_threshold_pct", 50.0))))
            target_pct = max(50.0, min(95.0, float(body.get("target_pct", 75.0))))
            auto_stop = 1 if body.get("auto_stop_on_lock", True) else 0
            with db_session() as conn:
                conn.execute(
                    """INSERT INTO students (roll_no, name, branch, section, consent_granted, consent_at,
                           auto_threshold_pct, target_pct, auto_stop_on_lock, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                       ON CONFLICT (roll_no) DO UPDATE SET
                           name = excluded.name, branch = excluded.branch, section = excluded.section,
                           consent_granted = excluded.consent_granted,
                           consent_at = COALESCE(excluded.consent_at, students.consent_at),
                           auto_threshold_pct = excluded.auto_threshold_pct, target_pct = excluded.target_pct,
                           auto_stop_on_lock = excluded.auto_stop_on_lock, updated_at = CURRENT_TIMESTAMP""",
                    (roll, name, branch, section, consent, consent_at, auto_thr, target_pct, auto_stop),
                )
                conn.commit()
                st = _row_dict(conn.execute("SELECT * FROM students WHERE roll_no = ?", (roll,)).fetchone())
            return self._send_json({"student": st})

        if path == "/api/buildings":
            bid = re.sub(r"[^A-Z0-9_-]", "", str(body.get("id") or "").strip().upper())
            name, lat, lon = str(body.get("name") or "").strip(), body.get("lat"), body.get("lon")
            if not bid or not name or lat is None or lon is None:
                return self._send_json({"error": "id, name, lat, lon are required"}, 400)
            aliases = body.get("aliases") or []
            if isinstance(aliases, str):
                aliases = [a.strip().upper() for a in aliases.split(",") if a.strip()]
            poly = body.get("polygon") or []
            with db_session() as conn:
                conn.execute(
                    """INSERT INTO buildings (id, name, category, lat, lon, radius_m, buffer_m, aliases_json, polygon_json, is_custom)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                       ON CONFLICT (id) DO UPDATE SET
                           name = excluded.name, category = excluded.category, lat = excluded.lat, lon = excluded.lon,
                           radius_m = excluded.radius_m, buffer_m = excluded.buffer_m, aliases_json = excluded.aliases_json,
                           polygon_json = CASE WHEN excluded.polygon_json != '[]' THEN excluded.polygon_json ELSE buildings.polygon_json END""",
                    (bid, name, str(body.get("category") or "academic"), float(lat), float(lon),
                     float(body.get("radius_m", 25.0)), float(body.get("buffer_m", 20.0)),
                     json.dumps(aliases), json.dumps(poly)),
                )
                for sr in conn.execute("SELECT id, room FROM schedules").fetchall():
                    conn.execute("UPDATE schedules SET building_id = ? WHERE id = ?", (resolve_building_id(conn, sr["room"]), sr["id"]))
                conn.commit()
                saved = _row_to_building(conn.execute("SELECT * FROM buildings WHERE id = ?", (bid,)).fetchone())
            return self._send_json({"building": saved})

        if path == "/api/schedule/upload":
            fmt, replace, content = str(body.get("format") or "csv").lower(), bool(body.get("replace", True)), body.get("content")
            if content is None:
                return self._send_json({"error": "Missing content"}, 400)
            with db_session() as conn:
                count = _import_schedule_records(conn, content if isinstance(content, list) else json.loads(content), replace=replace, is_sample=0) if fmt == "json" else _import_schedule_csv(conn, str(content), replace=replace, is_sample=0)
                conn.commit()
                branches = sorted({r["branch"] for r in conn.execute("SELECT DISTINCT branch FROM schedules").fetchall()})
            return self._send_json({"imported": count, "branches": branches})

        if path == "/api/attendance/ping":
            roll = str(body.get("roll_no") or "").strip().upper()
            schedule_id = int(body.get("schedule_id") or 0)
            session_date = str(body.get("session_date") or datetime.date.today().isoformat()).strip()
            lat, lon = body.get("lat"), body.get("lon")
            accuracy_m = float(body.get("accuracy_m", 10.0))
            simulated = bool(body.get("simulated", False))
            dwell_add_s = max(0, min(7200 if simulated else 120, int(body.get("dwell_add_s", 10))))
            finalize = bool(body.get("finalize", False))

            if not roll or not schedule_id or lat is None or lon is None:
                return self._send_json({"error": "roll_no, schedule_id, lat, lon required"}, 400)

            now_dt = datetime.datetime.now()
            now_iso = now_dt.isoformat(timespec="seconds")
            with db_session() as conn:
                sched = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
                if not sched:
                    return self._send_json({"error": "Schedule entry not found"}, 404)

                student = conn.execute("SELECT * FROM students WHERE UPPER(roll_no) = ?", (roll,)).fetchone()
                settings_map = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
                grace_min = int(float(settings_map.get("window_grace_min", "5")))
                window_info = evaluate_class_window(sched, now_dt=now_dt, grace_min=grace_min)

                if not simulated:
                    if not student or not student["consent_granted"]:
                        return self._send_json({"error": "Student GPS permission consent not granted", "code": "NO_CONSENT"}, 403)
                    fin_window = evaluate_class_window(sched, now_dt=now_dt, grace_min=max(grace_min, 15)) if finalize else window_info
                    if not (fin_window["in_window"] if finalize else window_info["in_window"]):
                        return self._send_json(
                            {
                                "error": f"Privacy Shield: GPS rejected outside class window ({sched['day']} {window_info['window_open']}–{window_info['window_close']}). No location stored.",
                                "code": "OUTSIDE_CLASS_WINDOW", "window": window_info,
                            },
                            403,
                        )

                existing_sess = conn.execute(
                    "SELECT * FROM attendance_sessions WHERE roll_no = ? AND schedule_id = ? AND session_date = ?",
                    (roll, schedule_id, session_date),
                ).fetchone()

                if existing_sess and existing_sess["status"] == "Cancelled" and not simulated:
                    return self._send_json({"error": "Privacy Shield: Class marked Cancelled — GPS stopped.", "code": "CLASS_CANCELLED"}, 403)
                auto_stop = bool(student["auto_stop_on_lock"]) if student else True
                if not simulated and auto_stop and existing_sess and existing_sess["locked_present"]:
                    return self._send_json({"error": "Privacy Shield: Already locked Present — GPS stopped.", "code": "ALREADY_LOCKED"}, 403)

                bid = sched["building_id"] or resolve_building_id(conn, sched["room"])
                b_row = conn.execute("SELECT * FROM buildings WHERE id = ?", (bid,)).fetchone()
                if not b_row:
                    return self._send_json({"error": f"Building {bid} not found"}, 404)
                building = _row_to_building(b_row)

                max_acc = float(settings_map.get("max_accuracy_m", 45.0))
                threshold_pct = float(student["auto_threshold_pct"]) if student else float(settings_map.get("auto_threshold_pct", 50.0))
                geo = evaluate_geofence(float(lat), float(lon), accuracy_m, building, max_accuracy_m=max_acc)
                dur_s = class_duration_seconds(sched["start_time"], sched["end_time"])

                if not finalize or window_info["in_window"]:
                    conn.execute(
                        """INSERT INTO location_pings (roll_no, schedule_id, session_date, ts, lat, lon, accuracy_m, inside_zone, distance_m, simulated)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (roll, schedule_id, session_date, now_iso, float(lat), float(lon), accuracy_m,
                         1 if geo["inside"] else 0, geo["distance_m"], 1 if simulated else 0),
                    )

                source_label = "Simulated" if simulated else "GPS Live"
                if not existing_sess:
                    dwell = dwell_add_s if geo["inside"] else 0
                    first_entry = now_iso if geo["inside"] else None
                    last_inside = now_iso if geo["inside"] else None
                    status, locked, early_ok, marked_at = "In Progress", 0, 0, None
                else:
                    dwell = min(dur_s, int(existing_sess["dwell_seconds"]) + (dwell_add_s if geo["inside"] else 0))
                    first_entry = existing_sess["first_entry_at"] or (now_iso if geo["inside"] else None)
                    last_inside = now_iso if geo["inside"] else existing_sess["last_inside_at"]
                    status, locked, early_ok, marked_at = existing_sess["status"], int(existing_sess["locked_present"]), int(existing_sess["early_leave_ok"]), existing_sess["marked_at"]
                    if existing_sess["source"] == "GPS Live" or not simulated:
                        source_label = "GPS Live" if not simulated else existing_sess["source"]

                pct = round((dwell / dur_s) * 100.0, 1)
                auto_triggered = False

                if status != "Cancelled":
                    if dwell / dur_s >= (threshold_pct / 100.0):
                        if not locked:
                            auto_triggered, marked_at = True, now_iso
                        locked = 1
                        status, early_ok = ("Present (Early Leave)", 1) if pct < 90.0 else ("Present", 0)
                    elif finalize and not locked:
                        status, marked_at = ("Partial" if pct >= 20.0 else "Absent"), now_iso

                if not existing_sess:
                    conn.execute(
                        """INSERT INTO attendance_sessions
                           (roll_no, schedule_id, session_date, subject_code, subject_name, room, building_id,
                            class_duration_s, dwell_seconds, threshold_pct, status, locked_present, early_leave_ok,
                            source, first_entry_at, last_inside_at, last_ping_at, marked_at,
                            last_lat, last_lon, last_dist_m, last_accuracy_m)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (roll, schedule_id, session_date, sched["subject_code"], sched["subject_name"],
                         sched["room"], bid, dur_s, dwell, threshold_pct, status, locked, early_ok,
                         source_label, first_entry, last_inside, now_iso, marked_at,
                         float(lat), float(lon), geo["distance_m"], accuracy_m),
                    )
                else:
                    conn.execute(
                        """UPDATE attendance_sessions
                           SET dwell_seconds=?, threshold_pct=?, status=?, locked_present=?, early_leave_ok=?,
                               source=?, first_entry_at=?, last_inside_at=?, last_ping_at=?, marked_at=?,
                               last_lat=?, last_lon=?, last_dist_m=?, last_accuracy_m=?
                           WHERE id=?""",
                        (dwell, threshold_pct, status, locked, early_ok, source_label, first_entry,
                         last_inside, now_iso, marked_at, float(lat), float(lon), geo["distance_m"],
                         accuracy_m, existing_sess["id"]),
                    )

                # Prune raw GPS pings immediately once class is settled (locked Present or finalized)!
                if locked or finalize:
                    _prune_session_pings(conn, roll, schedule_id, session_date)
                conn.commit()

            return self._send_json({
                "geofence": geo, "window": window_info, "stop_gps_recommended": bool(locked and auto_stop),
                "building": {"id": building["id"], "name": building["name"]},
                "session": {
                    "schedule_id": schedule_id, "session_date": session_date,
                    "subject_code": sched["subject_code"], "subject_name": sched["subject_name"],
                    "room": sched["room"], "duration_min": round(dur_s / 60, 1), "dwell_min": round(dwell / 60, 1),
                    "dwell_seconds": dwell, "pct_in_zone": pct, "threshold_pct": threshold_pct,
                    "status": status, "locked_present": bool(locked), "early_leave_ok": bool(early_ok),
                    "auto_triggered": auto_triggered, "source": source_label,
                },
            })

        if path in {"/api/attendance/status", "/api/attendance/manual"}:
            roll = str(body.get("roll_no") or "").strip().upper()
            schedule_id = int(body.get("schedule_id") or 0)
            session_date = str(body.get("session_date") or datetime.date.today().isoformat()).strip()
            status = str(body.get("status") or "Present (Manual)").strip()
            note = str(body.get("note") or "").strip()[:180]
            if not roll or not schedule_id:
                return self._send_json({"error": "roll_no and schedule_id required"}, 400)
            if status not in {"Present (Proxy)", "Present (Manual)", "Cancelled", "Absent", "Undo"}:
                return self._send_json({"error": "Invalid status"}, 400)

            now_iso = datetime.datetime.now().isoformat(timespec="seconds")
            with db_session() as conn:
                if status == "Undo":
                    conn.execute("DELETE FROM attendance_sessions WHERE UPPER(roll_no) = ? AND schedule_id = ? AND session_date = ?", (roll, schedule_id, session_date))
                    conn.commit()
                    return self._send_json({"ok": True, "status": "Removed", "stop_gps": False})
                sched = conn.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
                if not sched:
                    return self._send_json({"error": "Schedule not found"}, 404)
                bid = sched["building_id"] or resolve_building_id(conn, sched["room"])
                dur_s = class_duration_seconds(sched["start_time"], sched["end_time"])
                src = "Manual (Proxy)" if status == "Present (Proxy)" else ("Manual (Cancelled)" if status == "Cancelled" else "Manual")
                locked = 1 if status.startswith("Present") else 0
                dwell = dur_s if locked else 0
                conn.execute(
                    """INSERT INTO attendance_sessions
                       (roll_no, schedule_id, session_date, subject_code, subject_name, room, building_id,
                        class_duration_s, dwell_seconds, threshold_pct, status, locked_present, early_leave_ok,
                        note, source, last_ping_at, marked_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 50.0, ?, ?, 0, ?, ?, ?, ?)
                       ON CONFLICT (roll_no, schedule_id, session_date) DO UPDATE SET
                           status = excluded.status, locked_present = excluded.locked_present,
                           dwell_seconds = excluded.dwell_seconds, note = excluded.note,
                           source = excluded.source, marked_at = excluded.marked_at""",
                    (roll, schedule_id, session_date, sched["subject_code"], sched["subject_name"],
                     sched["room"], bid, dur_s, dwell, status, locked, note, src, now_iso, now_iso),
                )
                _prune_session_pings(conn, roll, schedule_id, session_date)
                conn.commit()
            return self._send_json({"ok": True, "status": status, "source": src, "stop_gps": status in {"Cancelled", "Present (Proxy)", "Present (Manual)"}})

        if path == "/api/reset-demo":
            roll = str(body.get("roll_no") or "").strip().upper()
            with db_session() as conn:
                if roll:
                    conn.execute("DELETE FROM attendance_sessions WHERE UPPER(roll_no) = ? AND source = 'Simulated'", (roll,))
                    conn.execute("DELETE FROM location_pings WHERE UPPER(roll_no) = ? AND simulated = 1", (roll,))
                else:
                    conn.execute("DELETE FROM attendance_sessions WHERE source = 'Simulated'")
                    conn.execute("DELETE FROM location_pings WHERE simulated = 1")
                conn.commit()
            return self._send_json({"ok": True})

        return self._send_json({"error": "Not found"}, 404)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/buildings/"):
            bid = urllib.parse.unquote(parsed.path.split("/api/buildings/", 1)[1]).strip().upper()
            with db_session() as conn:
                conn.execute("DELETE FROM buildings WHERE id = ? AND is_custom = 1", (bid,))
                conn.commit()
            return self._send_json({"ok": True})
        return self._send_json({"error": "Not found"}, 404)


def _get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main() -> None:
    parser = argparse.ArgumentParser(description="NIT Hamirpur Smart Attendance Tracker Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--cert", default="")
    parser.add_argument("--key", default="")
    args = parser.parse_args()

    init_db()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    proto = "http"
    if args.cert and args.key:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=args.cert, keyfile=args.key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        proto = "https"

    db_mode = "PostgreSQL (pooled)" if IS_PG else f"SQLite ({DB_PATH.name})"
    print(f"NITH Attendance Tracker [{db_mode} | auto_prune_pings={AUTO_PRUNE_PINGS}] running at:")
    print(f"  Local:   {proto}://localhost:{args.port}")
    print(f"  Network: {proto}://{_get_lan_ip()}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down cleanly...")
        server.server_close()


if __name__ == "__main__":
    main()
