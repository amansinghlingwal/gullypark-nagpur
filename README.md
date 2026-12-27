# GullyPark Nagpur

**Try it here: [gullypark-nagpur.onrender.com](https://gullypark-nagpur.onrender.com)**

It runs on a free server that sleeps when nobody visits, so the first load can take a minute. The
attendant and NMC pages ask for a PIN. To try those, run the app yourself.

**Problem 1: Hidden Parking in Nagpur's Side Lanes.**

Main streets around Sitabuldi, Dharampeth and Sadar choke with kerb parking while legal side lanes
nearby sit empty. GullyPark helps a driver **find** a legal side lane, **see** whether it has space
right now, and **trust** it enough to park there. It needs no sensors or cameras: a printed board
with a QR code at the lane mouth, and one warden with a phone who recounts each lane on a round.

| Wide screens get a 3D map | Phones get a simple list |
|---|---|
| <img src="docs/app-desktop.png" width="560" alt="3D night map of Nagpur's side lanes with the number of free bays in each"> | <img src="docs/app-phone.png" width="180" alt="Phone list: WHC Road Lane 3 has 9 of 12 car bays free, with a button to hold a spot for 10 minutes"> |

The lanes and counts in these screenshots and on the live site are sample data.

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
out for five minutes. One IPv6 line has billions of addresses, so its whole network counts as one.

To choose your own PINs instead, set these before starting the server (6 characters or more each,
and different from each other). The server never prints PINs you set yourself:

```powershell
$env:GULLYPARK_STAFF_PIN = "your-attendant-pin"
$env:GULLYPARK_ADMIN_PIN = "your-admin-pin"
```

## What to look at

| Who | Page | What they do |
|---|---|---|
| Driver | `/` and `/lane/1` | See free bays, legal status and vehicle size; hold a bay for 10 minutes; get Google Maps directions; confirm parked. Phones open a simple list, wide screens a 3D map. English, Hindi and Marathi. |
| Signboard | `/signboard?lane_id=1` | The printable kerb board with the QR code that opens the lane on a phone. |
| Attendant or patrol warden | `/attendant` | One-tap "+1 car entered / left", or a 20-second **recount of empty bays** on a walk past; sees holds and alerts; records the main-road kerb count. |
| Resident / shopkeeper | `/resident` | One-tap feedback such as "gate blocked" or "all fine". |
| NMC and traffic police | `/admin` | Kerb cars before vs now, search time saved, lane use, lane registry, rollout plan. |

A timed two-minute walkthrough is in [DEMO_SCRIPT.md](DEMO_SCRIPT.md).

## How it answers the brief

- **Works for everyday users:** scan a QR code, no app to install, no account, three languages, large buttons.
- **Starts small, no expensive hardware:** one printed board per lane and one phone per warden; a new lane is one form on the NMC page.
- **Does not need a person in every lane:** a warden on a round saves a recount of empty bays in each lane; drivers' own
  "parked" and "lane is full" taps keep it honest in between; a lane nobody has checked for an hour is shown to drivers as not recently checked.
- **Shows whether it is working:** main-road kerb counts before and after, time from hold to parked, and how full each lane is.

## Honest notes

- **The lanes and numbers are sample data.** Every page says so at the top. No real lane has been surveyed yet. The "minutes saved" figure uses an assumed baseline until real parks are timed, and the dashboard labels it "assumed". A quick tap on Confirm Parked during a demo is never counted as a measurement.
- **The rollout to other districts is a plan,** not a result.
- **The app itself speaks plain HTTP.** That is fine on one laptop. Online it must sit behind HTTPS (the hosting steps below do that) so PINs and bay holds cannot be read on shared Wi-Fi.
- **A driver's "parked" tap and a warden's "+1" for the same car count it twice.** The next recount corrects it.
- **There is no option yet for people without a smartphone** beyond the board itself and the attendant.

## Put it online (live demo URL)

The repository carries a `Dockerfile` and a Render blueprint (`render.yaml`) for a free web service.

1. Push this repository to GitHub.
2. On [render.com](https://render.com): **New → Blueprint**, pick the repository.
3. Render asks for two values: `GULLYPARK_STAFF_PIN` and `GULLYPARK_ADMIN_PIN`. Choose your own
   (6 or more characters each, and different from each other). Anyone you give them to can use
   the attendant and NMC pages.
4. Wait for the first build, then open the address Render shows (`https://<name>.onrender.com`).
5. Check the proxy setting once, with your own address and admin PIN in place of the two placeholders:

   ```powershell
   curl.exe -H "X-GullyPark-Key: YOUR-ADMIN-PIN" https://YOUR-NAME.onrender.com/api/whoami
   ```

   `address` must be your own public address and differ from `connection_from`. If the two are
   equal, every visitor shares one request limit and one PIN lock-out.

What to expect on the free plan:

- The service sleeps after 15 minutes without visitors and takes about a minute to wake. Open the
  link shortly before anyone needs it.
- The disk is wiped on every restart, so the demo returns to the sample lanes and all counts start
  again. That is fine for a demo and wrong for a pilot, which needs a paid disk or a hosted database.
- The QR code on `/signboard` then points at the public address, so it opens on any phone.

To run the same container on your own machine (Docker Desktop must be running):

```powershell
docker build -t gullypark .
```

```powershell
docker run --rm -p 8000:8000 gullypark
```

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

265 tests cover the parking logic, every page, the three languages, and the security rules (PINs,
rate limits, request-size cap, security headers, input checks). Twenty-two of them run the map's own
JavaScript in Node and are skipped if Node is not installed.

## Settings

All optional, read from the environment at start-up.

| Variable | Default | Purpose |
|---|---|---|
| `GULLYPARK_STAFF_PIN` | random | Attendant PIN |
| `GULLYPARK_ADMIN_PIN` | random | NMC admin PIN |
| `GULLYPARK_DB` | `gullypark.db` | Where the SQLite database lives |
| `GULLYPARK_RATE_LIMIT` | `on` | Set to `off` to disable per-address request limits |
| `GULLYPARK_DOCS` | off | Set to `1` to publish the interactive API docs at `/docs` |
| `GULLYPARK_CLIENT_IP_HEADER` | unset | Only behind a hosting proxy: the header in which that proxy writes each visitor's address (Render: `CF-Connecting-IP`). Never set it when the app is reached directly. |
| `PORT` | `8000` | Port used by the container image |

## What is inside

| Path | Contents |
|---|---|
| `main.py` | Routes and request checks (FastAPI) |
| `database.py` | SQLite schema, sample lanes, parking and statistics logic |
| `security.py` | PINs, rate limits, request-size cap, security headers |
| `templates/` | The five pages (Jinja2); the 3D view is drawn in code with Three.js |
| `static/vendor/` | Bundled Three.js, Tailwind and QR libraries; nothing loads from another site |
| `tests/` | The test suite |
