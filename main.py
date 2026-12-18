"""GullyPark Nagpur - FastAPI app (JSON API + Jinja2 views).

Start manually with:  uvicorn main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Path as PathParam, Query, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from starlette.exceptions import HTTPException as StarletteHTTPException

import database as db
import security

BASE_DIR = Path(__file__).resolve().parent
CLEANUP_INTERVAL_SECONDS = 30

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# Tables + seed exist as soon as the module is imported, so the app also works
# when no lifespan runs (e.g. a bare TestClient).
db.init_db()


async def _cleanup_loop() -> None:
    """Background sweep so expired holds are released even when nobody is
    looking at the app. (Every availability query also expires holds.)"""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        with suppress(Exception):
            await run_in_threadpool(db.expire_holds)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    db.refresh_untouched_seed()
    db.expire_holds()
    security.print_keys()   # the PINs for the attendant and NMC pages
    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


# The interactive API docs describe every endpoint and load their viewer
# from a CDN, so they are off unless asked for (GULLYPARK_DOCS=1).
_DOCS = os.environ.get("GULLYPARK_DOCS", "").strip().lower() in ("1", "on", "true")
app = FastAPI(
    title="GullyPark Nagpur", version="2.2.0", lifespan=lifespan,
    docs_url="/docs" if _DOCS else None,
    redoc_url="/redoc" if _DOCS else None,
    openapi_url="/openapi.json" if _DOCS else None,
)
# Rate limits, request-size cap and hardening headers on every response.
app.add_middleware(security.SecurityMiddleware)

# Three.js is bundled in ./static so the 3D view needs no internet. Browsers
# refuse module scripts with the wrong type, and Windows can map .js to
# text/plain in the registry, so the type is pinned here.
mimetypes.add_type("text/javascript", ".js")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


# --------------------------------------------------------------------------
# Error mapping. Every error carries a stable ``code`` so the UI can show the
# message in the user's language.
# --------------------------------------------------------------------------
@app.exception_handler(db.NotFound)
async def _not_found(_: Request, exc: db.NotFound) -> JSONResponse:
    return JSONResponse(status_code=404,
                        content={"detail": str(exc), "code": exc.code})


@app.exception_handler(db.Rejected)
async def _rejected(_: Request, exc: db.Rejected) -> JSONResponse:
    return JSONResponse(status_code=400,
                        content={"detail": str(exc), "code": exc.code})


def _wants_page(request: Request) -> bool:
    """A person in a browser opening a page address - not a script, and not
    the API. Only they get the readable "not found" page."""
    return (not request.url.path.startswith(("/api/", "/static/"))
            and request.method == "GET"
            and "text/html" in request.headers.get("accept", ""))


def _not_found_page(request: Request, lane_missing: bool) -> HTMLResponse:
    return _page(request, "notfound.html", active="", status_code=404,
                 lane_missing=lane_missing)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    # An old QR code or a mistyped address: show a page with a way back,
    # not {"detail": "Not Found"}.
    if exc.status_code == 404 and _wants_page(request):
        return _not_found_page(request, exc.detail == "Lane not found")
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def _invalid(request: Request, exc: RequestValidationError):
    if _wants_page(request):   # e.g. /lane/abc or /signboard?lane_id=abc
        return _not_found_page(request, lane_missing=True)
    # Say which field is wrong and why, but do not echo the caller's input
    # back. (FastAPI's default reply includes it, and crashed with a 500
    # when that input was NaN or Infinity.)
    problems = [
        {"loc": [str(part) for part in err.get("loc", ())],
         "msg": str(err.get("msg", "Invalid value.")),
         "type": str(err.get("type", "value_error"))}
        for err in exc.errors()
    ]
    return JSONResponse(status_code=422,
                        content={"detail": problems, "code": "invalid"})


@app.exception_handler(db.TooMany)
async def _too_many(_: Request, exc: db.TooMany) -> JSONResponse:
    return JSONResponse(status_code=429,
                        content={"detail": str(exc), "code": exc.code})


@app.exception_handler(security.AccessDenied)
async def _access_denied(_: Request, exc: security.AccessDenied) -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse(
        status_code=exc.status, headers=headers,
        content={"detail": exc.detail, "code": exc.code, "role": exc.role},
    )


@app.exception_handler(db.Conflict)
async def _conflict(_: Request, exc: db.Conflict) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": str(exc), "code": exc.code, **exc.payload},
    )


# --------------------------------------------------------------------------
# Request bodies
# --------------------------------------------------------------------------
Vehicle = Literal["car", "bike"]
# A hold's reservation token is 32 hex characters; nothing longer is valid.
Token = PathParam(min_length=1, max_length=64)
StaffOnly = Depends(security.require_staff)   # attendant PIN or NMC admin PIN
AdminOnly = Depends(security.require_admin)   # NMC admin PIN


class HoldRequest(BaseModel):
    vehicle_type: Vehicle
    client_id: Optional[str] = Field(
        default=None, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    # Seconds the driver spent looking in the app before holding. Out-of-range
    # values are ignored rather than rejected, so a hold never fails on this.
    searched_seconds: Optional[float] = None
    # Numbered bay picked in the 3D view. Optional. ``bay_id`` is the ID as
    # the driver sees it ("BAY C-04"); ``bay`` is the short form ("C-04")
    # that older clients send. Either works; ``bay_id`` wins if both come.
    bay_id: Optional[str] = Field(default=None, max_length=16)
    bay: Optional[str] = Field(default=None, max_length=8)


class ReleaseRequest(BaseModel):
    token: str = Field(min_length=1, max_length=64)


class ReportRequest(BaseModel):
    reason: Literal["full", "blocked"] = "full"


class AdjustRequest(BaseModel):
    action: Literal[
        "car_entered", "car_left", "bike_entered", "bike_left",
        "toggle_blocked", "verify",
    ]


class RecountRequest(BaseModel):
    """Empty bays counted on a walk past. Leave out a vehicle you did not count."""
    car_empty: Optional[int] = Field(default=None, ge=0, le=2000)
    bike_empty: Optional[int] = Field(default=None, ge=0, le=2000)


class SurveyRequest(BaseModel):
    bucket: Literal["lt5", "5to10", "10to20", "gt20"]


class ResidentFeedbackRequest(BaseModel):
    kind: Literal["gate_blocked", "too_crowded", "nuisance", "unsafe", "all_fine"]


class KerbCountRequest(BaseModel):
    main_road: str = Field(min_length=1, max_length=80)
    count: int = Field(ge=0, le=500)
    source: Literal["attendant", "official"] = "attendant"
    as_baseline: bool = False

    _plain = field_validator("main_road")(security.plain_text)


class LaneCreateRequest(BaseModel):
    name: str = Field(min_length=3, max_length=80)
    area: str = Field(min_length=2, max_length=40)
    main_road: str = Field(min_length=2, max_length=60)
    car_capacity: int = Field(ge=0, le=500)
    bike_capacity: int = Field(ge=0, le=500)
    width_label: str = Field(max_length=40)
    legal_status: str = Field(max_length=40)
    walk_minutes: int = Field(ge=1, le=30)
    walk_metres: int = Field(ge=5, le=2000)
    lat: float = Field(allow_inf_nan=False)
    lng: float = Field(allow_inf_nan=False)
    phase: Literal[1, 2, 3] = 1
    # e.g. "3 min walk to Sitabuldi Metro Interchange". Optional.
    metro_tag: Optional[str] = Field(default=None, max_length=80)

    @field_validator("name", "area", "main_road", "metro_tag")
    @classmethod
    def _plain(cls, value: Optional[str]) -> Optional[str]:
        return value if value is None else security.plain_text(value)


# --------------------------------------------------------------------------
# HTML views
# --------------------------------------------------------------------------
def _page(request: Request, name: str, **context) -> HTMLResponse:
    context.setdefault("hold_seconds", db.HOLD_SECONDS)
    context.setdefault("i18n", False)  # True -> EN / Hindi / Marathi switch
    # Every inline script carries this one-time value; the policy lets only
    # those scripts (and files from this server) run.
    nonce = security.new_nonce()
    context["csp_nonce"] = nonce
    status_code = context.pop("status_code", 200)
    response = templates.TemplateResponse(
        request, name, context, status_code=status_code)
    response.headers["Content-Security-Policy"] = security.page_csp(nonce)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/", response_class=HTMLResponse)
def driver_view(request: Request) -> HTMLResponse:
    return _page(
        request, "driver.html", active="driver", i18n=True,
        lanes=db.list_lanes(), corridors=db.CORRIDORS, focus_lane=None,
    )


@app.get("/lane/{lane_id}", response_class=HTMLResponse)
def lane_view(request: Request, lane_id: int) -> HTMLResponse:
    try:
        focus = db.get_lane(lane_id)
    except db.NotFound:
        raise HTTPException(status_code=404, detail="Lane not found")
    return _page(
        request, "driver.html", active="driver", i18n=True,
        lanes=db.list_lanes(), corridors=db.CORRIDORS, focus_lane=focus,
    )


@app.get("/attendant", response_class=HTMLResponse)
def attendant_view(request: Request) -> HTMLResponse:
    return _page(request, "attendant.html", active="attendant", i18n=True,
                 lanes=db.list_lanes())


@app.get("/resident", response_class=HTMLResponse)
def resident_view(request: Request, lane_id: Optional[int] = None) -> HTMLResponse:
    lanes = db.list_lanes()
    if lane_id is not None and all(l["id"] != lane_id for l in lanes):
        raise HTTPException(status_code=404, detail="Lane not found")
    return _page(request, "resident.html", active="resident", i18n=True,
                 lanes=lanes, selected_id=lane_id or lanes[0]["id"])


@app.get("/admin", response_class=HTMLResponse)
def admin_view(request: Request) -> HTMLResponse:
    return _page(request, "admin.html", active="admin", stats=db.stats())


@app.get("/signboard", response_class=HTMLResponse)
def signboard_view(request: Request, lane_id: int = 1) -> HTMLResponse:
    lanes = db.list_lanes()
    selected = next((l for l in lanes if l["id"] == lane_id), None)
    if selected is None:
        raise HTTPException(status_code=404, detail="Lane not found")
    return _page(request, "signboard.html", active="signboard",
                 lanes=lanes, lane=selected)


# --------------------------------------------------------------------------
# JSON API - lanes
# --------------------------------------------------------------------------
@app.get("/api/lanes")
def api_lanes(vehicle: Optional[Vehicle] = Query(default=None)) -> dict:
    return {"lanes": db.list_lanes(vehicle), "hold_seconds": db.HOLD_SECONDS}


@app.post("/api/lanes", status_code=201)
def api_create_lane(body: LaneCreateRequest, _role: str = AdminOnly) -> dict:
    """NMC registers a new side lane (pilot -> city growth)."""
    return {"lane": db.create_lane(**body.model_dump())}


@app.get("/api/lanes/{lane_id}")
def api_lane(lane_id: int,
             vehicle: Optional[Vehicle] = Query(default=None)) -> dict:
    return db.get_lane(lane_id, vehicle)


@app.post("/api/lanes/{lane_id}/hold", status_code=201)
def api_hold(lane_id: int, body: HoldRequest, request: Request) -> dict:
    hold = db.create_hold(lane_id, body.vehicle_type, body.client_id,
                          body.searched_seconds, body.bay_id or body.bay,
                          holder=security.source_tag(request),
                          max_active=security.MAX_ACTIVE_HOLDS)
    return {"hold": hold, "lane": db.get_lane(lane_id, body.vehicle_type)}


@app.post("/api/lanes/{lane_id}/release")
def api_release_in_lane(lane_id: int, body: ReleaseRequest) -> dict:
    """Release a hold (or a parked bay) by its reservation token."""
    hold = db.release_hold(body.token, lane_id)
    return {"hold": hold, "lane": db.get_lane(lane_id)}


@app.post("/api/lanes/{lane_id}/report")
def api_report(lane_id: int, body: Optional[ReportRequest] = None) -> dict:
    reason = body.reason if body else "full"
    return {"lane": db.report_lane(lane_id, reason)}


@app.post("/api/lanes/{lane_id}/clear-report")
@app.post("/api/lanes/{lane_id}/clear-reports")
def api_clear_reports(lane_id: int, _role: str = StaffOnly) -> dict:
    return {"lane": db.clear_reports(lane_id)}


@app.post("/api/lanes/{lane_id}/adjust")
def api_adjust(lane_id: int, body: AdjustRequest, _role: str = StaffOnly) -> dict:
    return {"lane": db.adjust_lane(lane_id, body.action)}


@app.post("/api/lanes/{lane_id}/recount")
def api_recount(lane_id: int, body: RecountRequest, _role: str = StaffOnly) -> dict:
    return {"lane": db.recount_lane(lane_id, body.car_empty, body.bike_empty)}


@app.get("/api/lanes/{lane_id}/attendant")
def api_attendant_feed(lane_id: int, _role: str = StaffOnly) -> dict:
    # Staff only: the feed carries the reservation token of every active
    # hold (for the "arrived" button), and a token is what lets someone
    # confirm or release that hold.
    return db.attendant_feed(lane_id)


@app.post("/api/lanes/{lane_id}/resident-feedback", status_code=201)
def api_resident_feedback(lane_id: int, body: ResidentFeedbackRequest) -> dict:
    return {"lane": db.add_resident_feedback(lane_id, body.kind)}


@app.post("/api/resident-feedback/{feedback_id}/resolve")
def api_resolve_resident_feedback(feedback_id: int, _role: str = StaffOnly) -> dict:
    return {"lane": db.resolve_resident_feedback(feedback_id)}


# --------------------------------------------------------------------------
# JSON API - holds
# --------------------------------------------------------------------------
@app.get("/api/holds/{token}")
def api_get_hold(token: str = Token) -> dict:
    return {"hold": db.get_hold(token)}


@app.post("/api/holds/{token}/confirm")
def api_confirm_hold(token: str = Token) -> dict:
    return {"hold": db.confirm_hold(token)}


@app.post("/api/holds/{token}/release")
def api_release_hold(token: str = Token) -> dict:
    return {"hold": db.release_hold(token)}


@app.post("/api/holds/{token}/survey")
def api_survey_hold(body: SurveyRequest, token: str = Token) -> dict:
    return {"hold": db.survey_hold(token, body.bucket)}


# --------------------------------------------------------------------------
# JSON API - impact measurement + admin
# --------------------------------------------------------------------------
@app.get("/api/kerb-counts")
def api_kerb_counts() -> dict:
    return db.kerb_summary()


@app.post("/api/kerb-counts", status_code=201)
def api_record_kerb_count(body: KerbCountRequest, role: str = StaffOnly) -> dict:
    if body.source == "official" and role != "admin":
        raise security.AccessDenied(
            403, "admin_key_required",
            "An official count needs the NMC admin PIN.", "admin")
    return {"kerb": db.record_kerb_count(
        body.main_road, body.count, body.source, body.as_baseline)}


@app.get("/api/stats")
def api_stats() -> dict:
    return db.stats()


@app.post("/api/simulate-rush-hour")
def api_simulate_rush_hour(_role: str = AdminOnly) -> dict:
    return {"ok": True, "stats": db.simulate_rush_hour()}


@app.post("/api/reset-demo")
def api_reset_demo(_role: str = AdminOnly) -> dict:
    db.reset_db()
    return {"ok": True, "stats": db.stats()}


@app.get("/api/whoami")
def api_whoami(request: Request, _role: str = AdminOnly) -> dict:
    """NMC admin only. After deploying behind a proxy, open this to check the
    server sees YOUR address and not the proxy's (see README, "Deploy")."""
    client = request.scope.get("client")
    return {
        "address": security.client_address(request.scope),
        "connection_from": client[0] if client else None,
        "client_ip_header": security.CLIENT_IP_HEADER or None,
        "rate_limits": security.RATE_LIMITS_ON,
    }


@app.head("/healthz", include_in_schema=False)
@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}
