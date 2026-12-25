import asyncio
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import ssl
import time
import urllib.parse
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.middleware.sessions import SessionMiddleware

from ics import APP_TZ, export_ics, parse_ics
from recurrence import MAX_YEAR, MIN_YEAR, build_rule, check_rule

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "calendar.db"

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
PUBLIC_VIEW = os.environ.get("PUBLIC_VIEW", "true").lower() in ("1", "true", "yes")
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")
APP_TITLE = os.environ.get("APP_TITLE", "My Calendar")

if ADMIN_PASSWORD in ("", "change-me-please"):  # the .env.example value is public knowledge
    ADMIN_PASSWORD = secrets.token_urlsafe(12)
    print(f"[calendar] ADMIN_PASSWORD is not set (or still the example value). Temporary password for '{ADMIN_USERNAME}': {ADMIN_PASSWORD}", flush=True)


def load_secret_key() -> str:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    path = DATA_DIR / ".secret_key"
    if path.exists():
        return path.read_text().strip()
    key = secrets.token_urlsafe(48)
    path.touch(mode=0o600)
    path.write_text(key)
    return key


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS calendars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    color TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    calendar_id INTEGER NOT NULL REFERENCES calendars(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    all_day INTEGER NOT NULL DEFAULT 0,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    memo TEXT NOT NULL DEFAULT '',
    rrule TEXT,
    exdates TEXT NOT NULL DEFAULT '[]',
    uid TEXT UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_events_range ON events(start, end);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    calendar_id INTEGER NOT NULL UNIQUE REFERENCES calendars(id) ON DELETE CASCADE,
    url TEXT NOT NULL,
    interval_minutes INTEGER NOT NULL DEFAULT 60,
    last_attempt_at TEXT,
    last_synced_at TEXT,
    last_error TEXT,
    event_count INTEGER NOT NULL DEFAULT 0
);
"""


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
        if "color" not in cols:
            conn.execute("ALTER TABLE events ADD COLUMN color TEXT")


init_db()


def get_setting(key: str, default: str = "") -> str:
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str):
    with db() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def hide_past_enabled() -> bool:
    return get_setting("hide_past", "0") == "1"

# ---------------------------------------------------------------- app & auth

@asynccontextmanager
async def lifespan(_app):
    bootstrap_calendars()
    task = asyncio.create_task(subscription_loop())
    yield
    task.cancel()


SECRET_KEY = load_secret_key()
SESSION_MAX_AGE = 60 * 60 * 24 * 7


# ---- session generation: every session carries the generation it was issued under;
# bumping the stored counter (logout-all, changed credentials) kills all older cookies.

def session_generation() -> int:
    try:
        return int(get_setting("session_gen", "1"))
    except ValueError:
        return 1


def bump_session_generation() -> int:
    with db() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES ('session_gen', '2') "
                     "ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)")
        return int(conn.execute("SELECT value FROM settings WHERE key = 'session_gen'").fetchone()["value"])


def revoke_sessions_if_credentials_changed():
    """A changed ADMIN_USERNAME/ADMIN_PASSWORD in .env invalidates every existing session."""
    fp = hmac.new(SECRET_KEY.encode(), f"{ADMIN_USERNAME}\0{ADMIN_PASSWORD}".encode(), hashlib.sha256).hexdigest()
    old = get_setting("credentials_fp", "")
    if old and not hmac.compare_digest(old, fp):
        print(f"[calendar] admin credentials changed; sessions revoked (generation {bump_session_generation()})",
              flush=True)
    if old != fp:
        set_setting("credentials_fp", fp)


revoke_sessions_if_credentials_changed()


# ---- real client address: X-Forwarded-For is honoured only from the edge proxy.
# TRUSTED_PROXIES is a comma list of IPs, CIDRs or hostnames (re-resolved every minute,
# so a recreated Caddy container with a new address keeps working). Anything else on
# the shared docker network that talks to us directly is seen as its own address.

TRUSTED_PROXIES = [p.strip() for p in os.environ.get("TRUSTED_PROXIES", "127.0.0.1").split(",") if p.strip()]
_trusted_cache: tuple[float, list] = (0.0, [])


def trusted_proxy_nets() -> list:
    global _trusted_cache
    now = time.monotonic()
    if now - _trusted_cache[0] < 60:
        return _trusted_cache[1]
    nets = []
    for item in TRUSTED_PROXIES:
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
            continue
        except ValueError:
            pass
        try:
            addrs = {ai[4][0] for ai in socket.getaddrinfo(item, None, proto=socket.IPPROTO_TCP)}
        except OSError:
            addrs = set()
        if len(addrs) == 1:
            nets.append(ipaddress.ip_network(addrs.pop()))
        elif addrs:
            # several containers answer to this name (alias collision): trust none of them
            print(f"[calendar] trusted proxy '{item}' resolves to {len(addrs)} addresses; ignoring it", flush=True)
    _trusted_cache = (now, nets)
    return nets


def is_trusted_proxy(host: Optional[str]) -> bool:
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return any(ip in net for net in trusted_proxy_nets())


class ProxyHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("client") and is_trusted_proxy(scope["client"][0]):
            headers = dict(scope["headers"])
            proto = headers.get(b"x-forwarded-proto", b"").decode("latin1").strip()
            if proto in ("http", "https"):
                scope["scheme"] = proto
            # walk right to left: the first hop that is not one of our proxies is the client
            hops = [h.strip() for h in headers.get(b"x-forwarded-for", b"").decode("latin1").split(",") if h.strip()]
            for hop in reversed(hops):
                if not is_trusted_proxy(hop):
                    scope["client"] = (hop, 0)
                    break
        await self.app(scope, receive, send)


# ---- CSRF: SameSite=Lax cookies still ride along on requests from any *.yunn.dev
# sibling (same *site*), so every state-changing request must prove it is same-*origin*.

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def same_origin_request(headers: dict) -> bool:
    site = headers.get(b"sec-fetch-site")
    if site is not None:
        return site == b"same-origin"
    origin = headers.get(b"origin")
    host = headers.get(b"host")
    if not origin or not host or origin == b"null":
        return False
    parsed = urllib.parse.urlsplit(origin.decode("latin1"))
    return parsed.scheme in ("http", "https") and parsed.netloc.lower() == host.decode("latin1").lower()


CSP = ("default-src 'self'; script-src 'self'; "
       "style-src 'self' https://cdn.jsdelivr.net; font-src 'self' https://cdn.jsdelivr.net; "
       "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'none'")


MAX_ICS_BYTES = 10 * 1024 * 1024
MAX_JSON_BYTES = 128 * 1024


def limited_receive(receive, limit: int):
    """FastAPI reads the whole body before it runs the login check, so without a cap
    anyone could make the server swallow gigabytes. Also covers chunked bodies."""
    total = 0

    async def wrapped():
        nonlocal total
        message = await receive()
        total += len(message.get("body", b""))
        if total > limit:
            raise HTTPException(413, "요청이 너무 큽니다.")
        return message
    return wrapped


class SecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers", []))
                hdrs.append((b"content-security-policy", CSP.encode()))
                hdrs.append((b"x-content-type-options", b"nosniff"))
                message["headers"] = hdrs
            await send(message)

        if scope["method"] not in SAFE_METHODS and not same_origin_request(dict(scope["headers"])):
            res = JSONResponse({"detail": "교차 출처 요청은 허용되지 않습니다."}, status_code=403)
            return await res(scope, receive, send_with_headers)
        limit = MAX_ICS_BYTES + 64 * 1024 if scope["path"] == "/api/import" else MAX_JSON_BYTES
        length = dict(scope["headers"]).get(b"content-length", b"")
        if length.isdigit() and int(length) > limit:
            res = JSONResponse({"detail": "요청이 너무 큽니다."}, status_code=413, headers={"Connection": "close"})
            return await res(scope, receive, send_with_headers)
        await self.app(scope, limited_receive(receive, limit), send_with_headers)


app = FastAPI(title=APP_TITLE, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    session_cookie="cal_session",
    max_age=SESSION_MAX_AGE,
    same_site="lax",
    https_only=COOKIE_SECURE,
)
app.add_middleware(SecurityMiddleware)
app.add_middleware(ProxyHeadersMiddleware)  # outermost: fixes the client address first
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

_failed: dict[str, list[float]] = {}
LOCK_WINDOW = 300
MAX_FAILS = 5
MAX_TRACKED_IPS = 4096
# Per-IP limits alone are useless against an attacker with many addresses, so also cap
# failures site-wide. While tripped, login is closed for everyone (the admin included)
# until the window drains — a lockout beats an unbounded guessing rate.
GLOBAL_WINDOW = 900
GLOBAL_MAX_FAILS = 30
_global_failed: deque = deque()


def forget_stale_failures(now: float):
    """Drop expired buckets so a flood of distinct client addresses cannot grow this
    dict without bound (every miss adds a key; only a success removes one)."""
    if len(_failed) <= MAX_TRACKED_IPS:
        return
    for ip, times in list(_failed.items()):
        if all(now - t >= LOCK_WINDOW for t in times):
            del _failed[ip]


def is_authed(request: Request) -> bool:
    if request.session.get("user") != ADMIN_USERNAME:
        return False
    if request.session.get("gen") != session_generation():
        request.session.clear()  # revoked: drop the stale cookie too
        return False
    return True


def require_auth(request: Request):
    if not is_authed(request):
        raise HTTPException(401, "로그인이 필요합니다.")


def require_view(request: Request):
    if not PUBLIC_VIEW and not is_authed(request):
        raise HTTPException(401, "로그인이 필요합니다.")


@app.get("/")
def index(request: Request):
    if not PUBLIC_VIEW and not is_authed(request):
        return RedirectResponse("/login", status_code=302)
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/login")
def login_page(request: Request):
    if is_authed(request):
        return RedirectResponse("/", status_code=302)
    return FileResponse(STATIC_DIR / "login.html", headers={"Cache-Control": "no-cache"})


class LoginBody(BaseModel):
    username: str
    password: str


# async on purpose: the 0.5s penalty below must not hold a worker thread. FastAPI runs
# a plain `def` endpoint in a bounded threadpool that every other endpoint here shares,
# so sleeping in one let a few dozen concurrent wrong passwords stall the whole site.
@app.post("/api/login")
async def login(body: LoginBody, request: Request):
    ip = request.client.host if request.client else "?"
    now = time.time()
    forget_stale_failures(now)
    while _global_failed and now - _global_failed[0] >= GLOBAL_WINDOW:
        _global_failed.popleft()
    fails = [t for t in _failed.get(ip, []) if now - t < LOCK_WINDOW]
    if len(fails) >= MAX_FAILS or len(_global_failed) >= GLOBAL_MAX_FAILS:
        raise HTTPException(429, "로그인 시도가 너무 많습니다. 잠시 후 다시 시도하세요.")
    ok_user = hmac.compare_digest(body.username.encode("utf-8", "surrogatepass"), ADMIN_USERNAME.encode())
    ok_pass = hmac.compare_digest(body.password.encode("utf-8", "surrogatepass"), ADMIN_PASSWORD.encode())
    if not (ok_user and ok_pass):
        fails.append(now)
        _failed[ip] = fails
        _global_failed.append(now)
        await asyncio.sleep(0.5)
        raise HTTPException(401, "아이디 또는 비밀번호가 올바르지 않습니다.")
    _failed.pop(ip, None)
    request.session.clear()
    request.session["user"] = ADMIN_USERNAME
    request.session["gen"] = session_generation()
    return {"ok": True}


@app.post("/api/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.post("/api/logout-all", dependencies=[Depends(require_auth)])
def logout_all(request: Request):
    """Sign out every device: bump the generation so all issued cookies stop working."""
    bump_session_generation()
    request.session.clear()
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    return {"authenticated": is_authed(request), "title": APP_TITLE, "public_view": PUBLIC_VIEW,
            "hide_past": hide_past_enabled()}


class SettingsBody(BaseModel):
    hide_past: bool


@app.put("/api/settings", dependencies=[Depends(require_auth)])
def update_settings(body: SettingsBody):
    set_setting("hide_past", "1" if body.hide_past else "0")
    return {"hide_past": body.hide_past}


# ---------------------------------------------------------------- past-event masking (for visitors)

def should_mask(request: Request) -> bool:
    return not is_authed(request) and hide_past_enabled()


def today_str() -> str:
    return datetime.now(APP_TZ).date().isoformat()


def last_day(ev: dict) -> str:
    """Last calendar day an event occupies (a timed event ending at 00:00 doesn't count the next day)."""
    sd, ed = ev["start"][:10], ev["end"][:10]
    if not ev["all_day"] and ed > sd and ev["end"][11:16] == "00:00":
        ed = (date.fromisoformat(ed) - timedelta(days=1)).isoformat()
    return ed


def is_past(ev: dict, today: str) -> bool:
    return last_day(ev) < today


def series_ended(ev: dict, today: str) -> bool:
    """True when nothing of this event is left in the present or future.

    A plain event is simply over once its last day has passed. A recurring one is
    not: it keeps coming back, so its title legitimately shows up in future months
    and hiding it would be pointless. But a series with UNTIL/COUNT in the past is
    as finished as a plain event, and used to keep its title in the detail view,
    in search results and in the exported file while the month view already hid it.
    """
    if not ev.get("rrule"):
        return is_past(ev, today)
    all_day = bool(ev["all_day"])
    try:
        start = parse_point(ev["start"], all_day)
        end = parse_point(ev["end"], all_day)
        span = (end - start) + (timedelta(days=1) if all_day else timedelta(0))
        rs = build_rule(ev["rrule"], start)
        exdates = ev.get("exdates") or []
        if isinstance(exdates, str):
            exdates = json.loads(exdates or "[]")
        for ex in exdates:
            try:
                rs.exdate(parse_point(ex, all_day))
            except ValueError:
                pass
        # an occurrence that started earlier but still runs today has not passed
        return rs.after(datetime.fromisoformat(today) - span, inc=True) is None
    except Exception:
        # unreadable rule: expand() falls back to the single start date, so judge it that way
        return is_past(ev, today)


def mask(ev: dict) -> dict:
    """Keep only when it happened: no title, place, notes, or identifiers."""
    ev.update(title="", location="", memo="", uid=None, rrule=None, exdates=[], masked=True)
    return ev


# ---------------------------------------------------------------- calendars

class CalendarBody(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")


@app.get("/api/calendars", dependencies=[Depends(require_view)])
def list_calendars(request: Request):
    authed = is_authed(request)
    with db() as conn:
        rows = conn.execute(
            "SELECT c.*, (SELECT COUNT(*) FROM events e WHERE e.calendar_id = c.id) AS event_count, "
            "s.id AS sub_id, s.url AS sub_url, s.interval_minutes AS sub_interval, "
            "s.last_synced_at AS sub_synced_at, s.last_error AS sub_error "
            "FROM calendars c LEFT JOIN subscriptions s ON s.calendar_id = c.id ORDER BY c.id"
        ).fetchall()
    out = []
    for r in rows:
        cal = {k: r[k] for k in ("id", "name", "color", "created_at", "event_count")}
        if r["sub_id"]:
            cal["subscription"] = {
                "id": r["sub_id"],
                "interval_minutes": r["sub_interval"],
                "last_synced_at": r["sub_synced_at"],
            }
            if authed:  # feed URLs often embed a private token; errors name hosts
                cal["subscription"]["url"] = r["sub_url"]
                cal["subscription"]["last_error"] = r["sub_error"]
        else:
            cal["subscription"] = None
        out.append(cal)
    return out


@app.post("/api/calendars", dependencies=[Depends(require_auth)])
def create_calendar(body: CalendarBody):
    with db() as conn:
        cur = conn.execute("INSERT INTO calendars (name, color) VALUES (?, ?)", (body.name, body.color))
        return {"id": cur.lastrowid, "name": body.name, "color": body.color}


@app.put("/api/calendars/{cal_id}", dependencies=[Depends(require_auth)])
def update_calendar(cal_id: int, body: CalendarBody):
    with db() as conn:
        cur = conn.execute("UPDATE calendars SET name = ?, color = ? WHERE id = ?", (body.name, body.color, cal_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "캘린더를 찾을 수 없습니다.")
    return {"ok": True}


@app.delete("/api/calendars/{cal_id}", dependencies=[Depends(require_auth)])
def delete_calendar(cal_id: int):
    with db() as conn:
        if conn.execute("SELECT COUNT(*) FROM calendars").fetchone()[0] <= 1:
            raise HTTPException(400, "마지막 캘린더는 삭제할 수 없습니다.")
        conn.execute("DELETE FROM calendars WHERE id = ?", (cal_id,))
    return {"ok": True}


# ---------------------------------------------------------------- events

def parse_point(value: str, all_day: bool) -> datetime:
    return datetime.fromisoformat(value + "T00:00" if all_day else value)


def fmt_point(value: datetime, all_day: bool) -> str:
    return value.strftime("%Y-%m-%d") if all_day else value.strftime("%Y-%m-%dT%H:%M")


class EventBody(BaseModel):
    calendar_id: int
    title: str = Field(min_length=1, max_length=200)
    all_day: bool = False
    start: str
    end: str
    location: str = Field(default="", max_length=300)
    memo: str = Field(default="", max_length=5000)
    rrule: Optional[str] = Field(default=None, max_length=500)
    color: Optional[str] = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")

    @field_validator("rrule")
    @classmethod
    def check_rrule(cls, v):
        if v in (None, ""):
            return None
        v = v.removeprefix("RRULE:")
        try:
            check_rule(v)
        except Exception:
            raise ValueError("잘못된 반복 규칙입니다.")
        return v

    def normalized(self):
        try:
            s = parse_point(self.start[:10] if self.all_day else self.start[:16], self.all_day)
            e = parse_point(self.end[:10] if self.all_day else self.end[:16], self.all_day)
        except ValueError:
            raise HTTPException(422, "날짜 형식이 올바르지 않습니다.")
        if e < s:
            raise HTTPException(422, "종료 시간이 시작 시간보다 빠릅니다.")
        return fmt_point(s, self.all_day), fmt_point(e, self.all_day)


def row_to_event(row, calendars) -> dict:
    ev = dict(row)
    ev["all_day"] = bool(ev["all_day"])
    ev["exdates"] = json.loads(ev["exdates"] or "[]")
    cal = calendars.get(ev["calendar_id"])
    ev["event_color"] = ev.get("color")
    ev["color"] = ev.get("color") or (cal["color"] if cal else "#999999")
    ev["calendar_name"] = cal["name"] if cal else ""
    return ev


def expand(ev: dict, range_start: datetime, range_end: datetime) -> list[dict]:
    all_day = ev["all_day"]
    start = parse_point(ev["start"], all_day)
    end = parse_point(ev["end"], all_day)
    # all-day ends are inclusive dates; treat as end-of-day for overlap checks
    span = (end - start) + (timedelta(days=1) if all_day else timedelta(0))

    if not ev.get("rrule"):
        return [dict(ev, occurrence=ev["start"])]

    try:
        rs = build_rule(ev["rrule"], start)
        for ex in ev["exdates"]:
            try:
                rs.exdate(parse_point(ex, all_day))
            except ValueError:
                pass
        occs = rs.between(range_start - span, range_end, inc=True)[:1000]
    except Exception:
        occs = [start]

    out = []
    for occ in occs:
        occ_end_excl = occ + span
        if occ_end_excl <= range_start and not (span == timedelta(0) and occ == range_start):
            continue
        if occ >= range_end:
            continue
        occ_end = occ + (end - start)
        out.append(dict(
            ev,
            start=fmt_point(occ, all_day),
            end=fmt_point(occ_end, all_day),
            occurrence=fmt_point(occ, all_day),
        ))
    return out


@app.get("/api/events", dependencies=[Depends(require_view)])
def list_events(start: str, end: str, request: Request):
    try:
        rstart = datetime.fromisoformat(start[:10])
        rend = datetime.fromisoformat(end[:10])
    except ValueError:
        raise HTTPException(422, "start/end 는 YYYY-MM-DD 형식이어야 합니다.")
    # recurring events are expanded over this window, so an open-ended one is expensive
    if not (MIN_YEAR <= rstart.year and rend.year <= MAX_YEAR and rend - rstart <= timedelta(days=400)):
        raise HTTPException(422, "조회할 수 없는 기간입니다.")
    start, end = rstart.strftime("%Y-%m-%d"), rend.strftime("%Y-%m-%d")
    with db() as conn:
        calendars = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM calendars")}
        rows = conn.execute(
            "SELECT * FROM events WHERE "
            "(rrule IS NULL AND start < ? AND end >= ?) OR (rrule IS NOT NULL AND start < ?)",
            (end, start, end),
        ).fetchall()
    result = []
    for row in rows:
        result.extend(expand(row_to_event(row, calendars), rstart, rend))
    if should_mask(request):
        today = today_str()
        result = [mask(e) if is_past(e, today) else e for e in result]
    result.sort(key=lambda e: (e["start"], not e["all_day"], e["title"]))
    return result


@app.get("/api/search", dependencies=[Depends(require_view)])
def search_events(request: Request, q: str = Query(max_length=100)):
    q = q.strip()
    if not q:
        return []
    like = "%" + re.sub(r"([\\%_])", r"\\\1", q) + "%"
    with db() as conn:
        calendars = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM calendars")}
        rows = conn.execute(
            "SELECT * FROM events WHERE title LIKE ? ESCAPE '\\' OR location LIKE ? ESCAPE '\\' "
            "OR memo LIKE ? ESCAPE '\\' ORDER BY start DESC LIMIT 100",
            (like, like, like),
        ).fetchall()
    result = [row_to_event(r, calendars) for r in rows]
    if should_mask(request):
        today = today_str()
        result = [e for e in result if not series_ended(e, today)]
    return result


@app.get("/api/events/{event_id}", dependencies=[Depends(require_view)])
def get_event(event_id: int, request: Request):
    with db() as conn:
        calendars = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM calendars")}
        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if not row:
        raise HTTPException(404, "일정을 찾을 수 없습니다.")
    ev = row_to_event(row, calendars)
    if should_mask(request) and series_ended(ev, today_str()):
        mask(ev)
    return ev


def ensure_calendar(conn, cal_id: int):
    if not conn.execute("SELECT 1 FROM calendars WHERE id = ?", (cal_id,)).fetchone():
        raise HTTPException(422, "존재하지 않는 캘린더입니다.")
    if conn.execute("SELECT 1 FROM subscriptions WHERE calendar_id = ?", (cal_id,)).fetchone():
        raise HTTPException(400, "구독 캘린더의 일정은 원본에서만 수정할 수 있습니다.")


def ensure_event_writable(conn, event_id: int):
    row = conn.execute(
        "SELECT e.id, s.id AS sub FROM events e LEFT JOIN subscriptions s ON s.calendar_id = e.calendar_id "
        "WHERE e.id = ?", (event_id,)).fetchone()
    if not row:
        raise HTTPException(404, "일정을 찾을 수 없습니다.")
    if row["sub"]:
        raise HTTPException(400, "구독 캘린더의 일정은 원본에서만 수정할 수 있습니다.")


@app.post("/api/events", dependencies=[Depends(require_auth)])
def create_event(body: EventBody):
    s, e = body.normalized()
    with db() as conn:
        ensure_calendar(conn, body.calendar_id)
        cur = conn.execute(
            "INSERT INTO events (calendar_id, title, all_day, start, end, location, memo, rrule, color) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (body.calendar_id, body.title, int(body.all_day), s, e, body.location, body.memo, body.rrule, body.color),
        )
    return {"id": cur.lastrowid}


@app.put("/api/events/{event_id}", dependencies=[Depends(require_auth)])
def update_event(event_id: int, body: EventBody):
    s, e = body.normalized()
    with db() as conn:
        ensure_calendar(conn, body.calendar_id)
        ensure_event_writable(conn, event_id)
        old = conn.execute("SELECT all_day, rrule FROM events WHERE id = ?", (event_id,)).fetchone()
        if not old:
            raise HTTPException(404, "일정을 찾을 수 없습니다.")
        reset_ex = bool(old["all_day"]) != body.all_day or old["rrule"] != body.rrule
        conn.execute(
            "UPDATE events SET calendar_id=?, title=?, all_day=?, start=?, end=?, location=?, memo=?, rrule=?, color=?, "
            "exdates = CASE WHEN ? THEN '[]' ELSE exdates END, updated_at=datetime('now') WHERE id=?",
            (body.calendar_id, body.title, int(body.all_day), s, e, body.location, body.memo, body.rrule, body.color,
             int(reset_ex), event_id),
        )
    return {"ok": True}


@app.delete("/api/events/{event_id}", dependencies=[Depends(require_auth)])
def delete_event(event_id: int, occurrence: Optional[str] = None):
    """Delete the whole event, or only one occurrence of a recurring event."""
    with db() as conn:
        ensure_event_writable(conn, event_id)
        row = conn.execute("SELECT rrule, exdates FROM events WHERE id = ?", (event_id,)).fetchone()
        if not row:
            raise HTTPException(404, "일정을 찾을 수 없습니다.")
        if occurrence and row["rrule"]:
            ex = json.loads(row["exdates"] or "[]")
            if occurrence not in ex:
                ex.append(occurrence)
            conn.execute("UPDATE events SET exdates = ?, updated_at=datetime('now') WHERE id = ?",
                         (json.dumps(ex), event_id))
        else:
            conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
    return {"ok": True}


# ---------------------------------------------------------------- ics

SEED_DIR = Path(os.environ.get("SEED_DIR", BASE_DIR / "seed"))


def bootstrap_calendars():
    """On a fresh database, import seed/*.ics (one calendar per file); otherwise create an empty calendar."""
    with db() as conn:
        if conn.execute("SELECT COUNT(*) FROM calendars").fetchone()[0] > 0:
            return
        seeded = 0
        for path in sorted(SEED_DIR.glob("*.ics")) if SEED_DIR.is_dir() else []:
            try:
                raw = path.read_bytes()
                cal_name, events = parse_ics(raw)
            except Exception as exc:
                print(f"[calendar] seed {path.name} skipped: {exc}", flush=True)
                continue
            m = re.search(rb"X-APPLE-CALENDAR-COLOR:(#[0-9A-Fa-f]{6})", raw)
            color = m.group(1).decode() if m else "#5B8DEF"
            cal_id = conn.execute("INSERT INTO calendars (name, color) VALUES (?, ?)",
                                  ((cal_name or path.stem)[:50], color)).lastrowid
            created, _ = upsert_events(conn, cal_id, events)
            seeded += 1
            print(f"[calendar] seeded '{cal_name or path.stem}' with {created} events from {path.name}", flush=True)
        if not seeded:
            conn.execute("INSERT INTO calendars (name, color) VALUES (?, ?)", ("내 캘린더", "#5B8DEF"))


def upsert_events(conn, cal_id: int, events: list[dict], uid_prefix: str = "") -> tuple[int, int]:
    created = updated = 0
    for ev in events:
        uid = uid_prefix + ev["uid"] if ev["uid"] else None
        exists = uid and conn.execute("SELECT id FROM events WHERE uid = ?", (uid,)).fetchone()
        values = (cal_id, ev["title"], int(ev["all_day"]), ev["start"], ev["end"], ev["location"],
                  ev["memo"], ev["rrule"], json.dumps(ev["exdates"]))
        if exists:
            conn.execute(
                "UPDATE events SET calendar_id=?, title=?, all_day=?, start=?, end=?, location=?, memo=?, "
                "rrule=?, exdates=?, updated_at=datetime('now') WHERE id=?",
                values + (exists["id"],),
            )
            updated += 1
        else:
            conn.execute(
                "INSERT INTO events (calendar_id, title, all_day, start, end, location, memo, rrule, exdates, uid) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values + (uid,),
            )
            created += 1
    return created, updated


@app.post("/api/import", dependencies=[Depends(require_auth)])
async def import_ics(file: UploadFile = File(...), calendar_id: str = Form("new"), color: str = Form("#F5A623")):
    raw = await file.read(MAX_ICS_BYTES + 1)
    if len(raw) > MAX_ICS_BYTES:
        raise HTTPException(413, "파일이 너무 큽니다 (최대 10MB).")
    try:
        cal_name, events = await asyncio.to_thread(parse_ics, raw)
    except Exception as exc:
        raise HTTPException(422, f"ICS 파일을 읽을 수 없습니다: {exc}")
    if not events:
        raise HTTPException(422, "가져올 일정이 없습니다.")

    with db() as conn:
        if calendar_id == "new":
            name = (cal_name or Path(file.filename or "가져온 캘린더").stem or "가져온 캘린더")[:50]
            if not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
                color = "#F5A623"
            # re-importing the same file reuses its calendar instead of creating a duplicate
            same = conn.execute(
                "SELECT id FROM calendars WHERE name = ? AND id NOT IN (SELECT calendar_id FROM subscriptions)",
                (name,)).fetchone()
            if same:
                cal_id = same["id"]
            else:
                cal_id = conn.execute("INSERT INTO calendars (name, color) VALUES (?, ?)", (name, color)).lastrowid
        else:
            try:
                cal_id = int(calendar_id)
            except ValueError:
                raise HTTPException(422, "잘못된 캘린더입니다.")
            ensure_calendar(conn, cal_id)

        created, updated = upsert_events(conn, cal_id, events)
    return {"created": created, "updated": updated, "calendar_id": cal_id}


# ---------------------------------------------------------------- subscriptions

SYNC_INTERVALS = (15, 30, 60, 180, 360, 720, 1440)


def normalize_feed_url(url: str) -> str:
    url = url.strip()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[9:]
    if not re.match(r"^https?://[^\s/]+", url, re.I):
        raise HTTPException(422, "http(s):// 또는 webcal:// 주소를 입력하세요.")
    return url


class FeedError(Exception):
    """A feed failure whose message is safe to show and store (no upstream bodies, no internals)."""


FEED_TIMEOUT = 15          # per socket operation
FEED_DEADLINE = 30         # whole fetch, redirects included
FEED_MAX_REDIRECTS = 5


NAT64 = ipaddress.ip_network("64:ff9b::/96")


def public_address(ip_text: str) -> bool:
    ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv6Address) and (ip in NAT64 or ip.sixtofour or ip.teredo):
        return False  # tunnels that could lead back to an internal IPv4 address
    # is_global excludes RFC1918 (docker's 172.16/12 included), loopback, link-local,
    # CGNAT 100.64/10, unique-local fc00::/7, documentation and reserved ranges
    return ip.is_global and not (ip.is_multicast or ip.is_private or ip.is_loopback or ip.is_link_local
                                 or ip.is_reserved or ip.is_unspecified)


def resolve_public(host: str, port: int) -> str:
    """Resolve host and return an address to connect to, refusing if ANY answer is non-public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise FeedError("주소를 찾을 수 없습니다.")
    addrs = [ai[4][0] for ai in infos]
    if not addrs:
        raise FeedError("주소를 찾을 수 없습니다.")
    if not all(public_address(a) for a in addrs):
        raise FeedError("내부망 주소로는 구독할 수 없습니다.")
    return addrs[0]


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """Connects to an already-vetted IP while keeping the real host for Host/SNI/cert checks."""

    def __init__(self, host, port, ip, tls, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip, self._tls = ip, tls

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        if self._tls:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
        self.sock = sock


def fetch_feed(url: str) -> bytes:
    deadline = time.monotonic() + FEED_DEADLINE
    for _ in range(FEED_MAX_REDIRECTS + 1):
        if time.monotonic() > deadline:
            raise FeedError("시간이 초과됐습니다.")
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FeedError("http(s) 주소만 구독할 수 있습니다.")
        tls = parts.scheme == "https"
        try:
            port = parts.port or (443 if tls else 80)
        except ValueError:
            raise FeedError("잘못된 주소입니다.")
        ip = resolve_public(parts.hostname, port)
        path = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
        conn = _PinnedHTTPConnection(parts.hostname, port, ip, tls, FEED_TIMEOUT)
        try:
            conn.request("GET", path, headers={"User-Agent": "SelfHostedCalendar/1.0",
                                               "Accept": "text/calendar, */*", "Accept-Encoding": "identity"})
            res = conn.getresponse()
            if res.status in (301, 302, 303, 307, 308):
                loc = res.getheader("Location")
                if not loc:
                    raise FeedError(f"원본 서버 응답 오류 (HTTP {res.status})")
                url = urllib.parse.urljoin(url, loc)  # next hop is re-validated from scratch
                continue
            if res.status != 200:
                raise FeedError(f"원본 서버 응답 오류 (HTTP {res.status})")
            length = res.getheader("Content-Length")
            if length and length.isdigit() and int(length) > MAX_ICS_BYTES:
                raise FeedError("피드가 너무 큽니다 (최대 10MB).")
            chunks, total = [], 0
            while True:
                if time.monotonic() > deadline:
                    raise FeedError("시간이 초과됐습니다.")
                chunk = res.read1(65536)  # one recv at a time so the deadline is honoured
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ICS_BYTES:
                    raise FeedError("피드가 너무 큽니다 (최대 10MB).")
                chunks.append(chunk)
            return b"".join(chunks)
        except FeedError:
            raise
        except ssl.SSLError:
            raise FeedError("TLS 인증서를 확인할 수 없습니다.")
        except (socket.timeout, TimeoutError):
            raise FeedError("시간이 초과됐습니다.")
        except (OSError, http.client.HTTPException):
            raise FeedError("원본 서버에 연결할 수 없습니다.")
        finally:
            conn.close()
    raise FeedError("리디렉션이 너무 많습니다.")


def parse_feed(data: bytes):
    try:
        return parse_ics(data)
    except Exception:
        raise FeedError("ICS 형식이 아닙니다.")


def error_text(exc: Exception) -> str:
    return str(exc)[:300] if isinstance(exc, FeedError) else "피드를 처리할 수 없습니다."


def sync_subscription(sub_id: int) -> dict:
    """Download a feed and make its calendar mirror it exactly. Raises on failure (after recording the error)."""
    with db() as conn:
        sub = conn.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
        if not sub:
            raise HTTPException(404, "구독을 찾을 수 없습니다.")
        conn.execute("UPDATE subscriptions SET last_attempt_at = datetime('now') WHERE id = ?", (sub_id,))
    try:
        _, events = parse_feed(fetch_feed(sub["url"]))
    except Exception as exc:
        with db() as conn:
            conn.execute("UPDATE subscriptions SET last_error = ? WHERE id = ?", (error_text(exc), sub_id))
        print(f"[calendar] subscription {sub_id} sync failed: {error_text(exc)}", flush=True)
        raise

    for ev in events:  # feeds without UIDs still need stable keys to avoid churn
        if not ev["uid"]:
            ev["uid"] = "nouid-" + hashlib.sha1(f'{ev["title"]}|{ev["start"]}|{ev["end"]}'.encode()).hexdigest()
    prefix = f"sub{sub_id}:"
    cal_id = sub["calendar_id"]
    with db() as conn:
        created, updated = upsert_events(conn, cal_id, events, prefix)
        keep = {prefix + ev["uid"] for ev in events}
        stale = [r["id"] for r in conn.execute("SELECT id, uid FROM events WHERE calendar_id = ?", (cal_id,))
                 if r["uid"] not in keep]
        conn.executemany("DELETE FROM events WHERE id = ?", [(i,) for i in stale])
        conn.execute(
            "UPDATE subscriptions SET last_synced_at = datetime('now'), last_error = NULL, event_count = ? WHERE id = ?",
            (len(keep), sub_id))
    return {"created": created, "updated": updated, "deleted": len(stale)}


async def subscription_loop():
    while True:
        try:
            with db() as conn:
                due = [r["id"] for r in conn.execute(
                    "SELECT id FROM subscriptions WHERE last_attempt_at IS NULL "
                    "OR datetime(last_attempt_at, '+' || interval_minutes || ' minutes') <= datetime('now')")]
            for sub_id in due:
                try:
                    await asyncio.to_thread(sync_subscription, sub_id)
                except Exception:
                    pass  # already recorded on the subscription
        except Exception as exc:
            print(f"[calendar] subscription loop error: {exc}", flush=True)
        await asyncio.sleep(60)


def check_interval(v: int) -> int:
    if v not in SYNC_INTERVALS:
        raise ValueError("지원하지 않는 동기화 주기입니다.")
    return v


class SubscriptionBody(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    name: Optional[str] = Field(default=None, max_length=50)
    color: str = Field(default="#4FB3E8", pattern=r"^#[0-9A-Fa-f]{6}$")
    interval_minutes: int = 60

    _interval = field_validator("interval_minutes")(check_interval)


class SubscriptionUpdate(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    interval_minutes: int

    _interval = field_validator("interval_minutes")(check_interval)


@app.post("/api/subscriptions", dependencies=[Depends(require_auth)])
async def create_subscription(body: SubscriptionBody):
    url = normalize_feed_url(body.url)
    try:
        cal_name, _ = await asyncio.to_thread(lambda: parse_feed(fetch_feed(url)))
    except Exception as exc:
        raise HTTPException(422, f"ICS 주소를 불러올 수 없습니다: {error_text(exc)}")
    name = (body.name or "").strip() or cal_name or "구독 캘린더"
    with db() as conn:
        cal_id = conn.execute("INSERT INTO calendars (name, color) VALUES (?, ?)", (name[:50], body.color)).lastrowid
        sub_id = conn.execute(
            "INSERT INTO subscriptions (calendar_id, url, interval_minutes) VALUES (?, ?, ?)",
            (cal_id, url, body.interval_minutes)).lastrowid
    try:
        result = await asyncio.to_thread(sync_subscription, sub_id)
    except Exception as exc:
        raise HTTPException(502, f"구독은 추가됐지만 첫 동기화에 실패했습니다: {error_text(exc)}")
    return {"calendar_id": cal_id, "subscription_id": sub_id, **result}


@app.put("/api/subscriptions/{sub_id}", dependencies=[Depends(require_auth)])
def update_subscription(sub_id: int, body: SubscriptionUpdate):
    url = normalize_feed_url(body.url)
    with db() as conn:
        cur = conn.execute(
            "UPDATE subscriptions SET interval_minutes = ?, "
            "last_attempt_at = CASE WHEN url = ? THEN last_attempt_at ELSE NULL END, url = ? WHERE id = ?",
            (body.interval_minutes, url, url, sub_id))
        if cur.rowcount == 0:
            raise HTTPException(404, "구독을 찾을 수 없습니다.")
    return {"ok": True}


@app.post("/api/subscriptions/{sub_id}/sync", dependencies=[Depends(require_auth)])
async def sync_now(sub_id: int):
    try:
        return await asyncio.to_thread(sync_subscription, sub_id)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f"동기화 실패: {error_text(exc)}")


@app.get("/api/export.ics", dependencies=[Depends(require_view)])
def export(request: Request, calendar_id: Optional[int] = None):
    with db() as conn:
        if calendar_id:
            rows = conn.execute("SELECT * FROM events WHERE calendar_id = ?", (calendar_id,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM events").fetchall()
    rows = [dict(r) for r in rows]
    if should_mask(request):
        today = today_str()
        for r in rows:
            if series_ended(r, today):
                r.update(title="일정", location="", memo="", uid=None)
    data = export_ics(APP_TITLE, rows)
    return Response(
        data,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="calendar.ics"'},
    )


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
