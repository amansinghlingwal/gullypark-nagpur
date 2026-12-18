# GullyPark Nagpur

**Problem 1: Hidden Parking in Nagpur's Side Lanes.**

Main streets around Sitabuldi, Dharampeth and Sadar choke with kerb parking while legal side lanes
nearby sit empty. GullyPark helps a driver **find** a legal side lane, **see** whether it has space
right now, and **trust** it enough to park there. It needs no sensors or cameras: a printed board
with a QR code at the lane mouth, and one person with a phone keeping the count.

## Run it (about two minutes)

Needs **Python 3.11 or newer** (built and tested on 3.14; the pinned packages refuse older versions). Everything else is bundled; the app works offline.

**Windows (PowerShell)**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
```

**macOS / Linux**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

Then open <http://localhost:8000>. The database is created with five sample lanes on first start.

## The two PINs (please read)

Drivers and residents need **no login**. Only the two staff pages are locked, so that nobody on
the same network can fake the counts or wipe the data:

| Page | PIN | What it unlocks |
|---|---|---|
| Attendant (`/attendant`) | Attendant PIN, 6 digits | Lane counts, alerts, main-road counts |
| NMC Admin (`/admin`) | NMC admin PIN, 8 digits | Everything above, plus registering lanes, the rush-hour simulation and the demo reset |

The PINs are **random and made on your machine** the first time the app starts. They are printed
in the server console at start-up. To see them again at any time:

```powershell
.\.venv\Scripts\python.exe -m security
```

(macOS / Linux: `.venv/bin/python -m security`)

A page asks for its PIN the first time you use a locked action. Five wrong PINs lock that address
out for five minutes.

To choose your own PINs instead, set these before starting the server (6 characters or more each,
and different from each other):

```powershell
$env:GULLYPARK_STAFF_PIN = "your-attendant-pin"
$env:GULLYPARK_ADMIN_PIN = "your-admin-pin"
```

## What to look at

| Who | Page | What they do |
|---|---|---|
| Driver | `/` and `/lane/1` | See free bays, legal status and vehicle size; hold a bay for 10 minutes; get Google Maps directions; confirm parked. Phones open a simple list, wide screens a 3D map. English, Hindi and Marathi. |
| Signboard | `/signboard?lane_id=1` | The printable kerb board with the QR code that opens the lane on a phone. |
| Attendant | `/attendant` | One-tap "+1 car entered / left", sees holds and alerts, records the main-road kerb count. |
| Resident / shopkeeper | `/resident` | One-tap feedback such as "gate blocked" or "all fine". |
| NMC and traffic police | `/admin` | Kerb cars before vs now, search time saved, lane use, lane registry, rollout plan. |

A timed two-minute walkthrough is in [DEMO_SCRIPT.md](DEMO_SCRIPT.md).

## How it answers the brief

- **Works for everyday users:** scan a QR code, no app to install, no account, three languages, large buttons.
- **Starts small, no expensive hardware:** one printed board and one phone per lane; a new lane is one form on the NMC page.
- **Shows whether it is working:** main-road kerb counts before and after, time from hold to parked, and how full each lane is.

## Honest notes

- **The lanes and numbers are sample data.** No real lane has been surveyed yet. The "minutes saved" figure uses an assumed baseline until real parks are timed, and the dashboard labels it "assumed". A quick tap on Confirm Parked during a demo is never counted as a measurement.
- **The rollout to other districts is a plan,** not a result.
- **The app speaks plain HTTP.** That is fine on one laptop. A real pilot must sit behind HTTPS so PINs and bay holds cannot be read on shared Wi-Fi.
- **There is no option yet for people without a smartphone** beyond the board itself and the attendant.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

216 tests cover the parking logic, every page, the three languages, and the security rules (PINs,
rate limits, request-size cap, security headers, input checks).

## Settings

All optional, read from the environment at start-up.

| Variable | Default | Purpose |
|---|---|---|
| `GULLYPARK_STAFF_PIN` | random | Attendant PIN |
| `GULLYPARK_ADMIN_PIN` | random | NMC admin PIN |
| `GULLYPARK_DB` | `gullypark.db` | Where the SQLite database lives |
| `GULLYPARK_RATE_LIMIT` | `on` | Set to `off` to disable per-address request limits |
| `GULLYPARK_DOCS` | off | Set to `1` to publish the interactive API docs at `/docs` |

## What is inside

| Path | Contents |
|---|---|
| `main.py` | Routes and request checks (FastAPI) |
| `database.py` | SQLite schema, sample lanes, parking and statistics logic |
| `security.py` | PINs, rate limits, request-size cap, security headers |
| `templates/` | The five pages (Jinja2); the 3D view is drawn in code with Three.js |
| `static/vendor/` | Bundled Three.js, Tailwind and QR libraries; nothing loads from another site |
| `tests/` | The test suite |
