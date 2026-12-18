"""GullyPark Nagpur - SQLite data layer.

Design notes
------------
* Every operation opens its own short-lived connection, so no connection is
  ever shared between threads (FastAPI runs sync endpoints in a thread pool).
* Every write runs inside ``BEGIN IMMEDIATE`` and under a process-wide lock,
  so read-modify-write sequences (hold a slot, expire holds, adjust counts)
  are atomic. Slot counts are additionally guarded by conditional UPDATEs and
  by CHECK constraints, so ``0 <= free <= capacity`` holds at the DB level.
* Timestamps are stored as UNIX epoch seconds (float).
"""

from __future__ import annotations

import math
import os
import random
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = os.environ.get("GULLYPARK_DB", str(BASE_DIR / "gullypark.db"))

HOLD_SECONDS = 600  # a driver's hold lasts 10 minutes
STALE_AFTER_SECONDS = 3600  # counts not verified for 1 hour are shown as stale
MAX_SEARCH_SECONDS = 3600  # ignore "search" times longer than this (tab left open)

# Fallbacks for the search-time KPI, used ONLY until real answers exist, and
# always labelled "assumed" in the API and on the dashboard.
ASSUMED_BASELINE_MIN = 12.0  # peak-hour search time without guidance
ASSUMED_GUIDED_MIN = 3.5  # hold-to-parked time with GullyPark

# "With GullyPark" time is the real gap between a hold being created and the
# driver tapping Confirm Parked. One hold left open for an hour, or one test
# tap, must not swing a city KPI, so each park counts as at least
# GUIDED_MIN_MINUTES and at most GUIDED_MAX_MINUTES. A park confirmed within
# DEMO_CONFIRM_SECONDS (nobody drove anywhere - a demo tap) is not a
# measurement at all: it is left out, and the figure stays "assumed" until a
# real park has been timed.
GUIDED_MIN_MINUTES = 1.0
GUIDED_MAX_MINUTES = 6.0
DEMO_CONFIRM_SECONDS = 30.0

VEHICLE_TYPES = ("car", "bike")

# One-tap driver survey: "before GullyPark, how long did parking here take?"
SURVEY_BUCKETS = {"lt5": 3.0, "5to10": 7.5, "10to20": 15.0, "gt20": 25.0}

# One-tap resident / shopkeeper feedback.
RESIDENT_ISSUES = ("gate_blocked", "too_crowded", "nuisance", "unsafe")
RESIDENT_KINDS = RESIDENT_ISSUES + ("all_fine",)

WIDTH_LABELS = (
    "SUV & Sedan Safe", "All Vehicles Safe", "Sedan Safe",
    "Hatchback / Compact Only", "Two-Wheelers Only",
)
LEGAL_STATUSES = ("NMC Approved Free Zone", "NMC Approved (₹10/hr)")

# New lanes must be inside greater Nagpur.
LAT_RANGE = (20.90, 21.30)
LNG_RANGE = (78.90, 79.30)

# SAMPLE PILOT DATA. These five lanes, their capacities and their "NMC
# Approved" status are illustrative, not real approvals or surveyed sites.
# (id, name, area, main_road, car_cap, car_free, bike_cap, bike_free,
#  width_label, legal_status, walk_time, lat, lng, rollout_phase)
SEED_LANES = [
    (1, "WHC Road - Lane 3 (Behind Coffee House)", "Dharampeth", "WHC Road",
     12, 9, 30, 22, "SUV & Sedan Safe", "NMC Approved Free Zone",
     "1 min (60m)", 21.1398, 79.0622, 1),
    (2, "Variety Square - Abhyankar Marg Lane", "Sitabuldi", "Sitabuldi Main Rd",
     8, 5, 40, 31, "Hatchback / Compact Only", "NMC Approved (₹10/hr)",
     "2 min (110m)", 21.1458, 79.0835, 1),
    (3, "Modi No. 3 Inner Service Lane", "Sitabuldi", "Central Avenue",
     0, 0, 55, 42, "Two-Wheelers Only", "NMC Approved Free Zone",
     "1 min (45m)", 21.1472, 79.0858, 1),
    (4, "Residency Road - Post Office Back Lane", "Sadar", "Residency Road",
     15, 11, 25, 18, "All Vehicles Safe", "NMC Approved (₹10/hr)",
     "2 min (130m)", 21.1585, 79.0812, 2),
    (5, "Mount Road Extension - Pocket B", "Sadar", "Mount Road",
     6, 4, 20, 15, "Sedan Safe", "NMC Approved Free Zone",
     "1 min (75m)", 21.1562, 79.0789, 2),
]

# Nagpur Metro "Park & Ride" feeder tags for the seeded lanes, by lane id.
# Walk times are sample values for the demo, not surveyed.
SEED_METRO_TAGS = {
    1: "🚇 6 min walk to Jhansi Rani Sq Metro",
    2: "🚇 3 min walk to Sitabuldi Metro Interchange",
    3: "🚇 3 min walk to Sitabuldi Metro Interchange",
}

# Approximate centre-lines of the choked main corridors, drawn as red dashed
# lines on the driver map. Illustrative geometry near the seeded lanes - not
# surveyed road data.
CORRIDORS = [
    {"name": "WHC Road", "area": "Dharampeth",
     "path": [[21.1389, 79.0588], [21.1394, 79.0622], [21.1400, 79.0660]]},
    {"name": "Sitabuldi Main Rd", "area": "Sitabuldi",
     "path": [[21.1438, 79.0822], [21.1452, 79.0831], [21.1466, 79.0840]]},
    {"name": "Central Avenue", "area": "Sitabuldi",
     "path": [[21.1476, 79.0838], [21.1477, 79.0862], [21.1479, 79.0890]]},
    {"name": "Residency Road", "area": "Sadar",
     "path": [[21.1572, 79.0802], [21.1583, 79.0816], [21.1596, 79.0829]]},
    {"name": "Mount Road", "area": "Sadar",
     "path": [[21.1551, 79.0772], [21.1559, 79.0789], [21.1568, 79.0806]]},
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS lanes (
    id               INTEGER PRIMARY KEY,
    name             TEXT    NOT NULL UNIQUE,
    area             TEXT    NOT NULL,
    main_road        TEXT    NOT NULL,
    car_capacity     INTEGER NOT NULL CHECK (car_capacity >= 0),
    car_free         INTEGER NOT NULL
                     CHECK (car_free >= 0 AND car_free <= car_capacity),
    bike_capacity    INTEGER NOT NULL CHECK (bike_capacity >= 0),
    bike_free        INTEGER NOT NULL
                     CHECK (bike_free >= 0 AND bike_free <= bike_capacity),
    width_label      TEXT    NOT NULL,
    legal_status     TEXT    NOT NULL,
    walk_time        TEXT    NOT NULL,
    lat              REAL    NOT NULL,
    lng              REAL    NOT NULL,
    is_blocked       INTEGER NOT NULL DEFAULT 0 CHECK (is_blocked IN (0, 1)),
    last_verified_at REAL    NOT NULL,
    phase            INTEGER NOT NULL DEFAULT 1,
    metro_tag        TEXT
);

CREATE TABLE IF NOT EXISTS holds (
    token             TEXT PRIMARY KEY,
    lane_id           INTEGER NOT NULL REFERENCES lanes(id) ON DELETE CASCADE,
    vehicle_type      TEXT    NOT NULL CHECK (vehicle_type IN ('car', 'bike')),
    client_id         TEXT,
    status            TEXT    NOT NULL
                      CHECK (status IN ('active', 'parked', 'released', 'expired')),
    created_at        REAL    NOT NULL,
    expires_at        REAL    NOT NULL,
    parked_at         REAL,
    closed_at         REAL,
    search_started_at REAL,
    baseline_minutes  REAL,
    bay               TEXT,
    holder            TEXT
);
CREATE INDEX IF NOT EXISTS idx_holds_status ON holds(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_holds_lane ON holds(lane_id, status);

CREATE TABLE IF NOT EXISTS reports (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id    INTEGER NOT NULL REFERENCES lanes(id) ON DELETE CASCADE,
    reason     TEXT    NOT NULL CHECK (reason IN ('full', 'blocked')),
    status     TEXT    NOT NULL CHECK (status IN ('open', 'cleared')),
    created_at REAL    NOT NULL,
    cleared_at REAL
);
CREATE INDEX IF NOT EXISTS idx_reports_lane ON reports(lane_id, status);

CREATE TABLE IF NOT EXISTS resident_feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id     INTEGER NOT NULL REFERENCES lanes(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL CHECK (kind IN
                ('gate_blocked', 'too_crowded', 'nuisance', 'unsafe', 'all_fine')),
    status      TEXT    NOT NULL CHECK (status IN ('open', 'resolved')),
    times       INTEGER NOT NULL DEFAULT 1,
    created_at  REAL    NOT NULL,
    updated_at  REAL    NOT NULL,
    resolved_at REAL
);
CREATE INDEX IF NOT EXISTS idx_resident_lane ON resident_feedback(lane_id, status);

CREATE TABLE IF NOT EXISTS kerb_counts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    main_road   TEXT    NOT NULL,
    count       INTEGER NOT NULL CHECK (count >= 0),
    is_baseline INTEGER NOT NULL DEFAULT 0 CHECK (is_baseline IN (0, 1)),
    source      TEXT    NOT NULL CHECK (source IN ('attendant', 'official')),
    created_at  REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kerb_road ON kerb_counts(main_road, id);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    lane_id      INTEGER,
    kind         TEXT NOT NULL,
    vehicle_type TEXT,
    created_at   REAL NOT NULL,
    detail       TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Columns added after the first release: (table, column, DDL).
_MIGRATIONS = [
    ("lanes", "phase", "INTEGER NOT NULL DEFAULT 1"),
    ("holds", "search_started_at", "REAL"),
    ("holds", "baseline_minutes", "REAL"),
    ("holds", "bay", "TEXT"),
    ("events", "detail", "TEXT"),
    ("lanes", "metro_tag", "TEXT"),
    ("holds", "holder", "TEXT"),
]


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------
class GullyParkError(Exception):
    """Base class for expected, user-facing failures. ``code`` is a stable
    machine-readable key the UI uses to show the message in the user's
    language."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


class NotFound(GullyParkError):
    def __init__(self, message: str, code: str = "not_found"):
        super().__init__(message, code)


class Rejected(GullyParkError):
    """The request is valid but cannot be done right now (no slots, bounds...)."""

    def __init__(self, message: str, code: str = "rejected"):
        super().__init__(message, code)


class Conflict(GullyParkError):
    """The request clashes with existing state (duplicate hold, closed hold)."""

    def __init__(self, message: str, code: str = "conflict",
                 payload: Optional[dict] = None):
        super().__init__(message, code)
        self.payload = payload or {}


class TooMany(GullyParkError):
    """One source is asking for more than its fair share."""

    def __init__(self, message: str, code: str = "too_many"):
        super().__init__(message, code)


# --------------------------------------------------------------------------
# Connection handling
# --------------------------------------------------------------------------
_write_lock = threading.RLock()


def _connect() -> sqlite3.Connection:
    # isolation_level=None -> autocommit; transactions are opened explicitly.
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def read_conn() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """One atomic write transaction. Commits on success, rolls back on error."""
    with _write_lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


# --------------------------------------------------------------------------
# Schema + seed
# --------------------------------------------------------------------------
def _seed(conn: sqlite3.Connection, now: float) -> None:
    conn.executemany(
        """
        INSERT OR IGNORE INTO lanes
            (id, name, area, main_road, car_capacity, car_free, bike_capacity,
             bike_free, width_label, legal_status, walk_time, lat, lng, phase,
             is_blocked, last_verified_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
        """,
        [lane + (now,) for lane in SEED_LANES],
    )
    _tag_seed_lanes(conn)


def _tag_seed_lanes(conn: sqlite3.Connection) -> None:
    """Give the seeded lanes their Metro feeder tag (never overwrites one)."""
    by_id = {lane[0]: lane[1] for lane in SEED_LANES}
    conn.executemany(
        "UPDATE lanes SET metro_tag = ? "
        "WHERE id = ? AND name = ? AND metro_tag IS NULL",
        [(tag, lane_id, by_id[lane_id])
         for lane_id, tag in SEED_METRO_TAGS.items()],
    )


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring a database created by an older version up to the current schema."""
    for table, column, ddl in _MIGRATIONS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column in existing:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        if (table, column) == ("lanes", "phase"):
            # Seeded lanes get their intended rollout phase.
            conn.executemany(
                "UPDATE lanes SET phase = ? WHERE id = ? AND name = ?",
                [(lane[13], lane[0], lane[1]) for lane in SEED_LANES],
            )
        if (table, column) == ("lanes", "metro_tag"):
            _tag_seed_lanes(conn)


def init_db() -> None:
    """Create tables and seed the 5 Nagpur lanes. Safe to call repeatedly."""
    with _write_lock:
        conn = _connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()
    with write_tx() as conn:
        _migrate(conn)
        _seed(conn, time.time())


def refresh_untouched_seed() -> bool:
    """Called at server start. If the database is still the pristine seed
    (no holds, reports or attendant activity yet), stamp the lanes as checked
    now, so a demo started hours after seeding does not open with every lane
    marked stale. Once anything real has happened this does nothing."""
    with write_tx() as conn:
        activity = conn.execute(
            "SELECT (SELECT COUNT(*) FROM events) + (SELECT COUNT(*) FROM holds)"
            " + (SELECT COUNT(*) FROM reports)"
            " + (SELECT COUNT(*) FROM resident_feedback)"
            " + (SELECT COUNT(*) FROM kerb_counts)"
        ).fetchone()[0]
        if activity:
            return False
        conn.execute("UPDATE lanes SET last_verified_at = ?", (time.time(),))
        return True


def reset_db() -> None:
    """Wipe all live state and restore the pristine seed (demo reset / tests)."""
    init_db()
    with write_tx() as conn:
        for table in ("holds", "reports", "resident_feedback", "kerb_counts",
                      "events", "lanes"):
            conn.execute(f"DELETE FROM {table}")
        # Demo state goes; server secrets (access PINs, hashing salt) stay,
        # so a reset never changes or reveals a PIN.
        conn.execute(
            "DELETE FROM meta WHERE substr(key, 1, 7) <> ?", (SECRET_PREFIX,))
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name IN "
            "('reports', 'events', 'resident_feedback', 'kerb_counts')"
        )
        _seed(conn, time.time())


# --------------------------------------------------------------------------
# Server-side secrets
# --------------------------------------------------------------------------
SECRET_PREFIX = "secret_"


def secret(name: str, factory) -> str:
    """A secret kept with the data (access PINs, hashing salt): created once
    by ``factory`` and then stable. Never returned by any API."""
    key = SECRET_PREFIX + name
    with read_conn() as conn:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return row["value"]
    with write_tx() as conn:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is not None:
            return row["value"]
        value = str(factory())
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)", (key, value))
        return value


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _check_vehicle(vehicle_type: str) -> str:
    if vehicle_type not in VEHICLE_TYPES:
        raise Rejected("vehicle_type must be 'car' or 'bike'")
    return vehicle_type


def _log(conn: sqlite3.Connection, lane_id: Optional[int], kind: str,
         vehicle_type: Optional[str], now: float,
         detail: Optional[str] = None) -> None:
    conn.execute(
        "INSERT INTO events (lane_id, kind, vehicle_type, created_at, detail) "
        "VALUES (?, ?, ?, ?, ?)",
        (lane_id, kind, vehicle_type, now, detail),
    )


def _local_day_start(now: float) -> float:
    """Epoch seconds of the most recent local midnight."""
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def slot_status(free: int, capacity: int, blocked: bool, open_reports: int) -> str:
    """Traffic-light colour for a lane, for one vehicle type."""
    if blocked or capacity <= 0 or free <= 0:
        return "red"
    if open_reports > 0 or free / capacity <= 0.25:
        return "amber"
    return "green"


def maps_url(lat: float, lng: float) -> str:
    return f"https://www.google.com/maps/dir/?api=1&destination={lat},{lng}"


_LANE_SELECT = """
SELECT l.*,
       (SELECT COUNT(*) FROM reports r
         WHERE r.lane_id = l.id AND r.status = 'open') AS open_reports,
       (SELECT COUNT(*) FROM resident_feedback f
         WHERE f.lane_id = l.id AND f.status = 'open') AS resident_open,
       (SELECT COUNT(*) FROM holds h
         WHERE h.lane_id = l.id AND h.status = 'active'
           AND h.vehicle_type = 'car') AS car_holds,
       (SELECT COUNT(*) FROM holds h
         WHERE h.lane_id = l.id AND h.status = 'active'
           AND h.vehicle_type = 'bike') AS bike_holds
FROM lanes l
"""


def _lane_dict(row: sqlite3.Row, now: float,
               vehicle: Optional[str] = None) -> dict[str, Any]:
    lane = dict(row)
    blocked = bool(lane["is_blocked"])
    lane["is_blocked"] = blocked
    age = max(0.0, now - lane["last_verified_at"])
    lane["verified_seconds_ago"] = int(age)
    if blocked or lane["open_reports"] > 0:
        lane["confidence"] = "flagged"
    elif age > STALE_AFTER_SECONDS:
        lane["confidence"] = "stale"
    else:
        lane["confidence"] = "verified"
    lane["car_status"] = slot_status(
        lane["car_free"], lane["car_capacity"], blocked, lane["open_reports"])
    lane["bike_status"] = slot_status(
        lane["bike_free"], lane["bike_capacity"], blocked, lane["open_reports"])
    lane["maps_url"] = maps_url(lane["lat"], lane["lng"])
    lane["held_bays"] = []  # filled by _attach_held_bays
    if vehicle:
        lane["vehicle"] = vehicle
        lane["free"] = lane[f"{vehicle}_free"]
        lane["capacity"] = lane[f"{vehicle}_capacity"]
        lane["status"] = lane[f"{vehicle}_status"]
    return lane


def _hold_dict(row: sqlite3.Row, now: float) -> dict[str, Any]:
    hold = dict(row)
    hold["seconds_left"] = (
        max(0, int(math.ceil(hold["expires_at"] - now)))
        if hold["status"] == "active" else 0
    )
    hold["surveyed"] = hold.pop("baseline_minutes") is not None
    # The exact bay the driver picked, as shown on the lock banner.
    hold["bay_id"] = bay_id(hold.get("bay"))
    hold["maps_url"] = maps_url(hold["lat"], hold["lng"])
    return hold


_HOLD_SELECT = """
SELECT h.token, h.lane_id, h.vehicle_type, h.status, h.created_at,
       h.expires_at, h.parked_at, h.closed_at, h.baseline_minutes, h.bay,
       l.name AS lane_name, l.lat AS lat, l.lng AS lng,
       l.walk_time AS walk_time
FROM holds h JOIN lanes l ON l.id = h.lane_id
"""


def _give_back_slot(conn: sqlite3.Connection, lane_id: int, vehicle: str) -> None:
    """Return one slot to a lane, never exceeding its capacity."""
    conn.execute(
        f"UPDATE lanes SET {vehicle}_free = MIN({vehicle}_capacity, "
        f"{vehicle}_free + 1) WHERE id = ?",
        (lane_id,),
    )


# "C-04", or the banner form "BAY C-04".
BAY_RE = re.compile(r"^(?:BAY )?([CB])-(\d{2,3})$")


def bay_label(vehicle: str, number: int) -> str:
    """Bay IDs shown to drivers: C-04 is car bay 4, B-17 is bike bay 17."""
    return f"{'C' if vehicle == 'car' else 'B'}-{number:02d}"


def bay_id(bay: Optional[str]) -> Optional[str]:
    """The ID a driver sees and shares: "BAY C-04"."""
    return f"BAY {bay}" if bay else None


def _check_bay(bay: str, vehicle: str, capacity: int) -> str:
    match = BAY_RE.match(" ".join(bay.split()).upper())
    if (match is None
            or match.group(1) != ("C" if vehicle == "car" else "B")
            or not 1 <= int(match.group(2)) <= capacity):
        raise Rejected("That bay does not exist in this lane.", "bad_bay")
    return bay_label(vehicle, int(match.group(2)))


def _attach_held_bays(conn: sqlite3.Connection,
                      lanes: list[dict[str, Any]]) -> None:
    """Tell clients which numbered bays are spoken for, so every phone draws
    the same bay as held. (Which of the remaining bays are occupied is not
    tracked - there are no sensors - only how many.)"""
    by_id = {lane["id"]: lane for lane in lanes}
    for row in conn.execute(
        "SELECT lane_id, bay, status FROM holds "
        "WHERE bay IS NOT NULL AND status IN ('active', 'parked') ORDER BY bay"
    ):
        lane = by_id.get(row["lane_id"])
        if lane is not None:
            lane["held_bays"].append({"bay": row["bay"], "status": row["status"]})


# --------------------------------------------------------------------------
# Hold expiry
# --------------------------------------------------------------------------
def _expire_in_tx(conn: sqlite3.Connection, now: float) -> int:
    rows = conn.execute(
        "SELECT token, lane_id, vehicle_type FROM holds "
        "WHERE status = 'active' AND expires_at <= ?",
        (now,),
    ).fetchall()
    for row in rows:
        _give_back_slot(conn, row["lane_id"], row["vehicle_type"])
        conn.execute(
            "UPDATE holds SET status = 'expired', closed_at = ? WHERE token = ?",
            (now, row["token"]),
        )
        _log(conn, row["lane_id"], "hold_expired", row["vehicle_type"], now)
    return len(rows)


def expire_holds(now: Optional[float] = None) -> int:
    """Release every hold past its 10 minutes. Returns how many were released."""
    now = time.time() if now is None else now
    with read_conn() as conn:  # cheap pre-check so reads don't take a write lock
        due = conn.execute(
            "SELECT 1 FROM holds WHERE status = 'active' AND expires_at <= ? "
            "LIMIT 1",
            (now,),
        ).fetchone()
    if not due:
        return 0
    with write_tx() as conn:
        return _expire_in_tx(conn, now)


# --------------------------------------------------------------------------
# Lanes
# --------------------------------------------------------------------------
def list_lanes(vehicle: Optional[str] = None) -> list[dict[str, Any]]:
    """All lanes (expired holds released first). With ``vehicle`` set, lanes
    that cannot take that vehicle type at all are filtered out."""
    if vehicle is not None:
        _check_vehicle(vehicle)
    expire_holds()
    now = time.time()
    with read_conn() as conn:
        rows = conn.execute(_LANE_SELECT + " ORDER BY l.id").fetchall()
        lanes = [_lane_dict(row, now, vehicle) for row in rows]
        _attach_held_bays(conn, lanes)
    if vehicle:
        lanes = [lane for lane in lanes if lane["capacity"] > 0]
    return lanes


def get_lane(lane_id: int, vehicle: Optional[str] = None) -> dict[str, Any]:
    if vehicle is not None:
        _check_vehicle(vehicle)
    expire_holds()
    now = time.time()
    with read_conn() as conn:
        row = conn.execute(_LANE_SELECT + " WHERE l.id = ?", (lane_id,)).fetchone()
        if row is None:
            raise NotFound(f"Lane {lane_id} not found")
        lane = _lane_dict(row, now, vehicle)
        _attach_held_bays(conn, [lane])
    return lane


def _require_lane(conn: sqlite3.Connection, lane_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM lanes WHERE id = ?", (lane_id,)).fetchone()
    if row is None:
        raise NotFound(f"Lane {lane_id} not found")
    return row


def create_lane(*, name: str, area: str, main_road: str, car_capacity: int,
                bike_capacity: int, width_label: str, legal_status: str,
                walk_minutes: int, walk_metres: int, lat: float, lng: float,
                phase: int, metro_tag: Optional[str] = None) -> dict[str, Any]:
    """NMC registers one more side lane. This is how the pilot grows: one row,
    one printed board, one volunteer with a phone. New lanes start empty."""
    name, area, main_road = name.strip(), area.strip(), main_road.strip()
    if not name or not area or not main_road:
        raise Rejected("Name, area and main road are required.", "invalid_lane")
    if car_capacity < 0 or bike_capacity < 0 or car_capacity + bike_capacity <= 0:
        raise Rejected("A lane needs at least one parking slot.", "invalid_lane")
    if width_label not in WIDTH_LABELS or legal_status not in LEGAL_STATUSES:
        raise Rejected("Unknown width or legal status.", "invalid_lane")
    if not (LAT_RANGE[0] <= lat <= LAT_RANGE[1]
            and LNG_RANGE[0] <= lng <= LNG_RANGE[1]):
        raise Rejected("Coordinates are outside Nagpur.", "invalid_lane")
    if phase not in (1, 2, 3):
        raise Rejected("Phase must be 1, 2 or 3.", "invalid_lane")
    now = time.time()
    with write_tx() as conn:
        if conn.execute("SELECT 1 FROM lanes WHERE name = ? COLLATE NOCASE",
                        (name,)).fetchone():
            raise Conflict("A lane with this name already exists.", "lane_exists")
        cur = conn.execute(
            """
            INSERT INTO lanes
                (name, area, main_road, car_capacity, car_free, bike_capacity,
                 bike_free, width_label, legal_status, walk_time, lat, lng,
                 phase, is_blocked, last_verified_at, metro_tag)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (name, area, main_road, car_capacity, car_capacity, bike_capacity,
             bike_capacity, width_label, legal_status,
             f"{int(walk_minutes)} min ({int(walk_metres)}m)", lat, lng, phase,
             now, (metro_tag or "").strip() or None),
        )
        lane_id = cur.lastrowid
        _log(conn, lane_id, "lane_registered", None, now)
    return get_lane(lane_id)


# --------------------------------------------------------------------------
# Holds
# --------------------------------------------------------------------------
def create_hold(lane_id: int, vehicle_type: str,
                client_id: Optional[str] = None,
                searched_seconds: Optional[float] = None,
                bay: Optional[str] = None,
                holder: Optional[str] = None,
                max_active: Optional[int] = None) -> dict[str, Any]:
    """Atomically take one free slot for 10 minutes.

    ``bay`` (e.g. "C-04" or "BAY C-04") is the numbered bay the driver
    picked in the 3D view. It is stored on the hold exactly as picked and
    two drivers can never hold the same bay.

    ``searched_seconds`` is how long the driver had the app open before
    holding. It is kept on the hold for reference; the dashboard KPI is
    timed from the hold itself (hold created -> Confirm Parked).

    ``holder`` is an opaque tag for where the request came from (a salted
    hash, never a raw address). With ``max_active`` it stops one source
    from locking up every bay in the city with holds it never uses."""
    vehicle = _check_vehicle(vehicle_type)
    now = time.time()
    searched = 0.0
    if searched_seconds is not None and 0 <= searched_seconds <= MAX_SEARCH_SECONDS:
        searched = float(searched_seconds)
    with write_tx() as conn:
        _expire_in_tx(conn, now)
        lane = _require_lane(conn, lane_id)
        if client_id:
            existing = conn.execute(
                _HOLD_SELECT + " WHERE h.client_id = ? AND h.status = 'active'",
                (client_id,),
            ).fetchone()
            if existing is not None:
                raise Conflict(
                    "You already have a spot on hold. Release it first.",
                    "already_holding",
                    {"hold": _hold_dict(existing, now)},
                )
        if holder and max_active is not None:
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM holds "
                "WHERE holder = ? AND status = 'active'", (holder,),
            ).fetchone()["n"]
            if active >= max_active:
                raise TooMany(
                    "Too many bays are on hold from this connection. "
                    "Release one or wait for a hold to run out.",
                    "too_many_holds")
        if lane[f"{vehicle}_capacity"] <= 0:
            raise Rejected("This lane does not take that vehicle type.",
                           "wrong_vehicle")
        if lane["is_blocked"]:
            raise Rejected("This lane is marked blocked right now.",
                           "lane_blocked")
        if bay:
            bay = _check_bay(bay, vehicle, lane[f"{vehicle}_capacity"])
            if conn.execute(
                "SELECT 1 FROM holds WHERE lane_id = ? AND bay = ? "
                "AND status IN ('active', 'parked')",
                (lane_id, bay),
            ).fetchone():
                raise Conflict("That bay was just taken. Pick another.",
                               "bay_taken")
        # Conditional UPDATE: the decrement only happens if a slot is free,
        # so the count can never go negative even under concurrent requests.
        cur = conn.execute(
            f"UPDATE lanes SET {vehicle}_free = {vehicle}_free - 1 "
            f"WHERE id = ? AND {vehicle}_free > 0",
            (lane_id,),
        )
        if cur.rowcount != 1:
            raise Rejected("No free slots left in this lane.", "no_slots")
        token = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO holds (token, lane_id, vehicle_type, client_id, status,"
            " created_at, expires_at, search_started_at, bay, holder)"
            " VALUES (?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)",
            (token, lane_id, vehicle, client_id, now, now + HOLD_SECONDS,
             now - searched, bay or None, holder or None),
        )
        _log(conn, lane_id, "hold_created", vehicle, now)
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
        return _hold_dict(row, now)


def get_hold(token: str) -> dict[str, Any]:
    expire_holds()
    now = time.time()
    with read_conn() as conn:
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
    if row is None:
        raise NotFound("Hold not found")
    return _hold_dict(row, now)


def confirm_hold(token: str) -> dict[str, Any]:
    """Driver (or attendant) confirms the vehicle is parked. The slot stays
    taken; only the 10-minute timer stops."""
    now = time.time()
    with write_tx() as conn:
        _expire_in_tx(conn, now)
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
        if row is None:
            raise NotFound("Hold not found")
        if row["status"] == "parked":
            return _hold_dict(row, now)  # idempotent
        if row["status"] != "active":
            raise Conflict(f"This hold has {row['status']}.", "hold_closed",
                           {"hold": _hold_dict(row, now)})
        conn.execute(
            "UPDATE holds SET status = 'parked', parked_at = ? WHERE token = ?",
            (now, token),
        )
        _log(conn, row["lane_id"], "parked", row["vehicle_type"], now)
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
        return _hold_dict(row, now)


def release_hold(token: str, lane_id: Optional[int] = None) -> dict[str, Any]:
    """Give the slot back: cancels an active hold, or a parked driver leaving.
    With ``lane_id`` set, the hold must belong to that lane."""
    now = time.time()
    with write_tx() as conn:
        _expire_in_tx(conn, now)
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
        if row is None or (lane_id is not None and row["lane_id"] != lane_id):
            raise NotFound("Hold not found")
        if row["status"] not in ("active", "parked"):
            raise Conflict(f"This hold has already {row['status']}.",
                           "hold_closed", {"hold": _hold_dict(row, now)})
        _give_back_slot(conn, row["lane_id"], row["vehicle_type"])
        conn.execute(
            "UPDATE holds SET status = 'released', closed_at = ? WHERE token = ?",
            (now, token),
        )
        kind = "left" if row["status"] == "parked" else "hold_released"
        _log(conn, row["lane_id"], kind, row["vehicle_type"], now)
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
        return _hold_dict(row, now)


def survey_hold(token: str, bucket: str) -> dict[str, Any]:
    """One-tap answer from a driver who has parked: how long parking here
    usually took them before GullyPark. This is the measured baseline."""
    if bucket not in SURVEY_BUCKETS:
        raise Rejected("Unknown survey answer.")
    now = time.time()
    with write_tx() as conn:
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
        if row is None:
            raise NotFound("Hold not found")
        if row["parked_at"] is None:
            raise Conflict("Answer after you have parked.", "not_parked")
        first_answer = row["baseline_minutes"] is None
        conn.execute("UPDATE holds SET baseline_minutes = ? WHERE token = ?",
                     (SURVEY_BUCKETS[bucket], token))
        if first_answer:
            _log(conn, row["lane_id"], "survey_answered", row["vehicle_type"], now)
        row = conn.execute(_HOLD_SELECT + " WHERE h.token = ?", (token,)).fetchone()
        return _hold_dict(row, now)


# --------------------------------------------------------------------------
# Attendant actions
# --------------------------------------------------------------------------
ADJUST_ACTIONS = (
    "car_entered", "car_left", "bike_entered", "bike_left",
    "toggle_blocked", "verify",
)


def adjust_lane(lane_id: int, action: str) -> dict[str, Any]:
    """One tap from the attendant remote. Enforces 0 <= free <= capacity."""
    if action not in ADJUST_ACTIONS:
        raise Rejected(f"Unknown action '{action}'")
    now = time.time()
    with write_tx() as conn:
        _expire_in_tx(conn, now)
        lane = _require_lane(conn, lane_id)
        if action == "toggle_blocked":
            conn.execute(
                "UPDATE lanes SET is_blocked = 1 - is_blocked, "
                "last_verified_at = ? WHERE id = ?",
                (now, lane_id),
            )
            _log(conn, lane_id,
                 "lane_cleared" if lane["is_blocked"] else "lane_blocked",
                 None, now)
        elif action == "verify":
            conn.execute(
                "UPDATE lanes SET last_verified_at = ? WHERE id = ?",
                (now, lane_id),
            )
            _log(conn, lane_id, "verified", None, now)
        else:
            vehicle, move = action.split("_")
            if lane[f"{vehicle}_capacity"] <= 0:
                raise Rejected("This lane does not take that vehicle type.",
                               "wrong_vehicle")
            if move == "entered":  # a vehicle came in -> one fewer free slot
                cur = conn.execute(
                    f"UPDATE lanes SET {vehicle}_free = {vehicle}_free - 1, "
                    f"last_verified_at = ? WHERE id = ? AND {vehicle}_free > 0",
                    (now, lane_id),
                )
                if cur.rowcount != 1:
                    raise Rejected("Lane is already full - free count is 0.",
                                   "lane_full")
            else:  # a vehicle left -> one more free slot
                cur = conn.execute(
                    f"UPDATE lanes SET {vehicle}_free = {vehicle}_free + 1, "
                    f"last_verified_at = ? WHERE id = ? "
                    f"AND {vehicle}_free < {vehicle}_capacity",
                    (now, lane_id),
                )
                if cur.rowcount != 1:
                    raise Rejected("Lane is already empty - all slots are free.",
                                   "lane_empty")
            _log(conn, lane_id, f"attendant_{move}", vehicle, now)
    return get_lane(lane_id)


def recount_lane(lane_id: int, car_empty: Optional[int] = None,
                 bike_empty: Optional[int] = None) -> dict[str, Any]:
    """A patrol recount: someone walks past and says how many bays are EMPTY.

    This is what lets one warden on a round look after several lanes instead
    of one attendant standing in each lane all day: the +1 / -1 taps need a
    person watching every car; a recount needs twenty seconds per visit.

    A bay held for a driver who is still on the way is empty to the eye but
    already promised, so active holds are taken off what drivers are offered.
    """
    counted = {"car": car_empty, "bike": bike_empty}
    if all(value is None for value in counted.values()):
        raise Rejected("Give the number of empty bays for cars or bikes.",
                       "bad_count")
    now = time.time()
    with write_tx() as conn:
        _expire_in_tx(conn, now)
        lane = _require_lane(conn, lane_id)
        for vehicle, empty in counted.items():
            if empty is None:
                continue
            capacity = lane[f"{vehicle}_capacity"]
            if capacity <= 0:
                raise Rejected("This lane does not take that vehicle type.",
                               "wrong_vehicle")
            if not 0 <= empty <= capacity:
                raise Rejected(
                    f"This lane has {capacity} {vehicle} bays - the count "
                    "must be between 0 and that.", "bad_count")
            promised = conn.execute(
                "SELECT COUNT(*) FROM holds WHERE lane_id = ? "
                "AND vehicle_type = ? AND status = 'active'",
                (lane_id, vehicle),
            ).fetchone()[0]
            conn.execute(
                f"UPDATE lanes SET {vehicle}_free = ? WHERE id = ?",
                (max(0, empty - promised), lane_id),
            )
            _log(conn, lane_id, "attendant_recount", vehicle, now,
                 detail=f"{lane['name']} - {empty} empty {vehicle} bays")
        conn.execute("UPDATE lanes SET last_verified_at = ? WHERE id = ?",
                     (now, lane_id))
    return get_lane(lane_id)


def report_lane(lane_id: int, reason: str = "full") -> dict[str, Any]:
    """A driver says the lane is actually full / blocked. Flags it for the
    attendant and lowers its confidence until someone verifies."""
    if reason not in ("full", "blocked"):
        raise Rejected("reason must be 'full' or 'blocked'")
    now = time.time()
    with write_tx() as conn:
        _require_lane(conn, lane_id)
        conn.execute(
            "INSERT INTO reports (lane_id, reason, status, created_at) "
            "VALUES (?, ?, 'open', ?)",
            (lane_id, reason, now),
        )
        _log(conn, lane_id, f"reported_{reason}", None, now)
    return get_lane(lane_id)


def clear_reports(lane_id: int) -> dict[str, Any]:
    """Attendant has checked the lane: clear every open driver report."""
    now = time.time()
    with write_tx() as conn:
        _require_lane(conn, lane_id)
        cur = conn.execute(
            "UPDATE reports SET status = 'cleared', cleared_at = ? "
            "WHERE lane_id = ? AND status = 'open'",
            (now, lane_id),
        )
        conn.execute(
            "UPDATE lanes SET last_verified_at = ? WHERE id = ?", (now, lane_id)
        )
        if cur.rowcount:
            _log(conn, lane_id, "reports_cleared", None, now)
    return get_lane(lane_id)


# --------------------------------------------------------------------------
# Residents and shopkeepers of the lane
# --------------------------------------------------------------------------
def add_resident_feedback(lane_id: int, kind: str) -> dict[str, Any]:
    """One tap from someone who lives or works in the lane. A problem opens an
    alert for the attendant and NMC; repeats of the same open problem are
    merged (``times`` goes up) so one issue cannot flood the list. "all_fine"
    is recorded as a positive signal and needs no follow-up."""
    if kind not in RESIDENT_KINDS:
        raise Rejected("Unknown feedback type.")
    now = time.time()
    with write_tx() as conn:
        _require_lane(conn, lane_id)
        if kind == "all_fine":
            conn.execute(
                "INSERT INTO resident_feedback (lane_id, kind, status, times,"
                " created_at, updated_at, resolved_at)"
                " VALUES (?, 'all_fine', 'resolved', 1, ?, ?, ?)",
                (lane_id, now, now, now),
            )
        else:
            cur = conn.execute(
                "UPDATE resident_feedback SET times = times + 1, updated_at = ?"
                " WHERE lane_id = ? AND kind = ? AND status = 'open'",
                (now, lane_id, kind),
            )
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT INTO resident_feedback (lane_id, kind, status,"
                    " times, created_at, updated_at)"
                    " VALUES (?, ?, 'open', 1, ?, ?)",
                    (lane_id, kind, now, now),
                )
        _log(conn, lane_id, f"resident_{kind}", None, now)
    return get_lane(lane_id)


def resolve_resident_feedback(feedback_id: int) -> dict[str, Any]:
    """Attendant (or a patrol) has dealt with a resident's problem."""
    now = time.time()
    with write_tx() as conn:
        row = conn.execute(
            "SELECT lane_id, status FROM resident_feedback WHERE id = ?",
            (feedback_id,),
        ).fetchone()
        if row is None:
            raise NotFound("Feedback not found")
        if row["status"] == "open":
            conn.execute(
                "UPDATE resident_feedback SET status = 'resolved',"
                " resolved_at = ? WHERE id = ?",
                (now, feedback_id),
            )
            _log(conn, row["lane_id"], "resident_resolved", None, now)
        lane_id = row["lane_id"]
    return get_lane(lane_id)


def _resident_issues(conn: sqlite3.Connection, lane_id: int,
                     now: float) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, kind, times, updated_at FROM resident_feedback "
        "WHERE lane_id = ? AND status = 'open' ORDER BY updated_at DESC",
        (lane_id,),
    ).fetchall()
    return [
        {"id": r["id"], "kind": r["kind"], "times": r["times"],
         "seconds_ago": int(max(0.0, now - r["updated_at"]))}
        for r in rows
    ]


# --------------------------------------------------------------------------
# Main-street kerb counts: the direct measure of "is it working?"
# --------------------------------------------------------------------------
def record_kerb_count(main_road: str, count: int, source: str = "attendant",
                      as_baseline: bool = False) -> dict[str, Any]:
    """Someone standing on the main road counts the vehicles parked along its
    kerb. The first count ever recorded for a road becomes its "before"
    baseline; later counts are compared against it. An official can set a new
    baseline explicitly."""
    if source not in ("attendant", "official"):
        raise Rejected("Unknown source.")
    if count < 0:
        raise Rejected("Count cannot be negative.")
    now = time.time()
    with write_tx() as conn:
        lane = conn.execute(
            "SELECT id, main_road FROM lanes WHERE main_road = ? ORDER BY id "
            "LIMIT 1",
            (main_road,),
        ).fetchone()
        if lane is None:
            raise NotFound("No registered side lane serves that main road.")
        has_baseline = conn.execute(
            "SELECT 1 FROM kerb_counts WHERE main_road = ? AND is_baseline = 1 "
            "LIMIT 1",
            (main_road,),
        ).fetchone()
        baseline = bool(as_baseline) or not has_baseline
        conn.execute(
            "INSERT INTO kerb_counts (main_road, count, is_baseline, source,"
            " created_at) VALUES (?, ?, ?, ?, ?)",
            (main_road, int(count), 1 if baseline else 0, source, now),
        )
        _log(conn, lane["id"],
             "kerb_baseline" if baseline else "kerb_count", None, now,
             f"{main_road}: {int(count)}")
    return kerb_summary()


def _kerb_road(conn: sqlite3.Connection, road: str, now: float) -> dict[str, Any]:
    base = conn.execute(
        "SELECT id, count, created_at FROM kerb_counts "
        "WHERE main_road = ? AND is_baseline = 1 ORDER BY id DESC LIMIT 1",
        (road,),
    ).fetchone()
    latest = None
    if base is not None:
        latest = conn.execute(
            "SELECT count, created_at FROM kerb_counts "
            "WHERE main_road = ? AND is_baseline = 0 AND id > ? "
            "ORDER BY id DESC LIMIT 1",
            (road, base["id"]),
        ).fetchone()
    entry: dict[str, Any] = {
        "main_road": road,
        "baseline": base["count"] if base else None,
        "baseline_seconds_ago": int(now - base["created_at"]) if base else None,
        "latest": latest["count"] if latest else None,
        "latest_seconds_ago": int(now - latest["created_at"]) if latest else None,
        "change": None,
        "change_pct": None,
    }
    if base is not None and latest is not None:
        entry["change"] = latest["count"] - base["count"]
        entry["change_pct"] = (
            round(100.0 * entry["change"] / base["count"], 1)
            if base["count"] else None
        )
    return entry


def _kerb_summary(conn: sqlite3.Connection, now: float) -> dict[str, Any]:
    roads = [
        r["main_road"] for r in conn.execute(
            "SELECT main_road, MIN(id) AS first FROM lanes "
            "GROUP BY main_road ORDER BY first")
    ]
    entries = [_kerb_road(conn, road, now) for road in roads]
    measured = [e for e in entries if e["change"] is not None]
    baseline_total = sum(e["baseline"] for e in measured)
    latest_total = sum(e["latest"] for e in measured)
    return {
        "roads": entries,
        "roads_total": len(entries),
        "roads_with_baseline": sum(1 for e in entries if e["baseline"] is not None),
        "roads_measured": len(measured),
        "baseline_total": baseline_total,
        "latest_total": latest_total,
        # Positive = fewer vehicles on the main-street kerb than before.
        "reduction": baseline_total - latest_total,
        "reduction_pct": (
            round(100.0 * (baseline_total - latest_total) / baseline_total, 1)
            if baseline_total else None
        ),
    }


def kerb_summary() -> dict[str, Any]:
    now = time.time()
    with read_conn() as conn:
        return _kerb_summary(conn, now)


# --------------------------------------------------------------------------
# Attendant feed
# --------------------------------------------------------------------------
def attendant_feed(lane_id: int) -> dict[str, Any]:
    """Everything the attendant remote shows for one lane."""
    lane = get_lane(lane_id)  # also expires old holds
    now = time.time()
    with read_conn() as conn:
        holds = conn.execute(
            _HOLD_SELECT + " WHERE h.lane_id = ? AND h.status = 'active' "
            "ORDER BY h.expires_at",
            (lane_id,),
        ).fetchall()
        reports = conn.execute(
            "SELECT id, reason, created_at FROM reports "
            "WHERE lane_id = ? AND status = 'open' ORDER BY created_at DESC",
            (lane_id,),
        ).fetchall()
        resident = _resident_issues(conn, lane_id, now)
        kerb = _kerb_road(conn, lane["main_road"], now)
    return {
        "lane": lane,
        "holds": [
            {
                "token": h["token"],
                "vehicle_type": h["vehicle_type"],
                "bay": h["bay"],
                "seconds_left": max(0, int(math.ceil(h["expires_at"] - now))),
            }
            for h in holds
        ],
        "reports": [
            {
                "id": r["id"],
                "reason": r["reason"],
                "seconds_ago": int(max(0.0, now - r["created_at"])),
            }
            for r in reports
        ],
        "resident_issues": resident,
        "kerb": kerb,
    }


# --------------------------------------------------------------------------
# NMC / Traffic Police dashboard
# --------------------------------------------------------------------------
ROLLOUT_PHASES = [
    {"phase": 1, "title": "Dharampeth / Sitabuldi Pilot",
     "note": "Prove it on a few lanes: attendant-kept counts, printed boards "
             "with a QR, weekly kerb counts."},
    {"phase": 2, "title": "Sadar & Market Corridors",
     "note": "Same kit, more lanes: register the lane, print a board, sign up "
             "one shopkeeper or watchman."},
    {"phase": 3, "title": "Vidarbha 11-District Civic Scale-Up",
     "note": "The same lane registry, printed boards and attendant kit, "
             "taken from the Nagpur pilot to the whole city and then to the "
             "busiest markets of the region.",
     "path": ["Nagpur Pilot", "Nagpur City-Wide",
              "Amravati, Akola, Chandrapur & Wardha commercial markets"]},
]

# The 11 districts of Vidarbha and where each sits in the rollout PLAN.
# This is a sequence, not a measurement: only Nagpur has any lanes at all.
VIDARBHA_DISTRICTS = [
    ("Nagpur", "pilot"),
    ("Amravati", "next"), ("Akola", "next"), ("Chandrapur", "next"),
    ("Wardha", "next"),
    ("Bhandara", "later"), ("Gondia", "later"), ("Gadchiroli", "later"),
    ("Yavatmal", "later"), ("Buldhana", "later"), ("Washim", "later"),
]

# Event kinds that show a person is actually looking after a lane.
ATTENDED_KINDS = (
    "attendant_entered", "attendant_left", "attendant_recount", "verified",
    "lane_blocked",
    "lane_cleared", "reports_cleared", "resident_resolved", "kerb_count",
    "kerb_baseline",
)


def _pct(part: float, whole: float) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def stats() -> dict[str, Any]:
    lanes = list_lanes()  # also expires old holds
    now = time.time()
    day_start = _local_day_start(now)

    car_cap = sum(l["car_capacity"] for l in lanes)
    car_free = sum(l["car_free"] for l in lanes)
    bike_cap = sum(l["bike_capacity"] for l in lanes)
    bike_free = sum(l["bike_free"] for l in lanes)
    capacity = car_cap + bike_cap
    free = car_free + bike_free
    occupied = capacity - free
    utilization = _pct(occupied, capacity)

    with write_tx() as conn:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'peak_utilization'"
        ).fetchone()
        peak = max(float(row["value"]) if row else 0.0, utilization)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('peak_utilization', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(peak),),
        )
        counts = {
            r["kind"]: r["n"]
            for r in conn.execute(
                "SELECT kind, COUNT(*) AS n FROM events WHERE created_at >= ? "
                "GROUP BY kind",
                (day_start,),
            )
        }
        placeholders = ", ".join("?" for _ in ATTENDED_KINDS)
        attended = {
            r["lane_id"] for r in conn.execute(
                f"SELECT DISTINCT lane_id FROM events WHERE created_at >= ? "
                f"AND kind IN ({placeholders}) AND lane_id IS NOT NULL",
                (day_start, *ATTENDED_KINDS),
            )
        }
        # Hold created -> Confirm Parked, per park. A demo tap (confirmed
        # within seconds) is counted separately and never as a measurement;
        # every real park is held inside the 1-6 minute band.
        guided = conn.execute(
            "SELECT"
            " COALESCE(SUM(CASE WHEN parked_at - created_at >= ? THEN 1 ELSE 0 END), 0) AS n,"
            " COALESCE(SUM(CASE WHEN parked_at - created_at < ? THEN 1 ELSE 0 END), 0) AS quick,"
            " AVG(CASE WHEN parked_at - created_at >= ?"
            "     THEN MIN(MAX(parked_at - created_at, ?), ?) END) AS avg_s "
            "FROM holds WHERE parked_at IS NOT NULL",
            (DEMO_CONFIRM_SECONDS, DEMO_CONFIRM_SECONDS, DEMO_CONFIRM_SECONDS,
             GUIDED_MIN_MINUTES * 60.0, GUIDED_MAX_MINUTES * 60.0),
        ).fetchone()
        surveyed = conn.execute(
            "SELECT COUNT(*) AS n, AVG(baseline_minutes) AS avg_min "
            "FROM holds WHERE baseline_minutes IS NOT NULL"
        ).fetchone()
        active_holds = conn.execute(
            "SELECT COUNT(*) AS n FROM holds WHERE status = 'active'"
        ).fetchone()["n"]
        resident = conn.execute(
            "SELECT "
            " COALESCE(SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), 0) AS open,"
            " COALESCE(SUM(CASE WHEN kind <> 'all_fine' AND status = 'resolved'"
            "   AND resolved_at >= ? THEN 1 ELSE 0 END), 0) AS resolved_today,"
            " COALESCE(SUM(CASE WHEN kind = 'all_fine' AND created_at >= ?"
            "   THEN 1 ELSE 0 END), 0) AS all_fine_today "
            "FROM resident_feedback",
            (day_start, day_start),
        ).fetchone()
        kerb = _kerb_summary(conn, now)
        events = conn.execute(
            "SELECT e.kind, e.vehicle_type, e.created_at, e.detail, "
            "l.name AS lane_name "
            "FROM events e LEFT JOIN lanes l ON l.id = e.lane_id "
            "ORDER BY e.id DESC LIMIT 12"
        ).fetchall()

    # --- search-to-park time: measured where possible, assumed otherwise ----
    guided_n = guided["n"] or 0
    baseline_n = surveyed["n"] or 0
    guided_min = (
        round(guided["avg_s"] / 60.0, 1) if guided_n else ASSUMED_GUIDED_MIN)
    baseline_min = (
        round(surveyed["avg_min"], 1) if baseline_n else ASSUMED_BASELINE_MIN)
    # Never reported below zero: if drivers say parking used to be quicker
    # than it is with the app, the honest figure is "no time saved".
    reduction_min = round(max(0.0, baseline_min - guided_min), 1)
    measured_parts = (1 if guided_n else 0) + (1 if baseline_n else 0)

    # --- vehicles diverted: a kerb count if we have one, else app parks -----
    parked_today = counts.get("parked", 0)
    if kerb["roads_measured"]:
        diverted = max(0, kerb["reduction"])
        diverted_basis = "kerb_counts"
    else:
        diverted = parked_today
        diverted_basis = "app_parks"

    per_lane = []
    for l in lanes:
        cap = l["car_capacity"] + l["bike_capacity"]
        occ = cap - l["car_free"] - l["bike_free"]
        per_lane.append({
            "id": l["id"], "name": l["name"], "area": l["area"],
            "main_road": l["main_road"], "legal_status": l["legal_status"],
            "phase": l["phase"],
            "car_free": l["car_free"], "car_capacity": l["car_capacity"],
            "bike_free": l["bike_free"], "bike_capacity": l["bike_capacity"],
            "occupied": occ, "capacity": cap, "utilization_pct": _pct(occ, cap),
            "is_blocked": l["is_blocked"], "open_reports": l["open_reports"],
            "resident_open": l["resident_open"],
            "confidence": l["confidence"],
            "verified_seconds_ago": l["verified_seconds_ago"],
            "attended_today": l["id"] in attended,
        })

    phases = []
    for phase in ROLLOUT_PHASES:
        mine = [p for p in per_lane if p["phase"] == phase["phase"]]
        active = sum(1 for p in mine if p["attended_today"])
        phases.append({
            **phase,
            "lanes": len(mine),
            "capacity": sum(p["capacity"] for p in mine),
            "areas": sorted({p["area"] for p in mine}),
            "attended_today": active,
            # Derived from data, not hard-coded: live once a person is
            # actually keeping counts in at least one of its lanes today.
            "state": "live" if active else ("mapped" if mine else "planned"),
        })

    # District readiness for the Vidarbha scale-up. Nagpur is "live" only
    # while somebody is really keeping counts in a lane today; every other
    # district is a planned step, and is labelled as such.
    nagpur_live = any(p["state"] == "live" for p in phases)
    districts = [
        {"name": name,
         "stage": ("live" if nagpur_live else "mapped") if stage == "pilot"
                  else stage}
        for name, stage in VIDARBHA_DISTRICTS
    ]
    for entry in phases:
        if entry["phase"] == 3:
            entry["districts"] = districts
            entry["readiness"] = {
                "total": len(districts),
                "with_lanes": 1 if per_lane else 0,
                "live": 1 if nagpur_live else 0,
                "next": sum(1 for d in districts if d["stage"] == "next"),
                "later": sum(1 for d in districts if d["stage"] == "later"),
                "basis": "plan",
            }

    return {
        "generated_at": now,
        "total_free": free,
        "car_free": car_free, "car_capacity": car_cap,
        "bike_free": bike_free, "bike_capacity": bike_cap,
        "total_capacity": capacity,
        "side_lane_occupied": occupied,
        "vehicles_diverted": diverted,
        "diverted_basis": diverted_basis,
        "utilization_pct": utilization,
        "peak_utilization_pct": round(peak, 1),
        "kerb": kerb,
        "search_time": {
            "baseline_min": baseline_min,
            "baseline_basis": "measured" if baseline_n else "assumed",
            "baseline_samples": baseline_n,
            "guided_min": guided_min,
            "guided_basis": "measured" if guided_n else "assumed",
            "guided_samples": guided_n,
            # Parks confirmed within seconds (demo taps): shown, not counted.
            "guided_quick_taps": guided["quick"] or 0,
            "reduction_min": reduction_min,
            "reduction_pct": _pct(reduction_min, baseline_min),
            "assumed_baseline_min": ASSUMED_BASELINE_MIN,
            "assumed_guided_min": ASSUMED_GUIDED_MIN,
            "guided_floor_min": GUIDED_MIN_MINUTES,
            "guided_cap_min": GUIDED_MAX_MINUTES,
            "basis": ("measured", "partly_measured", "assumed")[2 - measured_parts]
                     if measured_parts else "assumed",
        },
        "resident": {
            "open": resident["open"],
            "resolved_today": resident["resolved_today"],
            "all_fine_today": resident["all_fine_today"],
        },
        "today": {
            "holds_created": counts.get("hold_created", 0),
            "confirmed_parked": parked_today,
            "holds_expired": counts.get("hold_expired", 0),
            "driver_reports": counts.get("reported_full", 0)
                              + counts.get("reported_blocked", 0),
            "attendant_updates": counts.get("attendant_entered", 0)
                                 + counts.get("attendant_left", 0)
                                 + counts.get("verified", 0),
            "kerb_counts": counts.get("kerb_count", 0)
                           + counts.get("kerb_baseline", 0),
            "resident_reports": sum(
                counts.get(f"resident_{k}", 0) for k in RESIDENT_ISSUES),
        },
        "active_holds": active_holds,
        "needs_attention": [
            p for p in per_lane
            if p["is_blocked"] or p["open_reports"] > 0 or p["resident_open"] > 0
        ],
        "lanes": per_lane,
        "phases": phases,
        "form_options": {
            "width_labels": list(WIDTH_LABELS),
            "legal_statuses": list(LEGAL_STATUSES),
        },
        "events": [
            {
                "kind": e["kind"], "vehicle_type": e["vehicle_type"],
                "lane_name": e["lane_name"], "detail": e["detail"],
                "seconds_ago": int(max(0.0, now - e["created_at"])),
            }
            for e in events
        ],
    }


def simulate_rush_hour(rng: Optional[random.Random] = None) -> dict[str, Any]:
    """Demo helper: fill every lane to roughly 80-100% occupancy, as at peak.
    Free counts only ever go down here, and never below zero."""
    rng = rng or random.Random()
    now = time.time()
    with write_tx() as conn:
        _expire_in_tx(conn, now)
        for lane in conn.execute("SELECT * FROM lanes").fetchall():
            updates = {}
            for vehicle in VEHICLE_TYPES:
                cap = lane[f"{vehicle}_capacity"]
                ceiling = int(math.floor(cap * 0.2))
                target = rng.randint(0, ceiling) if ceiling > 0 else 0
                updates[vehicle] = max(0, min(lane[f"{vehicle}_free"], target))
            conn.execute(
                "UPDATE lanes SET car_free = ?, bike_free = ? WHERE id = ?",
                (updates["car"], updates["bike"], lane["id"]),
            )
        _log(conn, None, "rush_hour_simulated", None, now)
    return stats()
