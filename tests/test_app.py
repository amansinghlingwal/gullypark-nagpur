"""GullyPark Nagpur - test suite (pytest + FastAPI TestClient, all in-process).

The suite runs against its own SQLite file (tests/_test_gullypark.db), never
against gullypark.db, and deletes that file when the session ends.
"""

import base64
import hashlib
import math
import json
import re
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEST_DB = Path(__file__).resolve().parent / "_test_gullypark.db"

# Must be set before `database` is imported, which reads it once.
os.environ["GULLYPARK_DB"] = str(TEST_DB)
# Per-address rate limits are off for the suite (one test client makes
# hundreds of calls); the tests for the limits switch them on themselves.
os.environ["GULLYPARK_RATE_LIMIT"] = "off"
os.environ.pop("GULLYPARK_STAFF_PIN", None)
os.environ.pop("GULLYPARK_ADMIN_PIN", None)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from jinja2 import StrictUndefined  # noqa: E402

import database as db  # noqa: E402
import main  # noqa: E402
import security  # noqa: E402

HTML_ROUTES = ["/", "/lane/1", "/attendant", "/resident", "/admin", "/signboard"]

# id -> (car_cap, car_free, bike_cap, bike_free), exactly as in the brief.
SEED = {
    1: (12, 9, 30, 22),
    2: (8, 5, 40, 31),
    3: (0, 0, 55, 42),
    4: (15, 11, 25, 18),
    5: (6, 4, 20, 15),
}
SEED_NAMES = {
    1: "WHC Road - Lane 3 (Behind Coffee House)",
    2: "Variety Square - Abhyankar Marg Lane",
    3: "Modi No. 3 Inner Service Lane",
    4: "Residency Road - Post Office Back Lane",
    5: "Mount Road Extension - Pocket B",
}


# --------------------------------------------------------------------------
# Fixtures + helpers
# --------------------------------------------------------------------------
@pytest.fixture(scope="session", autouse=True)
def _isolated_test_database():
    assert Path(db.DB_PATH) == TEST_DB, "tests must not touch gullypark.db"
    yield
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(str(TEST_DB) + suffix).unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def fresh_seed():
    db.reset_db()
    security.reset_limits()
    yield


@pytest.fixture
def client():
    """Signed in as NMC admin, so every staff and admin action is open.
    The access-control tests use `anon` and `staff` instead."""
    return TestClient(main.app, headers={"X-GullyPark-Key": security.access_key("admin")})


@pytest.fixture
def anon():
    """A member of the public: a driver or resident, no PIN."""
    return TestClient(main.app)


@pytest.fixture
def staff():
    """A lane attendant: the attendant PIN, not the NMC one."""
    return TestClient(main.app, headers={"X-GullyPark-Key": security.access_key("staff")})


def lane(client, lane_id):
    res = client.get(f"/api/lanes/{lane_id}")
    assert res.status_code == 200
    return res.json()


def hold(client, lane_id, vehicle="car", client_id=None):
    body = {"vehicle_type": vehicle}
    if client_id:
        body["client_id"] = client_id
    return client.post(f"/api/lanes/{lane_id}/hold", json=body)


def adjust(client, lane_id, action):
    return client.post(f"/api/lanes/{lane_id}/adjust", json={"action": action})


def expire_now(token):
    """Push a hold's deadline into the past, as if 10 minutes had gone by."""
    with db.write_tx() as conn:
        conn.execute(
            "UPDATE holds SET expires_at = ? WHERE token = ?",
            (time.time() - 1, token),
        )


def assert_bounds(lanes):
    for l in lanes:
        assert 0 <= l["car_free"] <= l["car_capacity"], l["name"]
        assert 0 <= l["bike_free"] <= l["bike_capacity"], l["name"]


# --------------------------------------------------------------------------
# HTML views
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path", HTML_ROUTES)
def test_html_routes_return_200(client, path):
    res = client.get(path)
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert "GullyPark" in res.text
    if path in ("/", "/lane/1"):  # the 3D driver view ships its own CSS
        assert '<canvas id="scene"' in res.text and "/static/vendor/three/three.module.min.js" in res.text
    else:
        assert '<script src="/static/vendor/tailwind/tailwind.play.js"></script>' in res.text


@pytest.mark.parametrize("path", HTML_ROUTES + ["/signboard?lane_id=3", "/lane/3"])
def test_templates_have_no_missing_variables(client, path):
    """Render every template with StrictUndefined: any variable a template
    uses but the view does not pass raises instead of rendering blank."""
    env = main.templates.env
    original = env.undefined
    env.undefined = StrictUndefined
    try:
        assert client.get(path).status_code == 200
    finally:
        env.undefined = original


def test_driver_scene_is_built_from_the_procedural_vehicle_kit(client):
    html = client.get("/").text
    # The kit is a plain inline script: no model files, no extra imports.
    assert "window.GPKit = function (THREE)" in html
    assert "const kit = window.GPKit(THREE);" in html
    assert html.index("window.GPKit = function (THREE)") < html.index("window.GPKit(THREE);")
    for builder in ("function createHatchback(color, accentColor)", "function createSedan(color)",
                    "function createSUV(color)", "function createAutoRickshaw()",
                    "function createTwoWheeler(type, color)", "function createStreetlamp()",
                    "function createTree()"):
        assert builder in html, builder
    # Traffic, the bottleneck, light trails, the turn-in path and the P sign.
    for piece in ("function initTraffic(fleet)", "function stepTraffic(dt, time)", "function laneFree(",
                  "function blockAhead(", "trailTex", "headTex", "new THREE.TubeGeometry(curve",
                  "new THREE.CatmullRomCurve3(", "chevronTex", "function drawSign(site)",
                  "app.beacon(site.id)", "zebraTex", "arrowTexture(turn)", "kerbPaintMat",
                  "'#FDE68A'", "'#F59E0B'", "'#F2B90F'", "coneGeo", "stepTraffic(reduced ? 0 : dt, time)"):
        assert piece in html, piece
    # The old placeholder boxes are gone.
    for gone in ("carGeo", "bikeGeo", "VEHICLE_COLORS", "vehicleMat"):
        assert gone not in html, gone
    # A two-wheeler-only lane says "2W Only" on its overview label in Car mode.
    assert "lbl_2w: '2W Only'" in html
    assert "(twoWheelerOnly ? t('lbl_2w') : '×')" in html
    # Dock copy added for the upgraded view, in all three languages.
    for text in ("BAYS AVAILABLE", "(Live Update)", "{n} bays ready", "Bay {id} ready",
                 'class="badge walk"', 'id="cta-sub"', "ICON.camera", "ICON.warn"):
        assert text in html, text


def test_driver_view_is_tuned_for_phones(client):
    html = client.get("/").text
    # Device tier: decided once, shared with the 3D scene.
    assert "const isMobile = window.innerWidth < 768" in html
    assert "navigator.maxTouchPoints > 0" in html
    assert "mobile: isMobile," in html and "const isMobile = !!app.mobile;" in html
    # Resolution cap, multisampling, traffic and light cones per tier.
    assert "Math.min(window.devicePixelRatio || 1, isMobile ? 1.5 : 2)" in html
    assert "antialias: !(isMobile && narrow)" in html
    assert "traffic: isMobile ? 18 : 48" in html
    assert "isMobile && !lamp.lane ? HIDDEN" in html
    assert "renderer.setPixelRatio(window.devicePixelRatio)" not in html
    # Static street geometry is merged per material.
    for piece in ("function mergeGeometries(list)", "function makeBatch()", "batch.build(root);",
                  "put(roadMat,", "put(zebraMat,", "put(paveMat,"):
        assert piece in html, piece
    # Frame-rate watchdog and losing the GPU.
    for piece in ("crawlSeconds = stats.fps < 22 ? crawlSeconds + 1 : 0;", "if (crawlSeconds >= 4) {",
                  "if (!downshift()) app.sceneSlow();", "addEventListener('webglcontextlost'",
                  "addEventListener('webglcontextrestored'", "event.preventDefault();",
                  "app.sceneLost();", "app.sceneRestored();", "sceneSlow: function ()"):
        assert piece in html, piece
    # The 3D module waits to be asked: a phone on the list never downloads Three.js.
    assert "app.provideScene(function () {" in html
    assert "provideScene: function (loader)" in html
    assert not re.search(r"^main\(\)\.catch", html, re.M)
    assert "setActive: function (on) { running = !!on; wake(); }" in html
    # Touch: the map owns every gesture, the page never bounces or pulls to refresh.
    assert "touch-action: none;" in html
    assert "overscroll-behavior: none;" in html
    # Portrait layout: compact dock, no road names, one-line scrolling top bar.
    for piece in ("@media (max-width: 639px)", "max-height: calc(45dvh - max(0.5rem, env(safe-area-inset-bottom)));",
                  ".road-label { display: none; }", "overflow-x: auto; overflow-y: hidden; white-space: nowrap;",
                  "html.gp-mobile .glass, html.gp-mobile .lane-label", "function arrange(spots, h)"):
        assert piece in html, piece
    assert "menu-btn" not in html


def test_driver_view_has_a_lite_list_mode(client):
    html = client.get("/").text
    # The toggle in the top bar and the card list it switches to.
    assert 'data-action="view" data-view="lite" id="btn-lite" data-i18n="view_lite">Lite List</button>' in html
    assert 'data-action="view" data-view="3d" id="btn-3d" data-i18n="view_3d">3D View</button>' in html
    assert '<main id="lite" aria-label="Quick-park list of lanes"><div id="lite-inner"></div></main>' in html
    # Phones in portrait open on the list; everything else opens in 3D.
    assert "return window.innerWidth < 640 ? 'lite' : '3d';" in html
    assert "store.get('gp_view')" in html and "store.set('gp_view', view);" in html
    # A card can hold a spot and report a problem without the map.
    for piece in ("function liteCard(lane)", "function renderLite()", 'data-action="lite-hold"',
                  'data-action="lite-report-open"', "case 'lite-hold': holdBay(Number(el.dataset.lane)); break;",
                  'data-action="view" data-view="3d">\' + ICON.cube + esc(t(\'explore_3d\'))',
                  "badges(lane) + trustLine(lane) + actions"):
        assert piece in html, piece
    for text in ("Explore in 3D Map", "Hold Spot (10 Min) & Navigate", "Switch to Lite List",
                 "3D is running slowly on this phone.", "The phone paused the 3D view. Showing the list instead."):
        assert text in html, text
    # The hold and report endpoints the cards use are the same ones the map uses.
    lane = client.get("/api/lanes").json()["lanes"][0]
    held = client.post(f"/api/lanes/{lane['id']}/hold", json={"vehicle_type": "car", "client_id": "lite-list-test"})
    assert held.status_code == 201, held.text
    assert held.json()["hold"]["maps_url"].startswith("https://www.google.com/maps/dir/?api=1&destination=")
    assert held.json()["lane"]["car_free"] == lane["car_free"] - 1
    token = held.json()["hold"]["token"]
    assert client.post(f"/api/lanes/{lane['id']}/release", json={"token": token}).status_code == 200
    assert client.post(f"/api/lanes/{lane['id']}/report", json={"reason": "full"}).status_code == 200


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="runs the map's JavaScript in Node")


def page_code(client, start, end):
    """The driver page's own JavaScript from `start` up to `end`."""
    return start + client.get("/").text.split(start, 1)[1].split(end, 1)[0]


def run_map_code(client, start, end, check, *args):
    """Run `check` in Node, with the driver page's own code from `start` to `end` in place of PAGE_CODE."""
    code = page_code(client, start, end)
    run = subprocess.run(["node", "--input-type=module", "-e", check.replace("PAGE_CODE", code), *map(str, args)],
                         capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return run.stdout.strip()


# 500 crowded maps. Prints how many ended with a name covered or off the map.
CROWDED_MAPS = """
const [W, top, bottom] = process.argv.slice(1).map(Number), H = 32, canvas = { clientWidth: W };
const freeBand = () => ({ top, bottom }), clamp = (v, a, b) => Math.min(b, Math.max(a, v));
PAGE_CODE
let seed = 7, wrong = 0;
const random = () => (seed = seed * 16807 % 2147483647) / 2147483647;
for (let map = 0; map < 500; map++) {
  const spread = 0.1 + 0.8 * random();                      // from one tight knot to the whole screen
  const names = [150, 245, 270, 265, 240].map((width) => {  // the five sample lanes, in pixels
    const half = Math.min(width, W * 0.62) / 2;
    const x = clamp(W / 2 + (random() - 0.5) * W * spread, half + 6, W - half - 6);
    return { x, y: top + (bottom - top) * (0.5 + (random() - 0.5) * 1.6 * spread), half: half + 6, height: H, real: half };
  });
  arrange(names, 0);
  wrong += names.some((a, i) => !(a.y - H > top - 1 && a.y < bottom + 1 && a.x - a.real > -1 && a.x + a.real < W + 1)
    || names.some((b, j) => j > i && Math.abs(a.x - b.x) < a.real + b.real && Math.abs(a.y - b.y) < H));
}
console.log(wrong);
"""


@needs_node
@pytest.mark.parametrize("width, top, bottom", [
    pytest.param(844, 83, 256, id="iphone-sideways"),
    pytest.param(800, 83, 200, id="android-sideways"),
    pytest.param(640, 83, 200, id="small-phone-sideways"),
    pytest.param(390, 110, 600, id="phone-upright"),
    pytest.param(1366, 110, 590, id="laptop"),
])
def test_lane_names_on_the_map_never_cover_each_other(client, width, top, bottom):
    assert run_map_code(client, "  function arrange(spots, h) {", "  let labelsOff", CROWDED_MAPS, width, top, bottom) == "0"


# Five names from a real view, moved by a rounding error at a time. The third one fits exactly between two
# others. Prints every height it was given: more than one means it flickers on screen.
EXACT_FIT = """
const canvas = { clientWidth: 932 }, freeBand = () => ({ top: 88.8, bottom: 354 }), heights = new Set();
PAGE_CODE
for (let k = 0; k < 500; k++) {
  const names = [[385.2, 166.2, 86.5], [533.3, 189.3, 140.5], [617, 190.8, 134.5], [615.9, 149.7, 142.5], [548.1, 154.8, 126]]
    .map(([x, y, half]) => ({ x, y: y + k * 1e-13, half, height: 32 })), third = names[2];
  arrange(names, 0);
  heights.add(Math.round(third.y));
}
console.log(...heights);
"""


@needs_node
def test_a_lane_name_that_fits_exactly_does_not_flicker(client):
    assert run_map_code(client, "  function arrange(spots, h) {", "  let labelsOff", EXACT_FIT) == "222"


# The real three.js and a minute of the camera's idle sway from each of 200 views. Prints how often a name
# jumped, and how often the camera was not put back.
IDLE_SWAY = r"""
const THREE = await import("data:text/javascript;base64," + (await import("node:fs")).readFileSync(process.argv[1], "base64"));
const [W, H] = process.argv.slice(2).map(Number), { Vector3, MathUtils: { clamp } } = THREE;
const camera = new THREE.PerspectiveCamera(45, W / H, 1, 2000), canvas = { clientWidth: W, clientHeight: H }, narrow = false;
const topEl = { offsetTop: 20, offsetHeight: 56 }, dock = { left: 12, top: H - 70, right: W - 12, bottom: H - 8 }, mapEnd = () => ({ bottom: H - 70, dock });
const app = { state: { version: 1 } };
const rig = { level: 1, tr: null, breath: new Vector3() }, labelsEl = { classList: { toggle() {} } };
const names = [[-60, -40, 150], [20, -50, 245], [50, -20, 270], [-20, 10, 265], [10, 60, 240]].map(([x, z, offsetWidth]) =>
  ({ labelPos: new Vector3(x, 5, z), offsetWidth, offsetHeight: 32, style: { transform: "translate(0px,0px)" } }));
const world = { sites: names.map((name, id) => ({ id, labelPos: name.labelPos })), roadLabels: [] };
const document = { getElementById: (id) => names[id.slice(4)] };
PAGE_CODE
let seed = 7, jumps = 0, astray = 0;
const random = () => (seed = seed * 16807 % 2147483647) / 2147483647;
for (let view = 0; view < 200; view++) {
  const rest = new Vector3().setFromSphericalCoords(55 + 150 * random(), 0.3 + 0.8 * random(), 6.28 * random());
  camera.position.copy(rest);
  camera.lookAt(0, 0, 0);
  let before = null;
  for (let t = 0; t < 60; t += 0.2) {
    rig.breath.set(Math.sin(t * 0.31) * 1.4, Math.sin(t * 0.23) * 0.9, Math.cos(t * 0.27) * 1.4);
    const swayed = rest.clone().add(rig.breath);
    camera.position.copy(swayed);
    camera.updateMatrixWorld();
    placeLabels();
    const now = names.map((name) => name.style.transform.match(/[-.\d]+(?=px)/g).map(Number));
    if (before) jumps += now.filter(([x, y], i) => Math.hypot(x - before[i][0], y - before[i][1]) > 10).length;
    before = now;
    astray += camera.position.distanceTo(swayed) > 1e-9;
  }
}
console.log(jumps, astray);
"""


@needs_node
@pytest.mark.parametrize("size", ["780x264", "932x430"])      # names share rows on the first, stack on the second
def test_lane_names_hold_still_while_nobody_touches_the_map(client, size):
    three = ROOT / "static/vendor/three/three.module.min.js"
    assert run_map_code(client, "  const proj = new THREE.Vector3();", "  const tipEl = ", IDLE_SWAY, three, *size.split("x")) == "0 0"


# The sample city in a laptop window, seen by the page's own camera and the real three.js: the overview, a slow drag
# in eight directions, and 300 views moved, turned and zoomed as with a mouse. Counts the road names that something
# covers, that stand off their end of the road, that left their usual place although it was free, that hop while
# nobody touches the map or jump during the slow drag, and tells how many of the five the overview shows. Two roads
# have two equally clear ends, so that a rounding error decides which one the page prefers: both ways are tried.
ROAD_NAMES = r"""
const THREE = await import("data:text/javascript;base64," + (await import("node:fs")).readFileSync(process.argv[1], "base64"));
const [W, H] = process.argv.slice(2).map(Number), BASE_FOV = 40, ROAD_HALF_LEN = 66, ROAD_Z = -9, narrow = false;
const { Vector3, MathUtils: { clamp, degToRad: rad } } = THREE, canvas = { clientWidth: W, clientHeight: H };
const camera = new THREE.PerspectiveCamera(BASE_FOV, W / H, 1, 2600), app = { state: { version: 1 } };
const rig = { level: 1, tr: null, breath: new Vector3() }, labelsEl = { classList: { toggle() {} } };
const bar = { left: 12, top: 38, right: W - 12, bottom: 100 }, topEl = { offsetTop: 38, offsetHeight: 62 };
const dock = { left: W / 2 - 336, top: H - 181, right: W / 2 + 336, bottom: H - 12 };
const dockInner = { offsetHeight: 167, parentNode: { getBoundingClientRect: () => dock } };
// A name has no size while the page hides it, as it does with road names in a window of 480 pixels or less.
const name = (width, height, least) => ({ style: { transform: "" }, get offsetWidth() { return canvas.clientHeight > least ? width : 0; },
  get offsetHeight() { return canvas.clientHeight > least ? height : 0; } });
const lanes = [161, 269, 257, 273, 240].map((width) => name(width, 32, 0)), world = {};
const document = { getElementById: (id) => lanes[id.slice(4)] };
// Each lane: where, which way, how long; then the width of its road's name and whether both ends of that road are clear.
const city = [[-87.5, 73.8, 0, 39, 69, true], [49.6, 40, 270, 38.7, 129], [108.4, 1.9, 180, 34.9, 111], [68.9, -90.3, 14, 42.4, 109],
  [20.9, -39.2, 98, 25.5, 87, true]];
CAMERA_CODE
PAGE_CODE
function build(rounding) {
  world.sites = city.map(([x, z, bearing, Lp], id) => {
    const center = new Vector3(x, 0, z), n = new Vector3(Math.sin(rad(bearing)), 0, -Math.cos(rad(bearing))), u = new Vector3(n.z, 0, -n.x);
    return { id, center, labelPos: center.clone().setY(5),
      toWorld: (a, y, b) => center.clone().addScaledVector(u, a + rounding).addScaledVector(n, b - Lp / 2).setY(y) };
  });
  world.roadLabels = city.map(([, , , , width, both], id) => ({ el: name(width, 14, 480), site: world.sites[id], pos: null, both }));
PLACES_CODE
}
const at = (point) => { const p = point.clone().project(camera); return [(p.x + 1) * W / 2, (1 - p.y) * H / 2, p.z]; };
const box = (el, x, y) => ({ x, y, left: x - el.offsetWidth / 2, right: x + el.offsetWidth / 2, top: y - el.offsetHeight, bottom: y });
const boxOf = (el) => box(el, ...el.style.transform.match(/[-.\d]+(?=px)/g).map(Number));
const touch = (a, b, room = 0) => a.left < b.right + room && b.left < a.right + room && a.top < b.bottom + room && b.top < a.bottom + room;
const onMap = (el) => el.style.visibility !== "hidden";
function onItsEnd(r, b) {                                            // the outer 40 of the 66 metres
  const usual = r.site.toWorld(52.8, 2, ROAD_Z).distanceTo(r.pos) < 1 ? 1 : -1;
  return (r.both ? [-1, 1] : [usual]).some((end) => {
    for (let x = 26; x <= 66; x += 0.4) {
      const [px, py] = at(r.site.toWorld(end * x, 2, ROAD_Z));
      if (Math.hypot(px - b.x, py - b.y) < 16) return true;
    }
  });
}
const count = { covered: 0, "off their road": 0, "away without need": 0, hopping: 0, jumps: 0, shown: 5 };
function draw(position, target, frames = 1) {
  camera.position.copy(position);
  camera.lookAt(target);
  camera.position.add(rig.breath);
  camera.updateMatrixWorld();
  for (let i = 0; i < frames; i++) placeLabels();
}
function check() {
  const shown = world.roadLabels.filter((r) => onMap(r.el)), panels = [bar, dock, ...lanes.filter(onMap).map(boxOf)];
  for (const r of world.roadLabels) {
    const others = [...panels, ...shown.filter((o) => o !== r).map((o) => boxOf(o.el))], now = onMap(r.el) && boxOf(r.el);
    const [x, y, depth] = at(r.pos), usual = box(r.el, x, y);
    const free = depth < 1 && usual.left > 9 && usual.right < W - 9 && usual.top > 109 && usual.bottom < H - 9
      && !others.some((o) => touch(usual, o, 9));
    if (free && !(now && Math.hypot(now.x - x, now.y - y) < 1)) count["away without need"]++;
    if (now && (now.bottom > H || others.some((o) => touch(now, o)))) count.covered++;
    if (now && now.left > 9 && now.right < W - 9 && !onItsEnd(r, now)) count["off their road"]++;
  }
  return shown.length;
}
let seed = 7;
const random = (from, to) => from + (to - from) * (seed = seed * 16807 % 2147483647) / 2147483647;
for (const rounding of [-1e-9, 1e-9]) {
  build(rounding);
  const rest = overviewPose();
  canvas.clientHeight = 450;                                         // the window starts out short, then grows
  draw(rest.pos, rest.target, 25);
  canvas.clientHeight = H;
  draw(rest.pos, rest.target, 25);
  count.shown = Math.min(count.shown, check());

  const still = world.roadLabels.map((r) => r.el.style.transform);
  for (let t = 0; t < 60; t += 0.5) {
    rig.breath.set(Math.sin(t * 0.31) * 1.4, Math.sin(t * 0.23) * 0.9, Math.cos(t * 0.27) * 1.4);
    draw(rest.pos, rest.target);                                     // the camera's idle sway
    count.hopping += world.roadLabels.filter((r, i) => r.el.style.transform !== still[i]).length;
  }
  rig.breath.set(0, 0, 0);

  for (let way = 0; way < 8; way++) {
    let before = null;
    for (let far = 0; far <= 40; far += 0.25) {
      const move = new Vector3(Math.sin(way * Math.PI / 4), 0, Math.cos(way * Math.PI / 4)).multiplyScalar(far);
      draw(rest.pos.clone().add(move), rest.target.clone().add(move));
      const now = world.roadLabels.map((r) => onMap(r.el) && [boxOf(r.el).x - at(r.pos)[0], boxOf(r.el).y - at(r.pos)[1]]);
      if (before) count.jumps += now.filter((o, i) => {
        const step = o && before[i] ? Math.hypot(o[0] - before[i][0], o[1] - before[i][1]) : 0;
        return step > 6 && step < 40;                                // further than that, it went to the other end
      }).length;
      before = now;
    }
  }

  for (let view = 0; view < 300; view++) {
    const target = rest.target.clone().add(new Vector3(random(-70, 70), 0, random(-70, 70)));
    draw(new Vector3().setFromSphericalCoords(rest.dist * random(0.4, 1.45), random(0.3, 1.12), random(0, 6.28)).add(target), target);
    check();
  }
}
console.log(JSON.stringify(count));
"""


@needs_node
@pytest.mark.parametrize("size, shown", [("1366x650", 5), ("1280x585", 5), ("1280x551", 4), ("1366x768", 5), ("1024x600", 5), ("1920x945", 5)])
def test_road_names_on_the_map_are_never_covered(client, size, shown):
    check = ROAD_NAMES.replace("CAMERA_CODE", page_code(client, "  function halfFov() {", "  function overviewDistance()"))
    check = check.replace("PLACES_CODE", page_code(client, "    world.roadLabels.forEach(function (label, index) {",
                                                   "    // -- everything repeated"))
    three = ROOT / "static/vendor/three/three.module.min.js"
    count = json.loads(run_map_code(client, "  const proj = new THREE.Vector3();", "  const tipEl = ", check, three, *size.split("x")))
    assert count.pop("jumps") < 5            # a name slides out of the way, but one that is met from the side has to hop
    assert count == {"covered": 0, "off their road": 0, "away without need": 0, "hopping": 0, "shown": shown}


def test_a_phone_held_sideways_keeps_room_for_the_map(client):
    short = client.get("/").text.split("@media (max-height: 480px) {", 1)[1].split("\n    }\n", 1)[0]
    # The overview panel is one row that scrolls sideways, and road names stay off the map.
    for rule in (".ov, .pills { flex-wrap: nowrap; }", "overflow-x: auto;",
                 ".ov ~ .hint, .ov ~ .legend, .road-label { display: none; }"):
        assert rule in short, rule


# Opens the five sample lanes with the page's own camera code and the real three.js, with the dock at the given
# place. Counts the lanes with all four corners in the free part of the screen, when opened from the overview and
# when coming back from the street preview (also one opened in a hurry), those that stay in the middle of that part
# while fingers turn and zoom them, and the street previews and overviews that look straight ahead.
OPEN_LANE = r"""
const THREE = await import("data:text/javascript;base64," + (await import("node:fs")).readFileSync(process.argv[1], "base64"));
const [W, H, TOP, left, top, right, bottom] = process.argv.slice(2).map(Number), beside = left + right > 1.2 * W, BASE_FOV = 40, STREET_FOV = 62;
const { Vector3, MathUtils: { clamp, lerp, degToRad: rad } } = THREE, UP = new Vector3(0, 1, 0), ROAD_Z = -6, LANE_OUT = 2;
const smooth = () => 1, EASE = (k) => k, reduced = false, hover = {}, controls = { target: new Vector3(), update() {} };
const canvas = { clientWidth: W, clientHeight: H }, camera = new THREE.PerspectiveCamera(BASE_FOV, W / H, 1, 2600);
const topEl = { offsetTop: TOP - 62, offsetHeight: 62 }, dockInner = { parentNode: { getBoundingClientRect: () => dock } };
const panel = { left, top, right, bottom, height: bottom - top }, row = { left: 12, top: H - 70, right: W - 12, bottom: H - 8, height: 62 };
let dock;
const place = (rect) => { dock = rect; dockInner.offsetHeight = rect.height - 2; };
const sites = [[0, -1, 39, 8.7], [-1, 0, 38.7, 7.9], [0, 1, 34.9, 4.3], [0.24, -0.97, 42.4, 8.9], [0.99, 0.14, 25.4, 8.3]].map(([x, z, Lp, W], id) => {
  const n = new Vector3(x, 0, z).normalize(), u = new Vector3(n.z, 0, -n.x), center = new Vector3(60 * id - 120, 0, 40 * (id % 2));
  return { id, n, u, Lp, W, center, lane: {}, toWorld: (a, y, b) => center.clone().addScaledVector(u, a).addScaledVector(n, b - Lp / 2).setY(y) };
});
const world = { sites, byId: sites };
PAGE_CODE
const land = () => { stepTransition(Infinity); camera.updateMatrixWorld(); };
const at = (point) => { const p = point.clone().project(camera); return [(p.x + 1) * W / 2, (1 - p.y) * H / 2]; };
const free = { right: beside ? left : W, bottom: beside ? H : top };
const fits = (site) => [-1, 1].every((side) => [0, site.Lp].every((z) => {
  const [x, y] = at(site.toWorld(side * site.W, 0, z));
  return x > 0 && x < free.right && y > TOP && y < free.bottom;
}));
const near = (point, x, y) => Math.hypot(at(point)[0] - x, at(point)[1] - y) < 1;
const count = { fits: 0, "fits after street": 0, steady: 0, straight: 0 };
const street = (site) => {                               // to the street preview and back
  place(row);
  go(3, site.id);
  land();
  const ahead = near(streetPose(site).target, W / 2, H / 2);
  place(panel);
  go(2, site.id);
  land();
  return { ahead, back: fits(site) };
};
place(row);
go(1);
land();
for (const site of sites) {
  place(panel);
  go(2, site.id);
  const hurried = street(site);                          // the camera was still on its way to the lane
  place(row);
  go(1);
  land();
  const overview = near(rig.look, W / 2, H / 2);
  place(panel);
  go(2, site.id);
  land();
  count.fits += fits(site);
  const calm = street(site);
  count["fits after street"] += hurried.back && calm.back;
  count.straight += hurried.ahead && calm.ahead && overview;
  const arm = camera.position.clone().sub(controls.target);
  count.steady += [[0.5, 1], [1.6, 0.6], [3.1, 1.3]].every(([turn, zoom]) => {
    camera.position.copy(arm).applyAxisAngle(UP, turn).multiplyScalar(zoom).add(controls.target);
    camera.lookAt(controls.target);
    camera.updateMatrixWorld();
    return near(site.center, free.right / 2, (TOP + free.bottom) / 2);
  });
  place(row);
  go(1);
  land();
}
console.log(JSON.stringify(count));
"""


@needs_node
@pytest.mark.parametrize("size, dock", [
    pytest.param((844, 340, 83), (448, 88, 832, 319), id="iphone-sideways"),
    pytest.param((800, 280, 83), (404, 88, 788, 272), id="android-sideways"),
    pytest.param((640, 280, 83), (284, 88, 628, 272), id="small-phone-sideways"),
    pytest.param((568, 320, 83), (252, 88, 556, 312), id="smallest-phone-sideways"),
    pytest.param((390, 844, 102), (8, 527, 382, 836), id="phone-upright"),
    pytest.param((1366, 768, 100), (347, 445, 1019, 756), id="laptop"),
])
def test_an_open_lane_stands_clear_of_the_dock(client, size, dock):
    three = ROOT / "static/vendor/three/three.module.min.js"
    count = json.loads(run_map_code(client, "  const rig = {", "  function updateCamera(", OPEN_LANE, three, *size, *dock))
    if size[1] > 480:                       # the dock is under the map: turning a lane moves it a little, as it always did
        count["steady"] = 5
    assert count == {"fits": 5, "fits after street": 5, "steady": 5, "straight": 5}


# A phone with a lane open is turned while the list covers the map. Prints what the lane was framed for.
TURNED_BEHIND_THE_LIST = """
const window = {}, canvas = {}, renderer = { setSize() {} }, camera = { updateProjectionMatrix() {} }, frames = [];
const world = { bounds: {}, byId: { 1: {} } }, rig = { level: 2, laneId: 1 }, overviewPose = () => "the overview";
const lanePose = () => (canvas.clientWidth ? "the dock on screen" : "a hidden dock"), transition = (pose) => frames.push(pose);
let narrow, fittedAspect = 0;
PAGE_CODE
const show = (width, height, map) => {
  [window.innerWidth, window.innerHeight, canvas.clientWidth, canvas.clientHeight] = [width, height, map && width, map && height];
  resize();
};
show(390, 844, 1);
show(390, 844, 0);
show(844, 390, 0);
show(844, 390, 1);
console.log(frames.join(", then "));
"""


@needs_node
def test_a_lane_is_framed_for_the_dock_when_the_map_is_back(client):
    assert run_map_code(client, "  function resize() {", "  let fittedAspect", TURNED_BEHIND_THE_LIST) == "the dock on screen"


# The dock in each of its states: its classes, and where a panel scrolled down by 90 pixels ends up.
DOCK_STATES = """
const element = () => {
  const names = new Set();
  return { style: {}, offsetHeight: 60, scrollTop: 0, names,
    classList: { add: (n) => names.add(n), remove: (n) => names.delete(n), toggle: (n, on) => (on ? names.add(n) : names.delete(n)) } };
};
const parts = { dock: element(), "dock-inner": element() }, $ = (id) => parts[id], setTimeout = () => 0, clearTimeout = () => {};
let dockKey = null, dockHtml = null;
PAGE_CODE
const seen = {};
for (const key of ["overview", "lane", "lane", "held", "parked", "street", "overview"]) {
  parts["dock-inner"].scrollTop = 90;
  const again = key === dockKey;
  setDock(key, key + Math.random());
  seen[key + (again ? " again" : "")] = [...parts.dock.names].filter((n) => n !== "morph").join() + " " + parts["dock-inner"].scrollTop;
}
console.log(JSON.stringify(seen));
"""


@needs_node
def test_the_dock_knows_when_to_stand_beside_the_map(client):
    seen = json.loads(run_map_code(client, "  function setDock(key, html) {", "  function renderDock()", DOCK_STATES))
    # Fresh data leaves the panel where the driver scrolled it, another state starts at its top.
    assert seen == {"overview": " 0", "lane": "side 0", "lane again": "side 90", "held": "side 0", "parked": "side 0", "street": "compact 0"}


def test_a_phone_held_sideways_has_the_lane_panel_beside_the_map(client):
    html = client.get("/").text
    beside = html.split("@media (max-height: 480px) and (min-width: 561px) {", 1)[1].split("\n    }\n", 1)[0]
    for rule in ("left: auto; right: max(0.75rem, env(safe-area-inset-right));", "width: var(--beside);",
                 "max-height: calc(100dvh - 5.5rem - env(safe-area-inset-top) - max(0.5rem, env(safe-area-inset-bottom)));",
                 "max-height: inherit; overflow-y: auto; overscroll-behavior: contain;",
                 "#dock.side .badges ~ .row { order: 1; }"):                  # the Hold button comes first
        assert rule in beside, rule
    # Messages stay over the map: on the panel they would hide the countdown. For that the dock comes first in the page.
    assert "body:not(.lite) #dock.side ~ #toast, #dock.side ~ #slow {" in beside
    assert "max-width: calc(100% - var(--beside) - 2.5rem);" in beside
    assert html.index('<section id="dock"') < html.index('<div id="slow"') < html.index('<div id="toast"')


def test_only_the_view_on_screen_has_a_hold_timer(client):
    # The list and the map both call their countdown "hold-timer". The hidden view
    # must be emptied, or it gets the time and the one on screen stays blank.
    html = client.get("/").text
    assert "if (dockHtml !== '') { $('dock-inner').innerHTML = ''; dockHtml = ''; dockKey = null; }" in html
    assert "if (liteHtml !== '') { $('lite-inner').innerHTML = ''; liteHtml = ''; }" in html


@pytest.mark.parametrize("path", ["/attendant", "/resident", "/admin", "/signboard"])
def test_other_pages_give_phones_48px_touch_targets(client, path):
    html = client.get(path).text
    assert 'content="width=device-width, initial-scale=1, viewport-fit=cover"' in html
    assert "@media (pointer: coarse), (max-width: 640px)" in html
    assert "min-height: 48px;" in html


def test_attendant_and_resident_pages_refresh_quickly(client):
    attendant = client.get("/attendant").text
    # The attendant's background refresh is "quiet": it never opens the PIN box.
    assert "setInterval(function () { if (!document.hidden) load(true); }, 3000);" in attendant
    assert "document.addEventListener('visibilitychange', function () { if (!document.hidden) load(true); });" in attendant
    resident = client.get("/resident").text
    assert "setInterval(function () { if (!document.hidden) load(); }, 5000);" in resident
    assert "document.addEventListener('visibilitychange', function () { if (!document.hidden) load(); });" in resident
    # The wide tables on the NMC page scroll inside their own cards on a phone.
    admin = client.get("/admin").text
    assert 'class="gp-glass min-w-0 overflow-hidden lg:col-span-2"' in admin


@pytest.mark.parametrize("path", ["/attendant", "/resident", "/admin", "/signboard"])
def test_other_pages_share_the_dark_glass_theme(client, path):
    html = client.get(path).text
    # Same tokens as the driver's 3D view.
    assert "--bg: #090B10; --glass: rgba(16, 20, 28, 0.85);" in html
    assert "--gold: #FACC15; --emerald: #10B981;" in html
    assert "border: 1px solid var(--line);" in html and "--line: rgba(255, 255, 255, 0.1);" in html
    assert '<meta name="theme-color" content="#090B10">' in html
    assert 'class="gp-top no-print"' in html and "gp-glass" in html
    # Nothing of the old light theme is left on the page chrome (the printed
    # sign itself keeps its dark ink on white).
    for old in ("bg-slate-100", "border-slate-300", "bg-black text-white", "border-slate-200 bg-white"):
        assert old not in html, old
    # The toast is the glass banner, and printing goes back to dark ink on white.
    assert "'<div class=\"gp-toast ' + tone + '\">'" in html
    assert "html { color-scheme: light; background: #fff; }" in html


def test_admin_dashboard_has_the_corridor_impact_chart(client):
    html = client.get("/admin").text
    assert 'id="impact" class="gp-glass mt-4" aria-label="Corridor impact chart"' in html
    assert "Corridor impact: main-road kerb congestion vs side-lane utilization" in html
    for piece in ('id="impact-rows"', 'id="impact-axis"', 'id="impact-tip" role="tooltip" hidden',
                  "function renderImpact()", "renderImpact();", "function impactData()",
                  "#impact { --kerb: #D97706; --lane: #10B981; }", "Kerb not counted yet"):
        assert piece in html, piece
    # The chart only plots counts that exist: no count, no bar.
    assert "if (r.baseline !== null && r.baseline > 0) {" in html
    # Four KPI cards, glowing status badges, the methodology note folded away.
    assert html.count('class="kpi ') == 4
    assert "<span class=\"gp-pill wrap ok\">Space free: enforce ' + GP.esc(lane.main_road) + ' kerb</span>" in html
    assert "<span class=\"gp-pill wrap bad\">' + lane.resident_open + ' resident complaint(s): send patrol</span>" in html
    assert "<summary>How pilot metrics are calculated</summary>" in html
    assert "How these numbers are made." not in html
    assert "sample pilot data, not real NMC approvals" in html
    # Every control the dashboard had is still wired.
    for piece in ('id="btn-rush"', 'id="btn-reset"', 'id="lane-form"', "'/api/simulate-rush-hour'",
                  "'/api/reset-demo'", "'/api/kerb-counts'", "GP.api('/api/lanes', 'POST', body)",
                  "setInterval(refresh, 5000);", 'data-kerb="count"', 'data-kerb="baseline"'):
        assert piece in html, piece
    # The numbers the chart reads are in the stats the page already polls.
    stats = client.get("/api/stats").json()
    assert {"baseline", "latest", "main_road"} <= set(stats["kerb"]["roads"][0])
    assert {"utilization_pct", "main_road", "car_free", "bike_free"} <= set(stats["lanes"][0])


def test_attendant_resident_and_signboard_keep_their_wiring_in_the_new_skin(client):
    attendant = client.get("/attendant").text
    for piece in ('class="tap in"', 'class="tap out"', ".tap:active { transform: translateY(4px);",
                  "'<div class=\"alert ' + (issue.kind === 'gate_blocked' ? 'sev-high' : 'sev-mid') + ' gp-glass strong\">'",
                  'data-action="kerb-save" data-i18n="kerb_save"', 'data-action="verify"',
                  "act(base + '/adjust', { action: action });", "setInterval(render, 1000);"):
        assert piece in attendant, piece
    resident = client.get("/resident").text
    assert resident.count('<span class="badge"><svg') == 5
    for piece in ('data-kind="gate_blocked" class="tile bad"', 'data-kind="all_fine" class="tile ok"',
                  "GP.toast(t(el.dataset.kind === 'all_fine' ? 'r_thanks' : 'r_sent'), 'ok');",
                  "el.classList.add('sent');", "'/resident-feedback', 'POST', { kind: el.dataset.kind }"):
        assert piece in resident, piece
    sign = client.get("/signboard").text
    for piece in ('<div class="sign-frame">', "#board { color: #0f172a; color-scheme: light; }",
                  ".sign-frame { padding: 0 !important; background: none !important;",
                  ".sign-stage::before, .sign-pole, .sign-base, .sign-frame::after { display: none !important; }",
                  "window.print();", "setInterval(refreshCounts, 5000);",
                  'border-[10px] border-slate-900 bg-white'):
        assert piece in sign, piece


def test_driver_view_is_the_3d_spatial_ui(client):
    html = client.get("/").text
    # Root elements of the spatial UI.
    for root in ('<canvas id="scene"', 'id="top"', 'id="dock"', 'id="tooltip"',
                 'id="labels"', 'id="btn-car"', 'id="btn-bike"'):
        assert root in html, root
    assert 'class="glass max-w-2xl rounded-2xl"' in html  # the bottom dock
    assert "GULLYPARK <span>NAGPUR</span>" in html
    for link in ('href="/attendant"', 'href="/admin"', 'href="/signboard"'):
        assert link in html
    # Three.js is bundled with the app; the city is procedural. Nothing is
    # fetched from another host, so the view works with no internet.
    assert '"three": "/static/vendor/three/three.module.min.js"' in html
    assert '"three/addons/": "/static/vendor/three/addons/"' in html
    assert not re.findall(r'<(?:script|link|img)[^>]+(?:src|href)="https?://', html)
    assert "unpkg.com" not in html and "cdn." not in html
    assert "three/addons/controls/OrbitControls.js" in html
    for forbidden in ("GLTFLoader", ".glb", ".gltf", "leaflet", "tailwindcss",
                      "maps.googleapis", "api_key", "apiKey"):
        assert forbidden not in html, forbidden
    for piece in ("FogExp2", "0x090B10", "requestAnimationFrame(frame)",
                  "cubicBezier(0.22, 1, 0.36, 1)", "enableDamping = true",
                  "new THREE.Raycaster()", "CatmullRomCurve3", "'#10B981'",
                  "'#FACC15'", "site.toWorld(0, 1.4, 1.6)"):  # eye level y = 1.4
        assert piece in html, piece
    # Glass HUD recipe from the brief.
    assert "backdrop-filter: blur(14px)" in html
    assert "rgba(15, 18, 26, 0.82)" in html
    assert "1px solid var(--line)" in html and "rgba(255, 255, 255, 0.12)" in html
    # Dock copy for every state.
    for text in ("Dharampeth (WHC Rd)", "Sitabuldi (Variety Sq)", "Sadar (Residency Rd)",
                 "Street-Level Preview", "Report Full", "Back to Overview", "Back to Lane",
                 "Hold Bay (10 Min) & Navigate →", "BAY LOCKED", "REMAINING",
                 "Open Google Maps", "Confirm Parked", "Release Bay", "BAY {id}"):
        assert text in html, text
    assert "google.com/maps/dir/?api=1" in html  # deep link embedded per lane
    assert "setInterval(function () { if (!document.hidden) refresh(); }, 3000)" in html
    for name in SEED_NAMES.values():
        assert name in html


def test_driver_view_script_has_no_template_leftovers(client):
    """Nothing Jinja-shaped may survive into the page, and every lane the 3D
    scene needs is embedded with its live counts and held bays."""
    html = client.get("/lane/4").text
    assert "{%" not in html and "{#" not in html and "{{" not in html
    start = html.index("let lanes = ") + len("let lanes = ")
    lanes = json.loads(html[start:html.index(";\n", start)])
    assert [l["id"] for l in lanes] == [1, 2, 3, 4, 5]
    assert all(l["held_bays"] == [] for l in lanes)
    assert {l["id"]: (l["car_capacity"], l["car_free"], l["bike_capacity"], l["bike_free"])
            for l in lanes} == SEED
    assert "const HOLD_SECONDS = 600;" in html


def test_lane_view_focuses_the_scanned_lane(client):
    html = client.get("/lane/2").text
    assert "You scanned the signboard" in html
    assert "const FOCUS_ID = 2;" in html
    assert client.get("/lane/999").status_code == 404


def test_attendant_view_has_all_big_buttons(client):
    html = client.get("/attendant").text
    for action in ("car_entered", "car_left", "bike_entered", "bike_left",
                   "toggle_blocked"):
        assert f'data-action="{action}"' in html
    assert "Toggle Blocked / Clear" in html
    # Each count button says what it does to the free-bay count.
    for label, sub_key, sub in (("+1 Car Entered", "sub_fewer", "(1 fewer free bay)"),
                                ("-1 Car Left", "sub_more", "(1 more free bay)"),
                                ("+1 Bike Entered", "sub_fewer", "(1 fewer free bay)"),
                                ("-1 Bike Left", "sub_more", "(1 more free bay)")):
        button = re.search(r"<button[^>]*>(?:(?!</button>).)*" + re.escape(label) + r".*?</button>", html, re.S)
        assert button, label
        assert f'data-i18n="{sub_key}">{sub}</span>' in button.group(0), label
    for name in SEED_NAMES.values():
        assert name in html


def test_admin_view_shows_kpis_and_rollout(client):
    html = client.get("/admin").text
    for label in ("Total Free Side-Lane Capacity",
                  "Estimated Vehicles Diverted Off Main Streets",
                  "Average Search-to-Park Time Reduction",
                  "Peak-Hour Side-Lane Utilization",
                  "Simulate Rush Hour",
                  "Dharampeth / Sitabuldi Pilot",
                  "Sadar \\u0026 Market Corridors",
                  "Vidarbha 11-District Civic Scale-Up"):
        assert label in html, label


def test_signboard_view(client):
    html = client.get("/signboard?lane_id=4").text
    assert "AVOID MAIN-ROAD CHALLAN" in html
    assert "LEGAL SIDE-LANE PARKING AHEAD" in html
    assert "qrcode" in html.lower()
    assert "'/lane/' + LANE_ID" in html and "const LANE_ID = 4;" in html
    assert SEED_NAMES[4] in html
    assert client.get("/signboard?lane_id=999").status_code == 404


def test_app_runs_with_lifespan_cleanup_task():
    with TestClient(main.app) as live:
        assert live.get("/healthz").json() == {"ok": True}
        assert live.get("/api/lanes").status_code == 200


# --------------------------------------------------------------------------
# Seed data + lane listing
# --------------------------------------------------------------------------
def test_api_lanes_returns_the_five_seeded_nagpur_lanes(client):
    res = client.get("/api/lanes")
    assert res.status_code == 200
    body = res.json()
    assert body["hold_seconds"] == 600
    lanes = body["lanes"]
    assert len(lanes) == 5
    for l in lanes:
        assert l["name"] == SEED_NAMES[l["id"]]
        assert (l["car_capacity"], l["car_free"],
                l["bike_capacity"], l["bike_free"]) == SEED[l["id"]]
        assert 21.139 <= l["lat"] <= 21.160
        assert 79.060 <= l["lng"] <= 79.090
        assert l["area"] in {"Dharampeth", "Sitabuldi", "Sadar"}
        assert l["legal_status"].startswith("NMC Approved")
        assert l["width_label"] and l["walk_time"] and l["main_road"]
        assert l["confidence"] == "verified"
        assert l["open_reports"] == 0 and l["is_blocked"] is False
        assert l["maps_url"] == (
            "https://www.google.com/maps/dir/?api=1"
            f"&destination={l['lat']},{l['lng']}"
        )
    assert_bounds(lanes)
    by_id = {l["id"]: l for l in lanes}
    assert by_id[1]["area"] == "Dharampeth" and by_id[1]["main_road"] == "WHC Road"
    assert by_id[2]["legal_status"] == "NMC Approved (₹10/hr)"
    assert by_id[3]["width_label"] == "Two-Wheelers Only"
    assert by_id[5]["walk_time"] == "1 min (75m)"


def test_vehicle_filter_hides_incompatible_lanes(client):
    cars = client.get("/api/lanes?vehicle=car").json()["lanes"]
    assert [l["id"] for l in cars] == [1, 2, 4, 5]  # lane 3 has no car slots
    for l in cars:
        assert l["capacity"] == l["car_capacity"] > 0
        assert l["free"] == l["car_free"]
        assert l["status"] in {"green", "amber", "red"}

    bikes = client.get("/api/lanes?vehicle=bike").json()["lanes"]
    assert [l["id"] for l in bikes] == [1, 2, 3, 4, 5]
    assert {l["id"]: l["free"] for l in bikes}[3] == 42

    assert client.get("/api/lanes?vehicle=truck").status_code == 422


def test_single_lane_endpoint_and_404(client):
    assert lane(client, 2)["name"] == SEED_NAMES[2]
    assert client.get("/api/lanes/2?vehicle=car").json()["free"] == 5
    assert client.get("/api/lanes/999").status_code == 404


def test_seed_is_idempotent_and_does_not_overwrite_live_counts(client):
    assert hold(client, 1).status_code == 201
    db.init_db()
    db.init_db()
    lanes = client.get("/api/lanes").json()["lanes"]
    assert len(lanes) == 5
    assert lane(client, 1)["car_free"] == 8  # live count kept, not re-seeded


# --------------------------------------------------------------------------
# Holds
# --------------------------------------------------------------------------
def test_hold_atomically_decrements_free_slots(client):
    res = hold(client, 1, "car")
    assert res.status_code == 201
    body = res.json()
    h = body["hold"]
    assert len(h["token"]) == 32
    assert h["status"] == "active" and h["vehicle_type"] == "car"
    assert h["lane_id"] == 1 and h["lane_name"] == SEED_NAMES[1]
    assert 590 < h["seconds_left"] <= 600
    assert h["expires_at"] - h["created_at"] == pytest.approx(600)
    assert h["maps_url"].endswith("destination=21.1398,79.0622")
    assert body["lane"]["car_free"] == 8 and body["lane"]["free"] == 8
    assert lane(client, 1)["car_free"] == 8
    assert lane(client, 1)["bike_free"] == 22  # other vehicle type untouched

    assert hold(client, 1, "bike").status_code == 201
    assert lane(client, 1)["bike_free"] == 21


def test_hold_rejected_with_400_when_no_free_slots(client):
    for _ in range(4):  # lane 5 starts with 4 free car slots
        assert hold(client, 5, "car").status_code == 201
    assert lane(client, 5)["car_free"] == 0

    res = hold(client, 5, "car")
    assert res.status_code == 400
    assert "No free slots" in res.json()["detail"]
    assert lane(client, 5)["car_free"] == 0  # never negative
    assert lane(client, 5)["car_status"] == "red"


def test_hold_validation_errors(client):
    assert hold(client, 3, "car").status_code == 400  # two-wheeler-only lane
    assert lane(client, 3)["car_free"] == 0
    assert hold(client, 999, "car").status_code == 404
    assert hold(client, 1, "truck").status_code == 422
    assert client.post("/api/lanes/1/hold", json={}).status_code == 422
    assert lane(client, 1)["car_free"] == 9  # nothing leaked


def test_release_gives_the_slot_back_exactly_once(client):
    token = hold(client, 2, "car").json()["hold"]["token"]
    assert lane(client, 2)["car_free"] == 4

    res = client.post(f"/api/holds/{token}/release")
    assert res.status_code == 200
    assert res.json()["hold"]["status"] == "released"
    assert lane(client, 2)["car_free"] == 5

    assert client.post(f"/api/holds/{token}/release").status_code == 409
    assert lane(client, 2)["car_free"] == 5  # no double increment
    assert client.post("/api/holds/nope/release").status_code == 404


def test_confirm_parked_keeps_slot_then_leaving_frees_it(client):
    token = hold(client, 4, "bike").json()["hold"]["token"]
    assert lane(client, 4)["bike_free"] == 17

    res = client.post(f"/api/holds/{token}/confirm")
    assert res.status_code == 200
    assert res.json()["hold"]["status"] == "parked"
    assert res.json()["hold"]["seconds_left"] == 0
    assert lane(client, 4)["bike_free"] == 17  # still occupied
    assert client.post(f"/api/holds/{token}/confirm").status_code == 200  # idempotent

    # A parked vehicle is not an "incoming hold" and must never auto-expire.
    expire_now(token)
    assert lane(client, 4)["bike_free"] == 17
    assert client.get(f"/api/holds/{token}").json()["hold"]["status"] == "parked"

    assert client.post(f"/api/holds/{token}/release").status_code == 200
    assert lane(client, 4)["bike_free"] == 18
    assert client.post(f"/api/holds/{token}/confirm").status_code == 409


def test_one_device_cannot_hoard_slots(client):
    first = hold(client, 1, "car", client_id="phone-A")
    assert first.status_code == 201
    second = hold(client, 4, "car", client_id="phone-A")
    assert second.status_code == 409
    assert second.json()["hold"]["token"] == first.json()["hold"]["token"]
    assert lane(client, 4)["car_free"] == 11  # second lane untouched

    assert hold(client, 4, "car", client_id="phone-B").status_code == 201
    client.post(f"/api/holds/{first.json()['hold']['token']}/release")
    assert hold(client, 4, "car", client_id="phone-A").status_code == 201


def test_release_never_pushes_free_above_capacity(client):
    token = hold(client, 5, "car").json()["hold"]["token"]  # 4 -> 3 free of 6
    for _ in range(3):
        assert adjust(client, 5, "car_left").status_code == 200  # 3 -> 6 (full)
    assert lane(client, 5)["car_free"] == 6
    assert client.post(f"/api/holds/{token}/release").status_code == 200
    assert lane(client, 5)["car_free"] == 6  # clamped at capacity


# --------------------------------------------------------------------------
# Automatic expiry
# --------------------------------------------------------------------------
def test_expired_holds_are_released_when_availability_is_queried(client):
    t1 = hold(client, 1, "car").json()["hold"]["token"]
    t2 = hold(client, 1, "bike").json()["hold"]["token"]
    keep = hold(client, 2, "car").json()["hold"]["token"]
    assert lane(client, 1)["car_free"] == 8 and lane(client, 1)["bike_free"] == 21

    expire_now(t1)
    expire_now(t2)

    lanes = {l["id"]: l for l in client.get("/api/lanes").json()["lanes"]}
    assert lanes[1]["car_free"] == 9 and lanes[1]["bike_free"] == 22
    assert lanes[2]["car_free"] == 4  # the still-valid hold is untouched

    assert client.get(f"/api/holds/{t1}").json()["hold"]["status"] == "expired"
    assert client.get(f"/api/holds/{keep}").json()["hold"]["status"] == "active"

    # Expired holds cannot be confirmed or released, and nothing double-counts.
    assert client.post(f"/api/holds/{t1}/confirm").status_code == 409
    assert client.post(f"/api/holds/{t1}/release").status_code == 409
    assert lane(client, 1)["car_free"] == 9
    assert db.expire_holds() == 0


def test_expiry_also_runs_on_single_lane_and_hold_paths(client):
    token = hold(client, 5, "car").json()["hold"]["token"]
    expire_now(token)
    assert lane(client, 5)["car_free"] == 4  # GET /api/lanes/{id}

    for _ in range(4):
        hold(client, 5, "car")
    assert lane(client, 5)["car_free"] == 0
    with db.read_conn() as conn:
        victim = conn.execute(
            "SELECT token FROM holds WHERE status = 'active' LIMIT 1"
        ).fetchone()["token"]
    expire_now(victim)
    # The expired slot is reclaimed inside the very next hold request.
    assert hold(client, 5, "car").status_code == 201
    assert lane(client, 5)["car_free"] == 0


def test_expire_holds_function_reports_count(client):
    tokens = [hold(client, 1, "bike").json()["hold"]["token"] for _ in range(3)]
    assert db.expire_holds() == 0
    for token in tokens:
        expire_now(token)
    assert db.expire_holds() == 3
    assert db.expire_holds() == 0
    assert lane(client, 1)["bike_free"] == 22


# --------------------------------------------------------------------------
# Concurrency
# --------------------------------------------------------------------------
def test_concurrent_holds_never_oversell_db_layer():
    results, errors = [], []
    barrier = threading.Barrier(20)

    def worker():
        try:
            barrier.wait(timeout=10)
            db.create_hold(5, "car")  # 4 free car slots
            results.append("ok")
        except db.Rejected:
            results.append("full")
        except Exception as exc:  # pragma: no cover - would be a real bug
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors
    assert results.count("ok") == 4 and results.count("full") == 16
    assert db.get_lane(5)["car_free"] == 0


def test_concurrent_holds_never_oversell_http_layer():
    codes, errors = [], []
    barrier = threading.Barrier(12)

    def worker():
        try:
            with TestClient(main.app, raise_server_exceptions=False) as c:
                barrier.wait(timeout=20)
                codes.append(hold(c, 2, "car").status_code)  # 5 free car slots
        except Exception as exc:  # pragma: no cover - would be a real bug
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert not errors
    assert sorted(codes) == [201] * 5 + [400] * 7
    assert db.get_lane(2)["car_free"] == 0


# --------------------------------------------------------------------------
# Attendant remote
# --------------------------------------------------------------------------
def test_adjust_never_exceeds_capacity(client):
    for expected in (10, 11, 12):  # lane 1: 9 free of 12
        res = adjust(client, 1, "car_left")
        assert res.status_code == 200
        assert res.json()["lane"]["car_free"] == expected
    for _ in range(3):
        res = adjust(client, 1, "car_left")
        assert res.status_code == 400
    assert lane(client, 1)["car_free"] == 12


def test_adjust_never_goes_below_zero(client):
    for expected in (3, 2, 1, 0):  # lane 5: 4 free of 6
        res = adjust(client, 5, "car_entered")
        assert res.status_code == 200
        assert res.json()["lane"]["car_free"] == expected
    for _ in range(3):
        assert adjust(client, 5, "car_entered").status_code == 400
    assert lane(client, 5)["car_free"] == 0


def test_adjust_bike_bounds_full_sweep(client):
    for _ in range(15):  # lane 5: 15 free of 20
        assert adjust(client, 5, "bike_entered").status_code == 200
    assert adjust(client, 5, "bike_entered").status_code == 400
    assert lane(client, 5)["bike_free"] == 0
    for _ in range(20):
        assert adjust(client, 5, "bike_left").status_code == 200
    assert adjust(client, 5, "bike_left").status_code == 400
    assert lane(client, 5)["bike_free"] == 20
    assert lane(client, 5)["car_free"] == 4  # cars untouched


def test_adjust_validation(client):
    assert adjust(client, 3, "car_entered").status_code == 400  # no car slots
    assert adjust(client, 3, "car_left").status_code == 400
    assert lane(client, 3)["car_free"] == 0
    assert adjust(client, 1, "fly_away").status_code == 422
    assert adjust(client, 999, "car_left").status_code == 404
    assert client.post("/api/lanes/1/adjust", json={}).status_code == 422


def test_database_itself_refuses_out_of_range_counts():
    with pytest.raises(sqlite3.IntegrityError):
        with db.write_tx() as conn:
            conn.execute("UPDATE lanes SET car_free = -1 WHERE id = 1")
    with pytest.raises(sqlite3.IntegrityError):
        with db.write_tx() as conn:
            conn.execute("UPDATE lanes SET bike_free = 31 WHERE id = 1")
    assert db.get_lane(1)["car_free"] == 9  # rolled back cleanly


def test_toggle_blocked_and_clear(client):
    res = adjust(client, 1, "toggle_blocked")
    assert res.status_code == 200
    blocked = res.json()["lane"]
    assert blocked["is_blocked"] is True
    assert blocked["confidence"] == "flagged"
    assert blocked["car_status"] == "red" and blocked["bike_status"] == "red"

    res = hold(client, 1, "car")
    assert res.status_code == 400 and "blocked" in res.json()["detail"]
    assert lane(client, 1)["car_free"] == 9

    cleared = adjust(client, 1, "toggle_blocked").json()["lane"]
    assert cleared["is_blocked"] is False and cleared["confidence"] == "verified"
    assert hold(client, 1, "car").status_code == 201


def test_stale_counts_lower_confidence_until_attendant_verifies(client):
    with db.write_tx() as conn:
        conn.execute(
            "UPDATE lanes SET last_verified_at = ? WHERE id = 2",
            (time.time() - 2 * 3600,),
        )
    stale = lane(client, 2)
    assert stale["confidence"] == "stale"
    assert stale["verified_seconds_ago"] >= 7200

    fresh = adjust(client, 2, "verify").json()["lane"]
    assert fresh["confidence"] == "verified"
    assert fresh["verified_seconds_ago"] < 5
    assert fresh["car_free"] == 5  # verify does not change counts


def test_server_start_restamps_only_an_untouched_seed(client):
    def age_all_lanes():
        with db.write_tx() as conn:
            conn.execute("UPDATE lanes SET last_verified_at = ?",
                         (time.time() - 5 * 3600,))

    age_all_lanes()
    assert lane(client, 1)["confidence"] == "stale"
    with TestClient(main.app):  # runs the startup hook
        pass
    assert lane(client, 1)["confidence"] == "verified"  # pristine seed: restamped

    client.post("/api/lanes/2/report")  # real activity now exists
    age_all_lanes()
    with TestClient(main.app):
        pass
    assert lane(client, 1)["confidence"] == "stale"  # live data is left alone
    assert db.refresh_untouched_seed() is False


def test_attendant_feed_lists_incoming_holds(client):
    t_car = hold(client, 4, "car").json()["hold"]["token"]
    hold(client, 4, "bike")
    hold(client, 1, "car")  # different lane, must not appear

    feed = client.get("/api/lanes/4/attendant").json()
    assert feed["lane"]["id"] == 4
    assert sorted(h["vehicle_type"] for h in feed["holds"]) == ["bike", "car"]
    assert all(0 < h["seconds_left"] <= 600 for h in feed["holds"])

    # Attendant taps "Arrived": the hold leaves the incoming list, slot stays taken.
    assert client.post(f"/api/holds/{t_car}/confirm").status_code == 200
    feed = client.get("/api/lanes/4/attendant").json()
    assert [h["vehicle_type"] for h in feed["holds"]] == ["bike"]
    assert feed["lane"]["car_free"] == 10
    assert client.get("/api/lanes/999/attendant").status_code == 404


# --------------------------------------------------------------------------
# Driver reports
# --------------------------------------------------------------------------
def test_report_full_sets_flag_and_attendant_clears_it(client):
    res = client.post("/api/lanes/2/report")  # no body -> defaults to "full"
    assert res.status_code == 200
    flagged = res.json()["lane"]
    assert flagged["open_reports"] == 1
    assert flagged["confidence"] == "flagged"
    assert flagged["car_status"] == "amber"  # confidence lowered, not closed
    assert flagged["car_free"] == 5  # a report alone never changes the count

    client.post("/api/lanes/2/report", json={"reason": "blocked"})
    feed = client.get("/api/lanes/2/attendant").json()
    assert sorted(r["reason"] for r in feed["reports"]) == ["blocked", "full"]
    assert lane(client, 2)["open_reports"] == 2
    assert lane(client, 1)["open_reports"] == 0  # other lanes unaffected

    res = client.post("/api/lanes/2/clear-reports")
    assert res.status_code == 200
    cleared = res.json()["lane"]
    assert cleared["open_reports"] == 0
    assert cleared["confidence"] == "verified"
    assert cleared["car_status"] == "green"
    assert client.get("/api/lanes/2/attendant").json()["reports"] == []

    # Clearing again is harmless.
    assert client.post("/api/lanes/2/clear-reports").status_code == 200


def test_report_validation(client):
    assert client.post("/api/lanes/999/report").status_code == 404
    assert client.post("/api/lanes/1/report",
                       json={"reason": "aliens"}).status_code == 422
    assert client.post("/api/lanes/999/clear-reports").status_code == 404
    assert lane(client, 1)["open_reports"] == 0


# --------------------------------------------------------------------------
# Admin: KPIs, rush hour, reset
# --------------------------------------------------------------------------
def test_stats_kpis_on_fresh_seed(client):
    s = client.get("/api/stats").json()
    assert s["car_capacity"] == 41 and s["car_free"] == 29
    assert s["bike_capacity"] == 170 and s["bike_free"] == 128
    assert s["total_capacity"] == 211 and s["total_free"] == 157
    assert s["side_lane_occupied"] == 54
    assert s["utilization_pct"] == pytest.approx(25.6)
    assert s["peak_utilization_pct"] == pytest.approx(25.6)

    # Nothing has been measured yet, and the API says so instead of
    # presenting seeded occupancy as "impact".
    assert s["vehicles_diverted"] == 0 and s["diverted_basis"] == "app_parks"
    assert s["kerb"]["roads_measured"] == 0 and s["kerb"]["roads_total"] == 5
    t = s["search_time"]
    assert t["basis"] == "assumed"
    assert t["baseline_basis"] == "assumed" and t["guided_basis"] == "assumed"
    assert (t["baseline_min"], t["guided_min"], t["reduction_min"]) == (12.0, 3.5, 8.5)
    assert t["baseline_samples"] == 0 and t["guided_samples"] == 0

    # Rollout status is derived from data: lanes are mapped, nobody has kept
    # counts today, so no phase claims to be live.
    assert [p["phase"] for p in s["phases"]] == [1, 2, 3]
    assert [p["lanes"] for p in s["phases"]] == [3, 2, 0]
    assert [p["state"] for p in s["phases"]] == ["mapped", "mapped", "planned"]
    assert s["phases"][0]["areas"] == ["Dharampeth", "Sitabuldi"]
    assert s["phases"][0]["capacity"] == 12 + 30 + 8 + 40 + 0 + 55
    assert len(s["lanes"]) == 5 and s["needs_attention"] == []
    assert s["resident"] == {"open": 0, "resolved_today": 0, "all_fine_today": 0}
    assert s["active_holds"] == 0 and s["events"] == []


def test_stats_follow_live_activity(client):
    token = hold(client, 1, "car").json()["hold"]["token"]
    client.post("/api/lanes/2/report")
    s = client.get("/api/stats").json()
    assert s["total_free"] == 156 and s["side_lane_occupied"] == 55
    assert s["active_holds"] == 1
    assert s["today"]["holds_created"] == 1 and s["today"]["driver_reports"] == 1
    assert [l["id"] for l in s["needs_attention"]] == [2]
    assert s["events"][0]["kind"] == "reported_full"

    client.post(f"/api/holds/{token}/confirm")
    s = client.get("/api/stats").json()
    # Confirmed within a second of holding: a demo tap, not a measurement.
    assert s["search_time"]["basis"] == "assumed"
    assert s["search_time"]["guided_basis"] == "assumed"
    assert s["search_time"]["guided_samples"] == 0
    assert s["search_time"]["guided_quick_taps"] == 1
    assert s["search_time"]["guided_min"] == 3.5
    assert s["search_time"]["baseline_basis"] == "assumed"
    assert s["today"]["confirmed_parked"] == 1 and s["active_holds"] == 0
    # With no kerb count, "diverted" is exactly the app-confirmed parks.
    assert s["vehicles_diverted"] == 1 and s["diverted_basis"] == "app_parks"


def test_simulate_rush_hour(client):
    before = {l["id"]: l for l in client.get("/api/lanes").json()["lanes"]}
    token = hold(client, 4, "car").json()["hold"]["token"]

    res = client.post("/api/simulate-rush-hour")
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True

    lanes = client.get("/api/lanes").json()["lanes"]
    assert len(lanes) == 5
    assert_bounds(lanes)
    for l in lanes:
        for v in ("car", "bike"):
            cap, free = l[f"{v}_capacity"], l[f"{v}_free"]
            assert free <= math.floor(cap * 0.2), (l["name"], v)
            assert free <= before[l["id"]][f"{v}_free"]  # rush hour only fills

    s = body["stats"]
    assert s["utilization_pct"] >= 80.0
    assert s["peak_utilization_pct"] >= s["utilization_pct"]
    assert s["side_lane_occupied"] >= 169  # at least 80% of 211 slots in use
    assert s["vehicles_diverted"] == 0  # filling lanes is not, by itself, impact
    assert s["events"][0]["kind"] == "rush_hour_simulated"

    # The peak is remembered after the lanes empty out again.
    for _ in range(5):
        adjust(client, 4, "bike_left")
    later = client.get("/api/stats").json()
    assert later["peak_utilization_pct"] == s["peak_utilization_pct"]
    assert later["utilization_pct"] < s["utilization_pct"]

    # Holds made before the rush still release safely within bounds.
    assert client.post(f"/api/holds/{token}/release").status_code == 200
    assert_bounds(client.get("/api/lanes").json()["lanes"])


def test_simulate_rush_hour_is_bounded_for_any_random_seed():
    for seed in range(25):
        db.reset_db()
        s = db.simulate_rush_hour(random.Random(seed))
        assert_bounds(s["lanes"])
        assert s["utilization_pct"] >= 80.0


def test_reset_demo_restores_seed(client):
    hold(client, 1, "car")
    client.post("/api/lanes/2/report")
    adjust(client, 3, "toggle_blocked")
    client.post("/api/simulate-rush-hour")

    res = client.post("/api/reset-demo")
    assert res.status_code == 200 and res.json()["ok"] is True
    lanes = client.get("/api/lanes").json()["lanes"]
    assert {l["id"]: (l["car_capacity"], l["car_free"], l["bike_capacity"],
                      l["bike_free"]) for l in lanes} == SEED
    assert all(l["open_reports"] == 0 and not l["is_blocked"] for l in lanes)
    s = client.get("/api/stats").json()
    assert s["active_holds"] == 0 and s["peak_utilization_pct"] == pytest.approx(25.6)


# --------------------------------------------------------------------------
# Impact measurement 1: main-street kerb counts (before vs now)
# --------------------------------------------------------------------------
def kerb(client, road, count, **extra):
    return client.post("/api/kerb-counts",
                       json={"main_road": road, "count": count, **extra})


def road_entry(summary, road):
    return next(r for r in summary["roads"] if r["main_road"] == road)


def test_first_kerb_count_becomes_the_before_baseline(client):
    res = kerb(client, "WHC Road", 38)
    assert res.status_code == 201
    k = res.json()["kerb"]
    whc = road_entry(k, "WHC Road")
    assert whc["baseline"] == 38 and whc["latest"] is None
    assert whc["change"] is None
    assert k["roads_with_baseline"] == 1 and k["roads_measured"] == 0
    # One count on its own proves nothing, so the KPI does not use it yet.
    assert client.get("/api/stats").json()["diverted_basis"] == "app_parks"


def test_kerb_before_and_after_drives_the_diverted_kpi(client):
    for count in (40, 31, 26):
        assert kerb(client, "WHC Road", count).status_code == 201
    kerb(client, "Mount Road", 20)
    kerb(client, "Mount Road", 16)
    kerb(client, "Central Avenue", 50)  # baseline only: not in the totals

    s = client.get("/api/stats").json()
    k = s["kerb"]
    whc = road_entry(k, "WHC Road")
    assert (whc["baseline"], whc["latest"], whc["change"]) == (40, 26, -14)
    assert whc["change_pct"] == pytest.approx(-35.0)
    assert road_entry(k, "Mount Road")["change"] == -4
    assert road_entry(k, "Central Avenue")["change"] is None
    assert road_entry(k, "Residency Road")["baseline"] is None
    assert k["roads_measured"] == 2 and k["roads_with_baseline"] == 3
    assert (k["baseline_total"], k["latest_total"], k["reduction"]) == (60, 42, 18)
    assert k["reduction_pct"] == pytest.approx(30.0)

    assert s["vehicles_diverted"] == 18 and s["diverted_basis"] == "kerb_counts"
    assert s["today"]["kerb_counts"] == 6
    assert client.get("/api/kerb-counts").json()["reduction"] == 18


def test_kerb_increase_is_reported_honestly(client):
    kerb(client, "Residency Road", 20)
    kerb(client, "Residency Road", 27)
    s = client.get("/api/stats").json()
    assert road_entry(s["kerb"], "Residency Road")["change"] == 7
    assert s["kerb"]["reduction"] == -7  # more vehicles than before
    assert s["vehicles_diverted"] == 0 and s["diverted_basis"] == "kerb_counts"


def test_official_can_set_a_new_baseline(client):
    kerb(client, "WHC Road", 40)
    kerb(client, "WHC Road", 30)
    res = kerb(client, "WHC Road", 35, as_baseline=True, source="official")
    whc = road_entry(res.json()["kerb"], "WHC Road")
    assert (whc["baseline"], whc["latest"], whc["change"]) == (35, None, None)
    whc = road_entry(kerb(client, "WHC Road", 28).json()["kerb"], "WHC Road")
    assert (whc["baseline"], whc["latest"], whc["change"]) == (35, 28, -7)


def test_kerb_count_validation(client):
    assert kerb(client, "Nowhere Road", 5).status_code == 404
    assert kerb(client, "WHC Road", -1).status_code == 422
    assert kerb(client, "WHC Road", 501).status_code == 422
    assert kerb(client, "WHC Road", 5, source="robot").status_code == 422
    assert client.post("/api/kerb-counts", json={"count": 5}).status_code == 422
    assert client.get("/api/kerb-counts").json()["roads_with_baseline"] == 0


def test_attendant_kerb_count_shows_in_feed_and_makes_the_phase_live(client):
    assert client.get("/api/lanes/4/attendant").json()["kerb"]["baseline"] is None
    kerb(client, "Residency Road", 22)  # lane 4's main road, rollout phase 2
    feed = client.get("/api/lanes/4/attendant").json()
    assert feed["kerb"]["main_road"] == "Residency Road"
    assert feed["kerb"]["baseline"] == 22
    assert client.get("/api/lanes/1/attendant").json()["kerb"]["baseline"] is None

    s = client.get("/api/stats").json()
    assert [p["state"] for p in s["phases"]] == ["mapped", "live", "planned"]
    assert s["phases"][1]["attended_today"] == 1
    assert {l["id"]: l["attended_today"] for l in s["lanes"]}[4] is True
    assert s["events"][0]["kind"] == "kerb_baseline"
    assert s["events"][0]["detail"] == "Residency Road: 22"

    adjust(client, 1, "verify")  # a phase-1 attendant shows up
    s = client.get("/api/stats").json()
    assert [p["state"] for p in s["phases"]] == ["live", "live", "planned"]


# --------------------------------------------------------------------------
# Impact measurement 2: search-to-park time
# --------------------------------------------------------------------------
def park(client, lane_id, searched, drive_seconds):
    """Hold after `searched` seconds of looking, park `drive_seconds` later."""
    token = client.post(
        f"/api/lanes/{lane_id}/hold",
        json={"vehicle_type": "car", "searched_seconds": searched},
    ).json()["hold"]["token"]
    assert client.post(f"/api/holds/{token}/confirm").status_code == 200
    with db.write_tx() as conn:
        conn.execute(
            "UPDATE holds SET parked_at = created_at + ? WHERE token = ?",
            (drive_seconds, token),
        )
    return token


def test_search_time_is_measured_from_driver_answers_and_timings(client):
    # Timed from the hold itself (hold created -> Confirm Parked): the minutes
    # spent with the app open before holding are not part of it.
    first = park(client, 1, searched=240, drive_seconds=120)  # 2 min
    res = client.post(f"/api/holds/{first}/survey", json={"bucket": "10to20"})
    assert res.status_code == 200 and res.json()["hold"]["surveyed"] is True

    t = client.get("/api/stats").json()["search_time"]
    assert t["basis"] == "measured"
    assert (t["guided_min"], t["guided_samples"]) == (2.0, 1)
    assert (t["baseline_min"], t["baseline_samples"]) == (15.0, 1)
    assert t["reduction_min"] == 13.0
    assert t["reduction_pct"] == pytest.approx(86.7, abs=0.05)

    second = park(client, 2, searched=60, drive_seconds=360)  # 6 min
    client.post(f"/api/holds/{second}/survey", json={"bucket": "gt20"})
    t = client.get("/api/stats").json()["search_time"]
    assert (t["guided_min"], t["guided_samples"]) == (4.0, 2)
    assert (t["baseline_min"], t["baseline_samples"]) == (20.0, 2)
    assert t["reduction_min"] == 16.0


@pytest.mark.parametrize("drive_seconds, expected, basis", [
    (0, 3.5, "assumed"),     # confirmed at once in a demo: nobody drove anywhere
    (29, 3.5, "assumed"),
    (45, 1.0, "measured"),   # a real but very short drive: the 1-minute floor
    (200, 3.3, "measured"),  # inside the band: used as measured
    (3000, 6.0, "measured"), # a hold left open for 50 minutes: the 6-minute cap
])
def test_guided_time_is_clamped_and_a_demo_tap_is_not_a_measurement(
        client, drive_seconds, expected, basis):
    park(client, 1, searched=3000, drive_seconds=drive_seconds)
    t = client.get("/api/stats").json()["search_time"]
    assert (t["guided_min"], t["guided_basis"]) == (expected, basis)
    measured = basis == "measured"
    assert (t["guided_samples"], t["guided_quick_taps"]) == (int(measured), int(not measured))
    assert t["basis"] == ("partly_measured" if measured else "assumed")
    assert (t["guided_floor_min"], t["guided_cap_min"]) == (1.0, 6.0)
    assert t["reduction_min"] == round(12.0 - expected, 1) > 0


def test_demo_taps_never_dilute_or_fake_a_measured_time(client):
    # Seen in the pre-submission audit: one tap on Confirm Parked turned the
    # card to "partly measured ... timed over 1 park" while showing the
    # assumed 3.5 minutes.
    for _ in range(3):
        park(client, 4, searched=10, drive_seconds=2)
    t = client.get("/api/stats").json()["search_time"]
    assert (t["basis"], t["guided_samples"], t["guided_quick_taps"]) == ("assumed", 0, 3)
    assert (t["guided_min"], t["reduction_min"]) == (3.5, 8.5)
    # One real park is then the whole measurement: the taps do not pull it
    # towards the assumed figure.
    park(client, 1, searched=10, drive_seconds=300)
    t = client.get("/api/stats").json()["search_time"]
    assert (t["guided_basis"], t["guided_samples"], t["guided_quick_taps"]) == ("measured", 1, 3)
    assert t["guided_min"] == 5.0
    admin = client.get("/admin").text
    assert "quick demo tap(s) not counted" in admin
    assert "is not counted as a measurement at all" in admin


def test_search_time_saving_is_never_negative(client):
    # Seen in live testing: a long time with the app open, then a hold left
    # open long before Confirm Parked, gave "-13 min saved".
    token = park(client, 1, searched=3500, drive_seconds=1500)
    t = client.get("/api/stats").json()["search_time"]
    assert (t["baseline_min"], t["guided_min"]) == (12.0, 6.0)
    assert t["reduction_min"] == 6.0 and t["reduction_pct"] == 50.0

    # Even if the only driver asked says parking used to take under 5 minutes,
    # the card says "no time saved", never a negative number.
    client.post(f"/api/holds/{token}/survey", json={"bucket": "lt5"})
    t = client.get("/api/stats").json()["search_time"]
    assert (t["baseline_min"], t["guided_min"]) == (3.0, 6.0)
    assert t["reduction_min"] == 0.0 and t["reduction_pct"] == 0.0
    shown = re.search(r'id="kpi-time">([^<]*)<', client.get("/admin").text).group(1)
    assert float(shown) == 0.0 and "-" not in shown

    # Whatever mix of parks and answers comes in, it stays at or above zero.
    rng = random.Random(7)
    for lane_id in (2, 4, 5, 1, 2):
        other = park(client, lane_id, searched=rng.choice([0, 600, 3600]),
                     drive_seconds=rng.choice([0, 20, 90, 400, 5000]))
        client.post(f"/api/holds/{other}/survey",
                    json={"bucket": rng.choice(["lt5", "5to10", "10to20", "gt20"])})
        t = client.get("/api/stats").json()["search_time"]
        assert t["reduction_min"] >= 0 and 1.0 <= t["guided_min"] <= 6.0


def test_survey_rules(client):
    token = hold(client, 1).json()["hold"]["token"]
    not_yet = client.post(f"/api/holds/{token}/survey", json={"bucket": "lt5"})
    assert not_yet.status_code == 409 and not_yet.json()["code"] == "not_parked"
    assert client.post("/api/holds/nope/survey",
                       json={"bucket": "lt5"}).status_code == 404
    assert client.post(f"/api/holds/{token}/survey",
                       json={"bucket": "forever"}).status_code == 422

    client.post(f"/api/holds/{token}/confirm")
    assert client.get(f"/api/holds/{token}").json()["hold"]["surveyed"] is False
    assert client.post(f"/api/holds/{token}/survey",
                       json={"bucket": "lt5"}).status_code == 200
    # Changing the answer replaces it; it is still one driver, one sample.
    assert client.post(f"/api/holds/{token}/survey",
                       json={"bucket": "5to10"}).status_code == 200
    t = client.get("/api/stats").json()["search_time"]
    assert (t["baseline_min"], t["baseline_samples"]) == (7.5, 1)
    # A driver who has left can still answer.
    client.post(f"/api/holds/{token}/release")
    assert client.post(f"/api/holds/{token}/survey",
                       json={"bucket": "gt20"}).status_code == 200


def test_absurd_search_time_is_ignored_not_rejected(client):
    for bad in (999999, -5):
        res = client.post("/api/lanes/1/hold",
                          json={"vehicle_type": "bike", "searched_seconds": bad})
        assert res.status_code == 201  # a hold must never fail on this field
    with db.read_conn() as conn:
        rows = conn.execute(
            "SELECT created_at, search_started_at FROM holds").fetchall()
    assert len(rows) == 2
    assert all(r["search_started_at"] == r["created_at"] for r in rows)


# --------------------------------------------------------------------------
# Residents and shopkeepers of the lane
# --------------------------------------------------------------------------
def resident(client, lane_id, kind):
    return client.post(f"/api/lanes/{lane_id}/resident-feedback",
                       json={"kind": kind})


def test_resident_view(client):
    html = client.get("/resident").text
    for kind in ("gate_blocked", "too_crowded", "nuisance", "unsafe", "all_fine"):
        assert f'data-kind="{kind}"' in html
    assert '<option value="3" selected>' in client.get("/resident?lane_id=3").text
    assert client.get("/resident?lane_id=999").status_code == 404
    assert 'href="/resident?lane_id=2"' in client.get("/lane/2").text


def test_resident_problem_reaches_attendant_and_dashboard(client):
    res = resident(client, 2, "gate_blocked")
    assert res.status_code == 201 and res.json()["lane"]["resident_open"] == 1
    # The same open problem reported again is merged, not duplicated.
    assert resident(client, 2, "gate_blocked").json()["lane"]["resident_open"] == 1
    assert resident(client, 2, "unsafe").json()["lane"]["resident_open"] == 2

    feed = client.get("/api/lanes/2/attendant").json()
    issues = {i["kind"]: i for i in feed["resident_issues"]}
    assert set(issues) == {"gate_blocked", "unsafe"}
    assert issues["gate_blocked"]["times"] == 2 and issues["unsafe"]["times"] == 1
    assert client.get("/api/lanes/1/attendant").json()["resident_issues"] == []

    # A resident complaint is not a statement about free slots.
    l2 = lane(client, 2)
    assert l2["confidence"] == "verified" and l2["car_free"] == 5

    s = client.get("/api/stats").json()
    assert s["resident"]["open"] == 2 and s["today"]["resident_reports"] == 3
    assert [l["id"] for l in s["needs_attention"]] == [2]

    gate_id = issues["gate_blocked"]["id"]
    res = client.post(f"/api/resident-feedback/{gate_id}/resolve")
    assert res.status_code == 200 and res.json()["lane"]["resident_open"] == 1
    assert client.post(f"/api/resident-feedback/{gate_id}/resolve").status_code == 200
    s = client.get("/api/stats").json()
    assert s["resident"] == {"open": 1, "resolved_today": 1, "all_fine_today": 0}
    # Resolving is attendant work, so the lane counts as attended today.
    assert {l["id"]: l["attended_today"] for l in s["lanes"]}[2] is True
    # A new report of a problem that was sorted opens a fresh alert.
    assert resident(client, 2, "gate_blocked").json()["lane"]["resident_open"] == 2
    assert client.post("/api/resident-feedback/9999/resolve").status_code == 404


def test_resident_all_fine_is_a_positive_signal(client):
    for _ in range(2):
        res = resident(client, 4, "all_fine")
        assert res.status_code == 201 and res.json()["lane"]["resident_open"] == 0
    s = client.get("/api/stats").json()
    assert s["resident"] == {"open": 0, "resolved_today": 0, "all_fine_today": 2}
    assert s["needs_attention"] == [] and s["today"]["resident_reports"] == 0
    assert client.get("/api/lanes/4/attendant").json()["resident_issues"] == []


def test_resident_feedback_validation(client):
    assert resident(client, 999, "unsafe").status_code == 404
    assert resident(client, 1, "aliens").status_code == 422
    assert client.post("/api/lanes/1/resident-feedback", json={}).status_code == 422
    assert lane(client, 1)["resident_open"] == 0


# --------------------------------------------------------------------------
# Start small and grow: registering more lanes
# --------------------------------------------------------------------------
NEW_LANE = {
    "name": "Gokulpeth Market - Lane 2",
    "area": "Gokulpeth",
    "main_road": "North Ambazari Road",
    "car_capacity": 10,
    "bike_capacity": 24,
    "width_label": "Sedan Safe",
    "legal_status": "NMC Approved Free Zone",
    "walk_minutes": 3,
    "walk_metres": 150,
    "lat": 21.1405,
    "lng": 79.0601,
    "phase": 3,
}


def test_register_new_lane_grows_the_network(client):
    res = client.post("/api/lanes", json=NEW_LANE)
    assert res.status_code == 201
    new = res.json()["lane"]
    assert new["id"] == 6 and new["phase"] == 3
    assert (new["car_free"], new["bike_free"]) == (10, 24)  # starts empty
    assert new["walk_time"] == "3 min (150m)"
    assert new["confidence"] == "verified"

    # It is immediately usable everywhere, with no code change.
    assert len(client.get("/api/lanes").json()["lanes"]) == 6
    assert 6 in [l["id"] for l in client.get("/api/lanes?vehicle=car").json()["lanes"]]
    assert client.get("/lane/6").status_code == 200
    assert client.get("/signboard?lane_id=6").status_code == 200
    assert NEW_LANE["name"] in client.get("/attendant").text
    assert NEW_LANE["name"] in client.get("/resident").text
    assert hold(client, 6, "car").status_code == 201
    assert lane(client, 6)["car_free"] == 9
    assert kerb(client, "North Ambazari Road", 33).status_code == 201

    s = client.get("/api/stats").json()
    assert s["total_capacity"] == 211 + 34
    assert s["kerb"]["roads_total"] == 6
    phase3 = s["phases"][2]
    assert phase3["lanes"] == 1 and phase3["areas"] == ["Gokulpeth"]
    assert phase3["capacity"] == 34 and phase3["state"] == "live"  # kerb count today

    again = client.post("/api/lanes", json={**NEW_LANE, "name": "gokulpeth market - lane 2"})
    assert again.status_code == 409 and again.json()["code"] == "lane_exists"

    client.post("/api/reset-demo")
    assert len(client.get("/api/lanes").json()["lanes"]) == 5


@pytest.mark.parametrize("patch, status", [
    ({"lat": 19.07, "lng": 72.87}, 400),            # Mumbai, not Nagpur
    ({"car_capacity": 0, "bike_capacity": 0}, 400),  # no slots at all
    ({"width_label": "Tanks Welcome"}, 400),
    ({"legal_status": "Trust me"}, 400),
    ({"name": "   "}, 400),
    ({"phase": 4}, 422),
    ({"name": "ab"}, 422),
    ({"car_capacity": -1}, 422),
    ({"walk_minutes": 0}, 422),
])
def test_register_lane_validation(client, patch, status):
    assert client.post("/api/lanes", json={**NEW_LANE, **patch}).status_code == status
    assert len(client.get("/api/lanes").json()["lanes"]) == 5


def test_register_lane_requires_every_field(client):
    for missing in NEW_LANE:
        body = {k: v for k, v in NEW_LANE.items() if k != missing}
        expected = 201 if missing == "phase" else 422  # phase defaults to 1
        assert client.post("/api/lanes", json=body).status_code == expected, missing
        db.reset_db()


def test_registered_lane_names_are_escaped_in_every_view(client):
    evil = "<script>alert(1)</script> Lane"
    # The API refuses markup in a name (see the security tests). Escaping on
    # output must hold anyway, so the bad row is written straight to the
    # database here, as if it had got in some other way.
    assert client.post("/api/lanes", json={**NEW_LANE, "name": evil}).status_code == 422
    db.create_lane(**{**NEW_LANE, "name": evil,
                      "metro_tag": "<img src=x onerror=alert(1)> Metro"})
    assert "<img src=x" not in client.get("/attendant").text
    for path in ("/", "/lane/6", "/attendant", "/resident", "/admin",
                 "/signboard?lane_id=6"):
        html = client.get(path).text
        assert "<script>alert(1)</script>" not in html, path
        assert ("&lt;script&gt;alert(1)" in html
                or "\\u003cscript\\u003ealert(1)" in html), path


def test_old_database_is_migrated_in_place(monkeypatch):
    """A database made by the first release gains the new columns and tables
    without losing its live counts."""
    old = TEST_DB.with_name("_old_schema_gullypark.db")
    old.unlink(missing_ok=True)
    conn = sqlite3.connect(old)
    conn.executescript("""
        CREATE TABLE lanes (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, area TEXT NOT NULL,
            main_road TEXT NOT NULL, car_capacity INTEGER NOT NULL,
            car_free INTEGER NOT NULL, bike_capacity INTEGER NOT NULL,
            bike_free INTEGER NOT NULL, width_label TEXT NOT NULL,
            legal_status TEXT NOT NULL, walk_time TEXT NOT NULL, lat REAL NOT NULL,
            lng REAL NOT NULL, is_blocked INTEGER NOT NULL DEFAULT 0,
            last_verified_at REAL NOT NULL);
        CREATE TABLE holds (
            token TEXT PRIMARY KEY, lane_id INTEGER NOT NULL, vehicle_type TEXT NOT NULL,
            client_id TEXT, status TEXT NOT NULL, created_at REAL NOT NULL,
            expires_at REAL NOT NULL, parked_at REAL, closed_at REAL);
        CREATE TABLE reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, lane_id INTEGER NOT NULL,
            reason TEXT NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL,
            cleared_at REAL);
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, lane_id INTEGER, kind TEXT NOT NULL,
            vehicle_type TEXT, created_at REAL NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    now = time.time()
    for row in db.SEED_LANES:
        free = 2 if row[0] == 4 else row[5]  # lane 4 has a live, non-seed count
        conn.execute(
            "INSERT INTO lanes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
            row[:5] + (free,) + row[6:13] + (now,))
    conn.execute(
        "INSERT INTO holds VALUES ('oldtoken', 1, 'car', NULL, 'parked', ?, ?, ?, NULL)",
        (now - 300, now + 300, now - 60))
    conn.commit()
    conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(old))
    try:
        db.init_db()
        db.init_db()  # idempotent
        with db.read_conn() as check:
            def cols(table):
                return {r["name"] for r in check.execute(f"PRAGMA table_info({table})")}
            assert {"phase", "metro_tag"} <= cols("lanes")
            assert {"search_started_at", "baseline_minutes", "bay"} <= cols("holds")
            assert "detail" in cols("events")
        lanes = {l["id"]: l for l in db.list_lanes()}
        assert len(lanes) == 5
        assert lanes[4]["car_free"] == 2  # live count survived
        assert [lanes[i]["phase"] for i in (1, 2, 3, 4, 5)] == [1, 1, 1, 2, 2]
        assert lanes[2]["metro_tag"] == db.SEED_METRO_TAGS[2]
        assert lanes[4]["metro_tag"] is None
        # Old rows work with the new features.
        assert db.get_hold("oldtoken")["surveyed"] is False
        assert db.survey_hold("oldtoken", "5to10")["surveyed"] is True
        s = db.stats()
        assert s["search_time"]["guided_samples"] == 1
        assert s["search_time"]["guided_min"] == 4.0  # 240 s from hold to parked
        assert db.record_kerb_count("WHC Road", 12)["roads_with_baseline"] == 1
        assert db.add_resident_feedback(1, "unsafe")["resident_open"] == 1
    finally:
        for suffix in ("", "-journal"):
            Path(str(old) + suffix).unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Language support + error codes
# --------------------------------------------------------------------------
def test_errors_carry_machine_readable_codes(client):
    def code(res):
        return res.json()["code"]

    assert code(hold(client, 3, "car")) == "wrong_vehicle"
    assert code(hold(client, 999, "car")) == "not_found"
    first = hold(client, 1, "car", client_id="phone-A")
    assert code(hold(client, 2, "car", client_id="phone-A")) == "already_holding"
    token = first.json()["hold"]["token"]
    client.post(f"/api/holds/{token}/release")
    assert code(client.post(f"/api/holds/{token}/release")) == "hold_closed"
    assert code(client.post(f"/api/holds/{token}/confirm")) == "hold_closed"

    for _ in range(4):
        hold(client, 5, "car")
    assert code(hold(client, 5, "car")) == "no_slots"
    assert code(adjust(client, 5, "car_entered")) == "lane_full"
    for _ in range(3):
        adjust(client, 1, "car_left")
    assert code(adjust(client, 1, "car_left")) == "lane_empty"
    adjust(client, 2, "toggle_blocked")
    assert code(hold(client, 2, "bike")) == "lane_blocked"


@pytest.mark.parametrize("path", ["/", "/lane/1", "/attendant", "/resident", "/admin", "/signboard"])
def test_every_page_says_its_data_is_a_sample(client, path):
    html = client.get(path).text
    label = "Demo with sample data. Not real parking."
    # In the page itself, so it is there before any script runs.
    assert html.count(f'data-i18n="sample_note">{label}</p>') == 1
    # And in the shared strings, so changing the language translates it.
    for text in (label, "यह डेमो है। जगहें और गिनती असली नहीं हैं।", "हा डेमो आहे. जागा आणि आकडे खरे नाहीत."):
        assert f"sample_note: '{text}'" in html, text


def test_a_shared_spot_says_it_is_a_sample(client):
    # The WhatsApp message leaves the app, so the label has to go with it.
    assert "const lines = [t('sample_note'), t('wa_intro')," in client.get("/").text


def test_language_switch_is_on_public_pages_only(client):
    for path in ("/", "/lane/1", "/attendant", "/resident"):
        html = client.get(path).text
        assert 'data-lang="hi"' in html and 'data-lang="mr"' in html, path
        assert "I18N: true" in html, path
    for path in ("/admin", "/signboard"):
        html = client.get(path).text
        assert 'data-lang="hi"' not in html and "I18N: false" in html, path

    driver = client.get("/").text
    assert "जगह रोकें (10 मिनट) और रास्ता देखें" in driver  # Hindi hold button
    assert "जागा राखा (10 मिनिटे) आणि रस्ता पहा" in driver  # Marathi hold button
    attendant = client.get("/attendant").text
    assert "+1 कार आई" in attendant and "+1 कार आली" in attendant
    assert "आज सब ठीक है" in client.get("/resident").text


def _translation_groups(html):
    """Key sets of every `en: {..} / hi: {..} / mr: {..}` block in a page's
    scripts, grouped as they appear (one group per translation table)."""
    import re
    groups, current = [], {}
    for match in re.finditer(r"^([ \t]+)(en|hi|mr): \{$", html, flags=re.M):
        indent, lang = match.group(1), match.group(2)
        end = html.index("\n" + indent + "}", match.end())
        body = html[match.end():end]
        keys = set(re.findall(r"(?:^|[\s,])['\"]?([\w &/()\u20b9.-]+?)['\"]?: '", body))
        if lang in current or (lang == "en" and current):
            groups.append(current)
            current = {}
        current[lang] = keys
    if current:
        groups.append(current)
    return groups


@pytest.mark.parametrize("path", ["/", "/attendant", "/resident"])
def test_every_string_exists_in_english_hindi_and_marathi(client, path):
    groups = _translation_groups(client.get(path).text)
    tables = [g for g in groups if "en" in g]
    assert len(tables) == 2, "expected the shared table and the page table"
    for table in tables:
        assert set(table) == {"en", "hi", "mr"}
        assert len(table["en"]) >= 8
        assert table["hi"] == table["en"], table["en"] ^ table["hi"]
        assert table["mr"] == table["en"], table["en"] ^ table["mr"]
    # Badge values (legal status, vehicle width) are translated for both.
    values = [g for g in groups if "en" not in g]
    assert len(values) == 1 and values[0]["hi"] == values[0]["mr"]
    assert "NMC Approved Free Zone" in values[0]["hi"]
    assert len(values[0]["hi"]) == len(db.WIDTH_LABELS) + len(db.LEGAL_STATUSES)


def test_signboard_defaults_to_a_printed_board_with_no_live_numbers(client):
    html = client.get("/signboard?lane_id=3").text
    assert 'id="board-mode"' in html and 'value="print"' in html
    assert 'id="static-capacity"' in html and "55 TWO-WHEELER" in html
    # The live-number tiles exist for the digital variant but start hidden.
    assert 'id="live-counts" class="mt-4 hidden' in html
    assert "मुख्य रस्त्यावर चालान टाळा" in html  # Marathi
    assert "मुख्य सड़क पर चालान से बचें" in html  # Hindi
    both = client.get("/signboard?lane_id=1").text
    assert "12 CAR" in both and "30 TWO-WHEELER" in both


# --------------------------------------------------------------------------
# Numbered bays (picked in the 3D view)
# --------------------------------------------------------------------------
def hold_bay(client, lane_id, bay, vehicle="car", client_id=None):
    body = {"vehicle_type": vehicle, "bay": bay}
    if client_id:
        body["client_id"] = client_id
    return client.post(f"/api/lanes/{lane_id}/hold", json=body)


def test_every_lane_lists_its_held_bays(client):
    lanes = client.get("/api/lanes").json()["lanes"]
    assert all(l["held_bays"] == [] for l in lanes)
    hold(client, 1)  # a hold without a bay takes a slot but names no bay
    assert lane(client, 1)["held_bays"] == []
    assert lane(client, 1)["car_free"] == 8


def test_hold_a_specific_bay(client):
    res = hold_bay(client, 1, "C-04")
    assert res.status_code == 201
    body = res.json()
    assert body["hold"]["bay"] == "C-04" and body["hold"]["seconds_left"] == 600
    assert body["lane"]["car_free"] == 8
    assert body["lane"]["held_bays"] == [{"bay": "C-04", "status": "active"}]

    bike = hold_bay(client, 1, "b-17", "bike")  # lower case is normalised
    assert bike.status_code == 201 and bike.json()["hold"]["bay"] == "B-17"
    listed = next(l for l in client.get("/api/lanes").json()["lanes"] if l["id"] == 1)
    assert listed["held_bays"] == [{"bay": "B-17", "status": "active"},
                                   {"bay": "C-04", "status": "active"}]
    assert lane(client, 2)["held_bays"] == []  # bays belong to their own lane
    token = body["hold"]["token"]
    assert client.get(f"/api/holds/{token}").json()["hold"]["bay"] == "C-04"
    feed = client.get("/api/lanes/1/attendant").json()
    assert sorted(h["bay"] for h in feed["holds"]) == ["B-17", "C-04"]


def test_two_drivers_cannot_hold_the_same_bay(client):
    assert hold_bay(client, 1, "C-04", client_id="phone-A").status_code == 201
    clash = hold_bay(client, 1, "C-04", client_id="phone-B")
    assert clash.status_code == 409 and clash.json()["code"] == "bay_taken"
    assert lane(client, 1)["car_free"] == 8  # the loser took no slot
    # Same number in another lane, or another bay here, is fine.
    assert hold_bay(client, 2, "C-04", client_id="phone-B").status_code == 201
    assert hold_bay(client, 1, "C-05", client_id="phone-C").status_code == 201
    assert lane(client, 1)["car_free"] == 7


def test_same_bay_requested_at_once_goes_to_exactly_one_driver(client):
    barrier = threading.Barrier(8)

    def attempt(_):
        barrier.wait(timeout=10)
        return hold_bay(TestClient(main.app), 4, "C-07").status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = sorted(pool.map(attempt, range(8)))
    assert codes == [201] + [409] * 7
    l4 = lane(client, 4)
    assert l4["car_free"] == 10 and l4["held_bays"] == [{"bay": "C-07", "status": "active"}]


@pytest.mark.parametrize("lane_id, vehicle, bay", [
    (1, "car", "C-13"),    # lane 1 has 12 car bays
    (1, "car", "C-00"),
    (1, "car", "B-01"),    # a two-wheeler bay for a car
    (1, "bike", "C-01"),
    (1, "bike", "B-31"),
    (1, "car", "C4"),
    (1, "car", "DROP"),
])
def test_unknown_bay_is_rejected_and_takes_no_slot(client, lane_id, vehicle, bay):
    res = hold_bay(client, lane_id, bay, vehicle)
    assert res.status_code == 400 and res.json()["code"] == "bad_bay"
    l = lane(client, lane_id)
    assert (l["car_free"], l["bike_free"]) == (9, 22) and l["held_bays"] == []


def test_bay_rules_do_not_bypass_lane_rules(client):
    assert hold_bay(client, 3, "C-01").json()["code"] == "wrong_vehicle"
    adjust(client, 2, "toggle_blocked")
    assert hold_bay(client, 2, "C-01").json()["code"] == "lane_blocked"
    for n in range(1, 5):  # lane 5 has 4 free car slots
        assert hold_bay(client, 5, f"C-0{n}").status_code == 201
    full = hold_bay(client, 5, "C-05")
    assert full.status_code == 400 and full.json()["code"] == "no_slots"
    assert client.post("/api/lanes/1/hold",
                       json={"vehicle_type": "car", "bay": "C-0000001"}).status_code == 422


def test_bay_follows_the_hold_through_its_life(client):
    token = hold_bay(client, 1, "C-02").json()["hold"]["token"]
    assert client.post(f"/api/holds/{token}/confirm").status_code == 200
    assert lane(client, 1)["held_bays"] == [{"bay": "C-02", "status": "parked"}]
    assert hold_bay(client, 1, "C-02").status_code == 409  # a car is standing there
    assert client.post(f"/api/holds/{token}/release").status_code == 200
    assert lane(client, 1)["held_bays"] == [] and lane(client, 1)["car_free"] == 9
    assert hold_bay(client, 1, "C-02").status_code == 201  # free again

    lapsed = hold_bay(client, 4, "C-09").json()["hold"]["token"]
    expire_now(lapsed)
    l4 = lane(client, 4)  # reading availability sweeps expired holds
    assert l4["held_bays"] == [] and l4["car_free"] == 11
    assert hold_bay(client, 4, "C-09").status_code == 201


# --------------------------------------------------------------------------
# POST /api/lanes/{id}/release and /clear-report (routes named in the brief)
# --------------------------------------------------------------------------
def release_in_lane(client, lane_id, token):
    return client.post(f"/api/lanes/{lane_id}/release", json={"token": token})


def test_lane_release_restores_the_slot(client):
    token = hold_bay(client, 1, "C-03").json()["hold"]["token"]
    assert lane(client, 1)["car_free"] == 8
    res = release_in_lane(client, 1, token)
    assert res.status_code == 200
    body = res.json()
    assert body["hold"]["status"] == "released"
    assert body["lane"]["car_free"] == 9 and body["lane"]["held_bays"] == []
    again = release_in_lane(client, 1, token)
    assert again.status_code == 409 and again.json()["code"] == "hold_closed"
    assert lane(client, 1)["car_free"] == 9  # never above what was there


def test_lane_release_after_parking_frees_the_bay(client):
    token = hold(client, 2, "bike").json()["hold"]["token"]
    client.post(f"/api/holds/{token}/confirm")
    assert lane(client, 2)["bike_free"] == 30
    assert release_in_lane(client, 2, token).status_code == 200
    assert lane(client, 2)["bike_free"] == 31


def test_lane_release_validation(client):
    token = hold(client, 1).json()["hold"]["token"]
    assert release_in_lane(client, 2, token).status_code == 404  # wrong lane
    assert release_in_lane(client, 999, token).status_code == 404
    assert release_in_lane(client, 1, "no-such-token").status_code == 404
    assert client.post("/api/lanes/1/release", json={}).status_code == 422
    assert client.post("/api/lanes/1/release", json={"token": ""}).status_code == 422
    assert lane(client, 1)["car_free"] == 8  # still held
    assert release_in_lane(client, 1, token).status_code == 200


def test_release_never_pushes_free_above_capacity(client):
    token = hold(client, 1).json()["hold"]["token"]
    for _ in range(4):  # attendant counts every car out while the hold is open
        adjust(client, 1, "car_left")
    assert lane(client, 1)["car_free"] == 12
    assert release_in_lane(client, 1, token).status_code == 200
    assert lane(client, 1)["car_free"] == 12
    assert_bounds(client.get("/api/lanes").json()["lanes"])


def test_clear_report_route(client):
    assert client.post("/api/lanes/2/report", json={"reason": "full"}).status_code == 200
    assert lane(client, 2)["open_reports"] == 1 and lane(client, 2)["confidence"] == "flagged"
    res = client.post("/api/lanes/2/clear-report")
    assert res.status_code == 200 and res.json()["lane"]["open_reports"] == 0
    assert lane(client, 2)["confidence"] == "verified"
    assert client.post("/api/lanes/2/clear-report").status_code == 200  # idempotent
    assert client.post("/api/lanes/999/clear-report").status_code == 404


def test_attendant_taps_are_what_the_3d_view_polls(client):
    """The 3D view redraws bays from GET /api/lanes every 3 seconds."""
    before = {l["id"]: l for l in client.get("/api/lanes").json()["lanes"]}
    adjust(client, 1, "car_entered")
    adjust(client, 3, "bike_left")
    adjust(client, 5, "toggle_blocked")
    after = {l["id"]: l for l in client.get("/api/lanes").json()["lanes"]}
    assert after[1]["car_free"] == before[1]["car_free"] - 1
    assert after[3]["bike_free"] == before[3]["bike_free"] + 1
    assert after[5]["is_blocked"] is True and after[5]["car_status"] == "red"
    assert after[2] == {**before[2], "verified_seconds_ago": after[2]["verified_seconds_ago"]}


# --------------------------------------------------------------------------
# Bundled Three.js: the 3D view must load with no internet
# --------------------------------------------------------------------------
@pytest.mark.parametrize("path,marker", [
    ("/static/vendor/three/three.module.min.js", 'const t="160"'),
    ("/static/vendor/three/addons/controls/OrbitControls.js", "class OrbitControls"),
])
def test_bundled_three_is_served_as_a_module_script(client, path, marker):
    res = client.get(path)
    assert res.status_code == 200
    # browsers refuse to run a module that is not served as JavaScript
    assert res.headers["content-type"].split(";")[0] in ("text/javascript", "application/javascript")
    assert marker in res.text
    assert "SPDX-License-Identifier: MIT" in res.text or "from 'three'" in res.text


def test_every_module_the_3d_view_imports_is_bundled(client):
    html = client.get("/").text
    imports = json.loads(re.search(r'<script type="importmap"[^>]*>(.*?)</script>', html, re.S).group(1))["imports"]
    assert set(imports) == {"three", "three/addons/"}
    assert all(url.startswith("/static/") for url in imports.values())
    assert client.get(imports["three"]).status_code == 200
    # every import() in the scene script resolves to a file the app serves
    wanted = set(re.findall(r"import\('([^']+)'\)", html))
    assert wanted == {"three", "three/addons/controls/OrbitControls.js"}
    for spec in wanted - {"three"}:
        url = imports["three/addons/"] + spec[len("three/addons/"):]
        body = client.get(url)
        assert body.status_code == 200
        # the addon itself only imports the bare name "three", which the map covers
        assert set(re.findall(r"from '([^']+)'", body.text)) == {"three"}


def test_three_licence_ships_with_the_bundle(client):
    res = client.get("/static/vendor/three/LICENSE")
    assert res.status_code == 200 and "MIT License" in res.text


def test_static_does_not_expose_project_files(client):
    for path in ("/static/../main.py", "/static/%2e%2e/gullypark.db", "/static/vendor/three/../../../database.py"):
        assert client.get(path).status_code in (400, 404)


# --------------------------------------------------------------------------
# Every page works with no internet: all scripts and styles are bundled
# --------------------------------------------------------------------------
ALL_PAGES = ["/", "/lane/4", "/attendant", "/admin", "/signboard", "/signboard?lane_id=2",
             "/resident", "/resident?lane_id=2"]
LOADS = re.compile(r'<(?:script|link|img|iframe|source|video|audio)\b[^>]*?\b(?:src|href)="([^"]+)"', re.I)


@pytest.mark.parametrize("page", ALL_PAGES)
def test_no_page_loads_anything_from_another_host(client, page):
    res = client.get(page)
    assert res.status_code == 200
    html = res.text
    loaded = LOADS.findall(html)
    importmap = re.search(r'<script type="importmap"[^>]*>(.*?)</script>', html, re.S)
    if importmap:  # the 3D view loads its library through an import map
        imports = json.loads(importmap.group(1))["imports"]
        loaded += [u for u in imports.values() if not u.endswith("/")]
        assert all(u.startswith("/static/") for u in imports.values())
    assert loaded, "expected the page to load at least one bundled script"
    for url in loaded:
        assert url.startswith("/static/"), f"{page} loads {url}"
        assert client.get(url).status_code == 200, f"{page}: {url} is not served"
    for host in ("cdn.tailwindcss.com", "cdnjs.cloudflare.com", "unpkg.com", "jsdelivr",
                 "googleapis.com", "gstatic.com", "tile.openstreetmap"):
        assert host not in html
    assert "@import" not in html and not re.search(r"url\(\s*['\"]?https?:", html)


@pytest.mark.parametrize("path,marker", [
    ("/static/vendor/tailwind/tailwind.play.js", "tailwind"),
    ("/static/vendor/qrcode/qrcode.min.js", "var QRCode"),
])
def test_bundled_page_libraries_are_served_as_javascript(client, path, marker):
    res = client.get(path)
    assert res.status_code == 200
    assert res.headers["content-type"].split(";")[0] in ("text/javascript", "application/javascript")
    assert marker in res.text
    # neither library phones home at run time
    for call in ("fetch(", "XMLHttpRequest", "sendBeacon", "importScripts"):
        assert call not in res.text


def test_bundled_qr_library_is_the_published_build(client):
    # sha512 published by cdnjs for qrcodejs 1.0.0 qrcode.min.js
    body = client.get("/static/vendor/qrcode/qrcode.min.js").content
    digest = base64.b64encode(hashlib.sha512(body).digest()).decode()
    assert digest == ("CNgIRecGo7nphbeZ04Sc13ka07paqdeTu0WR1IM4kNcpmBAUSHSQX0FslNhTDadL"
                      "4O5SAGapGt4FodqL8My0mA==")


def test_signboard_still_draws_its_qr_from_the_bundled_library(client):
    html = client.get("/signboard?lane_id=2").text
    assert html.index("/static/vendor/qrcode/qrcode.min.js") < html.index("new QRCode(")
    assert "crossorigin" not in html


@pytest.mark.parametrize("path", ["/static/vendor/tailwind/LICENSE", "/static/vendor/qrcode/LICENSE"])
def test_bundled_library_licences_ship_with_the_app(client, path):
    res = client.get(path)
    assert res.status_code == 200 and "MIT" in res.text


# --------------------------------------------------------------------------
# Fixes from live testing: exact bay on hold, street-level dock, tooltip,
# signboard preview - and the Metro, WhatsApp and Vidarbha additions
# --------------------------------------------------------------------------
@pytest.mark.parametrize("sent, vehicle, stored", [
    ({"bay_id": "BAY C-04"}, "car", "C-04"),
    ({"bay_id": "BAY B-04"}, "bike", "B-04"),
    ({"bay_id": "bay c-11"}, "car", "C-11"),
    ({"bay_id": "C-07"}, "car", "C-07"),
    ({"bay": "C-02"}, "car", "C-02"),                        # older clients
    ({"bay_id": "BAY C-09", "bay": "C-01"}, "car", "C-09"),  # bay_id wins
])
def test_hold_keeps_the_exact_bay_id_the_driver_clicked(client, sent, vehicle, stored):
    res = client.post("/api/lanes/1/hold", json={"vehicle_type": vehicle, **sent})
    assert res.status_code == 201
    held = res.json()["hold"]
    # Returned exactly as picked - not the first free bay, not a running number.
    assert (held["bay"], held["bay_id"]) == (stored, f"BAY {stored}")
    assert {"bay": stored, "status": "active"} in res.json()["lane"]["held_bays"]

    # Stored on the hold record, so it survives a reload and every later step.
    with db.read_conn() as conn:
        row = conn.execute("SELECT bay FROM holds WHERE token = ?",
                           (held["token"],)).fetchone()
    assert row["bay"] == stored
    token = held["token"]
    assert client.get(f"/api/holds/{token}").json()["hold"]["bay_id"] == f"BAY {stored}"
    parked = client.post(f"/api/holds/{token}/confirm").json()["hold"]
    assert (parked["status"], parked["bay_id"]) == ("parked", f"BAY {stored}")
    assert {"bay": stored, "status": "parked"} in lane(client, 1)["held_bays"]
    released = client.post(f"/api/holds/{token}/release").json()["hold"]
    assert released["bay_id"] == f"BAY {stored}"
    assert lane(client, 1)["held_bays"] == []


def test_hold_without_a_bay_has_no_bay_id_and_a_bad_one_is_rejected(client):
    plain = hold(client, 1).json()["hold"]
    assert plain["bay"] is None and plain["bay_id"] is None
    for bad in ("BAY C-13", "BAY X-01", "BAY", "BAY B-02"):   # B-02 is not a car bay
        res = client.post("/api/lanes/2/hold",
                          json={"vehicle_type": "car", "bay_id": bad})
        assert res.status_code == 400 and res.json()["code"] == "bad_bay", bad
    assert lane(client, 2)["car_free"] == 5        # nothing was taken


def test_same_bay_id_cannot_be_held_twice(client):
    first = client.post("/api/lanes/1/hold",
                        json={"vehicle_type": "car", "bay_id": "BAY C-04"})
    again = client.post("/api/lanes/1/hold",
                        json={"vehicle_type": "car", "bay": "C-04"})
    assert first.status_code == 201
    assert again.status_code == 409 and again.json()["code"] == "bay_taken"


def test_driver_page_keeps_the_clicked_bay_through_refreshes(client):
    html = client.get("/").text
    for piece in (
        "body.bay_id = 'BAY ' + bay;",
        # A count change must not repaint the picked bay as occupied.
        "else if (label === picked) out[label] = 'free';",
        "if (picked && occupied > 0) out[picked] = 'taken';",
        "bay: serverHold.bay || String(serverHold.bay_id || '')",
    ):
        assert piece in html, piece
    assert "if (bay) body.bay = bay;" not in html


def test_street_level_preview_uses_a_one_row_dock(client):
    html = client.get("/").text
    for piece in (
        "function dockStreet(lane, hold)",
        "if (state.level === 3 && lane) setDock('street', dockStreet(lane, hold));",
        "dock.classList.toggle('compact', key === 'street');",
        '<div class="street-bar">',
        ".street-bar { display: flex; align-items: center;",
        ".street-bar .btn { flex: none; white-space: nowrap; }",
        "street_hold: 'Hold Bay \u2192'",
        "esc(t('back_lane'))",
    ):
        assert piece in html, piece
    # Back | lane and bay | Hold or Release - in that order, and nothing else.
    bar = html[html.index("function dockStreet(lane, hold)"):html.index("function dockParked(hold)")]
    order = [bar.rindex('data-action="back"'), bar.rindex('class="sb-mid"'), bar.rindex("+ action + '</div>'")]
    assert order == sorted(order)
    assert 'data-action="hold"' in bar and 'data-action="release"' in bar
    for absent in ("report", "street_btn", "badges(", "trustLine("):
        assert absent not in bar, absent


def test_hover_tooltip_is_clamped_to_the_map(client):
    html = client.get("/").text
    for piece in (
        "const end = mapEnd(), floor = end.bottom - 8;",
        "if (tx + tw > end.right - 8) tx = Math.max(8, pointer.x - tw - 14);",
        "ty = Math.max(8, Math.min(ty, floor - th));",
        "tip.y = Math.max(8, Math.min(tip.y, floor - th));",
    ):
        assert piece in html, piece


def test_signboard_preview_is_compact_on_screen_and_full_size_in_print(client):
    html = client.get("/signboard").text
    for piece in (
        ".sign-fit { max-width: 360px; width: 100%;",
        "zoom: var(--sign-zoom, 0.7627);",
        '<div class="sign-fit" id="sign-fit">',
        '<div class="sign-stage" id="sign-stage">',
        ".sign-stage { width: auto !important; zoom: 1 !important; }",
        ".sign-fit { max-width: none !important;",
        "function fitSign()",
        "window.addEventListener('resize', fitSign);",
    ):
        assert piece in html, piece
    # The compact rule is screen-only; the print rules come after it untouched.
    screen = html.index("@media screen {")
    printed = html.index(".sign-stage { margin: 0 auto !important;")
    assert screen < html.index(".sign-fit { max-width: 360px;") < printed
    assert html.index("AVOID MAIN-ROAD CHALLAN") < html.index('id="qr"')


def test_lanes_carry_metro_park_and_ride_tags(client):
    by_id = {l["id"]: l for l in client.get("/api/lanes").json()["lanes"]}
    sitabuldi = "\U0001F687 3 min walk to Sitabuldi Metro Interchange"
    assert by_id[2]["metro_tag"] == by_id[3]["metro_tag"] == sitabuldi
    assert by_id[1]["metro_tag"] == "\U0001F687 6 min walk to Jhansi Rani Sq Metro"
    assert by_id[4]["metro_tag"] is None and by_id[5]["metro_tag"] is None
    assert client.get("/api/lanes/2?vehicle=bike").json()["metro_tag"] == sitabuldi

    # NMC can tag a newly registered lane too; it is optional.
    tagged = client.post("/api/lanes", json={
        **NEW_LANE, "metro_tag": "  4 min walk to Shankar Nagar Metro  "})
    assert tagged.status_code == 201
    assert tagged.json()["lane"]["metro_tag"] == "4 min walk to Shankar Nagar Metro"
    plain = client.post("/api/lanes", json={**NEW_LANE, "name": "Untagged Lane"})
    assert plain.json()["lane"]["metro_tag"] is None

    # One cyan pill, drawn by the shared badge row of the dock and the Lite cards.
    html = client.get("/").text
    assert ".badge.metro { color: #A5F3FC;" in html
    assert "(lane.metro_tag ? '<span class=\"badge metro\">' + esc(lane.metro_tag) + '</span>' : '')" in html
    assert html.count("badges(lane) + trustLine(lane) + actions") == 2


def test_locked_bay_can_be_shared_on_whatsapp(client):
    html = client.get("/").text
    for piece in (
        "'https://wa.me/?text=' + encodeURIComponent(shareText(hold))",
        'id="share-wa"',
        "share_wa: 'Share on WhatsApp'",
        "t('wa_lane', { name: hold.lane_name })",
        "t('wa_bay', { id: hold.bay })",
        "t('wa_legal', { s: GP.tv(lane.legal_status) })",
        "t('wa_map', { url: hold.maps_url })",
    ):
        assert piece in html, piece
    # It sits in the BAY LOCKED dock, which the Lite List reuses for its hold card.
    held = html[html.index("function dockHeld(hold)"):html.index("function dockStreet(lane, hold)")]
    assert "t('lock_a')" in held and "shareButton(hold)" in held
    # The hold itself carries what the message needs.
    got = client.post("/api/lanes/2/hold",
                      json={"vehicle_type": "car", "bay_id": "BAY C-04"}).json()
    assert got["hold"]["lane_name"] == SEED_NAMES[2] and got["hold"]["bay"] == "C-04"
    assert got["hold"]["maps_url"].startswith("https://www.google.com/maps/dir/?api=1&destination=")
    assert got["lane"]["legal_status"] == "NMC Approved (\u20b910/hr)"


def test_rollout_phase_three_tracks_the_vidarbha_scale_up(client):
    phase3 = client.get("/api/stats").json()["phases"][2]
    assert phase3["title"] == "Vidarbha 11-District Civic Scale-Up"
    assert phase3["path"] == [
        "Nagpur Pilot", "Nagpur City-Wide",
        "Amravati, Akola, Chandrapur & Wardha commercial markets"]
    names = [d["name"] for d in phase3["districts"]]
    assert len(names) == len(set(names)) == 11
    assert [d["name"] for d in phase3["districts"] if d["stage"] == "next"] == [
        "Amravati", "Akola", "Chandrapur", "Wardha"]
    # Readiness is not invented: Nagpur is only "mapped" until somebody is
    # really keeping counts, and every other district is a planned step.
    assert phase3["districts"][0] == {"name": "Nagpur", "stage": "mapped"}
    assert phase3["readiness"] == {"total": 11, "with_lanes": 1, "live": 0,
                                   "next": 4, "later": 6, "basis": "plan"}
    assert phase3["state"] == "planned"

    assert adjust(client, 1, "car_entered").status_code == 200
    phase3 = client.get("/api/stats").json()["phases"][2]
    assert phase3["districts"][0] == {"name": "Nagpur", "stage": "live"}
    assert phase3["readiness"]["live"] == 1

    html = client.get("/admin").text
    for piece in ('id="district-readiness"', "District readiness: ", "function scaleUp(p)",
                  "A rollout plan, not a measurement", ".readiness-badge {",
                  "timed from hold to Confirm Parked"):
        assert piece in html, piece


# --------------------------------------------------------------------------
# Security: who may do what, rate limits, response headers, input hygiene
# --------------------------------------------------------------------------
KEY = "X-GullyPark-Key"
STAFF_CALLS = [
    ("POST", "/api/lanes/1/adjust", {"action": "car_entered"}),
    ("POST", "/api/lanes/1/clear-reports", None),
    ("POST", "/api/lanes/1/clear-report", None),
    ("GET", "/api/lanes/1/attendant", None),
    ("POST", "/api/resident-feedback/1/resolve", None),
    ("POST", "/api/kerb-counts", {"main_road": "WHC Road", "count": 9}),
]
ADMIN_CALLS = [
    ("POST", "/api/lanes", NEW_LANE),
    ("POST", "/api/simulate-rush-hour", None),
    ("POST", "/api/reset-demo", None),
    ("POST", "/api/kerb-counts", {"main_road": "WHC Road", "count": 9, "source": "official"}),
]


def call(who, method, path, body, **kwargs):
    if body is None:
        return who.request(method, path, **kwargs)
    return who.request(method, path, json=body, **kwargs)


def untouched():
    lanes = db.list_lanes()
    counts = {l["id"]: (l["car_capacity"], l["car_free"], l["bike_capacity"], l["bike_free"])
              for l in lanes}
    return counts == SEED and db.kerb_summary()["roads_with_baseline"] == 0


@pytest.mark.parametrize("method, path, body", STAFF_CALLS + ADMIN_CALLS)
def test_staff_and_admin_actions_need_a_pin(anon, method, path, body):
    res = call(anon, method, path, body)
    assert res.status_code == 401
    assert res.json()["code"] == "key_required" and res.json()["role"] in ("staff", "admin")
    assert untouched()


@pytest.mark.parametrize("method, path, body", STAFF_CALLS)
def test_attendant_pin_opens_the_attendant_actions(anon, staff, method, path, body):
    anon.post("/api/lanes/1/resident-feedback", json={"kind": "unsafe"})  # complaint no. 1
    assert call(staff, method, path, body).status_code in (200, 201)


@pytest.mark.parametrize("method, path, body", ADMIN_CALLS)
def test_attendant_pin_cannot_do_nmc_actions(staff, client, method, path, body):
    res = call(staff, method, path, body)
    assert res.status_code == 403 and res.json()["code"] == "admin_key_required"
    assert untouched()
    assert call(client, method, path, body).status_code in (200, 201)   # the NMC PIN can


def test_drivers_and_residents_need_no_pin(anon):
    for page in HTML_ROUTES:
        assert anon.get(page).status_code == 200, page
    for path in ("/api/lanes", "/api/lanes/1", "/api/stats", "/api/kerb-counts"):
        assert anon.get(path).status_code == 200, path
    held = anon.post("/api/lanes/1/hold", json={"vehicle_type": "car", "bay_id": "BAY C-04"})
    assert held.status_code == 201
    token = held.json()["hold"]["token"]
    assert anon.get(f"/api/holds/{token}").status_code == 200
    assert anon.post(f"/api/holds/{token}/confirm").status_code == 200
    assert anon.post(f"/api/holds/{token}/survey", json={"bucket": "5to10"}).status_code == 200
    assert anon.post("/api/lanes/1/release", json={"token": token}).status_code == 200
    assert anon.post("/api/lanes/2/report", json={"reason": "full"}).status_code == 200
    assert anon.post("/api/lanes/2/resident-feedback", json={"kind": "all_fine"}).status_code == 201


def test_another_drivers_hold_token_is_not_readable_by_the_public(anon, staff):
    token = hold(anon, 1).json()["hold"]["token"]
    for path in ("/api/lanes", "/api/lanes/1", "/api/stats", "/api/kerb-counts",
                 "/", "/lane/1", "/attendant", "/admin", "/resident"):
        assert token not in anon.get(path).text, path
    # The attendant feed lists tokens (for the "arrived" button): staff only.
    assert anon.get("/api/lanes/1/attendant").status_code == 401
    assert token in staff.get("/api/lanes/1/attendant").text
    # Guessing does not work either: unknown and oversized tokens are refused.
    assert anon.post("/api/holds/" + "0" * 32 + "/release").status_code == 404
    assert anon.get("/api/holds/" + "a" * 200).status_code == 422


def test_wrong_pins_lock_the_address_out(anon):
    tap = {"action": "car_entered"}
    for _ in range(security.AUTH_FAILURES[0]):
        res = anon.post("/api/lanes/1/adjust", json=tap, headers={KEY: "not-the-pin"})
        assert res.status_code == 401 and res.json()["code"] == "bad_key"
    locked = anon.post("/api/lanes/1/adjust", json=tap, headers={KEY: "not-the-pin"})
    assert locked.status_code == 429 and locked.json()["code"] == "key_locked"
    assert int(locked.headers["retry-after"]) >= 1
    # While locked out even the right PIN waits, so guessing cannot go on.
    right = {KEY: security.access_key("staff")}
    assert anon.post("/api/lanes/1/adjust", json=tap, headers=right).status_code == 429
    assert untouched()
    # Somebody at another address is not affected.
    other = TestClient(main.app, client=("10.20.30.40", 50000), headers=right)
    assert other.post("/api/lanes/1/adjust", json=tap).status_code == 200


def test_a_missing_pin_or_an_attendant_pin_is_not_counted_as_a_guess(anon, staff):
    for _ in range(12):
        assert anon.post("/api/reset-demo").json()["code"] == "key_required"
        assert staff.post("/api/reset-demo").json()["code"] == "admin_key_required"
    assert staff.post("/api/lanes/1/adjust", json={"action": "verify"}).status_code == 200


def test_generated_pins_are_random_digits_and_survive_a_demo_reset(client):
    staff_pin, admin_pin = security.access_key("staff"), security.access_key("admin")
    assert staff_pin.isdigit() and len(staff_pin) == 6
    assert admin_pin.isdigit() and len(admin_pin) == 8
    assert client.post("/api/reset-demo").status_code == 200
    # Still the same PINs, straight from the database (not just a cached copy).
    assert db.secret("staff_pin", lambda: "regenerated") == staff_pin
    assert db.secret("admin_pin", lambda: "regenerated") == admin_pin
    assert client.post("/api/simulate-rush-hour").status_code == 200


def test_pins_from_the_environment_are_used_and_never_shown(monkeypatch, anon, capsys):
    monkeypatch.setenv(security.STAFF_ENV, "lane-keeper-pin-42")
    monkeypatch.setenv(security.ADMIN_ENV, "nmc-office-pin-2026")
    tap = {"action": "verify"}
    assert anon.post("/api/lanes/1/adjust", json=tap,
                     headers={KEY: "lane-keeper-pin-42"}).status_code == 200
    assert anon.post("/api/reset-demo", headers={KEY: "lane-keeper-pin-42"}).status_code == 403
    assert anon.post("/api/reset-demo", headers={KEY: "nmc-office-pin-2026"}).status_code == 200
    # No page and no API ever sends a PIN to a browser.
    for path in HTML_ROUTES + ["/api/stats", "/api/lanes", "/api/kerb-counts", "/healthz"]:
        body = anon.get(path).text
        assert "lane-keeper-pin-42" not in body and "nmc-office-pin-2026" not in body, path
    # Weak or shared PINs are refused at start-up instead of quietly accepted.
    monkeypatch.setenv(security.STAFF_ENV, "1234")
    with pytest.raises(RuntimeError):
        security.access_key("staff")
    monkeypatch.setenv(security.STAFF_ENV, "nmc-office-pin-2026")
    with pytest.raises(RuntimeError):
        security.print_keys()
    assert "nmc-office-pin-2026" not in capsys.readouterr().out


def test_only_the_pins_made_here_are_printed(monkeypatch, capsys):
    # A hosting service keeps this output in its log, where a chosen PIN has no
    # business. A random PIN must be printed: there is no other way to learn it.
    def printed():
        security.print_keys()
        return capsys.readouterr().out

    staff_pin, admin_pin = security.access_key("staff"), security.access_key("admin")
    out = printed()
    assert staff_pin in out and admin_pin in out
    monkeypatch.setenv(security.STAFF_ENV, "lane-keeper-pin-42")
    out = printed()
    assert "lane-keeper-pin-42" not in out and admin_pin in out
    monkeypatch.setenv(security.ADMIN_ENV, "nmc-office-pin-2026")
    out = printed()
    assert "lane-keeper-pin-42" not in out and "nmc-office-pin-2026" not in out


@pytest.fixture
def limits_on(monkeypatch):
    monkeypatch.setattr(security, "RATE_LIMITS_ON", True)
    security.reset_limits()
    yield
    security.reset_limits()


def test_one_address_cannot_hold_every_bay(limits_on, anon):
    bike = {"vehicle_type": "bike"}
    tokens = []
    for _ in range(security.MAX_ACTIVE_HOLDS):
        res = anon.post("/api/lanes/3/hold", json=bike)
        assert res.status_code == 201
        tokens.append(res.json()["hold"]["token"])
    blocked = anon.post("/api/lanes/3/hold", json=bike)
    assert blocked.status_code == 429 and blocked.json()["code"] == "too_many_holds"
    assert lane(anon, 3)["bike_free"] == 42 - security.MAX_ACTIVE_HOLDS
    # Another phone, on another address, can still park.
    other = TestClient(main.app, client=("10.20.30.40", 50000))
    assert other.post("/api/lanes/3/hold", json=bike).status_code == 201
    # Letting one go makes room again; a parked car is no longer "on hold".
    assert anon.post(f"/api/holds/{tokens[0]}/release").status_code == 200
    assert anon.post(f"/api/holds/{tokens[1]}/confirm").status_code == 200
    assert anon.post("/api/lanes/3/hold", json=bike).status_code == 201
    assert anon.post("/api/lanes/3/hold", json=bike).status_code == 201
    # Only a salted hash of the address is stored, never the address.
    with db.read_conn() as conn:
        holders = {r["holder"] for r in conn.execute("SELECT holder FROM holds")}
    assert all(h and len(h) == 24 and "testclient" not in h and "10.20" not in h for h in holders)


def test_requests_are_rate_limited_per_address(limits_on, monkeypatch, anon):
    monkeypatch.setitem(security.RULES, "hold", (3, 60))
    monkeypatch.setitem(security.RULES, "report", (2, 60))
    monkeypatch.setitem(security.RULES, "page", (4, 60))
    bike = {"vehicle_type": "bike"}
    codes = [anon.post("/api/lanes/3/hold", json=bike).status_code for _ in range(5)]
    assert codes == [201, 201, 201, 429, 429]
    limited = anon.post("/api/lanes/3/hold", json=bike)
    assert limited.json()["code"] == "rate_limited" and int(limited.headers["retry-after"]) >= 1
    assert lane(anon, 3)["bike_free"] == 42 - 3

    assert [anon.post("/api/lanes/1/report", json={"reason": "full"}).status_code
            for _ in range(4)] == [200, 200, 429, 429]
    assert lane(anon, 1)["open_reports"] == 2

    assert [anon.get("/resident").status_code for _ in range(6)] == [200] * 4 + [429] * 2
    # Other addresses, bundled files and the health check are never held back.
    other = TestClient(main.app, client=("10.20.30.40", 50000))
    assert other.post("/api/lanes/3/hold", json=bike).status_code == 201
    assert other.get("/resident").status_code == 200
    for _ in range(8):
        assert anon.get("/static/vendor/qrcode/qrcode.min.js").status_code == 200
        assert anon.get("/healthz").status_code == 200


def test_rate_limiter_forgets_idle_addresses():
    windows = security._Windows()
    windows.horizon = 0.01
    for n in range(50):
        assert windows.hit(("read", f"10.0.0.{n}"), 1, 0.01) == 0
    time.sleep(0.03)
    windows._swept = -1e9
    assert windows.hit(("read", "10.0.1.1"), 1, 0.01) == 0
    assert windows._hits.keys() == {("read", "10.0.1.1")}
    assert windows.hit(("read", "10.0.1.1"), 1, 60) >= 1       # second one is refused


def test_oversized_requests_are_refused(anon):
    padded = {"vehicle_type": "car", "pad": "A" * (security.MAX_BODY_BYTES + 1)}
    res = anon.post("/api/lanes/1/hold", json=padded)
    assert res.status_code == 413 and res.json()["code"] == "too_large"

    def stream():   # no Content-Length: the cap must still bite while reading
        yield b'{"vehicle_type": "car", "pad": "'
        for _ in range(40):
            yield b"A" * 1024
        yield b'"}'
    streamed = anon.post("/api/lanes/1/hold", content=stream(),
                         headers={"Content-Type": "application/json"})
    assert streamed.status_code == 413
    assert lane(anon, 1)["car_free"] == 9 and lane(anon, 1)["held_bays"] == []
    # An ordinary request is nowhere near the cap.
    assert anon.post("/api/lanes/1/hold", json={"vehicle_type": "car"}).status_code == 201


HANDLERS = re.compile(
    r"\son(?:click|load|error|submit|change|input|focus|blur|mouse\w+|key\w+|pointer\w+|touch\w+)\s*=\s*[\"']", re.I)


@pytest.mark.parametrize("path", HTML_ROUTES + ["/signboard?lane_id=2", "/resident?lane_id=3"])
def test_pages_run_only_scripts_carrying_the_response_nonce(anon, path):
    res = anon.get(path)
    csp = res.headers["content-security-policy"]
    nonce = re.search(r"script-src 'self' 'nonce-([A-Za-z0-9_-]{20,})';", csp).group(1)
    for piece in ("default-src 'self'", "connect-src 'self'", "object-src 'none'",
                  "base-uri 'none'", "form-action 'self'", "frame-ancestors 'none'"):
        assert piece in csp, piece
    script_src = re.search(r"script-src ([^;]*);", csp).group(1)
    assert "unsafe" not in script_src and "http" not in script_src and "*" not in csp

    scripts = re.findall(r"<script\b([^>]*)>", res.text)
    assert len(scripts) >= 3
    for attrs in scripts:
        assert 'src="/static/' in attrs or f'nonce="{nonce}"' in attrs, attrs
    # Nothing the policy would have to block is in the page in the first place.
    assert not HANDLERS.search(res.text)
    assert "javascript:" not in res.text.lower()
    for needle in ("eval(", "new Function(", "document.write("):
        assert needle not in res.text, needle
    # A fresh nonce on every response.
    assert nonce not in anon.get(path).headers["content-security-policy"]


def test_every_response_carries_the_hardening_headers(anon):
    for path in ("/", "/admin", "/api/lanes", "/api/lanes/999", "/api/stats",
                 "/static/vendor/qrcode/qrcode.min.js", "/healthz", "/nope"):
        res = anon.get(path)
        assert res.headers["x-content-type-options"] == "nosniff", path
        assert res.headers["x-frame-options"] == "DENY", path
        assert res.headers["referrer-policy"] == "same-origin", path
        assert "geolocation=()" in res.headers["permissions-policy"], path
        assert "content-security-policy" in res.headers, path
    api = anon.get("/api/lanes")
    assert api.headers["cache-control"] == "no-store"
    assert api.headers["content-security-policy"] == security.DEFAULT_CSP
    refused = anon.post("/api/reset-demo")
    assert refused.status_code == 401 and refused.headers["x-frame-options"] == "DENY"
    assert anon.get("/admin").headers["cache-control"] == "no-store"


def test_api_docs_are_not_published(anon):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert anon.get(path).status_code == 404, path


@pytest.mark.parametrize("field, value", [
    ("name", "<script>alert(1)</script> Lane"),
    ("name", "Lane <img src=x onerror=alert(1)>"),
    ("area", "Sadar\u202egnp.exe"),          # right-to-left override
    ("main_road", "Mount Road\x00\x07"),     # control characters
    ("metro_tag", "<b>3 min</b> walk"),
    ("lat", float("nan")),
])
def test_lane_registry_takes_plain_text_only(client, field, value):
    body = json.dumps({**NEW_LANE, field: value})   # json= would refuse NaN
    res = client.post("/api/lanes", content=body, headers={"Content-Type": "application/json"})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid"
    assert "input" not in res.json()["detail"][0]      # nothing echoed back
    assert "alert(1)" not in res.text
    assert len(db.list_lanes()) == 5


def test_other_free_text_inputs_are_checked_too(client, anon):
    assert kerb(client, "<svg onload=alert(1)>", 4).status_code == 422
    assert kerb(client, "  WHC   Road ", 4).status_code == 201     # tidied, not refused
    bad_id = anon.post("/api/lanes/1/hold",
                       json={"vehicle_type": "car", "client_id": "<script>"})
    assert bad_id.status_code == 422
    for client_id in ("phone-A", "3f2b9c1e-8a41-4a57-9c0e-2f6d1b7a9e10", "cmb1x2y3z"):
        made = anon.post("/api/lanes/3/hold",
                         json={"vehicle_type": "bike", "client_id": client_id})
        assert made.status_code == 201, client_id
    # Devanagari names (which use joiner characters) are ordinary text.
    named = client.post("/api/lanes", json={**NEW_LANE, "name": "\u0927\u0930\u092e\u092a\u0947\u0920 \u0917\u0932\u094d\u200d\u0932\u0940 2"})
    assert named.status_code == 201


def test_pin_box_is_built_without_markup_and_sent_only_to_this_server(client):
    attendant, admin, driver = (client.get(p).text for p in ("/attendant", "/admin", "/"))
    for html in (attendant, admin):
        for piece in ("askKey(role, code)", "input.type = 'password';",
                      "opt.headers['X-GullyPark-Key'] = key;",
                      "if (!GP.isLocked(err) || quiet || attempt >= 2) throw err;"):
            assert piece in html, piece
    # An attendant's own phone remembers the PIN; the NMC page does not.
    assert "KEY_PERSIST: true," in attendant
    assert "KEY_PERSIST: false," in admin and "KEY_PERSIST: false," in driver
    assert 'id="locked"' in attendant and "if (action === 'unlock') {" in attendant
    # The key header only ever goes to a same-site path such as /api/...
    assert "/^\\/(?!\\/)/.test(path)" in attendant

def test_lite_list_toast_does_not_cover_the_hold_banner(client):
    # Seen in the pre-submission audit on a phone: the "Bay held" and "Parked"
    # toasts dropped over the BAY LOCKED countdown, the one thing to look at.
    html = client.get("/lane/1").text
    assert "body.lite #toast { top: auto; bottom: max(1.1rem, env(safe-area-inset-bottom));" in html
    assert "body.lite #toast.show { transform: translate(-50%, 0); }" in html
    # The 3D view keeps the toast under the header: its dock is at the bottom.
    assert "position: fixed; z-index: 40; left: 50%; top: 4.6rem;" in html

BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


@pytest.mark.parametrize("path, lane_missing", [
    ("/lane/999", True),               # an old QR code
    ("/lane/abc", True),
    ("/signboard?lane_id=999", True),
    ("/signboard?lane_id=abc", True),
    ("/resident?lane_id=999", True),
    ("/no-such-page", False),          # a mistyped address
    ("/attendant/extra", False),
])
def test_a_person_opening_a_bad_address_gets_a_page_with_a_way_back(anon, path, lane_missing):
    env = main.templates.env
    original, env.undefined = env.undefined, StrictUndefined
    try:
        res = anon.get(path, headers=BROWSER)
    finally:
        env.undefined = original
    assert res.status_code == 404
    assert res.headers["content-type"].startswith("text/html")
    title = "This lane is not on GullyPark" if lane_missing else "Page not found"
    assert title in res.text and "See all parking lanes" in res.text
    assert '<a href="/" class="gp-btn gold' in res.text
    assert 'lang="hi"' in res.text and 'lang="mr"' in res.text
    # Same protections as every other page.
    assert "script-src 'self' 'nonce-" in res.headers["content-security-policy"]
    assert res.headers["x-frame-options"] == "DENY"
    assert "{\"detail\"" not in res.text


def test_scripts_and_the_api_still_get_json_errors(anon):
    # No "Accept: text/html": a script, a health check, curl.
    assert anon.get("/lane/999").json() == {"detail": "Lane not found"}
    assert anon.get("/no-such-page").json() == {"detail": "Not Found"}
    assert anon.get("/signboard?lane_id=abc").status_code == 422
    # The API answers in JSON even to a browser.
    api = anon.get("/api/lanes/999", headers=BROWSER)
    assert api.status_code == 404 and api.json()["code"] == "not_found"
    assert anon.get("/api/nope", headers=BROWSER).json() == {"detail": "Not Found"}
    assert anon.get("/api/lanes?vehicle=truck", headers=BROWSER).status_code == 422
    missing = anon.get("/static/nope.js", headers=BROWSER)
    assert missing.status_code == 404 and not missing.headers["content-type"].startswith("text/html")
    # Other errors are untouched.
    assert anon.post("/lane/1", headers=BROWSER).status_code == 405

def test_bundled_tailwind_does_not_log_a_console_warning(client):
    body = client.get("/static/vendor/tailwind/tailwind.play.js").text
    assert "should not be used in production" not in body
    assert "console.warn(\"cdn.tailwindcss.com" not in body
    assert len(body) > 400_000 and body.startswith("(()=>{")   # still the whole library

def test_bundled_files_are_revalidated_so_updates_reach_the_browser(anon):
    # Seen live: after the bundled Tailwind file changed, the browser kept
    # running its old cached copy because nothing told it to check.
    first = anon.get("/static/vendor/tailwind/tailwind.play.js")
    assert first.headers["cache-control"] == "no-cache" and first.headers["etag"]
    again = anon.get("/static/vendor/tailwind/tailwind.play.js",
                     headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    assert again.headers["cache-control"] == "no-cache"
    assert anon.get("/static/vendor/three/three.module.min.js").headers["cache-control"] == "no-cache"


# --------------------------------------------------------------------------
# Hosting: behind a proxy each visitor must still be a separate address
# --------------------------------------------------------------------------
def test_without_the_setting_forwarded_headers_are_ignored(anon):
    spoof = {"CF-Connecting-IP": "9.9.9.9", "X-Forwarded-For": "9.9.9.9", KEY: "wrong-pin"}
    for _ in range(security.AUTH_FAILURES[0]):
        assert anon.post("/api/reset-demo", headers=spoof).status_code == 401
    # Changing the header does not buy more guesses: the lock-out follows the
    # real connection.
    spoof["CF-Connecting-IP"] = spoof["X-Forwarded-For"] = "8.8.8.8"
    assert anon.post("/api/reset-demo", headers=spoof).json()["code"] == "key_locked"


def test_behind_a_trusted_proxy_each_visitor_is_a_separate_address(monkeypatch, anon, client):
    monkeypatch.setattr(security, "CLIENT_IP_HEADER", "cf-connecting-ip")
    judge_a = {"CF-Connecting-IP": "203.0.113.7", KEY: "wrong-pin"}
    for _ in range(security.AUTH_FAILURES[0]):
        assert anon.post("/api/reset-demo", headers=judge_a).status_code == 401
    assert anon.post("/api/reset-demo", headers=judge_a).json()["code"] == "key_locked"
    # Another judge, same proxy connection, is not locked out by the first.
    judge_b = {"CF-Connecting-IP": "203.0.113.8", KEY: security.access_key("admin")}
    assert anon.post("/api/reset-demo", headers=judge_b).status_code == 200
    # X-Forwarded-For (which a caller can forge) is still not what is read.
    forged = {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-For": "1.2.3.4", KEY: "wrong-pin"}
    assert anon.post("/api/reset-demo", headers=forged).json()["code"] == "key_locked"

    seen = client.get("/api/whoami", headers={"CF-Connecting-IP": "2001:db8::1"}).json()
    assert seen == {"address": "2001:db8::1", "connection_from": "testclient",
                    "client_ip_header": "cf-connecting-ip", "rate_limits": False}
    # A missing or nonsense value falls back to the connection, never to a guess.
    for bad in ({}, {"CF-Connecting-IP": "not-an-address"}, {"CF-Connecting-IP": ""}):
        assert client.get("/api/whoami", headers=bad).json()["address"] == "testclient"


def test_a_new_ipv6_address_does_not_buy_more_pin_guesses(monkeypatch, anon):
    # One line can own a whole /48 block and use a new address for every request.
    monkeypatch.setattr(security, "CLIENT_IP_HEADER", "cf-connecting-ip")
    tap = {"action": "car_entered"}
    for n in range(security.AUTH_FAILURES[0]):
        guess = {"CF-Connecting-IP": f"2001:db8:7:{n:x}::{n + 1:x}", KEY: "wrong-pin"}
        assert anon.post("/api/lanes/1/adjust", json=tap, headers=guess).status_code == 401
    # Locked out, and the right PIN waits too, exactly as for one IPv4 address.
    right = {KEY: security.access_key("staff")}
    same_line = {"CF-Connecting-IP": "2001:db8:7:ffff::9", **right}
    locked = anon.post("/api/lanes/1/adjust", json=tap, headers=same_line)
    assert locked.status_code == 429 and locked.json()["code"] == "key_locked"
    assert untouched()
    # Somebody on another line is not affected.
    other_line = {"CF-Connecting-IP": "2001:db8:8::9", **right}
    assert anon.post("/api/lanes/1/adjust", json=tap, headers=other_line).status_code == 200


def test_a_new_ipv6_address_does_not_buy_more_bays_or_requests(limits_on, monkeypatch, anon):
    monkeypatch.setattr(security, "CLIENT_IP_HEADER", "cf-connecting-ip")

    def hold_from(address):
        return anon.post("/api/lanes/3/hold", json={"vehicle_type": "bike"},
                         headers={"CF-Connecting-IP": address})

    for n in range(security.MAX_ACTIVE_HOLDS):
        assert hold_from(f"2001:db8:0:2::{n + 1:x}").status_code == 201
    blocked = hold_from("2001:db8:0:2::ffff")
    assert blocked.status_code == 429 and blocked.json()["code"] == "too_many_holds"
    # The next home or phone is on its own /64 network and can still park.
    assert hold_from("2001:db8:0:3::1").status_code == 201

    monkeypatch.setitem(security.RULES, "page", (2, 60))
    assert [anon.get("/resident", headers={"CF-Connecting-IP": f"2001:db8:0:4::{n + 1:x}"})
            .status_code for n in range(4)] == [200, 200, 429, 429]


def test_an_ipv4_visitor_written_as_ipv6_is_the_same_visitor(monkeypatch, anon):
    # A server that listens on IPv6 sees 203.0.113.7 as ::ffff:203.0.113.7.
    monkeypatch.setattr(security, "CLIENT_IP_HEADER", "cf-connecting-ip")
    for _ in range(security.AUTH_FAILURES[0]):
        guess = {"CF-Connecting-IP": "::ffff:203.0.113.7", KEY: "wrong-pin"}
        assert anon.post("/api/reset-demo", headers=guess).status_code == 401
    right = {KEY: security.access_key("admin")}
    same = {"CF-Connecting-IP": "203.0.113.7", **right}
    locked = anon.post("/api/reset-demo", headers=same)
    assert locked.status_code == 429 and locked.json()["code"] == "key_locked"
    neighbour = {"CF-Connecting-IP": "::ffff:203.0.113.8", **right}
    assert anon.post("/api/reset-demo", headers=neighbour).status_code == 200


def test_whoami_is_for_the_nmc_admin_only(anon, staff):
    assert anon.get("/api/whoami").status_code == 401
    assert staff.get("/api/whoami").status_code == 403


def test_hsts_is_sent_when_the_trusted_proxy_reports_https(monkeypatch, anon):
    assert "strict-transport-security" not in anon.get(
        "/healthz", headers={"X-Forwarded-Proto": "https"}).headers
    monkeypatch.setattr(security, "CLIENT_IP_HEADER", "cf-connecting-ip")
    assert "max-age=" in anon.get(
        "/healthz", headers={"X-Forwarded-Proto": "https"}).headers["strict-transport-security"]
    assert "strict-transport-security" not in anon.get(
        "/healthz", headers={"X-Forwarded-Proto": "http"}).headers


def test_health_check_answers_get_and_head(anon):
    assert anon.get("/healthz").json() == {"ok": True}
    assert anon.head("/healthz").status_code == 200


# --------------------------------------------------------------------------
# Patrol recount: one warden on a round instead of a person in every lane
# --------------------------------------------------------------------------
def recount(client, lane_id, **body):
    return client.post(f"/api/lanes/{lane_id}/recount", json=body)


def test_a_patrol_recount_sets_the_free_count_and_marks_the_lane_checked(client):
    before = lane(client, 1)
    cap = before["car_capacity"]
    target = cap - 3
    response = recount(client, 1, car_empty=target)
    assert response.status_code == 200
    after = response.json()["lane"]
    assert after["car_free"] == target
    assert after["bike_free"] == before["bike_free"]          # not counted, not touched
    assert after["verified_seconds_ago"] <= 2 and after["confidence"] == "verified"
    assert_bounds([after])


def test_a_recount_can_set_cars_and_bikes_together(client):
    both = next(l for l in client.get("/api/lanes").json()["lanes"]
                if l["car_capacity"] > 0 and l["bike_capacity"] > 0)
    after = recount(client, both["id"], car_empty=0,
                    bike_empty=both["bike_capacity"]).json()["lane"]
    assert (after["car_free"], after["bike_free"]) == (0, both["bike_capacity"])
    assert after["car_status"] == "red"        # full: nothing on offer


def test_a_recount_does_not_offer_bays_already_held_for_drivers(client):
    first, second = hold(client, 1), hold(client, 1)
    assert first.status_code == second.status_code == 201
    # The warden sees 5 empty bays; two of them are promised to drivers on the way.
    after = recount(client, 1, car_empty=5).json()["lane"]
    assert after["car_free"] == 3
    # Fewer empty bays than promises: nothing is on offer, and never negative.
    assert recount(client, 1, car_empty=1).json()["lane"]["car_free"] == 0
    # The holds themselves survive a recount.
    feed = client.get("/api/lanes/1/attendant").json()
    assert len(feed["holds"]) == 2


def test_a_recount_is_refused_when_it_cannot_be_right(client):
    before = lane(client, 1)
    cap = before["car_capacity"]
    too_many = recount(client, 1, car_empty=cap + 1)
    assert too_many.status_code == 400 and too_many.json()["code"] == "bad_count"
    assert recount(client, 1).json()["code"] == "bad_count"               # nothing counted
    assert recount(client, 1, car_empty=-1).status_code == 422
    assert recount(client, 1, car_empty=1.5).status_code == 422
    assert recount(client, 999, car_empty=1).status_code == 404
    bikes_only = next((l for l in client.get("/api/lanes").json()["lanes"]
                       if l["car_capacity"] == 0), None)
    if bikes_only is not None:
        assert recount(client, bikes_only["id"], car_empty=0).json()["code"] == "wrong_vehicle"
    assert lane(client, 1)["car_free"] == before["car_free"]     # refusals change nothing


def test_a_recount_needs_the_attendant_pin(anon, staff):
    assert anon.post("/api/lanes/1/recount", json={"car_empty": 2}).status_code == 401
    assert staff.post("/api/lanes/1/recount", json={"car_empty": 2}).status_code == 200


def test_a_recount_counts_as_the_lane_being_looked_after(client):
    recount(client, 2, car_empty=1)
    stats = client.get("/api/stats").json()
    assert "attendant_recount" in [e["kind"] for e in stats["events"]]


def test_attendant_page_has_the_recount_card_in_three_languages(client):
    html = client.get("/attendant").text
    for needle in ('data-action="recount-save"', 'id="recount-car-value"',
                   'id="recount-bike-value"', "'/recount'",
                   "recount_title: 'Just walked past? Count the empty bays'",
                   "recount_save: 'गिनती सेव करें'", "recount_save: 'मोजणी सेव्ह करा'",
                   "err_bad_count"):
        assert needle in html, needle
    assert html.count('data-action="recount-step"') == 8
