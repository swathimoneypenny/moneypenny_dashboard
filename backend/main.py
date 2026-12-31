import os
import re
import sys
import csv
import io
import time
import json
import hmac
import base64
import hashlib
import secrets
import asyncio
import contextvars
import difflib
import html
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(__file__))

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from groq import Groq

# Whale (usewhale.io) SOPs API client. Reads WHALE_API_TOKEN +
# WHALE_WORKSPACE_ID env vars; gracefully degrades when unset.
from whale_api import WhaleAPI, WhaleAPIError, get_all_sops_cached, clear_sops_cache

# Team structure sourced from Timesheets.com (ADMINUSERID hierarchy). Wired up
# by _configure_dynamic_roster() near the bottom of this file, once the helpers
# it injects are defined.
import dynamic_roster

# Atlas Teams feed (the future source of truth for teams / members / clients).
# Polled in shadow mode until ATLAS_INTEGRATION_ENABLED=1 — see atlas_client.
import atlas_client
import atlas_mapping
import atlas_diff
import atlas_rollout

# Google Sheets transport. Reads go through this so they can be switched from
# unauthenticated public CSV export URLs to service-account Sheets API v4 calls
# via SHEETS_USE_API=1 — the prerequisite for restricting the 17 sheets that are
# currently readable by anyone with the link.
import sheets_client

# Email + OTP auth and the role/route policy. access_control.classify_path is
# the single decision point for scoping; see its module docstring for why the
# policy is default-deny rather than a path allowlist.
import access_control
import otp_auth
# Client portal accounts (Phase 1: email + password); see its docstring.
import client_accounts

load_dotenv()


def _user_teams(user: dict | None) -> list[str]:
    """Every team a session may see. Atlas allows a person on several teams
    (e.g. Shiyamala on Team A and Team T), so "team" alone is not enough."""
    if not user:
        return []
    return list(user.get("teams") or ([user["team"]] if user.get("team") else []))


def _client_visible_to_any(client_slug: str, user: dict | None) -> bool:
    return any(_client_visible_to_team(client_slug, t) for t in _user_teams(user))


def _client_visible_to_team(client_slug: str, team_id: str | None) -> bool:
    """May a non-admin on `team_id` open this client's dashboard?

    True when the client resolves against that team's own TEAM_CLIENTS, or when
    it's a SHARED_CLIENTS entry (deliberately unowned, worked by everyone).
    Lives here because access_control must not import main.
    """
    if not team_id:
        return False
    from urllib.parse import unquote
    name = unquote(client_slug or "").replace("-", " ").strip()
    if not name:
        return False
    # TEAM_HIDDEN_CLIENTS wins over everything below: a client suppressed for
    # this team must 403 on a hand-typed URL, not just vanish from the picker.
    # Checked before the shared-client shortcut so a team could suppress even a
    # shared client if that were ever configured.
    if is_hidden_client_for_team(team_id, name):
        return False
    if resolve_shared_client(name):
        return True
    if _resolve_client_for_team(team_id, name, ""):
        return True
    # Slugs may not round-trip exactly (punctuation stripped), so also compare
    # normalized against the team's configured names and aliases.
    target = _normalize_for_match(name)
    for entry in (TEAM_CLIENTS.get(team_id) or []):
        for cand in [entry.get("name", "")] + list(entry.get("tsMatch") or []):
            c = _normalize_for_match(cand)
            if c and target and (c in target or target in c):
                return True
    return False


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _log_auth_mode()
    _configure_dynamic_roster()
    _startup_load_roster()
    _deduplicate_rosters()
    _log_team_rosters()
    # Schedule warmup but don't block startup
    asyncio.create_task(_run_warmup_background())
    asyncio.create_task(_roster_refresh_loop())
    asyncio.create_task(_team_cache_refresh_loop())
    asyncio.create_task(_atlas_poll_loop())
    yield


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
# Team payloads carry every time entry per client (a monthly Team T response is
# ~4 MB of JSON). nginx doesn't compress proxied responses (gzip_proxied is
# off), so compress here — JSON shrinks ~10x.
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def add_cache_control(request: Request, call_next):
    response: Response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/team/") or path.startswith("/api/client/"):
        response.headers["Cache-Control"] = "private, max-age=60"
    return response


@app.middleware("http")
async def require_auth(request: Request, call_next):
    """Protect every /api/* route.

    Two modes, selected by OTP_AUTH_ENABLED:

      off (default) — legacy shared-password tokens, unchanged. OTP endpoints
                      still work, so the flow can be exercised before cutover.
      on            — OTP session tokens only, plus per-role scope enforcement.

    Scoping is DEFAULT-DENY: access_control.classify_path decides, and anything
    unrecognised is admin-only. Only 17 of 68 routes live under /api/team/, so a
    path-regex allowlist would have left team members reading every other team's
    data through /api/client/*, /api/debug/* and the cross-team audits.
    """
    path = request.url.path
    if request.method == "OPTIONS" or not path.startswith("/api/"):
        return await call_next(request)

    kind, detail = access_control.classify_path(path)
    if kind == "public":
        return await call_next(request)

    # ── Client-portal sessions, in BOTH modes ────────────────────
    # Checked before the legacy branch below, which lets any valid session
    # token through unscoped. A client may reach /api/portal/* only (the
    # handler there fixes the client from the session, never from the URL),
    # and nothing at all until the first password has been changed.
    early = otp_auth.verify_session_token(extract_bearer(request) or "")
    if early and early["role"] == "client":
        request.state.user = early
        if not path.startswith("/api/portal/"):
            return JSONResponse({"error": "forbidden",
                                 "message": "Not available to client accounts."}, status_code=403)
        if early.get("must_change_password"):
            return JSONResponse({"error": "password_change_required",
                                 "message": "Change your password to continue."}, status_code=403)
        return await call_next(request)

    if not otp_auth.enabled():
        # ── Legacy mode ──────────────────────────────────────────
        if NO_AUTH_CONFIGURED:
            return await call_next(request)
        if any(path.startswith(p) for p in AUTH_EXEMPT_PREFIXES):
            return await call_next(request)
        token = extract_bearer(request)
        # Accept an OTP token too, so users migrated early aren't logged out
        # when the flag is flipped back and forth during rollout.
        if verify_token(token or ""):
            return await call_next(request)
        user = otp_auth.verify_session_token(token or "")
        if user:
            request.state.user = user
            return await call_next(request)
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    # ── OTP mode ─────────────────────────────────────────────────
    user = otp_auth.verify_session_token(extract_bearer(request) or "")
    if not user:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    request.state.user = user

    if user["role"] == "admin":
        return await call_next(request)

    if kind == "any_user":
        return await call_next(request)

    if kind == "team":
        if detail not in _user_teams(user):
            return JSONResponse({
                "error": "forbidden",
                "message": f"You do not have access to {detail}. Your team is {user['team']}.",
                "yourTeam": user["team"],
            }, status_code=403)
        return await call_next(request)

    if kind == "client":
        if not _client_visible_to_any(detail, user):
            return JSONResponse({
                "error": "forbidden",
                "message": ("That client is not assigned to your team."),
                "yourTeam": user["team"],
            }, status_code=403)
        return await call_next(request)

    # kind == "admin_only"
    return JSONResponse({
        "error": "forbidden",
        "message": "This view is restricted to admins.",
        "yourTeam": user["team"],
    }, status_code=403)


# Registered LAST so it sits OUTERMOST in the stack — runs on every response
# including 401s short-circuited by require_auth. Forces UTF-8 charset on
# JSON/text responses so browsers don't fall back to Latin-1 and render
# emojis as mojibake (`📋` → `ðŸ"‹`). Starlette only auto-appends
# `; charset=utf-8` on text/* media types — application/json needs the nudge.
@app.middleware("http")
async def add_charset_header(request: Request, call_next):
    response: Response = await call_next(request)
    ct = response.headers.get("content-type", "")
    if ct and "charset" not in ct.lower():
        lower = ct.lower()
        if lower.startswith("application/json"):
            response.headers["content-type"] = "application/json; charset=utf-8"
        elif lower.startswith("text/html"):
            response.headers["content-type"] = "text/html; charset=utf-8"
        elif lower.startswith("text/plain"):
            response.headers["content-type"] = "text/plain; charset=utf-8"
    return response


@app.post("/api/auth/login")
async def auth_login(req: dict):
    """Legacy shared-password login. Disabled once OTP_AUTH_ENABLED is set."""
    if otp_auth.enabled():
        return JSONResponse(
            {"error": "password_login_disabled",
             "message": "Sign in with your work email — a login code will be emailed to you."},
            status_code=410,
        )
    password = (req or {}).get("password") or ""
    if not DASHBOARD_PASSWORD or not DASHBOARD_SESSION_SECRET:
        return JSONResponse(
            {"error": "auth_disabled", "message": "Server has no DASHBOARD_PASSWORD / DASHBOARD_SESSION_SECRET configured."},
            status_code=503,
        )
    if not hmac.compare_digest(password, DASHBOARD_PASSWORD):
        return JSONResponse({"error": "invalid_password"}, status_code=401)
    return {"token": issue_token(), "expiresInSecs": TOKEN_TTL_SECS}


@app.post("/api/auth/request-otp")
async def auth_request_otp(req: dict):
    return otp_auth.request_otp((req or {}).get("email") or "")


@app.post("/api/auth/verify-otp")
async def auth_verify_otp(req: dict):
    body = req or {}
    result, token = otp_auth.verify_otp_and_issue_token(
        body.get("email") or "", body.get("code") or "")
    if not token:
        return JSONResponse(result, status_code=401)
    return result


def _request_ip(request: Request) -> str:
    # nginx sets X-Real-IP to $remote_addr, overwriting anything the client sent.
    return (request.headers.get("x-real-ip")
            or (request.client.host if request.client else "") or "?")


def _client_login_user(acc: dict) -> dict:
    return {"email": acc["email"], "name": acc.get("name"), "role": "client", "team": None,
            "teams": [], "client_code": acc.get("client_code"), "firm_name": acc.get("firm_name"),
            "must_change_password": not acc.get("password_changed")}


@app.post("/api/auth/client-login")
async def auth_client_login(request: Request, req: dict = None):
    """Client portal sign-in (Phase 1): email + password, no OTP. Staff keep
    the OTP flow; a staff email never matches a client account."""
    body = req or {}
    acc, err = await asyncio.to_thread(
        client_accounts.authenticate, body.get("email") or "", body.get("password") or "",
        _request_ip(request))
    if not acc:
        return JSONResponse({"status": "error", "message": err}, status_code=401)
    token = otp_auth.issue_session_token(acc["email"], client_pwv=acc["pwv"])
    return {"status": "success", "token": token, "user": _client_login_user(acc),
            "mustChangePassword": not acc.get("password_changed"),
            "expiresInSecs": otp_auth.CLIENT_SESSION_TTL_DAYS * 24 * 3600}


@app.post("/api/auth/change-password")
async def auth_change_password(request: Request, req: dict = None):
    """Client accounts: {current_password, new_password}. Ends every other
    session for the account and returns a fresh token."""
    user = otp_auth.verify_session_token(extract_bearer(request) or "")
    if not user or user["role"] != "client":
        return JSONResponse({"status": "error", "message": "Sign in first."}, status_code=401)
    body = req or {}
    acc, err = await asyncio.to_thread(
        client_accounts.change_password, user["email"], body.get("current_password") or "",
        body.get("new_password") or "")
    if not acc:
        return JSONResponse({"status": "error", "message": err}, status_code=400)
    token = otp_auth.issue_session_token(acc["email"], client_pwv=acc["pwv"])
    return {"status": "success", "token": token, "user": _client_login_user(acc)}


@app.get("/api/auth/me")
async def auth_me(request: Request):
    """Current user + what the UI should let them reach."""
    user = otp_auth.verify_session_token(extract_bearer(request) or "")
    if user:
        return {
            **user,
            "authMode": "otp",
            "allTeams": user["role"] == "admin",
            "teams": (TEAM_ORDER if user["role"] == "admin"
                      else [t for t in TEAM_ORDER if t in _user_teams(user)]),
        }
    # Legacy password session: full access, no identity. Lets the UI keep
    # working during rollout instead of bouncing everyone to the login screen.
    if not otp_auth.enabled():
        if NO_AUTH_CONFIGURED:
            return {"email": None, "name": "Local dev", "role": "admin", "team": None,
                    "authMode": "disabled", "allTeams": True, "teams": TEAM_ORDER}
        if verify_token(extract_bearer(request) or ""):
            return {"email": None, "name": "Dashboard user", "role": "admin", "team": None,
                    "authMode": "password", "allTeams": True, "teams": TEAM_ORDER}
    return JSONResponse({"error": "unauthorized"}, status_code=401)


@app.get("/api/auth/verify")
async def auth_verify(request: Request):
    if otp_auth.enabled():
        user = otp_auth.verify_session_token(extract_bearer(request) or "")
        return {"valid": bool(user), "authMode": "otp",
                "role": user["role"] if user else None,
                "team": user["team"] if user else None}
    if NO_AUTH_CONFIGURED:
        return {"valid": True, "authDisabled": True}
    token = extract_bearer(request)
    payload = verify_token(token or "") if token else None
    if payload:
        return {"valid": True, "exp": payload.get("exp")}
    user = otp_auth.verify_session_token(token or "")
    return {"valid": bool(user), "authMode": "otp" if user else None}


@app.get("/api/auth/health")
async def auth_health():
    """OTP/SES readiness. Auth-exempt so it can be checked before login works."""
    return {**otp_auth.health(), "access_control": access_control.summarize()}


# Liveness probe. Also reports the git commit SHA when Railway sets the
# standard env var, so we can confirm which build is live without auth.
# Path is in AUTH_EXEMPT_PREFIXES so it returns even when bearer is missing.
@app.get("/api/health")
def health_endpoint():
    return {
        "ok":   True,
        "time": datetime.now().isoformat(),
        "build": {
            "git_sha": (
                os.getenv("RAILWAY_GIT_COMMIT_SHA")
                or os.getenv("VERCEL_GIT_COMMIT_SHA")
                or os.getenv("GIT_COMMIT_SHA")
                or "unknown"
            ),
            "marker": "debug-endpoints-hardened",
        },
    }

TIMESHEET_API_KEY   = os.getenv("TIMESHEET_API_KEY")
TIMESHEET_API_TOKEN = os.getenv("TIMESHEET_API_TOKEN")
ABS_SHEET_ID        = os.getenv("ABS_SHEET_ID")
groq_client         = Groq(api_key=os.getenv("GROQ_API_KEY"))


# ── Auth ──────────────────────────────────────────────────────────
# Single shared password. The frontend sends it to /api/auth/login, the server
# returns a 30-day HMAC-signed token. Every protected endpoint requires
# Authorization: Bearer <token>.
DASHBOARD_PASSWORD       = os.getenv("DASHBOARD_PASSWORD", "")
DASHBOARD_SESSION_SECRET = os.getenv("DASHBOARD_SESSION_SECRET", "")
TOKEN_TTL_SECS           = 30 * 24 * 3600  # 30 days
AUTH_DISABLED            = not DASHBOARD_PASSWORD or not DASHBOARD_SESSION_SECRET
# Auth is only genuinely OFF when there is no session secret at all — without
# one, no token of any kind can be verified. AUTH_DISABLED must NOT gate the
# middleware bypass: it flips true the moment DASHBOARD_PASSWORD is removed,
# which is exactly what the OTP cutover does, and would then have made every
# endpoint public the first time OTP_AUTH_ENABLED was flipped back off.
# Removing the password must mean "password login unavailable", never
# "no authentication".
NO_AUTH_CONFIGURED       = not DASHBOARD_SESSION_SECRET

# Paths that DO NOT require auth.
AUTH_EXEMPT_PREFIXES = (
    "/api/auth/",
    "/docs", "/openapi.json", "/redoc",
    "/api/health",
)


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


def issue_token() -> str:
    """Return a signed token of the form <payload_b64>.<sig_b64>.
    Payload is JSON {iat, exp, sub}."""
    secret = DASHBOARD_SESSION_SECRET.encode("utf-8")
    now    = int(time.time())
    payload = {
        "iat": now,
        "exp": now + TOKEN_TTL_SECS,
        "sub": "manager",
        "jti": secrets.token_hex(8),
    }
    payload_b = _b64url(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    sig_b = _b64url(hmac.new(secret, payload_b.encode("ascii"), hashlib.sha256).digest())
    return f"{payload_b}.{sig_b}"


def verify_token(token: str) -> dict | None:
    """Return the decoded payload if valid + unexpired, else None."""
    if not token or "." not in token:
        return None
    try:
        payload_b, sig_b = token.split(".", 1)
        secret = DASHBOARD_SESSION_SECRET.encode("utf-8")
        expected = _b64url(hmac.new(secret, payload_b.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(expected, sig_b):
            return None
        payload = json.loads(_b64url_decode(payload_b).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def extract_bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None

# ── Strict team mapping (Team Letter → Lead first name + EOD sheet) ─
# This is the authoritative source. Lead names are matched against
# timesheet users by FIRSTNAME (case-insensitive, lenient). Sheet ID + gid
# come from the URLs provided by the user.
TEAM_LETTER_MAP: dict[str, dict] = {
    "team_a": {"label": "Team A", "leadName": "Kokila",       "sheetId": "1ImF5ourEmcuszZaT7sQwd6XPSSov1CRAj-IWOl4tSHg", "gid": "1246554173"},
    "team_b": {"label": "Team B", "leadName": "Buelaangel",   "sheetId": None,                                            "gid": None},
    "team_c": {"label": "Team C", "leadName": "Grace",        "sheetId": "1YyC9iLWPP84KAmUPxO7FZG8a414QWud9V8Apq2QjtKg", "gid": "0"},
    "team_d": {"label": "Team D", "leadName": "Chandralekha", "sheetId": "1qUjeGSxxg8t7wDO_sy1H1q5XtoyPa7ey4_6XUNJcDeo", "gid": "73103774"},
    "team_e": {"label": "Team E", "leadName": "Shaalini",     "sheetId": "1L1ehxcPORi08LW_2725UI0Rtz17xqS780WG4erXLQf4", "gid": None},
    "team_f": {"label": "Team F", "leadName": "Inbamozhi",    "sheetId": "1KaYjE6vHZJBfrOUBBLZuGExKGOVWWELngDfzXDbv_a4", "gid": "1280455358"},
    "team_g": {"label": "Team G", "leadName": "Hema",         "sheetId": "1rjOjxuIHESYrqCmc0fQhtK7YSQsF_CsqlqbB0LPh5cQ", "gid": "132754161"},
    "team_h": {"label": "Team H", "leadName": "Deepali",      "sheetId": "1FPyae90xO8phccxB3DnQUWyF5Gz6qA9bGl4YY_awS94", "gid": "1490637527"},
    "team_i": {"label": "Team I", "leadName": "Krishna",      "sheetId": "18Ekx8uNL8r9gvKB4hwoOdv-yC05DvqS2a4hwlwltRBI", "gid": "641800524"},
    "team_j": {"label": "Team J", "leadName": "Logeshwari",   "sheetId": "19hygU7Txm5As_vPVI9xOuMRz7XXsyudxMAtGr3kHVqU", "gid": "132754161"},
    "team_k": {"label": "Team K", "leadName": "Karthika",     "sheetId": "1zb3sQ7Qgr3G8P3CoyFEbekzNmoB6WjELizXV0l0U7WQ", "gid": "0"},
    "team_l": {"label": "Team L", "leadName": "Nasreen",      "sheetId": "1XOh8DTk6K6EP2lm0BzylHS--cxiNUsSCB2AXXRVH4p4", "gid": "1374236313"},
    "team_m": {"label": "Team M", "leadName": "Pavithira",    "sheetId": "1aRDAD4rn6_Aezvf3MNNLTtE6di17Zd5JtUnHvGzMaaY", "gid": "422051761"},
    "team_n": {"label": "Team N", "leadName": "Vinodhini",    "sheetId": "1J4lTpCDnFaSyasFzK0sRF-4l6mboMu9zi_MCOs5oPDo", "gid": "476568108"},
    "team_t": {"label": "Team T", "leadName": "Pragathi",     "sheetId": "1C-62S_nZC-S6bMnyl8GYZFoQbYJ8U_qI2TcZmbnxp_g", "gid": "132754161"},
}

# Order in which teams appear on the Home page (matches the user's spec).
TEAM_ORDER = ["team_a", "team_b", "team_c", "team_d", "team_e", "team_f",
              "team_t", "team_g", "team_h", "team_i", "team_j", "team_k",
              "team_l", "team_m", "team_n"]


# ── Env-var overrides for EOD sheet IDs / gids ───────────────────
# Lets the manager set SHEET_TEAM_B / GID_TEAM_B etc. on Railway without
# editing the source. Any env var present here overrides the hardcoded value
# above. Useful for teams whose sheetId is None in TEAM_LETTER_MAP (e.g. team_b).
for _tid in list(TEAM_LETTER_MAP.keys()):
    _env_sid = os.getenv(f"SHEET_{_tid.upper()}")
    _env_gid = os.getenv(f"GID_{_tid.upper()}")
    if _env_sid:
        TEAM_LETTER_MAP[_tid]["sheetId"] = _env_sid
        print(f"[config] SHEET_{_tid.upper()} env override applied: {_env_sid[:8]}…")
    if _env_gid:
        TEAM_LETTER_MAP[_tid]["gid"] = _env_gid
        print(f"[config] GID_{_tid.upper()} env override applied: {_env_gid}")


# ── Team rosters (staff-name keyword filter) ─────────────────────
# EMERGENCY FALLBACK ONLY as of 2026-08-10. The live roster is derived from
# Timesheets.com (ADMINUSERID hierarchy) by backend/dynamic_roster.py; this
# hand-maintained copy is used only when that API is unreachable with no warm
# cache, or when DYNAMIC_ROSTER_ENABLED is off. See _apply_dynamic_roster().
#
# Each entry is a list of name keywords (token-prefix match against the
# timesheet FULLNAME). If a team's roster is empty, all rows pass through.
#
# Regenerated from the live roster on 2026-09-28 (GET /api/roster/fallback-drift →
# recommended_python). Full names, so each keyword matches exactly one person.
# Refresh the same way monthly, or whenever /api/roster/health reports the
# fallback as significantly behind.
FALLBACK_TEAM_ROSTERS: dict[str, list[str]] = {
    # Team A is on hold (TEAM_STATUS) — all members relieved. Uma moved to Team G.
    "team_a": ["kokila ramachandran"],
    "team_b": ["buelaangel t", "ivanjalin sofia irudhayaraj", "pavithra srinivasan", "varshini natarajan"],
    "team_c": [
        "grace god's",
        "jeevtha santhira",
        "keerthana loganathan",
        "mahalakshmi thiruthanidiraviam",
    ],
    "team_d": [
        "chandralekha vijay anand",
        "abirami radha",
        "keethika prakash",
        "krithiga dhandapani",
        "sandhiya jothi",
        "sirisha mallireddy",
        "swetha sagada",
        "yamini sathishkumar",
    ],
    "team_e": ["shaalini selvam", "preethi vkumar"],
    "team_f": ["inbamozhi nithyanandham", "jeevitha elumalai", "sarika mani", "sharumathi jawahar"],
    "team_t": [
        "pragathi selvaraj",
        "akshaya manojkumar",
        "dharani parthiban",
        "fathima saleem",
        "prithvi balu",
        "reshma hameeth",
        "shiyamala saravanan",
        "swetha subramaniyan",
    ],
    # Indra Vijayababu is placed on Team G by TEAM_MEMBER_OVERRIDES in
    # dynamic_roster.py — Timesheets.com still has her ADMINUSERID under Vidya.
    "team_g": [
        "hema narashiman",
        "amala bharathi bernard",
        "indra vijayababu",
        "nidishablessy biju",
        "pechiammal selvam",
        "uma maheshwari elumalai",
    ],
    "team_h": ["deepali vimalchand jain", "madumitha loganadin", "yashika bhaskar"],
    "team_i": ["krishna narayanan", "jayashree boopathy"],
    "team_j": [
        "logeshwari balaji",
        "dhanalakshmi rukmangathan",
        "monikaa balaji",
        "nisha manikandan",
        "sindhu selvaraj",
    ],
    "team_k": [
        "karthika rajasekaran",
        "abinaya sureshbabu",
        "janipriya saravanan",
        "kalpithaa janarthanan",
        "keerthana sathiyaseelan",
        "rohitha pacharu",
    ],
    "team_l": ["nasreen fayashussain", "afrin begum", "razia hussain", "swathi yogeswaran"],
    "team_m": ["pavithira vinayaga moorthy", "bhuvaneswari balaji", "reshma lakshmanaboopathi"],
    "team_n": ["vinodhini balaji", "saniya fathima", "shivani mohan", "snega murali"],
}
# ACTIVE roster. Seeded from the fallback, then replaced in place by
# _apply_dynamic_roster() once Timesheets.com data is available. Mutated rather
# than rebound so the ~30 modules-level readers of TEAM_ROSTERS (and the
# existing POST /api/team/{id}/roster overrides) all observe refreshes.
TEAM_ROSTERS: dict[str, list[str]] = {k: list(v) for k, v in FALLBACK_TEAM_ROSTERS.items()}

# Former members (Timesheets USERSTATUS=0), consulted by assign_row_to_team
# ONLY when a name matches no current roster. Keeps a departed preparer's
# historical hours credited to their old team without counting them as
# headcount. Populated by _apply_dynamic_roster(); empty under the fallback.
TEAM_ROSTERS_HISTORICAL: dict[str, list[str]] = {}

# Startup warning — Team T preparers haven't been provided by management yet.
# The single-entry roster will only match Pragathi herself; all other Team T
# work logged by preparers will fall through to Internal/Other or whichever
# team the ADMIN_MAP routes them to.
if len(TEAM_ROSTERS.get("team_t", [])) <= 1:
    print(f"[WARN] team_t roster has only {len(TEAM_ROSTERS['team_t'])} "
          f"member(s) configured ({TEAM_ROSTERS['team_t']}). Add Team T preparers "
          f"to TEAM_ROSTERS when available.")


# Expected roster sizes — startup self-check, and the headcount served while on
# the fallback roster. Replaced by live counts once the dynamic roster loads.
# Matches FALLBACK_TEAM_ROSTERS as regenerated on 2026-09-28.
TEAM_EXPECTED_COUNTS: dict[str, int] = {
    "team_a": 1,
    "team_b": 4,
    "team_c": 4,
    "team_d": 8,
    "team_e": 2,
    "team_f": 4,
    "team_t": 8,
    "team_g": 6,
    "team_h": 3,
    "team_i": 2,
    "team_j": 5,
    "team_k": 6,
    "team_l": 4,
    "team_m": 3,
    "team_n": 4,
}

# Teams with no working members right now (e.g. on hold). The team card stays on the Home page
# with a status badge, and every team data view returns an empty payload with
# the status message instead of members / clients. Remove the entry once the
# team has members again — the roster repopulates from Timesheets.com on its own.
TEAM_STATUS: dict[str, dict] = {
    # Every Team A member was relieved from MPLLC (2026-09-29).
    "team_a": {
        "status":  "hold",
        "label":   "HOLD",
        "reason":  "Team on hold",
        "message": "Team A is currently on hold.",
        "since":   "2026-09-29",
    },
}


def _team_status_response(team_id: str, cfg: dict, label: str, st: dict) -> dict:
    """Team payload for a team in TEAM_STATUS: no roster, no clients, no error."""
    team_label = cfg.get("label", team_id)
    return {
        "team":             team_label,
        "teamId":           team_id,
        "teamLabel":        team_label,
        "lead":             "",
        "leadName":         "",
        "period":           label,
        "status":           st.get("status", "hold"),
        "statusLabel":      st.get("label", "HOLD"),
        "statusReason":     st.get("reason", ""),
        "statusMessage":    st.get("message", ""),
        "statusSince":      st.get("since"),
        "roster":           [],
        "rosterCount":      0,
        "totalRows":        0,
        "matchedRows":      0,
        "needsRosterSetup": False,
        "fetchError":       False,
        "staffFound":       [],
        "formerStaffFound": [],
        "clients":          [],
        "organizations":    [],
        "summary": {
            "totalCommitted": 0, "totalCommittedFull": 0,
            "totalBillable": 0, "totalNonBillable": 0, "totalInternal": 0,
            "totalUtilized": 0, "memberCount": 0, "totalDelays": 0,
        },
    }


# Recurring team-meeting schedule — drives the /meeting-status endpoint + the
# dashboard meeting banner. `day` is a weekday name; `time` is a display string
# (IST). Add teams as TLs confirm their cadence.
TEAM_MEETINGS: dict[str, dict] = {
    # Corrected 2026-08-17: the meeting is 8:30 AM IST, not EST. NB the "EST"
    # label is the business wording; 8:30 IST Friday is 11:00 PM EDT Thursday
    # during US daylight time and 10:00 PM EST Thursday in winter.
    "team_g": {"day": "Friday", "time": "8:30 AM IST",
               "timezone_display": "IST (11:00 PM EST Thursday)",
               "display": "Every Friday 8:30 AM IST (11:00 PM EST Thursday)",
               "description": "EZ Ledger Weekly Meeting", "client": "EZ Ledger"},
}

_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _ist_now() -> datetime:
    """Current wall-clock in IST (UTC+5:30) as a naive datetime — used for the
    meeting-day calculation so 'today' matches the team's local day."""
    return datetime.utcnow() + timedelta(hours=5, minutes=30)


def _deduplicate_rosters() -> None:
    """Remove EXACT duplicate keywords (case-insensitive, trimmed) from each
    roster, preserving order. Deliberately does NOT collapse spacing — e.g.
    "jani priya" and "janipriya" are kept distinct because only one of them
    actually token-matches a given FULLNAME, and silently merging them can drop
    the only working spelling. Near-duplicate spellings are resolved per-team."""
    for team_id, roster in TEAM_ROSTERS.items():
        seen: set = set()
        unique: list[str] = []
        for kw in roster:
            norm = (kw or "").strip().lower()
            if norm and norm not in seen:
                seen.add(norm)
                unique.append(kw)
        if len(unique) != len(roster):
            dropped = [k for k in roster if k not in unique]
            print(f"[dedup] team {team_id}: removed exact-duplicate keyword(s) {dropped}")
        TEAM_ROSTERS[team_id] = unique


def _log_team_rosters() -> None:
    """Print every team's configured roster + size on startup, flagging any team
    whose configured size diverges from TEAM_EXPECTED_COUNTS (TL feedback)."""
    print("=" * 60)
    print("TEAM ROSTERS — authoritative member counts (verify with TLs)")
    print("=" * 60)
    for team_id in sorted(TEAM_ROSTERS.keys()):
        roster = TEAM_ROSTERS[team_id]
        expected = TEAM_EXPECTED_COUNTS.get(team_id)
        flag = ""
        if expected is not None and len(roster) != expected:
            flag = f"  ⚠ expected {expected} per TL — REVIEW"
        elif expected is not None:
            flag = f"  ✓ matches TL count ({expected})"
        print(f"{team_id}: {len(roster)} members - {roster}{flag}")
    print("=" * 60)


# Customer/project names that should always be treated as internal work,
# never assigned to a team's client list. Any row whose customer fuzzy-matches
# one of these gets bucketed into "Internal / Other" for the employee's team.
INTERNAL_CODES = [
    "SNMP",
    "BREAKS FOR TEAMS",
    "Choose Customer",
    "Training",
    "Internal",
    "Admin",
]


# Customers found in timesheets but not yet assigned to any team's TEAM_CLIENTS.
# This list is documentation-only — these names still appear in
# /api/debug/unmapped-clients until they're added to the appropriate team.
UNCATEGORIZED_CLIENTS = [
    "ASC Custom Books",      # 135h, 37 rows
    "Portrai Me",            # 5.7h, 4 rows
    "Happy Soul",            # 2.8h, 9 rows
    "Kacey Fitzpatrick",     # 2.4h, 2 rows
]


# Committed hours come from each client's estHrs below, taken from the Whale
# "Organization Structure" PDF (2026-09-29). Committed is that FIXED figure and
# status compares against it — no pro-rating. The BOD/EOD "Committed Hours"
# column is no longer consulted — see _fixed_committed_for_client.


# ── Curated team → client mapping ────────────────────────────────
# Per-team list of clients. tsMatch = case-insensitive substring keywords
# against CUSTOMERNAME (or WORKDESCRIPTION as fallback). estHrs = the monthly
# commitment from the PDF's "EST Hrs" column.
#
# Source of truth: Whale "Organization Structure" PDF, applied 2026-09-29 with
# the user's decisions on the conflicts it raised. Names are kept where the PDF
# only spells a client differently (e.g. "Equity Champions" vs "Equity Champs"),
# because the BOD/EOD and Delays tab lookups resolve by these names.
#
# billing: "hourly" = PDF "Hr" (billed by the hour, no monthly commitment);
#          "tax"    = PDF "TX" (tax-season work, no monthly commitment).
# Both carry estHrs = 0 — estHrs must always be a NUMBER, because committed
# hours, efficiency and the client dashboard target all do arithmetic on it.
#
# Clients on two teams (bookkeeping + tax): Officeheads, Tim Thompson, Manzelli,
# Neve, Financial Synergy. Hours are assigned to a team by WHO logged them
# (assign_row_to_team) before any client matching, so the same row can never
# count on both teams. Team T's entries deliberately use the SAME keywords as
# the bookkeeping team's: find_team_for_client breaks ties in team order, so the
# client's owner (used for the client dashboard target) stays the bookkeeping
# team. Don't give Team T a longer alias for these.
#
# This stays hand-curated: estHrs / tz / meeting / tsMatch have NO equivalent
# in the Timesheets.com API (there is no customer endpoint at all — it 404s).
# dynamic_roster.build_dynamic_team_clients() MERGES on top of this — it adds
# clients a team is demonstrably working on but that aren't configured here,
# and never removes or rewrites a curated entry.
FALLBACK_TEAM_CLIENTS: dict[str, list[dict]] = {
    "team_a": [
        # Team A is on hold (TEAM_STATUS) and has no clients.
        # Ollin Balance moved to Team G 2026-09-29 — Team G does ~90% of the work.
        # Bookkeeping Doctor and 24hr Bookkeeper left MPLLC (see INACTIVE_CLIENTS).
    ],
    "team_b": [
        {"name": "NisiVoccia",           "tsMatch": ["NisiVoccia"],                            "estHrs": 100, "tz": "EST", "meeting": "3rd week Thursday 6:30pm IST"},
        {"name": "Katy Advisors",        "tsMatch": ["Katy Advisors"],                         "estHrs": 80,  "tz": "CST", "meeting": "Every Wednesday 5pm IST"},
        {"name": "CBMS",                 "tsMatch": ["CBMS", "MyProsperityTree"],              "estHrs": 160, "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "Back Office People",   "tsMatch": ["Back Office People"],                    "estHrs": 120, "tz": "PST", "meeting": "No scheduled meeting"},
    ],
    "team_c": [
        {"name": "Stay by Rafa",         "tsMatch": ["Stay by Rafa"],                          "estHrs": 80,  "tz": "EST", "meeting": "No scheduled meeting"},
        # Never add the bare code "AFA" as an alias: it is a substring of
        # "Stay By R-afa" and would pull Stay by Rafa's hours in here.
        {"name": "Financial Synergy",    "tsMatch": ["Financial Synergy", "AFA-Financial Synergy", "AFS-Financial Synergy"], "estHrs": 120, "tz": "CST", "meeting": "No scheduled meeting"},
        {"name": "Neve",                 "tsMatch": ["Neve"],                                  "estHrs": 40,  "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "Sambrano Services",    "tsMatch": ["Sambrano"],                              "estHrs": 60,  "tz": "PST", "meeting": "No scheduled meeting"},
        {"name": "RDG Tax Group",        "tsMatch": ["RDG"],                                   "estHrs": 60,  "tz": "CST", "meeting": "No scheduled meeting"},
        {"name": "Radicle Science",      "tsMatch": ["Radicle"],                               "estHrs": 60,  "tz": "PST", "meeting": "No scheduled meeting"},
    ],
    "team_d": [
        # Smith Bookkeeping dropped 2026-09-29 — not in the PDF.
        {"name": "Financly",             "tsMatch": ["Financly"],                              "estHrs": 320, "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "AIS Solutions",        "tsMatch": ["AIS Solutions", "AIS"],                  "estHrs": 560, "tz": "PST", "meeting": "Bi-weekly every Thursday"},
    ],
    "team_e": [
        # Was named "ACS" with tsMatch ["ACS"], which never matched the real
        # customer "ASC Custom Books" (letters transposed).
        {"name": "ASC Custom Books",     "tsMatch": ["ASC Custom Books", "ASC"],               "estHrs": 320, "tz": "PST", "meeting": "No scheduled meeting"},
    ],
    "team_f": [
        {"name": "Pereira Azevedo",      "tsMatch": ["Pereira Azevedo", "Pereira", "Azevedo"], "estHrs": 80,  "tz": "PST", "meeting": "First and Third Wednesday of month"},
        {"name": "Scotts Laws",          "tsMatch": ["Scotts Laws", "Scotts"],                 "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
        {"name": "Inspire Advisors & CPA", "tsMatch": ["Inspire Advisors & CPA", "Inspire Advisors", "Inspire"], "estHrs": 80, "tz": "EST", "meeting": "No scheduled meeting"},
        # Moved from Team I 2026-09-29 per the PDF.
        {"name": "SoCo",                 "tsMatch": ["SoCo", "SoCo Business"],                 "estHrs": 200, "tz": "CST", "meeting": "No scheduled meeting"},
    ],
    "team_g": [
        {"name": "Ez Ledger",            "tsMatch": ["Ez Ledger", "EZ Ledger", "EzLedger"],    "estHrs": 240, "tz": "EST", "meeting": "Every Friday 8:30 AM IST (11:00 PM EST Thursday)"},
        # Mintage Labs and LAA-Artesani are billed under Proper Trust (PDF: its
        # 160h covers all three) but shown as their own rows (2026-09-29), so
        # Proper Trust must NOT alias them.
        {"name": "Proper Trust",         "tsMatch": ["Proper Trust", "ProperTrust"],           "estHrs": 160, "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "LAA-Artesani Accounting", "tsMatch": ["LAA-Artesani", "LAA Artesani", "Artesani Accounting", "Artesani"], "estHrs": 0, "tz": "EST", "meeting": "No scheduled meeting", "billing": "hourly", "note": "Part of Proper Trust billing group"},
        {"name": "Mintage Labs",         "tsMatch": ["Mintage Labs", "MintageLabs", "Mintage"], "estHrs": 0,   "tz": "EST", "meeting": "No scheduled meeting", "billing": "hourly", "note": "Part of Proper Trust billing group"},
        {"name": "Putman Accountancy",   "tsMatch": ["Putman"],                                "estHrs": 40,  "tz": "PST", "meeting": "No scheduled meeting"},
        # Moved from Team A 2026-09-29 — Team G does ~90% of the work.
        {"name": "Ollin Balance",        "tsMatch": ["Ollin Balance", "Ollinbalance", "Ollin"], "estHrs": 160, "tz": "EST", "meeting": "4th week Tuesday 4:30pm IST"},
        # Bookkeeping side of Manzelli; Team T holds the tax side ("Joe Manzelli").
        # "Manzelli" forward-matches every customer spelling seen so far.
        {"name": "Manzelli Consulting",  "tsMatch": ["Manzelli"],                              "estHrs": 120, "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "Oh My ROI",            "tsMatch": ["Oh My ROI", "OhMyROI"],                  "estHrs": 0,   "tz": "EST", "meeting": "No scheduled meeting", "billing": "hourly"},
    ],
    "team_h": [
        {"name": "JB Advisory",          "tsMatch": ["JB Advisory"],                           "estHrs": 320, "tz": "MST", "meeting": "Every Tuesday and Thursday 9:00 AM IST"},
    ],
    "team_i": [
        # Core 4 moved to Team N and SoCo to Team F 2026-09-29 per the PDF.
        {"name": "Redmond",              "tsMatch": ["Redmond"],                               "estHrs": 160, "tz": "PST", "meeting": "No scheduled meeting"},
    ],
    "team_j": [
        {"name": "GFA",                  "tsMatch": ["GFA", "Go Figure", "Go Figure Accounting"], "estHrs": 640, "tz": "EST", "meeting": "Monthly 3rd week Thursday 5:30pm IST"},
    ],
    "team_k": [
        {"name": "Portnoy CPA",          "tsMatch": ["Portnoy"],                               "estHrs": 320, "tz": "EST", "meeting": "Monthly"},
        {"name": "Empower Accounting",   "tsMatch": ["Empower Accounting", "Empower"],         "estHrs": 80,  "tz": "PST", "meeting": "Monthly 2nd Wednesday 9:45am IST"},
        {"name": "Modern CPAs",          "tsMatch": ["Modern CPAs", "Modern CPA"],             "estHrs": 320, "tz": "PST", "meeting": "Monthly"},
    ],
    "team_l": [
        {"name": "Taxsense",             "tsMatch": ["Taxsense"],                              "estHrs": 160, "tz": "EST", "meeting": "No scheduled meeting"},
        # Officeheads: Team L bookkeeping, Team T tax filing.
        {"name": "Officeheads",          "tsMatch": ["Officeheads"],                           "estHrs": 80,  "tz": "CST", "meeting": "No scheduled meeting"},
        {"name": "Web Books",            "tsMatch": ["Web Books"],                             "estHrs": 80,  "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "Baker Bookkeeps",      "tsMatch": ["Baker Bookkeeps", "Baker"],              "estHrs": 80,  "tz": "CST", "meeting": "No scheduled meeting"},
        {"name": "Debra Angiletti",      "tsMatch": ["Debra Angiletti", "Angiletti", "Debra"],  "estHrs": 0,   "tz": "CST", "meeting": "No scheduled meeting", "billing": "hourly"},
        {"name": "LAH",                  "tsMatch": ["LAH"],                                   "estHrs": 80,  "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "SDC Group",            "tsMatch": ["SDC"],                                   "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
    ],
    "team_m": [
        # "ABS" alone also matched "Mintage Labs" (l-ABS); the customer is
        # "ABS-Accounting Benefit Solutions (ABS)".
        {"name": "ABS",                  "tsMatch": ["Accounting Benefit"],                    "estHrs": 80,  "tz": "PST", "meeting": "No scheduled meeting"},
        {"name": "Pokorny CPAs",         "tsMatch": ["Pokorny"],                               "estHrs": 60,  "tz": "PST", "meeting": "No scheduled meeting"},
        {"name": "Taxes with Jones",     "tsMatch": ["Taxes with Jones"],                      "estHrs": 80,  "tz": "PST", "meeting": "No scheduled meeting"},
        {"name": "Equity Champions",     "tsMatch": ["Equity Champ"],                          "estHrs": 0,   "tz": "EST", "meeting": "Every Thursday 4:30pm IST", "billing": "hourly"},
        # "DAA" alone also matched Team L's "DAA-Debra Angiletti"; this client's
        # customer is "DAC-DAA CPA".
        {"name": "DAA CPA",              "tsMatch": ["DAA CPA"],                               "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
        {"name": "Helvetica",            "tsMatch": ["Helvetica"],                             "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
        # One client, two names: timesheet rows come in as "Portrai Me"; "Shane
        # Butler" is the BOD/EOD + Delays tab naming.
        {"name": "Shane Butler",         "tsMatch": ["Shane Butler", "Portrai Me", "Portrai"],  "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
        # Was "Sybilline Records" with tsMatch ["Sybilline", "Sybylline"], which
        # never matched the real customer "SYB-Sibylline" (Sib- vs Syb-), so the
        # hours showed as a second, ad-hoc "SYB-Sibylline" row. One entry now.
        {"name": "SYB-Sibylline",        "tsMatch": ["SYB-Sibylline", "Sibylline", "Sybilline Records", "Sybilline"], "estHrs": 0, "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
        # Not in the PDF, kept per the user 2026-09-29 (TL's list, 2026-08-17).
        {"name": "Kacey Fitzpatrick",    "tsMatch": ["Kacey Fitzpatrick", "Kacey"],            "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
        {"name": "Malmi",                "tsMatch": ["Malmi"],                                 "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting", "billing": "hourly"},
        {"name": "Happy Soul",           "tsMatch": ["Happy Soul"],                            "estHrs": 0,   "tz": "PST", "meeting": "No scheduled meeting"},
    ],
    "team_n": [
        # Bookkeeping side of Tim Thompson; Team T holds the tax side.
        {"name": "Tim Thompson",         "tsMatch": ["Tim Thompson"],                          "estHrs": 40,  "tz": "CST", "meeting": "No scheduled meeting"},
        {"name": "Beacon Advisors",      "tsMatch": ["Beacon Advisor", "Beacon"],              "estHrs": 120, "tz": "EST", "meeting": "No scheduled meeting"},
        {"name": "FitProfit Solutions",  "tsMatch": ["FitProfit"],                             "estHrs": 80,  "tz": "CST", "meeting": "No scheduled meeting"},
        # Moved from Team I 2026-09-29 per the PDF.
        {"name": "Core 4",               "tsMatch": ["Core 4"],                                "estHrs": 100, "tz": "PST", "meeting": "No scheduled meeting"},
    ],
    "team_t": [
        {"name": "Wiebe Hinton Hambalek","tsMatch": ["Wiebe", "Hinton Hambalek"],              "estHrs": 960, "tz": "PST", "meeting": "No scheduled meeting"},
        # Tax side of clients another team keeps for bookkeeping. Same keywords as
        # the bookkeeping team on purpose — see the header note.
        {"name": "Neve",                 "tsMatch": ["Neve"],                                  "estHrs": 0,   "tz": "EST", "meeting": "No scheduled meeting", "billing": "tax"},
        {"name": "Tim Thompson",         "tsMatch": ["Tim Thompson"],                          "estHrs": 0,   "tz": "CST", "meeting": "No scheduled meeting", "billing": "tax"},
        {"name": "Joe Manzelli",         "tsMatch": ["Manzelli"],                              "estHrs": 0,   "tz": "EST", "meeting": "No scheduled meeting", "billing": "tax"},
        # Officeheads: Team L bookkeeping, Team T tax filing. Named to match Team
        # T's own BOD/EOD tab ("OfficeHeads").
        {"name": "Officeheads, Inc.",    "tsMatch": ["Officeheads"],                           "estHrs": 0,   "tz": "CST", "meeting": "No scheduled meeting", "billing": "tax"},
        {"name": "MC Tax Advisors",      "tsMatch": ["MC Tax Advisors", "MCTax Advisors", "MC Tax"], "estHrs": 0, "tz": "CST", "meeting": "No scheduled meeting", "billing": "tax"},
        # Tax side of Inspire; Team F keeps the bookkeeping (Pragathi, 2026-09-29).
        # Aliases no longer than Team F's so Team F stays the client's owner.
        {"name": "Inspire Advisors & CPA - Tax", "tsMatch": ["Inspire Advisors", "Inspire Advisors & CPA", "ISC-Inspire"], "estHrs": 0, "tz": "EST", "meeting": "No scheduled meeting", "billing": "tax", "note": "Tax work — bookkeeping handled by Team F"},
        # Financial Synergy and We Add Value removed 2026-09-29 (Pragathi) —
        # hidden below so they can't reappear; PREFLIGHT is blocked too.
        {"name": "Jim Baltimore",        "tsMatch": ["Jim Baltimore"],                         "estHrs": 0,   "tz": "MST", "meeting": "No scheduled meeting", "billing": "tax"},
        {"name": "Business Fitness",     "tsMatch": ["Business Fitness"],                      "estHrs": 0,   "tz": "AEST","meeting": "No scheduled meeting", "billing": "tax"},
        {"name": "David Beck",           "tsMatch": ["David Beck"],                            "estHrs": 0,   "tz": "EST", "meeting": "No scheduled meeting", "billing": "tax"},
    ],
}

# ACTIVE client map — see the TEAM_ROSTERS note above for why this is a mutated
# copy rather than a rebind.
TEAM_CLIENTS: dict[str, list[dict]] = {
    k: [dict(e) for e in v] for k, v in FALLBACK_TEAM_CLIENTS.items()
}


def is_internal_code(customer: str) -> bool:
    """True iff `customer` fuzzy-matches any entry in INTERNAL_CODES. Used to
    route internal/break/admin/training rows into "Internal / Other" without
    consulting TEAM_CLIENTS."""
    if not customer:
        return True  # empty customer name → treat as internal
    cust_norm = _normalize_for_match(customer)
    if not cust_norm:
        return True
    for code in INTERNAL_CODES:
        code_norm = _normalize_for_match(code)
        if not code_norm:
            continue
        if code_norm in cust_norm:
            return True
    return False


# Clients that have churned but may still have legacy timesheet rows. These are
# dropped from org grouping entirely (not even surfaced as a dynamic bucket) so
# they never reappear in "Performance by Organization" after being de-configured.
INACTIVE_CLIENTS = {
    "bkp repair",
    "bookkeeping repair",
    "bookkeeping repair llc",
    "thrive",
    # Left MPLLC 2026-08-10. Matching is normalized substring, so
    # "24hr bookkeeper" -> "24hrbookkeeper" also catches the timesheet's actual
    # "ZZZ-24 Hr Bookkeeper" ("zzz24hrbookkeeper"). NOTE this is a GLOBAL drop,
    # not Team A only: Team I logged 105.2h against this client in the last 90
    # days, and those rows stop counting toward Team I's totals as well.
    "24hr bookkeeper",
    "24 hr bookkeeper",
    "zzz-24 hr bookkeeper",
    # Plural / long-form spellings. The live timesheet customer is
    # "ZZZ-24 Hr Bookkeeper", but CLIENT_ALIASES shows these variants have
    # appeared, and "24hrbookkeeper" alone does NOT match "24hrsbookkeeper".
    "24 hrs bookkeeper",
    "24hrs bookkeeper",
    "24 hours bookkeeper",
    # Left MPLLC 2026-09-29. No timesheet hours in the 90 days before removal.
    "bookkeeping doctor",
    "bookkeepingdoctor",
}


def is_inactive_client(customer: str) -> bool:
    """True iff `customer` (normalized) matches a churned/inactive client. Such
    rows are skipped in org grouping so the client never shows on a dashboard."""
    cust_norm = _normalize_for_match(customer)
    if not cust_norm:
        return False
    for name in INACTIVE_CLIENTS:
        nm = _normalize_for_match(name)
        if nm and nm in cust_norm:
            return True
    return False


# Per-team client suppression: a customer that belongs to ANOTHER team but
# occasionally gets logged by this team's preparers (mis-tag) would otherwise
# surface as a stray org bucket on the wrong team. Hidden ONLY for the listed
# team — the client still shows on its real team(s). Exact normalized match so
# a short token like "lah" can't accidentally hide other customers.
TEAM_HIDDEN_CLIENTS: dict[str, set[str]] = {
    # "SoCo" is >=4 normalized chars so the substring rule catches the full
    # "SoCo Business Solutions, Inc"; verified it matches nothing else in the
    # config. Kokila's hours on it were cross-team help for Team I.
    # Bookkeeping Doctor left MPLLC 2026-09-29 and Ollin Balance moved to Team G
    # the same day — both hidden so activity discovery can never re-add them.
    "team_a": {"Stay by Rafa", "SoCo", "Bookkeeping Doctor", "Ollin Balance"},
    "team_d": {"LAH", "LAH CPA", "LAH CPAs", "L A H"}, # LAH belongs to Team L / Team T
    # SoCo is no longer hidden here: it moved to Team F per the PDF (2026-09-29).
    "team_f": {"Empower Accounting"},                  # Empower→Team K
    # Oh My ROI moved to Team G 2026-08-17; hidden here so activity discovery
    # cannot re-add it to Team M on the next roster sync.
    "team_m": {"Oh My ROI"},
    # Fit Profit belongs to Team N. Team I logs ~18% of its hours, which the
    # earlier review left as shared work; the TL has since confirmed it should
    # not appear on Team I. Those hours now land in Cross-Team Help.
    "team_i": {"Fit Profit", "FitProfit"},
    # Removed from Team T 2026-09-29 (Pragathi). PREFLIGHT is also blocked via
    # SHARED_CLIENT_TEAM_BLOCKS, which is what the shared-client path checks.
    "team_t": {"Financial Synergy", "We Add Value", "PREFLIGHT"},
}


def is_hidden_client_for_team(team_id: str, customer: str) -> bool:
    """True iff `customer` should be suppressed for THIS team (configured in
    TEAM_HIDDEN_CLIENTS). A hidden name of >=4 normalized chars matches as a
    substring of the customer (so "SoCo"/"Empower Accounting" catch "SoCo
    Business Solutions Inc" / "Empower Accounting & Tax"); shorter names (e.g.
    "LAH") require an exact match so they can't over-hit ("Lahiri")."""
    cust_norm = _normalize_for_match(customer)
    if not cust_norm:
        return False
    for name in TEAM_HIDDEN_CLIENTS.get(team_id, set()):
        nm = _normalize_for_match(name)
        if not nm:
            continue
        if len(nm) >= 4:
            if nm in cust_norm:
                return True
        elif nm == cust_norm:
            return True
    return False


# ── Permanent (assigned) clients vs cross-team help ──────────────
# Timesheets.com carries NO customer→team assignment. Verified 2026-08-10:
# every customer endpoint 404s (11 variants tried), CUSTOMERNUMBER is empty for
# all 65 customers, and PROJECTNAME holds the CLIENT's own sub-client (Ollin
# Balance → "Voss Coaching", 1311 distinct values), not a team. So the permanent
# assignment must come from configuration, and it already exists: the curated
# TEAM_CLIENTS list, independently corroborated by BOD_EOD_TAB_GIDS and
# DELAYS_TAB_GIDS (per-team, per-client tabs the TLs maintain in their own
# sheets). Those three agree exactly for 10 of 15 teams.
#
# When PERMANENT_CLIENTS_ONLY is on, a team's dashboard shows only clients that
# resolve against its own TEAM_CLIENTS; everything else its members logged is
# swept into the CROSS_TEAM_BUCKET so the hours are still counted and the team
# total reconciles with the timesheet — never silently dropped.
CROSS_TEAM_BUCKET = "Cross-Team Help"


def _ensure_cross_team_bucket(orgs: dict) -> dict:
    """Get-or-create the Cross-Team Help bucket in an orgs map."""
    if CROSS_TEAM_BUCKET not in orgs:
        orgs[CROSS_TEAM_BUCKET] = {
            "billable": 0.0, "nonBillable": 0.0, "staff": set(),
            "estHrs": 0, "tz": "", "meeting": "No scheduled meeting",
            "tsMatch": [], "matchedCustomers": set(), "rowsMatched": 0,
            "isConfig": False, "entries": [], "isCrossTeam": True,
        }
    return orgs[CROSS_TEAM_BUCKET]

# Under this many hours in the period, a permanent client is labelled "Hardly"
# rather than shown as ordinary activity. Every permanent client is listed
# regardless of hours so a TL sees the whole roster; the label distinguishes
# "worked a little" from "not touched at all".
HARDLY_WORKED_THRESHOLD_HOURS = float(os.getenv("HARDLY_WORKED_THRESHOLD_HOURS", "5"))


def _permanent_clients_only() -> bool:
    """Read at call time so pm2 restart --update-env applies it."""
    return os.getenv("PERMANENT_CLIENTS_ONLY", "").strip().lower() in ("1", "true", "yes")


# Manual escape hatch: force a customer onto a team even when its TEAM_CLIENTS
# entry doesn't match. Takes priority over resolution, so an edge case can be
# fixed without touching tsMatch. Matching is the same normalized-substring rule
# used by TEAM_HIDDEN_CLIENTS.
TEAM_CLIENT_OVERRIDES: dict[str, set[str]] = {
    # Belt and braces: Team E's entry was misnamed "ACS" (tsMatch ["ACS"]) until
    # 2026-09-29 and never matched "ASC Custom Books". The entry is fixed now;
    # this keeps Team E's biggest client pinned regardless.
    "team_e": {"ASC Custom Books"},
}


# Clients that belong to NO single team — shared work anyone may log against.
# They are shown as a normal client entry on EVERY team whose members touched
# them (never swept into CROSS_TEAM_BUCKET), and they are excluded from
# activity-based discovery so they never get "assigned" to one team's list.
#
# canonical display name → alias spellings. Matching is the same normalized
# substring rule as the rest of the config, so PREFLIGHT / Preflight /
# Pre-Flight / "PREFLIGHT " all collapse into one bucket named "PREFLIGHT".
SHARED_CLIENTS: dict[str, list[str]] = {
    "PREFLIGHT": ["PREFLIGHT", "Preflight", "Pre-Flight", "Pre Flight"],
}


# Teams that must never show a given shared client, even when their members
# log time on it (user rule 2026-09-29). Those hours are left out of the team
# view but still count on the client's own Client view.
SHARED_CLIENT_TEAM_BLOCKS: dict[str, set[str]] = {
    "PREFLIGHT": {"team_t", "team_h"},
}


def shared_client_blocked(shared_name: str, team_id: str) -> bool:
    return team_id in SHARED_CLIENT_TEAM_BLOCKS.get(shared_name, set())


def resolve_shared_client(customer: str) -> str | None:
    """Canonical shared-client name for `customer`, else None.

    Longest matching alias wins, so a future "Preflight Tax" entry couldn't be
    swallowed by a shorter "Preflight".
    """
    cust_norm = _normalize_for_match(customer)
    if not cust_norm:
        return None
    best, best_len = None, 0
    for canonical, aliases in SHARED_CLIENTS.items():
        for alias in list(aliases) + [canonical]:
            n = _normalize_for_match(alias)
            if n and n in cust_norm and len(n) > best_len:
                best, best_len = canonical, len(n)
    return best


def is_shared_client(customer: str) -> bool:
    return resolve_shared_client(customer) is not None


def is_override_client_for_team(team_id: str, customer: str) -> bool:
    cust_norm = _normalize_for_match(customer)
    if not cust_norm:
        return False
    for name in TEAM_CLIENT_OVERRIDES.get(team_id, set()):
        nm = _normalize_for_match(name)
        if not nm:
            continue
        if len(nm) >= 4:
            if nm in cust_norm:
                return True
        elif nm == cust_norm:
            return True
    return False


def _reverse_match(customer_norm: str, kw_norm: str, min_short_len: int = 4) -> bool:
    """True iff the customer name (normalized) is a substring of the keyword.
    Use this when the config's tsMatch entry is LONGER than the actual
    Timesheets.com customer name. Length guard prevents short customer names
    (e.g. "A", "B", 1-3 chars) from reverse-matching arbitrary keywords."""
    if not customer_norm or not kw_norm:
        return False
    if len(customer_norm) < min_short_len:
        return False
    if len(customer_norm) >= len(kw_norm):
        # Equal-length is already handled by forward containment;
        # longer-customer never reverse-matches a shorter kw.
        return False
    return customer_norm in kw_norm


def client_customer_matcher(client_name: str):
    """Predicate customer -> bool: does this timesheet customer belong to the
    client the user picked, across ALL teams' preparers?

    The picker sends either a configured name ("Pereira Azevedo", "Scotts Laws")
    or a raw Timesheets customer ("PAL-Pereira & Azevedo"). A plain substring
    test fails the first kind — "pereira azevedo" is not inside "pal-pereira &
    azevedo" — and showed 0 hours. So the name is resolved to its configured
    client, and a customer matches when the SAME resolution the team view uses
    maps it to that client. Client and team totals therefore agree by
    construction. Unconfigured names fall back to a normalized substring test.
    """
    target_norm = _normalize_for_match(client_name)
    target: tuple[str, str] | None = None
    for team_id, clients in TEAM_CLIENTS.items():
        for c in clients:
            if _normalize_for_match(c.get("name", "")) == target_norm:
                target = (team_id, c["name"])
                break
        if target:
            break
    if target is None and target_norm:
        owner = find_team_for_client(client_name)
        entry = _resolve_client_for_team(owner, client_name) if owner else None
        if entry:
            target = (owner, entry)

    cache: dict[str, bool] = {}

    def matches(customer: str) -> bool:
        customer = customer or ""
        if customer not in cache:
            if target:
                cache[customer] = _resolve_client_for_team(target[0], customer) == target[1]
            else:
                cn = _normalize_for_match(customer)
                cache[customer] = bool(target_norm) and target_norm in cn
        return cache[customer]

    return matches


def find_team_for_client(client_name: str) -> str | None:
    """Reverse-lookup: which team owns this client? Returns team_id or None.

    Forward direction (kw inside customer name) always wins over reverse
    direction (customer name inside kw), so "Tim Thompson" → team_n (forward
    match on "Tim Thompson") rather than team_t (reverse match on
    "Tim Thompson TX"). Within each direction, longest matching keyword wins.
    """
    if not (client_name or "").strip():
        return None
    cn_norm = _normalize_for_match(client_name)
    if not cn_norm:
        return None

    forward: tuple[int, str] | None = None
    reverse: tuple[int, str] | None = None
    for team_id, clients in TEAM_CLIENTS.items():
        for c in clients:
            for kw in c.get("tsMatch", []):
                kw_norm = _normalize_for_match(kw)
                if not kw_norm:
                    continue
                if kw_norm in cn_norm:
                    if forward is None or len(kw_norm) > forward[0]:
                        forward = (len(kw_norm), team_id)
                elif _reverse_match(cn_norm, kw_norm):
                    if reverse is None or len(kw_norm) > reverse[0]:
                        reverse = (len(kw_norm), team_id)
    if forward:
        return forward[1]
    if reverse:
        return reverse[1]
    return None


def _resolve_client_for_team(team_id: str, customer: str, desc: str = "") -> str | None:
    """Return the canonical client name from TEAM_CLIENTS[team_id] that matches
    the CUSTOMER field only. Same forward-beats-reverse precedence as
    find_team_for_client.

    The CUSTOMER/CLIENT field is the single source of truth for client
    identification — the NOTES/`desc` field is free-text and is NEVER used for
    matching (a row whose customer is "ABS" but whose notes mention "TAKOFJONES"
    must bucket under ABS, not TAKOFJONES). `desc` is kept as a parameter for
    call-site compatibility but is intentionally ignored."""
    cfg = TEAM_CLIENTS.get(team_id) or []
    if not cfg:
        return None
    cust_norm = _normalize_for_match(customer)

    forward: tuple[int, str] | None = None
    reverse: tuple[int, str] | None = None
    for client in cfg:
        for kw in client.get("tsMatch", []):
            kw_norm = _normalize_for_match(kw)
            if not kw_norm:
                continue
            fwd = bool(cust_norm and kw_norm in cust_norm)
            if fwd:
                if forward is None or len(kw_norm) > forward[0]:
                    forward = (len(kw_norm), client["name"])
                continue
            if _reverse_match(cust_norm, kw_norm):
                if reverse is None or len(kw_norm) > reverse[0]:
                    reverse = (len(kw_norm), client["name"])
    if forward:
        return forward[1]
    if reverse:
        return reverse[1]
    return None


# ── Admin-hierarchy → team map ────────────────────────────────────
# Derived from /api/debug/admin-groups. Maps team_id → ADMINUSERID of the lead.
# This is the *source of truth*: any timesheet user whose ADMINUSERID matches one
# of these values, OR who IS one of these admins, belongs to that team.
TEAM_ADMIN_MAP: dict[str, str] = {
    "team_a": "372147",  # Kokila Ramachandran    (8 members)
    "team_b": "376614",  # Buelaangel T           (4 members)
    "team_c": "382697",  # Grace God's            (4 members)
    "team_d": "372151",  # Chandralekha Vijay Anand (7 members)
    "team_e": "375803",  # Shaalini Selvam        (1 member)
    "team_f": "372158",  # Inbamozhi Nithyanandham (7 members)
    "team_g": "372164",  # Hema Narashiman        (3 members)
    "team_h": "372150",  # Deepali Vimalchand Jain (11 members)
    "team_i": "372179",  # Krishna Narayanan — TL from 2026-09-28 (Radhika Sasikumar 372171 left)
    "team_j": "372159",  # Logeshwari Balaji      (6 members)
    "team_k": "372190",  # Karthika Rajasekaran   (9 members)
    "team_l": "372170",  # Nasreen Fayashussain   (6 members)
    "team_t": "372148",  # Pragathi Selvaraj      (13 members)
    # team_m (Pavithira) and team_n (Vinodhini) have no direct reports per ADMINUSERID;
    # they fall through to TEAM_ROSTERS substring matching.
}


# Cached {userid → team_label} lookup. Rebuilt whenever USERS_CACHE refreshes.
_USERID_TEAM_MAP_CACHE: dict = {"map": {}, "users_at": None}


def _build_userid_to_team_map(users: list) -> dict[str, str]:
    """For every user, derive their team label via:
      1. Their USERID matches an admin in TEAM_ADMIN_MAP → they are that team's lead.
      2. Their ADMINUSERID matches an admin in TEAM_ADMIN_MAP → they are a member.
    Returns {userid: team_label} where team_label is the value from TEAM_LETTER_MAP."""
    admin_to_team_id = {admin_id: tid for tid, admin_id in TEAM_ADMIN_MAP.items()}
    out: dict[str, str] = {}
    for u in users:
        uid = str(u.get("USERID", ""))
        admin_id = str(u.get("ADMINUSERID") or "").strip()
        team_id = admin_to_team_id.get(admin_id)
        if team_id:
            out[uid] = TEAM_LETTER_MAP[team_id]["label"]
    # The lead themselves belongs to their own team.
    for team_id, admin_id in TEAM_ADMIN_MAP.items():
        out[admin_id] = TEAM_LETTER_MAP[team_id]["label"]
    return out


def get_userid_to_team_map() -> dict[str, str]:
    """Cached lookup keyed by USERS_CACHE timestamp — rebuilds only on refresh."""
    cache_marker = USERS_CACHE.get("at")
    if _USERID_TEAM_MAP_CACHE.get("users_at") != cache_marker:
        users = USERS_CACHE.get("data") or []
        if not users:
            return _USERID_TEAM_MAP_CACHE.get("map") or {}
        _USERID_TEAM_MAP_CACHE["map"]      = _build_userid_to_team_map(users)
        _USERID_TEAM_MAP_CACHE["users_at"] = cache_marker
        print(f"[admin-map] rebuilt userid→team lookup: {len(_USERID_TEAM_MAP_CACHE['map'])} entries")
    return _USERID_TEAM_MAP_CACHE["map"]


def _kw_matches_name(kw: str, fullname: str) -> bool:
    """Does roster keyword `kw` match `fullname` using word-token prefix?
    Every token in kw must be a prefix of some token in fullname; single-char
    tokens act as initials. Empty kw → no match.
    """
    k = (kw or "").lower().strip()
    n = (fullname or "").lower().strip()
    if not k or not n:
        return False
    n_tokens = [t for t in re.split(r"[\s\-\.,]+", n) if t]
    k_tokens = [t for t in re.split(r"[\s\-\.,]+", k) if t]
    if not n_tokens or not k_tokens:
        return False
    return all(any(nt.startswith(kt) for nt in n_tokens) for kt in k_tokens)


def staff_in_team(fullname: str, roster: list[str]) -> bool:
    """STRICT word-token matcher. Empty roster ⇒ include all.

    A roster keyword matches a full name iff every token in the keyword is a
    prefix of some token in the full name (case-insensitive). Single-char
    tokens act as initials. This prevents cross-team leakage where short
    keywords like "uma" used to substring-match every "*kumar" surname.
    """
    if not roster:
        return True
    if not (fullname or "").strip():
        return False
    return any(_kw_matches_name(r, fullname) for r in roster)


def assign_row_to_team(row: dict) -> str | None:
    """Pick the single best-fit team_id for this timesheet row.

    Multiple teams may have roster keywords that match the same name (e.g.
    "Pavithra" matches Team M's "pavithra" AND Team B's "pavithra s"). We
    disambiguate via:
      1. row["team"] (TEAM_ADMIN_MAP-derived label) — authoritative when set
      2. Longest matching roster keyword wins
      3. Alphabetical team_id as last resort, with a [DEBUG ambiguous] log

    Result is cached on the row dict so each row is computed at most once.
    """
    if "_assignedTeam" in row:
        return row["_assignedTeam"]
    name = (row.get("name") or "").strip()
    if not name:
        row["_assignedTeam"] = None
        return None
    def _collect(source: dict[str, list[str]]) -> list[tuple[str, int]]:
        found: list[tuple[str, int]] = []
        for tid, roster in source.items():
            best = 0
            for kw in roster or []:
                if _kw_matches_name(kw, name) and len(kw) > best:
                    best = len(kw)
            if best > 0:
                found.append((tid, best))
        return found

    matches = _collect(TEAM_ROSTERS)
    if not matches and TEAM_ROSTERS_HISTORICAL:
        # Nobody current owns this name — try former members so historical
        # rows (e.g. a preparer who left in May) still credit their old team.
        matches = _collect(TEAM_ROSTERS_HISTORICAL)

    result: str | None = None
    if not matches:
        result = None
    elif len(matches) == 1:
        result = matches[0][0]
    else:
        row_team_label = (row.get("team") or "").strip().lower()
        if row_team_label:
            for tid, _ in matches:
                label = TEAM_LETTER_MAP.get(tid, {}).get("label", "").strip().lower()
                if label and label == row_team_label:
                    result = tid
                    break
        if result is None:
            ms = sorted(matches, key=lambda x: (-x[1], x[0]))
            if ms[0][1] > ms[1][1]:
                result = ms[0][0]
            else:
                result = ms[0][0]
                print(f"[DEBUG ambiguous] name='{name}' rowTeam='{row.get('team')}' matches={matches} → {result}")
    row["_assignedTeam"] = result
    return result


def row_belongs_to_team(row: dict, team_id: str) -> bool:
    """True iff the row's best-fit team (via assign_row_to_team) is team_id.
    Teams with no roster fall back to row["team"] label equality."""
    roster = TEAM_ROSTERS.get(team_id) or []
    if not roster:
        label = TEAM_LETTER_MAP.get(team_id, {}).get("label", "")
        return (row.get("team") or "").strip().lower() == label.strip().lower()
    return assign_row_to_team(row) == team_id

# ── In-memory cache ───────────────────────────────────────────────
_cache: dict = {}
CACHE_SECS = 300

# Team-specific cache (30 min TTL) so team dashboards reload instantly after warm-up
_team_cache: dict = {}
TEAM_CACHE_SECS = 1800

# Shared parsed-rows cache keyed by (start_date, end_date).
# Every team and client endpoint hitting the same period reuses this — one upstream call serves them all.
_rows_cache: dict = {}
ROWS_CACHE_SECS = 1800  # 30 min — matches _team_cache TTL

# Per-key in-flight events to coalesce concurrent fetches for the same (start, end).
import threading as _threading
_rows_inflight: dict = {}
_rows_inflight_lock = _threading.Lock()


def cache_get(key: str):
    entry = _cache.get(key)
    if entry and (datetime.now() - entry["ts"]).total_seconds() < CACHE_SECS:
        return entry["data"]
    return None


def cache_set(key: str, data):
    _cache[key] = {"data": data, "ts": datetime.now()}


def team_cache_get(team_id: str, period: str):
    key = f"{team_id}_{period}"
    entry = _team_cache.get(key)
    if entry and (datetime.now() - entry["at"]).total_seconds() < TEAM_CACHE_SECS:
        return entry["data"]
    return None


def team_cache_set(team_id: str, period: str, data):
    _team_cache[f"{team_id}_{period}"] = {"data": data, "at": datetime.now()}


# ── EOD Sheet helpers ─────────────────────────────────────────────
def _safe_float(val: str) -> float:
    try:
        return float(str(val).replace(",", "").strip())
    except (ValueError, TypeError):
        return 0.0


class EodSheetError(Exception):
    """Raised when an EOD sheet fetch fails. Carries a UI-friendly reason."""
    def __init__(self, reason: str, status: int | None = None):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def _eod_date_iso(date_raw) -> str:
    """Return the YYYY-MM-DD form of a raw EOD cell value, or '' if unparseable.
    Wraps _parse_eod_date so callers that need a string (not datetime) get the
    canonical form directly."""
    dt = _parse_eod_date(date_raw)
    return dt.strftime("%Y-%m-%d") if dt else ""


def _fetch_eod_csv(sheet_id: str, tab: str | None = None, gid: str | None = None) -> tuple[str, str]:
    """Fetch the raw CSV for an EOD tab. Returns (csv_text, url_used).

    Prefers the /export endpoint (which exports the entire sheet including
    blank rows) when gid is known. Falls back to /gviz/tq with an explicit
    range when only a tab name is available. Raises EodSheetError on permission
    / not-found errors so the picker can move on to the next candidate.
    """
    if not sheet_id:
        return "", ""
    # gid → whole tab (blank rows included, bypassing gviz's truncate-at-first-
    # blank). tab name → the A1:O10000 window the gviz calls always used; kept
    # so the column count doesn't shift under the API transport.
    res = sheets_client.fetch_csv(
        sheet_id,
        gid=gid,
        tab=None if gid else tab,
        cell_range=None if gid else "A1:O10000",
    )
    print(f"[eod-fetch] url={res.url}")
    if res.status_code in (401, 403):
        raise EodSheetError(
            "EOD source not accessible. Grant the service account Viewer access "
            "to this sheet (or, in legacy mode, share as 'Anyone with the link can view').",
            res.status_code,
        )
    if res.status_code == 404:
        raise EodSheetError("EOD source not found (404). Verify the sheet URL.", 404)
    if res.status_code != 200:
        raise EodSheetError(f"EOD source fetch failed (HTTP {res.status_code}).",
                            res.status_code)
    return res.text, res.url


def _normalize_eod_status(raw: str) -> str:
    """Map free-text column-L into one of:
       awaiting_response | in_progress | completed | ""

    Strips every non-letter (so "Awaiting REstponse" → "awaitingrestponse"
    still matches the "awaiting" substring; "In-Process" / "In Process" /
    "WIP" / "On-going" all collapse into a single check).
    """
    if not raw:
        return ""
    s = re.sub(r"[^a-z]", "", raw.lower())
    if not s:
        return ""
    # Awaiting Response — also catches the "Awaiting REstponse" typo seen in
    # the Team J sheet and any "awaitingreply"-style variant.
    if "awaiting" in s:
        return "awaiting_response"
    # In-Progress family
    if "inprogress" in s or "inprocess" in s or "wip" in s or "ongoing" in s:
        return "in_progress"
    # Completed family — "Delay Resolved" and similar map here.
    if ("completed" in s or "complete" in s or "done" in s
            or "resolved" in s or "closed" in s):
        return "completed"
    return ""


# Notes-column heuristic patterns. Kept as lowercase substrings so the caller
# only has to lowercase once.
_NOTES_PENDING_SIGNALS = (
    "awaiting", "in process", "in progress", "pending", "query",
    "queries", "blocked", "blocker", "open issue",
)
_NOTES_COMPLETED_SIGNALS = (
    "completed", "resolved", "closed", "done", "no issues",
)


def _infer_status_from_notes(notes: str) -> str:
    """When column L is blank, scan column M (status details) for delay
    keywords. Returns awaiting_response if any pending signal fires,
    completed if ONLY completed signals fire, "" if neither side fires."""
    if not notes:
        return ""
    t = notes.lower()
    has_pending   = any(sig in t for sig in _NOTES_PENDING_SIGNALS)
    has_completed = any(sig in t for sig in _NOTES_COMPLETED_SIGNALS)
    if has_pending:
        return "awaiting_response"
    if has_completed:
        return "completed"
    return ""


def get_eod_data(sheet_id: str, tab: str | None = None, gid: str | None = None) -> list[dict]:
    csv_text, _url = _fetch_eod_csv(sheet_id, tab=tab, gid=gid)
    if not csv_text:
        return []
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    result = []
    start = 1 if rows and not _safe_float(rows[0][0] if rows[0] else "") else 0
    for row in rows[start:]:
        while len(row) < 15:
            row.append("")
        date_raw = str(row[0]).strip()
        if not date_raw or date_raw.lower() in ("", "nan", "date"):
            continue
        # Normalize the date at parse time. Rows whose date won't parse still
        # ship through downstream (date_iso = ""), and downstream filters drop
        # them — but stamping the normalized ISO form on every row makes the
        # debug endpoint show real values and avoids re-parsing per consumer.
        date_iso = _eod_date_iso(date_raw)
        committed_val = _safe_float(row[1])
        booked_val    = _safe_float(row[2])
        eod_status    = str(row[11]).strip() if len(row) > 11 else ""  # col L
        eod_notes     = str(row[12]).strip() if len(row) > 12 else ""  # col M (Status Details)
        posted_query  = str(row[13]).strip() if len(row) > 13 else ""  # col N (Posted Query Details)
        util_pct      = round(booked_val / committed_val * 100, 1) if committed_val > 0 else 0.0

        # Status: prefer the explicit column-L value. When blank, infer from
        # the notes column ("WORKPAPER Awaiting - 1" → awaiting_response).
        status_norm   = _normalize_eod_status(eod_status)
        status_source = "explicit_column_L" if status_norm else ""
        if not status_norm:
            inferred = _infer_status_from_notes(eod_notes)
            if inferred:
                status_norm   = inferred
                status_source = "notes_heuristic"
            else:
                status_source = "blank"

        note_delays = (
            len([x for x in eod_notes.split("\n") if x.strip()])
            if eod_notes not in ("", "nan") else 0
        )
        if note_delays == 0 and committed_val > 0 and booked_val < committed_val * 0.75:
            delays = 1
        else:
            delays = note_delays

        result.append({
            "date":             date_iso or date_raw[:10],
            "dateRaw":          date_raw,
            "committed":        committed_val,
            "booked":           booked_val,
            "utilPct":          util_pct,
            "eodStatus":        eod_status,
            "statusNorm":       status_norm,
            "statusNormSource": status_source,
            "notes":            eod_notes,
            "queryText":        posted_query,
            "delays":           delays,
        })
    return result


def _resolve_eod_rows_for_client(team_id: str, client_name: str) -> tuple[list[dict], str]:
    """Fetch EOD rows for a client with flexible tab matching.

    Tries in order:
      1. tab name == client name (e.g. "Go Figure Accounting")
      2. tab name == "{client name} Delays"
      3. Each tsMatch alias from TEAM_CLIENTS as a tab name + "{alias} Delays"
         (so "GFA" / "Go Figure" tabs match a client whose canonical name is
         "Go Figure Accounting")
      4. configured gid (the team's default tab)
      5. sheet's first tab (no tab/gid specified)
    Returns (rows, matched_label). Picks the candidate that returns the MOST
    rows, not just the first non-empty one — avoids picking a near-empty
    per-client tab when the populated team-wide tab also exists.
    """
    cfg = TEAM_LETTER_MAP.get(team_id) or {}
    sid = cfg.get("sheetId")
    gid = cfg.get("gid")
    label_safe = (sid or "")[:8] + ("…" if sid else "")
    if not sid:
        print(f"[eod] team={team_id} client={client_name} sheetId=None matchedTab=none rows=0")
        return [], "none"

    # Pull tsMatch aliases for this client from TEAM_CLIENTS, so the picker
    # can try tabs named after the alias (e.g. "GFA") as well as the
    # canonical client name.
    aliases: list[str] = []
    for client_cfg in (TEAM_CLIENTS.get(team_id) or []):
        if (client_cfg.get("name") or "").strip() == (client_name or "").strip():
            aliases = list(client_cfg.get("tsMatch") or [])
            break
        if client_name and fuzzy_contains(client_cfg.get("name") or "", client_name):
            aliases = list(client_cfg.get("tsMatch") or [])
            break

    candidates: list[tuple[str, dict]] = []
    seen: set[str] = set()
    def _add(label: str, kwargs: dict, key: str):
        if key in seen:
            return
        seen.add(key)
        candidates.append((label, kwargs))
    if client_name:
        _add(f"tab={client_name!r}",         {"tab": client_name},               f"t:{client_name.lower()}")
        _add(f"tab={client_name!r}+Delays", {"tab": f"{client_name} Delays"},   f"t:{client_name.lower()} delays")
    for alias in aliases:
        if not alias:
            continue
        _add(f"tab={alias!r}",          {"tab": alias},                 f"t:{alias.lower()}")
        _add(f"tab={alias!r}+Delays",  {"tab": f"{alias} Delays"},     f"t:{alias.lower()} delays")
    if gid:
        _add(f"gid={gid}", {"gid": gid}, f"gid:{gid}")
    _add("default-first-tab", {}, "default")

    last_error: str | None = None
    best_rows: list[dict] = []
    best_label: str | None = None
    best_score: tuple[int, int] = (-1, -1)   # (rows_with_recent_dates, total_rows)
    attempts: list[tuple[str, int, int]] = []  # (label, total, recent) for one summary log
    today_date = datetime.now()
    recent_cutoff = today_date - timedelta(days=90)
    for label, kwargs in candidates:
        try:
            rows = get_eod_data(sid, **kwargs)
        except EodSheetError as e:
            last_error = e.reason
            continue
        except Exception as e:
            last_error = str(e)
            continue
        if not rows:
            continue
        # Score each candidate by how many rows fall in the last 90 days —
        # so a tab that returns only March-2025 rows loses to one returning
        # current-month rows, even if the stale tab is listed first.
        recent_ct = 0
        for r in rows:
            d = _parse_eod_date(r.get("date") or r.get("dateRaw") or "")
            if d and d >= recent_cutoff:
                recent_ct += 1
        attempts.append((label, len(rows), recent_ct))
        score = (recent_ct, len(rows))
        if score > best_score:
            best_score = score
            best_rows = rows
            best_label = label

    if best_label:
        print(f"[eod] team={team_id} client={client_name} sheetId={label_safe} "
              f"matchedTab={best_label} rows={len(best_rows)} "
              f"recent90d={best_score[0]} attempts={attempts}")
        return best_rows, best_label

    err_suffix = f" error={last_error}" if last_error else ""
    print(f"[eod] team={team_id} client={client_name} sheetId={label_safe} "
          f"matchedTab=none rows=0 attempts={attempts}{err_suffix}")
    return [], "none"


_EOD_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%y",                   # 5/14/26 — Google Sheets default
    "%m.%d.%y",                   # 05.20.25 — dotted (JB Advisory Delays tab)
    "%m.%d.%Y",                   # 05.20.2025 — dotted, 4-digit year
    "%m.%d.%y %H:%M:%S",
    "%m/%d/%y %H:%M:%S",          # 5/14/26 00:00:00
    "%m-%d-%Y",
    "%m-%d-%y",
    "%b, %d %Y %H:%M:%S",
    "%b, %d %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%d/%m/%Y",
    "%d-%m-%Y",
)


def _normalize_eod_date(date_str) -> str:
    """Normalize an EOD-sheet date cell to a 'YYYY-MM-DD' string. Returns
    "" on failure. Companion to _parse_eod_date — same parser, different
    output shape. Used by the Delays-tab parser, which wants a stable
    string key for date-matching across rows."""
    if not date_str:
        return ""
    dt = _parse_eod_date(date_str)
    return dt.strftime("%Y-%m-%d") if dt else ""


def _parse_eod_date(date_str) -> datetime | None:
    """Parse an EOD-sheet date cell into a datetime.

    Google Sheets exports dates in whatever the cell formatting says, so the
    same column can hold "5/14/26", "5/14/2026", "5/14/26 00:00:00",
    "2026-05-14", or "May 14, 2026". This walks a list of strptime patterns
    and also strips any leading apostrophe (Sheets' text-literal marker)
    before parsing. Returns None if nothing matches.
    """
    s = ("" if date_str is None else str(date_str)).strip()
    if not s:
        return None
    # Sheets sometimes prefixes text-typed dates with an apostrophe so they
    # don't auto-format. Strip it.
    if s.startswith("'"):
        s = s[1:].strip()
    # Try the full string first (catches time-of-day variants), then the
    # whitespace-split first chunk (catches "5/14/26 0:00:00" type values
    # whose time-of-day format we didn't enumerate).
    base = s.split()[0] if " " in s else s
    for candidate in (s, base):
        for fmt in _EOD_DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt)
            except ValueError:
                continue
    # Last-ditch manual numeric split for bare slash forms we may have missed
    if "/" in base:
        try:
            parts = base.split("/")
            if len(parts) >= 3:
                mo = int(parts[0])
                dy = int(parts[1])
                yr = int(parts[2])
                if yr < 100:
                    yr += 2000 if yr <= 68 else 1900
                return datetime(yr, mo, dy)
        except (ValueError, TypeError):
            pass
    return None


_STOPWORDS = frozenset((
    "the", "a", "an", "and", "or", "for", "to", "of", "in", "on", "at",
    "is", "are", "was", "were", "be", "been", "by", "from", "with", "as",
    "this", "that", "it", "we", "you", "they", "he", "she", "i", "but",
    "not", "no", "yes", "have", "has", "had", "do", "does", "did", "will",
    "would", "should", "can", "could", "may", "might", "all", "any", "some",
    "task", "tasks", "client", "clients", "weekly", "monthly", "today",
    "yesterday", "please", "need", "needs", "needed", "pending", "open",
))


def _query_keyset(text: str) -> set[str]:
    """Lowercase, strip non-letter, keep tokens >3 chars and not stopwords.
    Used to compare two queryText strings for "same query?" fuzzy matching."""
    if not text:
        return set()
    cleaned = re.sub(r"[^a-z\s]", " ", text.lower())
    return {
        t for t in cleaned.split()
        if len(t) > 3 and t not in _STOPWORDS
    }


def _estimate_resolved_in_days(completed_row: dict, all_eod_rows: list[dict],
                                completed_date: datetime) -> int | None:
    """Best-effort: for a completed EOD row, find the earliest prior open row
    in the same sheet whose queryText overlaps significantly, and return the
    days-between. Returns None if no plausible match.

    Uses Jaccard similarity on filtered word tokens with a 0.4 threshold and
    a minimum of 3 shared significant words to avoid false positives from
    incidental word overlap."""
    cur_text = (completed_row.get("queryText") or completed_row.get("notes") or "").strip()
    if not cur_text:
        return None
    cur_keys = _query_keyset(cur_text)
    if len(cur_keys) < 3:
        return None

    earliest: datetime | None = None
    for r in all_eod_rows or []:
        sn = (r.get("statusNorm") or "").lower()
        if sn == "completed":
            continue
        d = _parse_eod_date(r.get("date") or r.get("dateRaw") or "")
        if not d or d >= completed_date:
            continue
        other_text = (r.get("queryText") or r.get("notes") or "").strip()
        if not other_text:
            continue
        other_keys = _query_keyset(other_text)
        if len(other_keys) < 3:
            continue
        shared = cur_keys & other_keys
        if len(shared) < 3:
            continue
        union = cur_keys | other_keys
        if not union:
            continue
        if len(shared) / len(union) < 0.4:
            continue
        if earliest is None or d < earliest:
            earliest = d

    if earliest is None:
        return None
    days = (completed_date - earliest).days
    return max(0, days)


# ══════════════════════════════════════════════════════════════════════
# Weekly Review sheet — Team Lead reflections, one row per week per lead.
# Read-only consumption of a separate Google Sheet keyed by tab name.
# ══════════════════════════════════════════════════════════════════════

WEEKLY_REVIEW_SHEET_ID = os.getenv(
    "WEEKLY_REVIEW_SHEET_ID",
    # Default to the sheet ID the user provided; env var overrides.
    "1E-4WDKWWb2oFjXC5kgqJdML6VJ56iJ5e",
)
WEEKLY_REVIEW_CACHE_SECS = 300   # 5 min per spec
_WEEKLY_TAB_MATCH_TTL    = 3600  # 1 h per spec — cache positive matches
_ACTION_ITEMS_CACHE_TTL  = 3600  # 1 h per spec — cache Groq responses

# Module-level cache: { (team_id, week_offset): {"at": datetime, "data": dict} }
_weekly_review_cache: dict[tuple[str, int], dict] = {}
# Cache for resolved tab names: { team_id: {"at": datetime, "tab": str | None} }
# We cache negatives ("tab: None") with a shorter TTL window below so a lead
# adding their tab is picked up within minutes, not an hour.
_weekly_tab_match_cache: dict[str, dict] = {}
# AI action-items: { (team_id, weekRange): {"at": datetime, "items": list[str]} }
_action_items_cache: dict[tuple[str, str], dict] = {}
# Departure analysis (Groq) per client_slug, 1h TTL
_DEPARTURE_ANALYSIS_TTL = 3600
_departure_analysis_cache: dict[str, dict] = {}
# Kept for backward compat with /clear-cache callers.
_weekly_review_tab_resolved: dict[str, str] = {}


def _csv_belongs_to_lead(csv_text: str, lead: str) -> bool:
    """Anti-fallback guard. gviz silently returns the FIRST tab's CSV when
    you pass an unknown sheet name (HTTP 200, no error). The weekly-review
    tabs all have a header row "WEEKLY TEAM REVIEW — {Lead}…", so we accept
    a candidate's CSV only if the first few rows mention the lead's name
    (or a known alias). Buelaangel's probe → Kokila's CSV → title says
    "Kokila", not "Buelaangel" → rejected.
    """
    if not csv_text or not lead:
        return False
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    if not rows:
        return False
    title_blob = " ".join(c for r in rows[:3] for c in (r or [])).lower()
    names = [lead, lead.split()[0]] + list(_LEAD_ALIASES.get(lead, []))
    for n in names:
        n_low = (n or "").lower().strip()
        if n_low and n_low in title_blob:
            return True
    return False

# Common alternate spellings / short forms for Team Lead names — used to
# generate candidate tab names. Lead names in TEAM_LETTER_MAP don't always
# match the tab spelling in the sheet (e.g. "Vinodhini" → "Vinothini").
_LEAD_ALIASES: dict[str, list[str]] = {
    "Buelaangel":   ["Buela"],
    "Chandralekha": ["Chandra"],
    "Logeshwari":   ["Logeswari", "Logesh"],
    "Vinodhini":    ["Vinothini", "Vino"],
    "Pavithira":    ["Pavithra"],
    "Inbamozhi":    ["Inba"],
    "Shaalini":     ["Shalini"],
}


def _candidate_weekly_tab_names(lead: str) -> list[str]:
    """Generate candidate Weekly-Review tab names for a team lead.

    Spec examples:
      "Kokila - Weekly Review"    (space-dash-space)
      "Vinothini- Weekly Review"  (no space before dash)

    Each form crosses with several separator variants. Order matters —
    earlier candidates are tried first.
    """
    forms: list[str] = [lead]
    # First word (e.g. "Buelaangel" → also "Buela")
    if " " in lead:
        forms.append(lead.split()[0])
    forms.extend(_LEAD_ALIASES.get(lead, []))

    candidates: list[str] = []
    seen: set[str] = set()
    for f in forms:
        for sep in (" - ", "- ", " -", "-"):
            name = f"{f}{sep}Weekly Review"
            if name.lower() not in seen:
                seen.add(name.lower())
                candidates.append(name)
    return candidates


# ── Column → semantic field mapping for the Weekly Review tab ──
# Columns A-Y per spec.
_WEEKLY_REVIEW_COLUMNS: list[tuple[int, str]] = [
    (0,  "weekRange"),           # A: "May 18 - May 23"
    (1,  "reviewedBy"),           # B
    (2,  "teamClient"),           # C
    (3,  "lateFiles"),            # D
    (4,  "blockedJobs"),          # E
    (5,  "scopeCreep"),           # F
    (6,  "deliveredVsContracted"),# G
    (7,  "clientBlockedHours"),   # H
    (8,  "trainingPto"),          # I
    (9,  "utilFlags"),            # J
    (10, "usNotes"),              # K
    (11, "repeatIssues"),         # L
    (12, "questionVolume"),       # M
    (13, "recognize"),            # N
    (14, "needsConversation"),    # O
    (15, "spanOfControl"),        # P
    (16, "sopGap"),               # Q
    (17, "complaintTheme"),       # R
    (18, "singlePointFailure"),   # S
    (19, "updatedThisWeek"),      # T (Whale)
    (20, "newProcedure"),         # U
    (21, "pendingUpdates"),       # V
    (22, "iOweClients"),          # W
    (23, "iOweStaff"),            # X
    (24, "iOweUS"),               # Y
]

# Sections grouping for the response payload
_WEEKLY_REVIEW_SECTIONS: dict[str, list[str]] = {
    "workIntake":    ["lateFiles", "blockedJobs", "scopeCreep"],
    "hoursCapacity": ["deliveredVsContracted", "clientBlockedHours", "trainingPto", "utilFlags"],
    "quality":       ["usNotes", "repeatIssues", "questionVolume"],
    "staffNotes":    ["recognize", "needsConversation", "spanOfControl"],
    "patterns":      ["sopGap", "complaintTheme", "singlePointFailure"],
    "whale":         ["updatedThisWeek", "newProcedure", "pendingUpdates"],
    "commitments":   ["iOweClients", "iOweStaff", "iOweUS"],
}


# Matches week-range strings in col A of a real data row. Examples that pass:
#   "May 18 - May 23", "Apr 27 - May 02", "Jun 01 - Jun 06", "5/18 - 5/23".
# Header/title rows ("Week of", "Reviewed by", "WEEKLY TEAM REVIEW — Kokila…")
# are rejected because they don't have the "<date> - <date>" shape.
_WEEK_RANGE_RE = re.compile(
    r"^\s*"
    r"(?:[A-Za-z]{3,}\.?,?\s+\d{1,2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)"
    r"\s*[-–—]\s*"
    r"(?:[A-Za-z]{3,}\.?,?\s+\d{1,2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)"
    r".*$"
)


def _looks_like_week_range(s: str) -> bool:
    return bool(_WEEK_RANGE_RE.match((s or "").strip()))


def _parse_weekly_review_csv(csv_text: str) -> list[dict]:
    """Parse the weekly-review tab CSV into a list of row dicts (one per week).

    Filters down to rows whose col A matches the "<date> - <date>" pattern, so
    the title row, section-header row, and column-header row ("Week of",
    "Reviewed by"…) are all rejected — even though their col A is non-empty.
    """
    if not csv_text:
        return []
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    if not rows:
        return []

    out: list[dict] = []
    for raw in rows:
        if not raw:
            continue
        col_a = (raw[0] if raw else "").strip()
        if not _looks_like_week_range(col_a):
            continue
        # Pad to 25 columns so column-N lookups never IndexError
        padded = list(raw) + [""] * max(0, 25 - len(raw))
        row_dict: dict[str, str] = {}
        for idx, field in _WEEKLY_REVIEW_COLUMNS:
            row_dict[field] = str(padded[idx] or "").strip()
        out.append(row_dict)
    return out


def _row_is_filled(row: dict) -> bool:
    """True iff any of cols D-Y carries text (i.e. the lead filled something
    beyond weekRange / reviewedBy / teamClient header metadata)."""
    for _, field in _WEEKLY_REVIEW_COLUMNS[3:]:  # cols D-Y
        if (row.get(field) or "").strip():
            return True
    return False


_SEVERITY_HIGH_KEYWORDS = (
    "waiting for", "blocked", "stuck", "urgent", "escalat",
    "delay", "overdue", "missing", "pending for", "not provided",
    "5+ days", "weeks", "month", "issue", "problem", "failure",
    "high priority", "critical",
)
_SEVERITY_COMPLETED_KEYWORDS = (
    "all work completed", "completed on time", "no issues",
    "no concerns", "all done", "everything fine", "running smoothly",
    "no work", "nil",
)
_SEVERITY_MEDIUM_KEYWORDS = (
    "working on", "in progress", "ongoing", "review",
    "pending", "training", "preparing", "need to",
)


def _classify_issue_severity(line: str) -> str:
    """Best-effort severity tag for a single line of weekly-review text.
    Keyword-driven; defaults to 'neutral' when no signal fires.
    """
    if not line or not line.strip():
        return "neutral"
    t = line.lower()
    if any(kw in t for kw in _SEVERITY_HIGH_KEYWORDS):
        return "high"
    if any(kw in t for kw in _SEVERITY_COMPLETED_KEYWORDS):
        return "completed"
    if any(kw in t for kw in _SEVERITY_MEDIUM_KEYWORDS):
        return "medium"
    return "neutral"


def _classify_field_lines(text: str) -> list[dict]:
    """Split free-text into non-empty trimmed lines and attach a severity tag."""
    if not text or not text.strip():
        return []
    out: list[dict] = []
    for ln in text.split("\n"):
        ln = ln.strip()
        if ln:
            out.append({"text": ln, "severity": _classify_issue_severity(ln)})
    return out


def _build_review_payload(row: dict | None) -> dict:
    """Turn a flat row dict into the section-grouped response shape.

    Each section field is emitted as {text, lines}, where `lines` is a list
    of {text, severity} entries (one per non-empty line). `text` keeps the
    raw multi-line string for callers that still want a single blob.
    """
    if not row:
        return {
            "weekRange":  None,
            "isFilled":   False,
            "reviewedBy": None,
            "sections":   None,
        }
    sections: dict[str, dict[str, dict]] = {}
    for sec_name, fields in _WEEKLY_REVIEW_SECTIONS.items():
        sections[sec_name] = {}
        for f in fields:
            raw = (row.get(f) or "").strip()
            sections[sec_name][f] = {
                "text":  raw,
                "lines": _classify_field_lines(raw),
            }
    return {
        "weekRange":   row.get("weekRange") or "",
        "isFilled":    _row_is_filled(row),
        "reviewedBy":  row.get("reviewedBy") or "",
        "teamClient":  row.get("teamClient") or "",
        "sections":    sections,
    }


def _section_field_text(section_field) -> str:
    """Accessor for the new {text, lines} field shape that also tolerates
    the legacy plain-string form."""
    if isinstance(section_field, dict):
        return (section_field.get("text") or "").strip()
    if isinstance(section_field, str):
        return section_field.strip()
    return ""


def _resolve_weekly_tab(team_id: str) -> tuple[str | None, str | None, list[str]]:
    """Returns (matched_tab_name, csv_text, candidates_tried).

    Strategy: probe each candidate tab name via gviz. For every 200 OK
    response, verify the CSV's title row actually mentions the expected
    lead — this catches gviz's silent fallback to the FIRST tab when the
    requested sheet name doesn't exist (the root cause of the original
    "all teams show Kokila's data" bug).

    Positive matches are cached for _WEEKLY_TAB_MATCH_TTL (1 h); negative
    results are cached too but with a shorter window so a lead adding their
    tab later is picked up within ~5 min (we piggyback on
    _weekly_review_cache's 5-min TTL — every full payload re-resolves).
    """
    cfg = TEAM_LETTER_MAP.get(team_id) or {}
    lead = (cfg.get("leadName") or "").strip()
    if not lead or not WEEKLY_REVIEW_SHEET_ID:
        return None, None, []

    candidates = _candidate_weekly_tab_names(lead)

    # Fast path: previously matched tab still works
    cached = _weekly_tab_match_cache.get(team_id)
    if cached and (datetime.now() - cached["at"]).total_seconds() < _WEEKLY_TAB_MATCH_TTL:
        tab = cached.get("tab")
        if tab:
            try:
                csv_text, _ = _fetch_eod_csv(WEEKLY_REVIEW_SHEET_ID, tab=tab)
                if _csv_belongs_to_lead(csv_text, lead):
                    return tab, csv_text, [tab]
            except Exception:
                pass  # fall through and re-probe

    for cand in candidates:
        try:
            csv_text, _url = _fetch_eod_csv(WEEKLY_REVIEW_SHEET_ID, tab=cand)
        except EodSheetError as e:
            # 401/403/404 from gviz → tab doesn't exist, try next
            print(f"[weeklyTab] team={team_id} cand={cand!r} skip ({e.reason})")
            continue
        except Exception as e:
            print(f"[weeklyTab] team={team_id} cand={cand!r} error: {e}")
            continue
        if not csv_text:
            continue
        if _csv_belongs_to_lead(csv_text, lead):
            _weekly_tab_match_cache[team_id] = {"at": datetime.now(), "tab": cand}
            print(f"[weeklyTab] team={team_id} matched cand={cand!r}")
            return cand, csv_text, candidates
        # gviz silently fell back to the first tab — keep probing.

    _weekly_tab_match_cache[team_id] = {"at": datetime.now(), "tab": None}
    print(f"[weeklyTab] team={team_id} lead={lead!r} no candidate matched "
          f"(tried {len(candidates)})")
    return None, None, candidates


def _fetch_weekly_review_rows(team_id: str) -> tuple[list[dict], str | None]:
    """Fetch all weekly-review rows for a team. Returns ([], None) if no tab
    candidate matched, so the caller emits isFilled=False rather than
    another team's data."""
    matched_tab, csv_text, _candidates = _resolve_weekly_tab(team_id)
    if not matched_tab or not csv_text:
        return [], None

    rows = _parse_weekly_review_csv(csv_text)
    print(f"[weeklyReview] team={team_id} matchedTab={matched_tab!r} rows={len(rows)}")
    return rows, matched_tab


def _count_commitments(text: str) -> int:
    """Counts distinct commitment items in a single 'I owe — …' field.

    Leads sometimes write commitments as one long sentence with no
    separators, so a naive newline-split underreports. We split on both
    newlines and semicolons, ignore the placeholder dash, and fall back to
    a count of 1 when there's substantive text but no separators to split on.
    """
    if not text or not text.strip():
        return 0
    items: list[str] = []
    for chunk in text.replace(";", "\n").split("\n"):
        chunk = chunk.strip()
        if chunk and len(chunk) > 5 and chunk != "—":
            items.append(chunk)
    if not items and len(text.strip()) > 10:
        return 1
    return len(items)


def _commitment_counts(commitments_section: dict | None) -> dict:
    """Returns {iOweClients, iOweStaff, iOweUS} count per category."""
    if not commitments_section:
        return {"iOweClients": 0, "iOweStaff": 0, "iOweUS": 0}
    return {
        "iOweClients": _count_commitments(_section_field_text(commitments_section.get("iOweClients"))),
        "iOweStaff":   _count_commitments(_section_field_text(commitments_section.get("iOweStaff"))),
        "iOweUS":      _count_commitments(_section_field_text(commitments_section.get("iOweUS"))),
    }


def _compute_client_mentions(team_id: str, work_intake: dict | None) -> list[dict]:
    """Counts how often each configured client (name + tsMatch aliases) appears
    in the team's Work Intake free-text fields for the picked week. Returns
    [{"client": <display name>, "count": <int>}] sorted by count desc.
    Substring match, case-insensitive."""
    if not work_intake:
        return []
    clients = TEAM_CLIENTS.get(team_id) or []
    if not clients:
        return []
    blob = " ".join([
        _section_field_text(work_intake.get("lateFiles")),
        _section_field_text(work_intake.get("blockedJobs")),
        _section_field_text(work_intake.get("scopeCreep")),
    ]).lower()
    if not blob.strip():
        return []
    out: list[dict] = []
    for c in clients:
        aliases = [c.get("name") or ""] + list(c.get("tsMatch") or [])
        seen_count = 0
        for a in aliases:
            a_low = (a or "").lower().strip()
            if a_low:
                seen_count += blob.count(a_low)
        if seen_count > 0:
            out.append({"client": c.get("name") or "", "count": seen_count})
    out.sort(key=lambda x: (-x["count"], x["client"]))
    return out


def _generate_action_items(payload: dict) -> list[str]:
    """Call Groq to produce 1-3 concrete next-week action items from this
    week's review. Returns [] if anything goes wrong (Groq error, bad JSON,
    non-list shape). Only runs when isFilled is true — avoids 15 LLM calls
    on the admin-hour fan-out for empty weeks.
    """
    if not payload or not payload.get("isFilled"):
        return []
    sections = payload.get("sections") or {}

    def _t(sec: str, field: str) -> str:
        return _section_field_text((sections.get(sec) or {}).get(field))

    review_lines = [
        f"WORK INTAKE — Late files: {_t('workIntake', 'lateFiles')}",
        f"WORK INTAKE — Blocked jobs: {_t('workIntake', 'blockedJobs')}",
        f"WORK INTAKE — Scope creep: {_t('workIntake', 'scopeCreep')}",
        f"HOURS — Delivered vs contracted: {_t('hoursCapacity', 'deliveredVsContracted')}",
        f"HOURS — Client-blocked: {_t('hoursCapacity', 'clientBlockedHours')}",
        f"HOURS — Training/PTO: {_t('hoursCapacity', 'trainingPto')}",
        f"QUALITY — US notes: {_t('quality', 'usNotes')}",
        f"QUALITY — Repeat issues: {_t('quality', 'repeatIssues')}",
        f"QUALITY — Question volume: {_t('quality', 'questionVolume')}",
        f"STAFF — Needs conversation: {_t('staffNotes', 'needsConversation')}",
        f"STAFF — Span of control: {_t('staffNotes', 'spanOfControl')}",
        f"PATTERNS — SOP gap: {_t('patterns', 'sopGap')}",
        f"PATTERNS — Complaint theme: {_t('patterns', 'complaintTheme')}",
        f"PATTERNS — Single-point failure: {_t('patterns', 'singlePointFailure')}",
        f"COMMITMENTS — I owe clients: {_t('commitments', 'iOweClients')}",
        f"COMMITMENTS — I owe staff: {_t('commitments', 'iOweStaff')}",
        f"COMMITMENTS — I owe US: {_t('commitments', 'iOweUS')}",
    ]
    review_text = "\n".join(l for l in review_lines if l.split(": ", 1)[-1].strip())
    if not review_text.strip():
        return []

    system = (
        "You read a Team Lead's weekly review and produce 1-3 concrete action "
        "items for next week. Output ONLY a JSON array of short strings — one "
        "sentence each, max 120 characters, no markdown, no code fences, no "
        "commentary. Focus on the highest-urgency unresolved items: blocked "
        "work, missing files, single-point-of-failure risks, SOP gaps, and "
        "open commitments. Skip anything already completed."
    )
    user = (
        f"Review for {payload.get('leadName') or ''} — week of "
        f"{payload.get('weekRange') or ''}:\n\n{review_text}\n\n"
        "Return JSON array now."
    )

    try:
        resp = groq_client.chat.completions.create(
            model="llama-3.1-8b-instant",
            messages=[
                {"role": "system", "content": system},
                {"role": "user",   "content": user},
            ],
            max_tokens=300,
            temperature=0.3,
        )
        content = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"[actionItems] Groq error: {e}")
        return []

    # Tolerate a stray ```json fence around the JSON array
    if content.startswith("```"):
        inner = content.strip("`").strip()
        if inner.lower().startswith("json"):
            inner = inner[4:].lstrip()
        content = inner

    try:
        parsed = json.loads(content)
    except Exception as e:
        print(f"[actionItems] JSON parse error: {e} content={content[:200]!r}")
        return []

    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    for item in parsed[:3]:
        if isinstance(item, str):
            s = item.strip()
            if s:
                out.append(s[:160])
    return out


def _get_action_items(payload: dict) -> list[str]:
    """Cache wrapper around _generate_action_items, keyed by (team_id,
    weekRange) so the same week's items aren't re-generated every fetch."""
    if not payload or not payload.get("isFilled"):
        return []
    team_id    = payload.get("teamId")
    week_range = (payload.get("weekRange") or "").strip()
    if not team_id or not week_range:
        return _generate_action_items(payload)
    key = (team_id, week_range)
    entry = _action_items_cache.get(key)
    if entry and (datetime.now() - entry["at"]).total_seconds() < _ACTION_ITEMS_CACHE_TTL:
        return entry["items"]
    items = _generate_action_items(payload)
    _action_items_cache[key] = {"at": datetime.now(), "items": items}
    return items


# ── Client departure analysis (AI-driven root-cause detector) ──────────
# Aggregates ~6 months of operational data for a client (timesheet hours,
# EOD entries, weekly-review mentions, delay history) and asks Groq to
# identify why the relationship soured. Designed to be reusable across
# clients — the URL slug picks the client.

def _client_slug_to_canonical(slug: str) -> str:
    """'bookkeeping-doctor' → 'bookkeeping doctor'."""
    return (slug or "").replace("-", " ").replace("_", " ").strip().lower()


def _resolve_client_slug(slug: str) -> tuple[str | None, dict | None]:
    """Find which team a client_slug belongs to. Returns (team_id, client_cfg)
    or (None, None) if no match. Matches against canonical name AND every
    tsMatch alias, case- and whitespace-insensitive."""
    target  = _client_slug_to_canonical(slug)
    target_squashed = target.replace(" ", "")
    if not target:
        return None, None
    for tid, clients in TEAM_CLIENTS.items():
        for c in clients:
            name = (c.get("name") or "").lower().strip()
            if name == target or name.replace(" ", "") == target_squashed:
                return tid, c
            for a in (c.get("tsMatch") or []):
                al = (a or "").lower().strip()
                if al and (al == target or al.replace(" ", "") == target_squashed):
                    return tid, c
    return None, None


def _build_client_departure_data(team_id: str, client_cfg: dict) -> dict:
    """Aggregate ~6 months of operational data for the client. Returns a
    compact, LLM-safe summary (raw rows are NOT passed to Groq — only counts,
    snippets, and per-month rollups)."""
    client_name = (client_cfg.get("name") or "").strip()
    aliases     = [client_name.lower()] + [(a or "").lower() for a in (client_cfg.get("tsMatch") or []) if a]
    aliases     = [a for a in aliases if a]

    today      = datetime.now()
    start_date = (today - timedelta(days=185)).replace(day=1)
    start_str  = start_date.strftime("%Y-%m-%d")
    end_str    = today.strftime("%Y-%m-%d")

    # ── Timesheet hours per month + preparer breakdown ──
    monthly_hours: dict[str, dict] = {}
    preparer_hours: dict[str, float] = {}
    try:
        ts_rows = get_cached_rows(start_str, end_str)
    except Exception as e:
        print(f"[departure] timesheet fetch failed: {e}")
        ts_rows = []
    for r in ts_rows:
        cust = (r.get("customer") or "").lower()
        if not any(a in cust for a in aliases if a):
            continue
        d = (r.get("date") or "")[:10]
        if len(d) < 7:
            continue
        ym = d[:7]
        try:
            h = float(r.get("hours") or 0)
        except Exception:
            h = 0
        is_billable = bool(r.get("billable"))
        bucket = monthly_hours.setdefault(ym, {"billable": 0.0, "nonBillable": 0.0, "total": 0.0, "entries": 0})
        bucket["total"]   += h
        bucket["entries"] += 1
        if is_billable:
            bucket["billable"]    += h
        else:
            bucket["nonBillable"] += h
        nm = (r.get("name") or "").strip()
        if nm:
            preparer_hours[nm] = preparer_hours.get(nm, 0) + h

    # Round + sort monthly
    monthly_summary = []
    for ym in sorted(monthly_hours.keys()):
        b = monthly_hours[ym]
        monthly_summary.append({
            "month":       ym,
            "billable":    round(b["billable"], 1),
            "nonBillable": round(b["nonBillable"], 1),
            "total":       round(b["total"], 1),
            "entries":     b["entries"],
            "utilPct":     round(b["billable"] * 100 / b["total"], 1) if b["total"] else 0,
        })
    top_preparers = sorted(preparer_hours.items(), key=lambda x: -x[1])[:8]
    top_preparers = [{"name": n, "hours": round(h, 1)} for n, h in top_preparers]

    # ── EOD entries: monthly status counts + last 20 status notes ──
    eod_monthly: dict[str, dict] = {}
    recent_notes: list[dict]      = []
    try:
        eod_rows, eod_tab = _resolve_eod_rows_for_client(team_id, client_name)
    except Exception as e:
        print(f"[departure] EOD fetch failed: {e}")
        eod_rows, eod_tab = [], "error"
    for er in eod_rows:
        d = _parse_eod_date(str(er.get("date") or ""))
        if not d:
            continue
        if d < start_date:
            continue
        ym = d.strftime("%Y-%m")
        sn = (er.get("statusNorm") or "").lower()
        bucket = eod_monthly.setdefault(ym, {"completed": 0, "awaiting": 0, "inProgress": 0, "other": 0, "total": 0})
        bucket["total"] += 1
        if sn == "completed":
            bucket["completed"] += 1
        elif sn == "awaiting_response":
            bucket["awaiting"] += 1
        elif sn == "in_progress":
            bucket["inProgress"] += 1
        else:
            bucket["other"] += 1
        notes_text = (er.get("notes") or "").strip()
        query_text = (er.get("queryText") or "").strip()
        if notes_text or query_text:
            recent_notes.append({
                "date":   d.strftime("%Y-%m-%d"),
                "status": sn or (er.get("eodStatus") or ""),
                "query":  query_text[:200],
                "notes":  notes_text[:200],
            })
    recent_notes = sorted(recent_notes, key=lambda x: x["date"], reverse=True)[:25]
    eod_summary = [
        {"month": ym, **eod_monthly[ym]} for ym in sorted(eod_monthly.keys())
    ]

    # ── Weekly Review mentions ──
    weekly_mentions: list[dict] = []
    try:
        wr_rows, _wr_tab = _fetch_weekly_review_rows(team_id)
    except Exception as e:
        print(f"[departure] weekly-review fetch failed: {e}")
        wr_rows = []
    for r in wr_rows:
        snippets: list[str] = []
        for k, v in r.items():
            if not isinstance(v, str) or not v.strip():
                continue
            v_low = v.lower()
            if any(a in v_low for a in aliases):
                snippets.append(f"{k}: {v[:240]}")
        if snippets:
            weekly_mentions.append({"weekRange": r.get("weekRange"), "snippets": snippets[:6]})
    weekly_mentions = weekly_mentions[:12]

    # ── Delay-tab questions for this client ──
    delay_questions: list[dict] = []
    try:
        all_delays = _get_team_delay_questions(team_id)
        for q in all_delays:
            if (q.get("clientName") or "").lower() == client_name.lower():
                delay_questions.append({
                    "datePosted":      q.get("datePosted"),
                    "questionText":    (q.get("questionText") or "")[:240],
                    "status":          q.get("status"),
                    "dateAnswered":    q.get("dateAnswered"),
                    "resolutionNotes": (q.get("resolutionNotes") or "")[:240],
                    "ageDays":         q.get("ageDays"),
                    "resolvedInDays":  q.get("resolvedInDays"),
                    "isResolved":      q.get("isResolved"),
                })
    except Exception as e:
        print(f"[departure] delay-tab fetch failed: {e}")

    return {
        "clientName":     client_name,
        "teamId":         team_id,
        "teamLabel":      TEAM_LETTER_MAP.get(team_id, {}).get("label", team_id),
        "rangeStart":     start_str,
        "rangeEnd":       end_str,
        "monthlyHours":   monthly_summary,
        "topPreparers":   top_preparers,
        "eodTabUsed":     eod_tab,
        "eodMonthly":     eod_summary,
        "recentNotes":    recent_notes,
        "weeklyMentions": weekly_mentions,
        "delayHistory":   delay_questions[:30],
    }


def _generate_departure_analysis(data: dict) -> dict:
    """Call Groq with the aggregated client data and parse the response into
    the structured JSON shape expected by the frontend."""
    client_name = data.get("clientName") or "this client"
    summary_payload = json.dumps({
        "clientName":     client_name,
        "teamLabel":      data.get("teamLabel"),
        "range":          f"{data.get('rangeStart')} → {data.get('rangeEnd')}",
        "monthlyHours":   data.get("monthlyHours"),
        "topPreparers":   data.get("topPreparers"),
        "eodMonthly":     data.get("eodMonthly"),
        "recentNotes":    data.get("recentNotes")[:15],
        "weeklyMentions": data.get("weeklyMentions"),
        "delayHistory":   data.get("delayHistory")[:20],
    }, default=str)[:7500]  # cap context

    system = (
        "You analyze operational data for a back-office bookkeeping team and "
        "identify why a client is leaving. Output ONLY valid JSON in the "
        "exact shape requested — no markdown, no code fences, no commentary."
    )
    user = (
        f"Client '{client_name}' is leaving MoneyPenny LLC in July 2026. "
        "Analyze the last ~6 months of data and identify root causes, missed "
        "warning signals, recovery options, and prevention rules.\n\n"
        f"DATA:\n{summary_payload}\n\n"
        'Return JSON with this exact shape:\n'
        '{\n'
        '  "rootCauses": [{"rank": 1, "cause": "...", "evidence": "...", '
        '"severity": "high|medium|low"}],\n'
        '  "earlyWarnings": [{"month": "YYYY-MM", "signal": "...", "missed": true}],\n'
        '  "recovery": {"possible": "yes|no|maybe", "confidence": 0-100, "actions": ["..."]},\n'
        '  "preventionRules": [{"trigger": "...", "threshold": "...", "intervention": "..."}],\n'
        '  "summaryForPenny": "2-3 sentence executive summary"\n'
        '}\n'
        'Cite specific months, numbers, and quotes from the data as evidence. '
        '3-5 root causes max, ranked by severity. Return JSON now.'
    )

    try:
        resp = groq_client.chat.completions.create(
            model="llama-3.1-8b-instant",
            messages=[
                {"role": "system", "content": system},
                {"role": "user",   "content": user},
            ],
            max_tokens=2000,
            temperature=0.3,
        )
        content = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"[departure] Groq error: {e}")
        return {"error": "groq_error", "error_detail": str(e)}

    # Strip optional ```json fence
    if content.startswith("```"):
        inner = content.strip("`").strip()
        if inner.lower().startswith("json"):
            inner = inner[4:].lstrip()
        content = inner

    try:
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("expected JSON object at top level")
    except Exception as e:
        print(f"[departure] JSON parse error: {e} content_head={content[:200]!r}")
        return {"error": "parse_error", "error_detail": str(e), "raw_head": content[:400]}

    return parsed


def analyze_client_departure(client_slug: str) -> dict:
    """Orchestrates the departure-analysis pipeline. Cached per slug for 1 h."""
    base = {"client_slug": client_slug}
    cached = _departure_analysis_cache.get(client_slug)
    if cached and (datetime.now() - cached["at"]).total_seconds() < _DEPARTURE_ANALYSIS_TTL:
        return cached["data"]

    team_id, client_cfg = _resolve_client_slug(client_slug)
    if not team_id or not client_cfg:
        return {**base, "error": "unknown_client",
                "error_detail": f"slug {client_slug!r} did not match any client in TEAM_CLIENTS"}

    try:
        data = _build_client_departure_data(team_id, client_cfg)
    except Exception as e:
        import traceback
        return {**base, "error": "data_aggregation_failed",
                "error_detail": f"{type(e).__name__}: {e}",
                "traceback_tail": traceback.format_exc().splitlines()[-6:]}

    analysis = _generate_departure_analysis(data)

    out = {
        "clientSlug":  client_slug,
        "clientName":  data.get("clientName"),
        "teamId":      data.get("teamId"),
        "teamLabel":   data.get("teamLabel"),
        "rangeStart":  data.get("rangeStart"),
        "rangeEnd":    data.get("rangeEnd"),
        "monthlyHours":   data.get("monthlyHours"),
        "topPreparers":   data.get("topPreparers"),
        "eodMonthly":     data.get("eodMonthly"),
        "weeklyMentions": data.get("weeklyMentions"),
        "delayHistory":   data.get("delayHistory"),
        "recentNotes":    data.get("recentNotes"),
        "analysis":       analysis,
        "generatedAt":    datetime.now().isoformat(),
    }
    _departure_analysis_cache[client_slug] = {"at": datetime.now(), "data": out}
    return out


def get_weekly_review(team_id: str, week_offset: int = 0) -> dict:
    """Returns the weekly-review payload for a team at a given week offset.

    week_offset = 0 → most recent row; 1 → previous week; etc.

    Cached for WEEKLY_REVIEW_CACHE_SECS to limit upstream Google Sheets hits.
    """
    cache_key = (team_id, week_offset)
    entry = _weekly_review_cache.get(cache_key)
    if entry and (datetime.now() - entry["at"]).total_seconds() < WEEKLY_REVIEW_CACHE_SECS:
        return entry["data"]

    cfg = TEAM_LETTER_MAP.get(team_id) or {}
    rows, matched_tab = _fetch_weekly_review_rows(team_id)
    # Sheet stores weeks chronologically with newest at the bottom, so reverse
    # to get a newest-first list. We only surface filled rows in the dropdown
    # — empty future-week placeholders aren't useful navigation targets.
    filled_rows_newest_first = [r for r in reversed(rows) if _row_is_filled(r)]
    available_weeks = [
        {"weekRange": r["weekRange"], "isFilled": True}
        for r in filled_rows_newest_first
    ]
    selected_row = (
        filled_rows_newest_first[week_offset]
        if 0 <= week_offset < len(filled_rows_newest_first)
        else None
    )
    payload = _build_review_payload(selected_row)
    work_intake = (payload.get("sections") or {}).get("workIntake") if payload.get("isFilled") else None
    commitments_section = (payload.get("sections") or {}).get("commitments") if payload.get("isFilled") else None
    # Debug logging to diagnose "Commitments chart empty despite text" reports.
    # Visible in Railway logs; cheap to leave in.
    if commitments_section:
        for _f in ("iOweClients", "iOweStaff", "iOweUS"):
            _raw = _section_field_text(commitments_section.get(_f))
            _ct  = _count_commitments(_raw)
            print(f"[admin-review] team={team_id} {_f} count={_ct} raw={_raw[:120]!r}")
    payload.update({
        "teamId":           team_id,
        "teamLabel":        cfg.get("label", team_id),
        "leadName":         cfg.get("leadName", ""),
        "matchedTab":       matched_tab,
        "weekOffset":       week_offset,
        "availableWeeks":   available_weeks,
        "clientMentions":   _compute_client_mentions(team_id, work_intake),
        "commitmentCounts": _commitment_counts(commitments_section),
    })
    # AI action items come last because the generator reads fields off the
    # populated payload (teamId, weekRange, leadName).
    payload["actionItems"] = _get_action_items(payload)
    _weekly_review_cache[cache_key] = {"at": datetime.now(), "data": payload}
    return payload


# ── Per-client "Delays" tab integration ────────────────────────────
# Each team's main EOD sheet has one tab per client with day-level batch
# totals. The actual delay questions live in SEPARATE tabs whose GIDs are
# documented below (TLs gave us the canonical mapping — relying on tab
# *name* probes was unreliable because leads renamed tabs frequently).
#
# Column layout in every Delays tab (TL-confirmed 2026-06-05):
#   0 Date  1 S.No.  2 File Name  3 Workflow Status  4 Reason
#   5 Question Posted  6 Client reply  7 MP reply  8 Status  9 Close date
#
# `DELAYS_TAB_GIDS[team_id][client_key]` → gid string. client_key is a
# free-form lowercase label the TL recognizes; it surfaces in the API
# response as `client_name` after we Title-Case it.
# Delays older than this ISO date are hidden everywhere (TL request 2026-06-19,
# cutoff set to Mar 1 2026 — pre-March Jan/Feb entries were clutter). Single parse
# chokepoint so team day-popup, open-all-dates, client delays, and the aging
# aggregation all respect it. Undated rows are kept (can't judge their age).
DELAYS_CUTOFF_ISO = "2026-03-01"

DELAYS_TAB_COLUMNS = {
    "date":             0,
    "serial_no":        1,
    "file_name":        2,
    "workflow_status":  3,
    "reason":           4,
    "question":         5,
    "client_reply":     6,
    "mp_reply":         7,
    "status":           8,
    "close_date":       9,
}

DELAYS_TAB_GIDS: dict[str, dict[str, str]] = {
    "team_a": {
        # "bookkeeping doctor": "1721105744" removed 2026-09-29 — client left MPLLC.
        "ollin balance":        "213832720",
        # "24HR Bookkeeper": "1240442985" removed 2026-08-10 — client left MPLLC.
    },
    "team_b": {
        "Nisivoccia":           "146469907",
        "Katy Advisors":        "1349962771",
        "cbms":                 "2018676923",
        "back office people":   "426401586",
    },
    "team_c": {
        # Was 1911560805 — that is "Sambrano Delays", so Financial Synergy showed
        # Sambrano's delays. Its own tab is "FS Delays" (fixed 2026-09-29).
        "financial synergy":    "1909927729",
        "neve":                 "1323234528",
        "radicle sci":          "1626887593",
        "rdg tax":              "456000129",
        "sambrono service":     "1911560805",
        "stay rafa":            "1713393298",
    },
    "team_d": {
        "financly":             "736413282",
        "ais solutions":        "1283683586",
        "smith bookkeeping":    "1173306991",
    },
    "team_e": {
        # Key was "acs" (transposed) until 2026-09-29 — it never matched the
        # client "ASC Custom Books", so Team E's delays never loaded.
        "asc custom books":     "1718260091",
    },
    "team_f": {
        "scotts laws":          "1565152388",
        "pereira azevedo":      "2140023746",
        # "Inspire Advisors CPA- Delayed Questions" and "Soco -Delays" tabs.
        "inspire advisors":     "433251005",
        "soco":                 "1429130293",
    },
    "team_g": {
        "manzelli":             "1255292486",
        "putman accounting":    "897073748",
        "ezledger":             "568156373",
        "propertrust":          "1972853558",
        "artesani":             "1327466892",
        "mintage":              "1972095391",
        "oh my roi":            "1845759061",
    },
    "team_h": {
        "jb advisory":          "79293325",
    },
    "team_i": {
        "core4":                "1733835502",
        "redmond":              "227530337",
        "soco":                 "1560685342",
    },
    "team_j": {
        "gfa":                  "652109970",
    },
    "team_k": {
        "portnoy":              "1016105895",
        "empower accounting":   "692364230",
        "modern cpa":           "1054202184",
    },
    "team_l": {
        "lah":                  "641886372",
        "taxsense":             "1595692974",
        "officeheads":          "419095802",
        "sdc groups":           "1187817497",
        "webbooks":             "1536427229",
        "baker books":          "2133646169",
    },
    "team_m": {
        "abs":                  "1912713326",
        "equity camps":         "717863282",
        "daa cpa":              "2126486701",
        "pokorny":              "1265454301",
        "tax with jones":       "872413982",
        "kacey":                "1881407505",
        "happy soul":           "992676495",
        "shane butler":         "250473014",
        "sibylline":            "516412081",
        "helvitica":            "2057092751",
    },
    "team_n": {
        "tim thompson":         "131850060",
        "fit profit solution":  "1658682498",
        "beacon advisor":       "971993840",
    },
    "team_t": {
        "wiebe":                "1773308048",
    },
}

# Rows whose Status / Workflow Status / Question text contains any of these
# tokens are placeholder noise and never make it into the API response.
_DELAYS_PLACEHOLDER_TOKENS = (
    "no query to post",
    "no query posted",
    "no question to post",
    "no question posted",
)

# Exact-match placeholders for the QUESTION cell — rows whose question is one of
# these (or shorter than 3 chars) are not real delays and are skipped. Kept as
# an EXACT set (not substring) so a real question merely containing "no" or "na"
# isn't filtered. Catches the "No Questions" rows TLs leave to keep row numbering.
_QUESTION_PLACEHOLDER_EXACT = {
    "no questions", "no question", "no questions posted", "no question posted",
    "no query", "no queries", "no query to post", "no query posted",
    "nil", "n/a", "na", "none", "no", "-", "--", "—",
}

# CSV cache keyed by (sheet_id, gid) — 5 min TTL per spec.
_delays_csv_cache: dict[tuple[str, str], dict] = {}
# 60 sec TTL — TLs edit delays/Q&A tabs live (Penny's 2026-06-10 feedback).
_DELAYS_CSV_TTL = 60


# ── Weekly Admin Checklist tabs ───────────────────────────────────
# One tab per team on the same master sheet as the Delays tabs. Column
# layout is shared across teams (TL-confirmed 2026-06-05). team_f's gid
# is None — the endpoint surfaces a clear "not configured" message rather
# than 404 so the modal can render a friendly empty state.
WEEKLY_CHECKLIST_GIDS: dict[str, str | None] = {
    "team_a": "990415838",
    "team_b": "135187606",
    "team_c": "1312977007",
    "team_d": "885695460",
    "team_e": "730935679",
    "team_f": "1089038000",
    "team_g": "1291078606",
    "team_h": "1391629922",
    "team_i": "704609157",
    "team_j": "1110008086",
    "team_k": "488571943",
    "team_l": "694721645",
    "team_m": "387054095",
    "team_n": "1515770345",
    "team_t": "2027349398",
}

WEEKLY_CHECKLIST_COLUMNS = {
    "week":                  0,    # "Jun 01 - 05"
    "client":                1,    # Client name
    "reviewed_procedure":    2,    # Yes/No/N/A
    "updated_procedure":     3,    # Free text
    "new_procedure":         4,    # Free text
    "updated_escalation":    5,    # Yes/No
    "identified_turn":       6,    # Free text / N/A
    "assigned_reading":      7,    # Yes/No
    "assigned_quiz":         8,    # Yes/No
    "training_preparers":    9,    # Free text
    "training_myself":       10,   # Free text
    "checked_tsheet":        11,   # Yes/No
    "checked_meeting_notes": 12,   # Yes/No/N/A
    "meeting_notes_shared":  13,   # Yes/No/N/A
    "flag_tm_ops":           14,   # Free text (NIL when nothing to flag)
    "whale_links":           15,   # URL
}

# ── BOD/EOD Review per-client tabs ─────────────────────────────────
# Each team has a set of client tabs on its main sheet (TEAM_LETTER_MAP.sheetId).
# Each tab carries one row per day with columns: A=Date, B=Committed,
# C=Booked, D-F=BOD admin checks, G-J=BOD plan blocks, K-N=EOD workflow,
# O-R=EOD actual blocks, S-U=notes/reply/training. Only Team A populated for
# now — extend per-team as the lead supplies the gids.
BOD_EOD_TAB_GIDS: dict[str, dict[str, str]] = {
    "team_a": {
        # "Bookkeeping Doctor": "273916475" removed 2026-09-29 — client left MPLLC.
        "Ollinbalance":       "677777582",
        # "24 Hrs Bookkeeper": "930660300" removed 2026-08-10 — client left MPLLC.
    },
    "team_b": {
        "Nisivoccia":         "1774184677",
        "KATY":               "1126093348",
        "CBMS":               "1552758839",
        "Backoffice":         "1617642333",
    },
    "team_c": {
        "Financial Synergy":  "1048490178",
        "Neve Group":         "1639972569",
        "Radicle Science":    "857142819",
        "RDG Tax":            "677171439",
        "Sambrano Services":  "2041501320",
        "Stay By Rafa":       "1792355847",
    },
    "team_d": {
        "Financly":           "742512208",
        "AIS":                "630505979",
        "Smith Bookkeeping":  "1071432665",
    },
    "team_e": {
        "ACS":                "955761467",
    },
    "team_f": {
        "Scotts Laws":        "139250466",
        "Pereira Azevedo":    "609837330",
        # Tabs "Inspire Advisors CPA" and "Soco" in Team F's sheet (2026-09-29).
        "Inspire Advisors & CPA": "1349859745",
        "SoCo":               "1935170437",
    },
    "team_g": {
        "Jeo Manzelli":       "2126272770",
        # FIXED 2026-08-10: was "2126272770", which is the "Joe Manzelli " tab —
        # so Putman's BOD/EOD row showed Manzelli's committed hours. The flagged
        # typo above is now resolved. 175850952 is "Putmanaccountancy Corp", the
        # tab in the CURRENT BOD/EOD format (Date | Committed | Booked | Practice
        # Protect | ...) with rows running to 2026-08-12. The similarly-named
        # "Putman Accountancy Corp" (894064860) is the ARCHIVE tab: legacy column
        # layout and rows that stop at 2026-06-02.
        "Putman Accountancy": "175850952",
        "EZ Ledger":          "535352390",
        "The Proper Trust":   "892917002",
        "Artesani Accounting": "1692283",
        "Mintage Lab":        "415661635",
        "Oh My ROI":          "901566119",
    },
    "team_h": {
        "JB Advisory":        "1518865569",
    },
    "team_i": {
        "Core4":              "1618364342",
        "Redmond":            "1625384455",
        "Soco":               "73614225",
    },
    "team_j": {
        "Go Figure Accounting": "113518047",
    },
    "team_k": {
        "Portnoy CPA":        "1829121366",
        "Empower":            "64928295",
        "Modern CPA":         "91793281",
    },
    "team_l": {
        "LAH":                "126056103",
        "TaxSense":           "1847933640",
        "OfficeHeads":        "989562601",
        "SDC Group":          "1062995821",
        "Web Books":          "141444981",
        "BakerBookkeeps":     "1724037432",
    },
    "team_m": {
        "ABS":                "1190948043",
        "Pokorny":            "1298034951",
        "Kacey Fitz":         "906864259",
        "Taxes With Jones":   "1745415506",
        "Equity Champs":      "1837318471",
        "DAA CPA":            "800946343",
        "Happy Soul":         "1869348518",
        "Shane Bulter":       "1865555336",
        "Sibyline Record":    "614383760",
        "Helvetica":          "529100105",
    },
    "team_n": {
        "Tim Thompson":       "2066456112",
        "Beacon Advisors":    "2059901996",   # corrected — was swapped with FitProfit
        "FitProfit Solutions": "1900219561",   # corrected — was swapped with Beacon
    },
    # team_t shares client names with team_l (LAH, OfficeHeads) and team_n
    # (Tim Thompson) but the gids differ — separate tabs on a separate
    # team sheet (confirmed via TEAM_LETTER_MAP["team_t"].sheetId).
    "team_t": {
        "Wiebe":              "132754161",
        "Business Fitness":   "181336899",
        "KCO":                "142585076",
        "Jim Baltimore":      "987946767",
        "Tim Thompson":       "1514337330",
        "OfficeHeads":        "936264188",
        "LAH":                "456196997",
        "David Beck CPA":     "586798551",
        "M CTax Advisors":    "1912356174",
    },
}

# Surface mapping counts at module load so any deploy that mishandles the
# dict (e.g. accidentally trims a team during a merge) is immediately
# visible in pm2 logs without needing to hit the endpoint.
print(
    f"[config] BOD_EOD_TAB_GIDS loaded: {len(BOD_EOD_TAB_GIDS)} teams, "
    f"{sum(len(v) for v in BOD_EOD_TAB_GIDS.values())} client tabs"
)
for _tid, _clients in BOD_EOD_TAB_GIDS.items():
    print(f"[config]   {_tid}: {len(_clients)} client{'s' if len(_clients) != 1 else ''}")

# Boolean-ish columns we run through compliance % math. Free-text columns
# (updated_procedure, new_procedure, training_*, flag_tm_ops, whale_links,
# identified_turn) are excluded — they don't have a yes/no axis.
_CHECKLIST_BOOL_FIELDS = (
    "reviewed_procedure",
    "updated_escalation",
    "assigned_reading",
    "assigned_quiz",
    "checked_tsheet",
    "checked_meeting_notes",
    "meeting_notes_shared",
)

# CSV cache for checklist tabs — 60 sec TTL. TLs edit these sheets live in
# meetings and expect dashboard changes to reflect within ~1 min (was 600s,
# which felt stale — see Penny's 2026-06-10 feedback). Lower TTL also makes
# the manual ⟳ Refresh button in WeeklyChecklistSection mostly redundant —
# but the button is still useful for forcing a fetch mid-edit.
_checklist_csv_cache: dict[tuple[str, str], dict] = {}
_CHECKLIST_CSV_TTL = 60


_YES_PREFIX_RE = re.compile(r"^yes[\s,.\-:;()]")


def _normalize_yes_no(text: str) -> str:
    """Map any cell value → 'yes' / 'no' / 'na' / 'other'.

    Handles compound forms TLs actually type into the sheet — "No Escalation",
    "No quiz this week", "Yes - updated", "N/A this period" — instead of just
    the bare tokens. Without this, those cells render as 'other' (a grey
    fallback glyph) in the heatmap and never count toward compliance.
    """
    s = (text or "").strip().lower()
    if not s:
        return "na"
    # N/A placeholders (exact + substring)
    if s in ("n/a", "na", "nil", "-", "—", "none", "not applicable"):
        return "na"
    if "n/a" in s or "not applicable" in s:
        return "na"
    # Exact yes / no tokens
    if s in ("yes", "y", "✓", "true", "x", "done", "completed", "checked"):
        return "yes"
    if s in ("no", "n", "✗", "false", "not done", "pending"):
        return "no"
    # Compound "no X" — "no escalation", "no quiz needed", etc.
    if s.startswith("no ") and len(s) > 3:
        return "no"
    # Compound "yes X" — "yes - updated", "yes (rev'd)", "yes: done"
    if _YES_PREFIX_RE.match(s):
        return "yes"
    return "other"


def _fetch_weekly_checklist_csv(sheet_id: str, gid: str) -> str:
    """Cached CSV export for a checklist tab. 10-min TTL per (sheet, gid).
    Returns "" on any failure (network or non-200).

    Forces UTF-8 decoding: Google Sheets' CSV export rarely sets a charset
    in the Content-Type, which makes requests default to ISO-8859-1 and turn
    em-dashes / curly quotes into 'â€"' style garbage. Decoding from
    response.content directly side-steps the issue.
    """
    if not sheet_id or not gid:
        return ""
    key = (sheet_id, gid)
    entry = _checklist_csv_cache.get(key)
    now = datetime.now()
    if entry and (now - entry["at"]).total_seconds() < _CHECKLIST_CSV_TTL:
        return entry["csv"]
    res = sheets_client.fetch_csv(sheet_id, gid=gid)
    if res.status_code != 200:
        print(f"[checklist] fetch gid={gid} returned {res.status_code}")
        _checklist_csv_cache[key] = {"at": now, "csv": ""}
        return ""
    csv_text = res.text
    _checklist_csv_cache[key] = {"at": now, "csv": csv_text}
    return csv_text


# ── Sheets API path: preserves cell hyperlinks (Penny 2026-06-12) ───────
# CSV export strips out Ctrl+K hyperlinks — TLs type a label like "1099" and
# attach a Whale URL underneath, but the CSV only carries the label. The
# Sheets API returns both. Falls back to the CSV path when GOOGLE_API_KEY is
# missing or any call fails, so the feature is purely additive.
_sheets_metadata_cache: dict[str, dict] = {}
_SHEETS_METADATA_TTL = 3600  # 1 hour — tab names rarely change

_checklist_rich_cache: dict[tuple[str, str], dict] = {}
# Same 60s TTL as the CSV cache so live edits surface on the same cadence.

_HYPERLINK_FORMULA_RE = re.compile(
    r'^=HYPERLINK\(\s*"([^"]+)"\s*,\s*"([^"]*)"\s*\)\s*$',
    re.IGNORECASE,
)


def _get_sheets_api_key() -> str:
    return (os.environ.get("GOOGLE_API_KEY") or "").strip()


def _sheet_tab_name_for_gid(sheet_id: str, gid: str) -> str | None:
    """Look up the sheet (tab) name for a numeric GID via the Sheets API
    metadata endpoint. Cached for 1 hour per spreadsheet. Returns None when
    the API key is missing, the metadata fetch fails, or the GID isn't found.
    """
    if not sheet_id or gid is None:
        return None
    entry = _sheets_metadata_cache.get(sheet_id)
    now = datetime.now()
    if entry and (now - entry["at"]).total_seconds() < _SHEETS_METADATA_TTL:
        return entry["gid_to_name"].get(str(gid))
    # Routed through sheets_client so this uses the service account once
    # SHEETS_USE_API=1. An API key can only read PUBLIC files, so leaving this
    # on &key= would 403 the moment the sheets are set to Restricted.
    status, data = sheets_client.api_get(
        sheet_id, "?fields=sheets(properties(sheetId,title))")
    if status != 200 or not data:
        print(f"[sheets-api] metadata fetch sid={sheet_id} returned {status}")
        return None
    gid_to_name = {
        str((s.get("properties") or {}).get("sheetId")):
            (s.get("properties") or {}).get("title", "")
        for s in (data.get("sheets") or [])
        if (s.get("properties") or {}).get("title")
    }
    _sheets_metadata_cache[sheet_id] = {"at": now, "gid_to_name": gid_to_name}
    return gid_to_name.get(str(gid))


_WHALE_URL_BARE_RE = re.compile(r"https?://[^\s,;'\"\)<>]+", re.IGNORECASE)


def _extract_cell_hyperlinks(cell: dict) -> list[dict]:
    """Extract every {label, url} pair carried by a Sheets API cell.

    Handles four shapes:
      1. textFormatRuns — per-segment hyperlinks. Google Sheets stores a
         multi-line cell where each line is Ctrl+K-linked to a different URL
         as a list of runs partitioning formattedValue; each run with
         format.link.uri is a hyperlinked segment. The segment text becomes
         the label.
      2. Top-level cell.hyperlink — single hyperlink applied to the whole
         cell (only used when no per-run links were found, so we don't
         double-count).
      3. =HYPERLINK("url","label") formula cells.
      4. Bare https:// URLs in the text (legacy "label - https://…" format).

    Dedupes URLs. Auto-labels blanks: single → "Whale SOP", multiple →
    "Whale 1, Whale 2, …".
    """
    if not isinstance(cell, dict):
        return []
    text = cell.get("formattedValue") or ""
    results: list[dict] = []
    seen: set[str] = set()

    # 1. textFormatRuns — multi-line, one hyperlink per line.
    runs = cell.get("textFormatRuns") or []
    if runs and text:
        for i, run in enumerate(runs):
            try:
                start = int(run.get("startIndex") or 0)
            except (TypeError, ValueError):
                start = 0
            if i + 1 < len(runs):
                try:
                    end = int(runs[i + 1].get("startIndex") or len(text))
                except (TypeError, ValueError):
                    end = len(text)
            else:
                end = len(text)
            segment = text[start:end]
            fmt = run.get("format") or {}
            link = fmt.get("link") if isinstance(fmt, dict) else None
            uri = link.get("uri") if isinstance(link, dict) else None
            if not uri:
                continue
            uri = uri.strip().rstrip(".,;:)")
            if not uri or not uri.lower().startswith("http"):
                continue
            label = segment.strip().strip(" \n\t-–—:|,")
            if "\n" in label:
                label = label.split("\n", 1)[0].strip()
            # Skip whitespace-only segments — Google emits zero-content runs
            # between labelled lines (the bare "\n"). If such a run carries
            # a URL, it would claim the URL before the next labelled run can,
            # producing a "Whale 1" chip and deduping the real label out.
            # Defer to the next run instead.
            if not label:
                continue
            if uri in seen:
                continue
            results.append({"label": label, "url": uri})
            seen.add(uri)

    # 2. Top-level hyperlink — only when textFormatRuns yielded nothing, so
    #    we don't re-add the same URL that's already in `results`.
    if not results:
        top = (cell.get("hyperlink") or "").strip().rstrip(".,;:)")
        if top and top not in seen:
            label = text.split("\n", 1)[0].strip() if text else ""
            results.append({"label": label, "url": top})
            seen.add(top)

    # 3. =HYPERLINK("url","label") formula.
    if not results:
        uev = cell.get("userEnteredValue") or {}
        formula = (uev.get("formulaValue") or "").strip() if isinstance(uev, dict) else ""
        if formula:
            m = _HYPERLINK_FORMULA_RE.match(formula)
            if m:
                url, label = m.group(1), m.group(2)
                if url and url not in seen:
                    results.append({"label": label or "", "url": url})
                    seen.add(url)

    # 4. Bare URL fallback (text contains raw https:// with no hyperlink set).
    if text:
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            m = _WHALE_URL_BARE_RE.search(line)
            if not m:
                continue
            url = m.group().rstrip(".,;:)")
            if not url or url in seen:
                continue
            label = line[: m.start()].rstrip(" -–—:|,").strip()
            results.append({"label": label, "url": url})
            seen.add(url)

    # Auto-label blanks.
    blanks = [r for r in results if not r["label"]]
    if len(blanks) == 1 and len(results) == 1:
        results[0]["label"] = "Whale SOP"
    elif blanks:
        n = 1
        for r in results:
            if not r["label"]:
                r["label"] = f"Whale {n}"
                n += 1
    return results


def _fetch_weekly_checklist_rich(
    sheet_id: str, gid: str,
) -> tuple[list[list[str]], dict[tuple[int, int], list[dict]]] | None:
    """Fetch a checklist tab via the Sheets API so cell hyperlinks survive.

    Returns (rows, links) where:
      - rows  = list[list[str]] — same 2D string grid the CSV path produces,
                so the existing _parse_weekly_checklist code can consume it
                without modification.
      - links = dict[(row_idx, col_idx) -> list[{label, url}]] — sparse map of
                every cell that carries one or more hyperlinks. Multi-line
                cells (each line Ctrl+K-linked to a different URL) produce one
                {label, url} entry per line via textFormatRuns; single-link
                cells produce a one-element list; =HYPERLINK formulas also
                produce a one-element list.

    Returns None when GOOGLE_API_KEY is missing, the metadata lookup fails,
    or any error occurs — caller falls back to the CSV path.
    """
    if not sheet_id or not gid:
        return None
    key = (sheet_id, gid)
    entry = _checklist_rich_cache.get(key)
    now = datetime.now()
    if entry and (now - entry["at"]).total_seconds() < _CHECKLIST_CSV_TTL:
        return entry["rows"], entry["links"]

    tab_name = _sheet_tab_name_for_gid(sheet_id, gid)
    if not tab_name:
        return None
    from urllib.parse import quote
    # Escape an embedded apostrophe by doubling it — A1 notation requires it and
    # tab titles here do contain them.
    range_param = quote(f"'{tab_name.replace(chr(39), chr(39) * 2)}'!A1:Z300", safe="")
    status, data = sheets_client.api_get(
        sheet_id,
        f"?ranges={range_param}"
        f"&fields=sheets(data(rowData(values(formattedValue,hyperlink,userEnteredValue,textFormatRuns(startIndex,format(link(uri)))))))",
    )
    if status != 200 or not data:
        print(f"[sheets-api] checklist sid={sheet_id} gid={gid} returned {status}")
        return None

    sheets_block = (data.get("sheets") or [])
    if not sheets_block:
        return None
    data_blocks = (sheets_block[0].get("data") or [])
    if not data_blocks:
        return None
    row_data = (data_blocks[0].get("rowData") or [])

    rows: list[list[str]] = []
    links: dict[tuple[int, int], list[dict]] = {}
    for r_idx, rd in enumerate(row_data):
        cells = rd.get("values") or []
        row_strs: list[str] = []
        for c_idx, cell in enumerate(cells):
            text = cell.get("formattedValue") or ""
            # When a =HYPERLINK formula has no formattedValue, surface the
            # formula's label so the text grid still carries something.
            if not text:
                uev = cell.get("userEnteredValue") or {}
                formula = (uev.get("formulaValue") or "").strip() if isinstance(uev, dict) else ""
                m = _HYPERLINK_FORMULA_RE.match(formula) if formula else None
                if m:
                    text = m.group(2) or ""
            row_strs.append(text)
            cell_links = _extract_cell_hyperlinks(cell)
            if cell_links:
                links[(r_idx, c_idx)] = cell_links
        rows.append(row_strs)

    _checklist_rich_cache[key] = {"at": now, "rows": rows, "links": links}
    return rows, links


_WEEK_RANGE_RE = re.compile(
    r"^([A-Za-z]{3,9})\s+(\d{1,2})\s*[-–—to]+\s*(?:([A-Za-z]{3,9})\s+)?(\d{1,2})",
    re.IGNORECASE,
)


def _parse_week_label_to_iso(week_label: str, fallback_year: int) -> str:
    """Parse 'Jun 01 - 05' style labels into the ISO start-date 'YYYY-MM-DD'.
    Best-effort: returns "" on failure. Assumes fallback_year when the cell
    doesn't include one (the checklist sheet never does)."""
    if not week_label:
        return ""
    m = _WEEK_RANGE_RE.match(week_label.strip())
    if not m:
        return ""
    start_mon, start_day = m.group(1), int(m.group(2))
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            dt = datetime.strptime(f"{start_mon} {start_day} {fallback_year}", fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


_MONTH_PREFIXES = (
    "jan", "feb", "mar", "apr", "may", "jun",
    "jul", "aug", "sep", "oct", "nov", "dec",
)

# Exact-match text we've seen in placeholder / instruction rows leads paste
# above the data. Stripped + lowercased before comparing.
_CHECKLIST_HEADER_WEEK_TEXTS = (
    "week",
    "week range (mon-fri)",
    "week range",
    "mon-fri",
)
_CHECKLIST_HEADER_CLIENT_TEXTS = (
    "client",
    "mention client name you have updated",
    "mention client name you have updated the procedure for",
    "clients",
    "client name",
)
# Only the two instruction-row strings + truly blank cells are rejected.
# NIL / N/A / "-" are kept and surfaced as muted entries — TLs use them to
# show they actively reviewed the row and had nothing to flag.
_CHECKLIST_FLAG_HEADER_STRINGS = (
    "flag for training manager / ops",
)
_CHECKLIST_FLAG_INSTRUCTION_FRAGMENT = "one item only"


_CHECKLIST_EMPTY_CELL_TOKENS = ("", "—", "-")


def _is_valid_week_row(
    week_text: str,
    client_text: str,
    row_cells: list[str] | None = None,
) -> bool:
    """True only for genuine data rows. Rejects instruction / column-header
    rows the TL pastes above the data. Validation:
      • Week cell must start with a 3-letter month prefix (Jan…Dec).
      • Client cell can be empty — some TLs (e.g. Team L / Nasreen) track
        team-wide tasks without naming a specific client. When the client
        cell is empty, at least one other column (2..15) must contain
        non-placeholder text or the row is treated as truly empty.
      • Client cell exactly matching a known header label ("Client",
        "Mention client name…") is always rejected.
    """
    w = (week_text or "").strip()
    c = (client_text or "").strip()
    if w.lower() in _CHECKLIST_HEADER_WEEK_TEXTS:
        return False
    if c.lower() in _CHECKLIST_HEADER_CLIENT_TEXTS:
        return False
    w_lower = w.lower()
    if not any(w_lower.startswith(m) for m in _MONTH_PREFIXES):
        return False
    if c:
        return True
    # Empty client → need at least one populated checklist column to accept.
    if not row_cells:
        return False
    for cell in row_cells[2:16]:
        if (cell or "").strip() not in _CHECKLIST_EMPTY_CELL_TOKENS:
            return True
    return False


_NIL_FLAG_TOKENS = frozenset({"nil", "n/a", "na", "none", "-", "—", ""})


def _is_nil_flag(flag_text: str) -> bool:
    """True iff the flag cell holds a 'nothing-to-flag' placeholder (NIL,
    N/A, None, dash). Real-content flags return False and bubble up to the
    Open Flags summary count."""
    return (flag_text or "").strip().lower() in _NIL_FLAG_TOKENS


def _is_valid_flag(flag_text: str) -> bool:
    """True iff `flag_text` is a non-empty cell that isn't one of the two
    instruction strings the TL sees in the column header. NIL / N/A / "-"
    are intentionally NOT filtered — they represent an explicit "nothing
    this week" annotation and the dashboard surfaces them muted.
    """
    s = (flag_text or "").strip()
    if not s:
        return False
    sl = s.lower()
    if sl in _CHECKLIST_FLAG_HEADER_STRINGS:
        return False
    if _CHECKLIST_FLAG_INSTRUCTION_FRAGMENT in sl:
        return False
    return True


def _looks_like_checklist_header(row: list[str]) -> bool:
    """True if this row is the column-header row (case-insensitive match on
    multiple known labels). Used to skip past pre-header title rows AND the
    header row itself."""
    blob = " ".join((c or "").lower() for c in row)
    hits = 0
    for keyword in ("week", "client", "review", "procedure", "escalation",
                    "reading", "quiz", "tsheet", "training"):
        if keyword in blob:
            hits += 1
    return hits >= 3


_WHALE_URL_RE = re.compile(r"https?://[^\s,;'\"\)]+", re.IGNORECASE)


def _parse_whale_links(text: str) -> list[dict]:
    """Extract labelled URL pairs from a free-form Whale-links cell.

    Each cell line is parsed as "{label} - {url}" (separator can be -, –, —,
    :, |, or whitespace). The label is whatever text precedes the URL on the
    same line; an empty label falls back to "Whale SOP" / "Whale 1, 2, …".

    Returns: [{"label": "Reconciliation SOP", "url": "https://app.usewhale.io/..."}]

    Penny's 2026-06-10 feedback: TLs paste meaningful labels next to each
    Whale URL ("Reconciliation SOP", "Vendor Setup") and want the dashboard
    to surface that label as the link text, not a generic "🐳 Whale 1".
    """
    if not text or not str(text).strip():
        return []
    raw_text = str(text)
    seen_urls: set[str] = set()
    out: list[dict] = []

    # Try line-by-line first — the labelled format.
    for line in raw_text.split("\n"):
        line = line.strip()
        if not line:
            continue
        m = _WHALE_URL_RE.search(line)
        if not m:
            continue
        url = m.group().rstrip(".,;:)")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        label = line[: m.start()].rstrip(" -–—:|").strip()
        out.append({"label": label or "", "url": url})

    # Fallback: cell with only URLs (no labels). Numbered "Whale 1 / Whale 2"
    # or just "Whale SOP" for a single link.
    if not out:
        urls = [u.rstrip(".,;:)") for u in _WHALE_URL_RE.findall(raw_text)]
        urls = [u for u in urls if u]
        for i, url in enumerate(urls):
            if url in seen_urls:
                continue
            seen_urls.add(url)
            out.append({"label": "", "url": url})

    # Backfill empty labels so the frontend doesn't have to do it.
    blanks = [r for r in out if not r["label"]]
    if len(blanks) == 1 and len(out) == 1:
        out[0]["label"] = "Whale SOP"
    elif blanks:
        # Number only the blank ones, leaving labelled entries alone.
        n = 1
        for r in out:
            if not r["label"]:
                r["label"] = f"Whale {n}"
                n += 1
    return out


_LIST_BULLET_RE = re.compile(r"^[\d]+[\.\)]\s*")
_LIST_DASH_RE   = re.compile(r"^[•\-\*]\s*")


def _split_multi_client(client_text: str) -> list[str]:
    """Split a Client cell that holds multiple clients. TLs commonly
    newline-separate or bullet-list multiple clients in a single row when
    the same checklist applies to all of them. Returns one cleaned name per
    client. Single-client input returns [text]."""
    if not client_text:
        return []
    text = str(client_text).strip()
    if not text:
        return []
    if "\n" in text:
        parts = text.split("\n")
    elif ";" in text:
        parts = text.split(";")
    elif "," in text and len(text.split(",")) > 1:
        parts = text.split(",")
    else:
        return [text]
    cleaned: list[str] = []
    for part in parts:
        p = part.strip()
        if not p:
            continue
        p = _LIST_BULLET_RE.sub("", p)
        p = _LIST_DASH_RE.sub("", p).strip()
        if p:
            cleaned.append(p)
    return cleaned or [text]


# Numbered-prefix pattern. Matches "1.", "1)", "1-", etc. at the start of a
# logical paragraph (line start or after whitespace). Capturing group holds
# the number so we can splice paragraphs back together.
_NUMBERED_PREFIX_RE = re.compile(r"(?:^|\n)\s*(\d+)\s*[\.\)\-:]\s*")


def _split_numbered_updates(text: str, num_clients: int) -> list[str]:
    """Split a free-text Updates / New Procedures cell into per-client
    chunks when its content is numbered "1. ...", "2. ...", and the count
    of numbered items matches `num_clients`. Returns the full text in a
    one-element list otherwise (i.e. fall back to "shared across all").
    """
    if not text or num_clients <= 1:
        return [text]
    s = str(text).strip()
    if not s:
        return [text]
    parts = _NUMBERED_PREFIX_RE.split(s)
    # split yields [pre, '1', body1, '2', body2, ...]. Pre is usually "".
    if len(parts) < 3:
        return [text]
    bodies: list[str] = []
    for i in range(1, len(parts), 2):
        if i + 1 < len(parts):
            bodies.append(parts[i + 1].strip())
    if len(bodies) == num_clients:
        return bodies
    return [text]


def _shape_checklist_row(
    row: list[str],
    *,
    client_override: str | None = None,
    updated_override: str | None = None,
    new_override: str | None = None,
    is_multi_client_row: bool = False,
    siblings: list[str] | None = None,
    whale_links_override: list[dict] | None = None,
) -> dict:
    """Convert a raw CSV row to the public-API entry shape. Optional overrides
    let `_parse_weekly_checklist` emit one entry per client when a single CSV
    row carries a multi-client cell.

    whale_links_override: the rich-path output of `_extract_cell_hyperlinks`
    for the Whale-links cell — one {label, url} per Ctrl+K-linked line, so a
    multi-line cell like "SOP Policy\\nLandolfi\\nBank VA request" with each
    line linked separately surfaces as three chips. When None / empty, falls
    back to the text-based parser for legacy "label - https://…" cells.
    """
    def col(key: str) -> str:
        idx = WEEKLY_CHECKLIST_COLUMNS[key]
        return (row[idx] if idx < len(row) else "").strip()

    whale_text = col("whale_links")
    if whale_links_override:
        whale_links = list(whale_links_override)
    else:
        whale_links = _parse_whale_links(whale_text)

    return {
        "client":                (client_override if client_override is not None else col("client")),
        "reviewed_procedure":    _normalize_yes_no(col("reviewed_procedure")),
        "updated_procedure":     (updated_override if updated_override is not None else col("updated_procedure")),
        "new_procedure":         (new_override if new_override is not None else col("new_procedure")),
        "updated_escalation":    _normalize_yes_no(col("updated_escalation")),
        "identified_turn":       col("identified_turn"),
        "assigned_reading":      _normalize_yes_no(col("assigned_reading")),
        "assigned_quiz":         _normalize_yes_no(col("assigned_quiz")),
        "training_preparers":    col("training_preparers"),
        "training_myself":       col("training_myself"),
        "checked_tsheet":        _normalize_yes_no(col("checked_tsheet")),
        "checked_meeting_notes": _normalize_yes_no(col("checked_meeting_notes")),
        "meeting_notes_shared":  _normalize_yes_no(col("meeting_notes_shared")),
        "flag_tm_ops":           col("flag_tm_ops"),
        "whale_links":           whale_links,
        "is_multi_client_row":   is_multi_client_row,
        "siblings":              list(siblings) if siblings else [],
    }


def _parse_weekly_checklist(
    csv_text: str,
    team_id: str,
    *,
    rich_rows: list[list[str]] | None = None,
    links_map: dict[tuple[int, int], str] | None = None,
) -> list[dict]:
    """Return weeks grouped by week label. Skips title rows, the header row,
    and rows with no client filled (sentinel empty rows leads leave between
    weeks). Week ordering follows first-seen in the CSV — leads typically
    keep them chronological.

    Two input paths:
      - csv_text: legacy CSV export. Used when GOOGLE_API_KEY isn't set or
        the rich fetch fails.
      - rich_rows + links_map: Sheets API path that preserves cell hyperlinks.
        rich_rows is the same string grid the CSV parser produces; links_map
        is the sparse (row, col) → URL map. When present, the Whale-links
        cell's hyperlink (if any) becomes the link URL and the cell text its
        label — matching what the TL actually typed (e.g. "1099" or
        "Bill Matching and Buildertrend Bill Import Verification").
    """
    if rich_rows is not None:
        rows = rich_rows
    else:
        if not csv_text:
            return []
        reader = csv.reader(io.StringIO(csv_text))
        rows = list(reader)
    if not rows:
        return []

    # Find header row: scan first 6 rows for a row that looks like the column
    # header. Anything before it is title/notes — skip.
    header_idx = -1
    for i, row in enumerate(rows[:6]):
        if _looks_like_checklist_header(row):
            header_idx = i
            break
    data_start = (header_idx + 1) if header_idx >= 0 else 3

    fallback_year = datetime.now().year
    week_buckets: dict[str, dict] = {}
    week_order: list[str] = []
    current_week = ""
    whale_col_idx = WEEKLY_CHECKLIST_COLUMNS["whale_links"]
    links_map = links_map or {}

    for absolute_row_idx, row in enumerate(rows[data_start:], start=data_start):
        if not row or not any((c or "").strip() for c in row):
            continue
        week_cell   = (row[WEEKLY_CHECKLIST_COLUMNS["week"]]   if len(row) > 0 else "").strip()
        client_cell = (row[WEEKLY_CHECKLIST_COLUMNS["client"]] if len(row) > 1 else "").strip()

        # Sheets commonly merge the Week cell across multiple client rows —
        # CSV export drops the merge, leaving only the first row populated.
        # Carry the last-seen week forward so subsequent rows inherit it.
        if week_cell:
            current_week = week_cell
        if not current_week:
            continue

        # Hard-filter instruction / column-header rows that survived the
        # data_start skip (TLs sometimes paste reminders mid-table). The
        # validator also handles empty-client team-wide rows — pass the
        # full row so it can scan columns 2..15 for substantive content.
        if not _is_valid_week_row(current_week, client_cell, row):
            continue

        if current_week not in week_buckets:
            week_buckets[current_week] = {
                "week":           current_week,
                "week_start_iso": _parse_week_label_to_iso(current_week, fallback_year) or None,
                "entries":        [],
            }
            week_order.append(current_week)

        # Look up the Whale-links cell hyperlinks for this row (Sheets API
        # path only — empty for CSV path). Returns a list[{label, url}] when
        # the cell has any rich hyperlinks, one entry per Ctrl+K-linked line.
        whale_links_override = links_map.get((absolute_row_idx, whale_col_idx)) or None

        # Multi-client cells: when the Client cell holds multiple clients
        # (newline / semicolon / comma), emit one entry per client. Numbered
        # Updated / New text gets split per client when the count matches;
        # otherwise it's broadcast (each entry shows the same text).
        clients_in_cell = _split_multi_client(client_cell)
        if len(clients_in_cell) > 1:
            updated_raw = (row[WEEKLY_CHECKLIST_COLUMNS["updated_procedure"]]
                           if WEEKLY_CHECKLIST_COLUMNS["updated_procedure"] < len(row) else "")
            new_raw     = (row[WEEKLY_CHECKLIST_COLUMNS["new_procedure"]]
                           if WEEKLY_CHECKLIST_COLUMNS["new_procedure"] < len(row) else "")
            updated_split = _split_numbered_updates(updated_raw, len(clients_in_cell))
            new_split     = _split_numbered_updates(new_raw,     len(clients_in_cell))
            for idx, name in enumerate(clients_in_cell):
                week_buckets[current_week]["entries"].append(
                    _shape_checklist_row(
                        row,
                        client_override=name,
                        updated_override=(updated_split[idx] if len(updated_split) == len(clients_in_cell) else updated_raw.strip()),
                        new_override=(new_split[idx]     if len(new_split)     == len(clients_in_cell) else new_raw.strip()),
                        is_multi_client_row=True,
                        siblings=clients_in_cell,
                        whale_links_override=whale_links_override,
                    )
                )
        else:
            week_buckets[current_week]["entries"].append(
                _shape_checklist_row(row, whale_links_override=whale_links_override)
            )

    return [week_buckets[w] for w in week_order]


def _compute_checklist_summary(weeks: list[dict]) -> dict:
    """Aggregate stats across every entry on every week."""
    total_weeks   = len(weeks)
    total_entries = 0
    distinct_clients: set[str] = set()
    yes_count     = 0
    no_count      = 0
    whale_links   = 0
    preparer_topics: dict[str, int] = {}
    myself_topics:   dict[str, int] = {}
    real_flags: list[dict] = []
    nil_flags:  list[dict] = []
    field_totals: dict[str, dict[str, int]] = {f: {"yes": 0, "no": 0, "na": 0, "other": 0} for f in _CHECKLIST_BOOL_FIELDS}

    # Multi-client CSV rows get exploded into one entry per sibling. For
    # counts that describe the SHEET (Whale updates, flags), credit each
    # multi-client row only once — otherwise a single Whale-link cell shared
    # across 3 siblings inflates the "Whale updates" stat by 3×.
    seen_multi_sigs: set[tuple] = set()

    for w in weeks:
        for e in w.get("entries") or []:
            total_entries += 1
            client_name = (e.get("client") or "").strip()
            if client_name:
                distinct_clients.add(client_name.lower())

            is_multi = bool(e.get("is_multi_client_row"))
            sibs     = tuple(sorted(e.get("siblings") or [])) if is_multi else ()
            multi_sig = (w.get("week"), sibs) if is_multi else None
            is_first_of_multi = (multi_sig is not None and multi_sig not in seen_multi_sigs)
            if multi_sig is not None:
                seen_multi_sigs.add(multi_sig)
            credit_once = (not is_multi) or is_first_of_multi

            for f in _CHECKLIST_BOOL_FIELDS:
                v = e.get(f) or "na"
                field_totals[f][v if v in field_totals[f] else "other"] += 1
                if v == "yes":
                    yes_count += 1
                elif v == "no":
                    no_count += 1
            flag_text = (e.get("flag_tm_ops") or "").strip()
            # Real flag = non-empty, not a NIL/N/A/None placeholder, and not
            # the column-header / instruction-prompt text leads sometimes
            # forget to clear. Multi-client siblings share the same flag cell —
            # only credit the first sibling so a single "NIL" doesn't show as
            # 3 NIL entries in the Open Flags list.
            if _is_valid_flag(flag_text) and credit_once:
                if _is_nil_flag(flag_text):
                    nil_flags.append({
                        "week":   w.get("week"),
                        "client": (", ".join(e.get("siblings") or []) if is_multi else e.get("client")),
                        "flag":   flag_text,
                        "is_placeholder": True,
                    })
                else:
                    real_flags.append({
                        "week":   w.get("week"),
                        "client": (", ".join(e.get("siblings") or []) if is_multi else e.get("client")),
                        "flag":   flag_text,
                        "is_placeholder": False,
                    })
            if credit_once:
                whale_links += len(e.get("whale_links") or [])
                for raw, bucket in ((e.get("training_preparers"), preparer_topics),
                                    (e.get("training_myself"),   myself_topics)):
                    for topic in _split_training_topics(raw):
                        bucket[topic] = bucket.get(topic, 0) + 1

    denom = yes_count + no_count
    compliance_pct = round(yes_count / denom * 100, 1) if denom > 0 else 0.0

    top_preparer = sorted(preparer_topics.items(), key=lambda kv: -kv[1])[:10]
    top_myself   = sorted(myself_topics.items(),   key=lambda kv: -kv[1])[:10]

    # Combined top-N for the "top training topics" widget — emit objects so
    # the frontend can render `{topic} · ×{count}` instead of bare strings.
    combined: dict[str, int] = {}
    for t, c in top_preparer + top_myself:
        combined[t] = combined.get(t, 0) + c
    top_combined = sorted(combined.items(), key=lambda kv: -kv[1])[:10]

    return {
        "total_weeks":             total_weeks,
        "total_clients_reviewed":  len(distinct_clients),
        "total_entries":           total_entries,
        "compliance_pct":          compliance_pct,
        # Real flags only — NIL placeholders are counted separately so the
        # top "Open flags" stat card doesn't light up just because the TL
        # typed NIL in every row.
        "open_flags":              len(real_flags),
        "nil_flags_count":         len(nil_flags),
        "whale_links_count":       whale_links,
        "top_training_topics": [{"topic": t, "count": c} for t, c in top_combined],
        "training_preparers":  [{"topic": t, "count": c} for t, c in top_preparer],
        "training_myself":     [{"topic": t, "count": c} for t, c in top_myself],
        # Real flags first, NIL after — the modal renders them in that order
        # and uses `is_placeholder` to style NIL rows muted.
        "flags":               real_flags + nil_flags,
        "field_compliance": {
            f: {
                **counts,
                "pct": round(counts["yes"] / (counts["yes"] + counts["no"]) * 100, 1)
                        if (counts["yes"] + counts["no"]) > 0 else 0.0,
            }
            for f, counts in field_totals.items()
        },
    }


def _split_training_topics(raw: str) -> list[str]:
    """Split a free-text training cell into individual topics. Conservative —
    only split on commas / ampersands / ' and ' to avoid breaking phrases
    like 'Bill Matching and Buildertrend Bill Import'."""
    if not raw:
        return []
    s = raw.strip()
    if not s or s.lower() in ("n/a", "na", "nil", "-", "—", "none"):
        return []
    # Split first on commas, then on bullet separators, then on standalone &.
    parts: list[str] = []
    for chunk in s.split(","):
        for sub in chunk.split("•"):
            for piece in sub.split("&"):
                p = piece.strip(" .;:-")
                if p:
                    parts.append(p)
    return parts



_DELAYS_TAB_MATCH_TTL = 3600  # 1 h — resolver cache (which tab name matched)
# 15 min — per-team delay questions for the day-popup enrichment. Longer than
# the 5-min background refresh so each refresh doesn't re-read every team's
# Delays tabs; that burst exceeded the Sheets API's 60 reads/min quota.
_DELAYS_QUESTIONS_TTL = 900
# A Delays lookup that FAILED (e.g. HTTP 429) is retried after this, instead of
# being cached as "no tab" for _DELAYS_TAB_MATCH_TTL.
_DELAYS_FAILED_RETRY_SECS = 60
# (team_id, client_name) -> {at, tab_name | None, csv_text | None, candidates}
_delays_tab_match_cache: dict[tuple[str, str], dict] = {}
# team_id -> {at, questions: list[dict]} — flattened across all configured clients
_team_delay_questions_cache: dict[str, dict] = {}

_DELAYS_HEADER_KEYWORDS = (
    "question", "query", "delay", "resolution", "posted query", "raised",
)


def _list_team_sheet_tabs(sheet_id: str) -> list[str]:
    """Best-effort enumeration of tab names in a Google Sheet via /htmlview
    page scrape. Returns [] on any failure (network, parse, or unsupported
    page format). For diagnostic use only — never relied on for actual
    routing, since the page format has changed in production before.
    """
    if not sheet_id:
        return []
    # Prefer the Sheets API — it returns tab titles directly, needs no HTML
    # parsing, and keeps working once the sheet is Restricted. The /htmlview
    # scrape below is retained only for legacy (flag-off) mode; it depends on
    # public access and on a page format that has changed in production before.
    tabs = sheets_client.list_tabs(sheet_id)
    if tabs:
        return [t["title"] for t in tabs]

    url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/htmlview"
    try:
        resp = requests.get(url, timeout=12)
        if resp.status_code != 200:
            return []
        html = resp.text
    except Exception as e:
        print(f"[debugDelaysTab] htmlview fetch error: {e}")
        return []

    tabs: list[str] = []
    # Primary pattern: <li id="sheet-button-{gid}" ...>...<a ...>TabName</a>...</li>
    for m in re.finditer(r'id="sheet-button-(\d+)"[^>]*>(.*?)</li>', html, re.DOTALL):
        block = m.group(2)
        name = re.sub(r"<[^>]+>", "", block).strip()
        name = (name.replace("&amp;", "&")
                    .replace("&quot;", '"')
                    .replace("&#39;", "'")
                    .replace("&#34;", '"')
                    .replace("&lt;", "<")
                    .replace("&gt;", ">"))
        if name and name not in tabs:
            tabs.append(name)
    # Fallback: bootstrap JSON
    if not tabs:
        for m in re.finditer(r'"name":"([^"\\]*(?:\\.[^"\\]*)*)","sheetId":\d+', html):
            try:
                name = m.group(1).encode("utf-8").decode("unicode_escape")
            except Exception:
                name = m.group(1)
            if name and name not in tabs:
                tabs.append(name)
    return tabs


def _csv_looks_like_delays_tab(csv_text: str) -> bool:
    """Detect gviz's silent fallback to the first (main EOD) tab. The Delays
    tab has 'question' / 'query' / 'delay' / 'resolution' in its header row;
    the main EOD tab does not."""
    if not csv_text:
        return False
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)[:5]
    blob = " ".join(c for r in rows for c in (r or [])).lower()
    return any(kw in blob for kw in _DELAYS_HEADER_KEYWORDS)


def _candidate_delays_tab_names(client_name: str, aliases: list[str] | None) -> list[str]:
    """Generate candidate tab names for a client's Delays tab. Crosses each
    name form with several suffix patterns leads have been seen to use."""
    forms: list[str] = [client_name]
    for a in aliases or []:
        if a and a not in forms:
            forms.append(a)
    suffixes = (" Delays", " - Delays", " Delay Questions", " Delay Qns", " Delay Q&A")
    out: list[str] = []
    seen: set[str] = set()
    for f in forms:
        f = (f or "").strip()
        if not f:
            continue
        for s in suffixes:
            name = f"{f}{s}"
            if name.lower() not in seen:
                seen.add(name.lower())
                out.append(name)
    return out


def _delays_gids_for_client(team_id: str, client_name: str,
                            aliases: list[str] | None) -> list[tuple[str, str]]:
    """[(gid_key, gid)] of the client's Delays tab(s) in DELAYS_TAB_GIDS.

    Substring match on normalized names first (every key that matches, so
    Proper Trust also picks up its Mintage and Artesani tabs), then a fuzzy
    match for the misspelt keys TLs use ("helvitica", "sambrono service").
    """
    gid_map = DELAYS_TAB_GIDS.get(team_id) or {}
    forms = [f for f in (_normalize_for_match(x) for x in [client_name, *(aliases or [])]) if len(f) >= 3]
    if not gid_map or not forms:
        return []
    hits = []
    for key, gid in gid_map.items():
        k = _normalize_for_match(key)
        if len(k) >= 3 and any(k == f or k in f or f in k for f in forms):
            hits.append((key, gid))
    if hits:
        return hits
    best, best_ratio = None, 0.0
    for key, gid in gid_map.items():
        k = _normalize_for_match(key)
        for f in forms:
            r = difflib.SequenceMatcher(None, k, f).ratio()
            if r > best_ratio:
                best, best_ratio = (key, gid), r
    return [best] if best and best_ratio >= 0.8 else []


_SHEET_TABS_TTL = 6 * 3600        # tab titles change rarely
_SHEET_TABS_EMPTY_TTL = 30 * 60   # retry a failed listing sooner
_sheet_tabs_cache: dict[str, dict] = {}   # sheet_id -> {at, titles}
_sheet_tabs_ok: set[str] = set()          # sheets whose last listing succeeded


def _sheet_tab_titles(sheet_id: str) -> list[str]:
    """Every tab title in a team sheet, one request, cached.

    Sheets API when it's enabled; otherwise the tab captions on the /edit page
    (the /htmlview markup _list_team_sheet_tabs scrapes no longer carries tab
    names). [] if neither works.
    """
    cached = _sheet_tabs_cache.get(sheet_id)
    if cached:
        ttl = _SHEET_TABS_TTL if cached["titles"] else _SHEET_TABS_EMPTY_TTL
        if (datetime.now() - cached["at"]).total_seconds() < ttl:
            return cached["titles"]
    titles: list[str] = []
    if sheets_client.use_api():
        titles = [t["title"] for t in sheets_client.list_tabs(sheet_id)]
    if not titles:
        try:
            resp = requests.get(f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit", timeout=20)
            if resp.status_code == 200:
                for m in re.finditer(r'docs-sheet-tab-caption">([^<]{1,120})<', resp.text):
                    t = html.unescape(m.group(1)).strip()
                    if t and t not in titles:
                        titles.append(t)
        except Exception as e:
            print(f"[delaysTab] tab listing failed for sheet {sheet_id[:8]}…: {e}")
    _sheet_tabs_cache[sheet_id] = {"at": datetime.now(), "titles": titles}
    if titles:
        _sheet_tabs_ok.add(sheet_id)
    else:
        _sheet_tabs_ok.discard(sheet_id)
    return titles


def _delays_titles_for_client(titles: list[str], client_name: str,
                              aliases: list[str] | None) -> list[str]:
    """Delays-tab titles naming this client, best (longest name match) first.
    A title qualifies when it mentions "delay" and contains the client's name
    or one of its aliases — e.g. "Tim Thompson TX Delays", "AIS Delayed Question"."""
    forms = [f for f in (_normalize_for_match(x) for x in [client_name, *(aliases or [])]) if len(f) >= 3]
    scored = []
    for t in titles:
        n = _normalize_for_match(t)
        if "delay" not in n:
            continue
        hit = max((len(f) for f in forms if f in n), default=0)
        if hit:
            scored.append((hit, t))
    return [t for _, t in sorted(scored, key=lambda x: -x[0])]


def _delays_sources_for_client(team_id: str, client_name: str, aliases: list[str] | None
                               ) -> tuple[list[tuple[str, str]], list[str]]:
    """([(label, csv_text)], tried) — the client's Delays tab CSV(s).

    Resolution order, cheapest and most authoritative first:
      1. DELAYS_TAB_GIDS  — the gid(s) TLs registered; fetched by gid.
      2. Real tab titles  — one listing per sheet; fetch the named tab.

    Guessing used to be the ONLY strategy: ~5 sequential Google requests per
    name form, most of them HTTP 400 for tabs that don't exist, which made a
    cold team dashboard take ~25-30 s and drew thousands of HTTP 429s.
    """
    cfg = TEAM_LETTER_MAP.get(team_id) or {}
    sheet_id = cfg.get("sheetId")
    if not sheet_id or not client_name:
        return [], []

    sources: list[tuple[str, str]] = []
    tried: list[str] = []
    for key, entry in _delays_gids_for_client(team_id, client_name, aliases):
        src_sheet, gid = _delays_source(sheet_id, entry)
        tried.append(f"gid:{gid} ({key})")
        csv_text = _fetch_delays_csv(src_sheet, gid) if src_sheet and gid else ""
        if not csv_text:
            tried.append("fetch-failed")   # empty/failed read — retry soon, see caller
        elif _csv_looks_like_delays_tab(csv_text):
            sources.append((f"gid:{gid} ({key})", csv_text))
    if sources:
        return sources, tried

    # No guessing when the listing is unavailable (e.g. rate-limited): guessed
    # names almost never match how TLs name these tabs, and each miss is one
    # more Google request that deepens the rate limiting. The empty listing is
    # retried after _SHEET_TABS_EMPTY_TTL.
    titles = _sheet_tab_titles(sheet_id)
    candidates = _delays_titles_for_client(titles, client_name, aliases)[:2] if titles else []
    for cand in candidates:
        tried.append(cand)
        try:
            csv_text, _url = _fetch_eod_csv(sheet_id, tab=cand)
        except EodSheetError as e:
            print(f"[delaysTab] team={team_id} client={client_name!r} cand={cand!r} skip ({e.reason})")
            tried.append("fetch-failed")
            continue
        except Exception as e:
            print(f"[delaysTab] team={team_id} client={client_name!r} cand={cand!r} error: {e}")
            tried.append("fetch-failed")
            continue
        if csv_text and _csv_looks_like_delays_tab(csv_text):
            return [(cand, csv_text)], tried
    if not titles and sheet_id not in _sheet_tabs_ok:
        tried.append("fetch-failed")   # tab listing failed — also retry soon
    return [], tried


def _resolve_delays_tab(team_id: str, client_name: str, aliases: list[str] | None
                       ) -> tuple[str | None, str | None, list[str]]:
    """(first matched tab label, its csv_text, what was tried) — kept for the
    debug endpoint. Cached 1 h, negatives included, so a client with no Delays
    tab costs nothing on later loads. See _delays_sources_for_client."""
    entry = _delays_sources_cached(team_id, client_name, aliases)
    first = entry["sources"][0] if entry["sources"] else (None, None)
    return first[0], first[1], entry["candidates"]


def _delays_sources_cached(team_id: str, client_name: str, aliases: list[str] | None) -> dict:
    key = (team_id, (client_name or "").strip())
    cached = _delays_tab_match_cache.get(key)
    if cached:
        ttl = _DELAYS_FAILED_RETRY_SECS if cached.get("failed") else _DELAYS_TAB_MATCH_TTL
        if (datetime.now() - cached["at"]).total_seconds() < ttl:
            return cached
    sources, tried = _delays_sources_for_client(team_id, client_name, aliases)
    # A lookup that found nothing only because a read failed (429 etc.) must
    # not hide the client's delays for an hour — retry it after a minute.
    failed = not sources and "fetch-failed" in tried
    entry = {"at": datetime.now(), "sources": sources, "candidates": tried, "failed": failed}
    _delays_tab_match_cache[key] = entry
    if sources:
        print(f"[delaysTab] team={team_id} client={client_name!r} matched {[l for l, _ in sources]}")
    else:
        print(f"[delaysTab] team={team_id} client={client_name!r} no Delays tab (tried {tried})")
    return entry


def _parse_delays_tab_csv(csv_text: str) -> tuple[list[dict], dict]:
    """Parse a Delays tab CSV into structured rows. Column positions are
    header-driven (we don't assume fixed A-G layout). Returns (rows, mapping)
    where mapping records the column-index → semantic-field map we used."""
    if not csv_text:
        return [], {}
    reader = csv.reader(io.StringIO(csv_text))
    raw = list(reader)
    if not raw:
        return [], {}

    # Find header — first row in the top 5 that has "date" + ("question" or "query")
    header_idx = -1
    for i, row in enumerate(raw[:5]):
        if not row:
            continue
        rlow = " ".join((c or "").lower() for c in row)
        if "date" in rlow and ("question" in rlow or "query" in rlow or "delay" in rlow):
            header_idx = i
            break
    if header_idx == -1:
        # Looser fallback: any row containing 'question' / 'query'
        for i, row in enumerate(raw[:5]):
            rlow = " ".join((c or "").lower() for c in row)
            if "question" in rlow or "query" in rlow:
                header_idx = i
                break
    if header_idx == -1:
        return [], {}

    headers = [(c or "").strip() for c in raw[header_idx]]
    mapping: dict[str, int] = {}
    for idx, h in enumerate(headers):
        hl = h.lower()
        if "datePosted" not in mapping and (
            "date posted" in hl or "date raised" in hl or "posted on" in hl
            or hl == "date" or "raised date" in hl
        ):
            mapping["datePosted"] = idx
        if "questionText" not in mapping and ("question" in hl or "query" in hl or hl.startswith("delay")):
            mapping["questionText"] = idx
        if "fileReference" not in mapping and ("file" in hl or "account" in hl or "ref" in hl):
            mapping["fileReference"] = idx
        if "postedTo" not in mapping and ("posted to" in hl or "raised to" in hl or "addressee" in hl or "assigned" in hl):
            mapping["postedTo"] = idx
        if "status" not in mapping and "status" in hl:
            mapping["status"] = idx
        if "dateAnswered" not in mapping and ("date answered" in hl or "answered on" in hl or "resolved on" in hl or "date resolved" in hl):
            mapping["dateAnswered"] = idx
        if "resolutionNotes" not in mapping and ("resolution" in hl or "answer" in hl or "notes" in hl):
            mapping["resolutionNotes"] = idx

    def _col(row: list[str], key: str) -> str:
        idx = mapping.get(key)
        if idx is None or idx >= len(row):
            return ""
        return (row[idx] or "").strip()

    today = datetime.now()
    out: list[dict] = []
    for row in raw[header_idx + 1:]:
        if not row or not any((c or "").strip() for c in row):
            continue
        date_posted = _col(row, "datePosted")
        question    = _col(row, "questionText")
        if not date_posted and not question:
            continue  # skip blank rows
        normalized_posted = _normalize_eod_date(date_posted) if date_posted else ""
        date_answered = _col(row, "dateAnswered")
        normalized_answered = _normalize_eod_date(date_answered) if date_answered else ""

        # Days math (best effort)
        age_days = None
        resolved_in_days = None
        try:
            posted_dt = _parse_eod_date(normalized_posted) if normalized_posted else None
            if posted_dt:
                age_days = max(0, (today - posted_dt).days)
                if normalized_answered:
                    answered_dt = _parse_eod_date(normalized_answered)
                    if answered_dt:
                        resolved_in_days = max(0, (answered_dt - posted_dt).days)
        except Exception:
            pass

        status_raw = _col(row, "status")
        is_resolved = bool(normalized_answered) or "resolv" in status_raw.lower() or "closed" in status_raw.lower() or "complete" in status_raw.lower()

        out.append({
            "datePosted":      normalized_posted or date_posted,
            "questionText":    question,
            "fileReference":   _col(row, "fileReference"),
            "postedTo":        _col(row, "postedTo"),
            "status":          status_raw,
            "dateAnswered":    normalized_answered or None,
            "resolutionNotes": _col(row, "resolutionNotes"),
            "ageDays":         age_days,
            "resolvedInDays":  resolved_in_days,
            "isResolved":      is_resolved,
        })
    return out, mapping


def _get_team_delay_questions(team_id: str) -> list[dict]:
    """Returns a flat list of delay questions across every configured client
    for the team. Each entry carries a `clientName` field so the modal can
    show provenance. Cached per team for 1 h."""
    cached = _team_delay_questions_cache.get(team_id)
    if cached and (datetime.now() - cached["at"]).total_seconds() < _DELAYS_QUESTIONS_TTL:
        return cached["questions"]

    clients = [c for c in (TEAM_CLIENTS.get(team_id) or []) if c.get("name")]
    # Clients resolve in parallel — each is an independent Google fetch, and
    # doing them one after another is what made cold loads slow.
    # 3 workers: parallel enough for a fast cold load, gentle enough for the
    # Sheets API's 60 reads/min/user quota.
    with ThreadPoolExecutor(max_workers=3) as pool:
        entries = list(pool.map(
            lambda c: _delays_sources_cached(team_id, c["name"], list(c.get("tsMatch") or [])),
            clients))
    out: list[dict] = []
    for c, entry in zip(clients, entries):
        for label, csv_text in entry["sources"]:
            rows, _mapping = _parse_delays_tab_csv(csv_text)
            for r in rows:
                r["clientName"] = c["name"]
                r["tabUsed"]    = label
                out.append(r)
    _team_delay_questions_cache[team_id] = {"at": datetime.now(), "questions": out}
    print(f"[delaysTab] team={team_id} aggregated {len(out)} delay questions across clients")
    return out


def compute_delays_aging(eod_rows: list[dict], period_start: str, period_end: str) -> dict:
    """Build aging-report aggregates from EOD rows for the given period.

    Per-day age tiers on each delaysByDay entry:
      - completed: rows whose status normalized to "completed" (any age)
      - fresh:    open rows aged 0-2 days
      - aging:    open rows aged 3-7 days
      - overdue:  open rows aged 8+ days
      - total:    completed + fresh + aging + overdue
    A row is "open" iff its statusNorm is not "completed" (or fell back to
    in_progress via the missing-status heuristic below).

    delaysAgeSummary keeps the per-card buckets the cards on the dashboard
    expect: today (age 0), 1to2days (age 1-2), 3to7days (age 3-7),
    8plusDays (age 8+), plus totalOpen and the oldest open query.
    """
    now = datetime.now()
    today_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_d = _parse_eod_date(period_start) or today_date.replace(day=1)
    end_d   = _parse_eod_date(period_end)   or today_date

    # Bucket EOD rows by their date string (YYYY-MM-DD)
    by_day: dict[str, list[dict]] = {}
    for r in eod_rows or []:
        d = _parse_eod_date(str(r.get("date") or ""))
        if not d:
            continue
        if d < start_d or d > end_d:
            continue
        key = d.strftime("%Y-%m-%d")
        by_day.setdefault(key, []).append(r)

    today_count   = 0
    bucket_1_2    = 0
    bucket_3_7    = 0
    bucket_8_plus = 0
    oldest_days   = 0
    oldest_query  = ""

    delays_by_day: list[dict] = []
    cur = start_d
    cap = min(end_d, today_date)
    while cur <= cap:
        key = cur.strftime("%Y-%m-%d")
        day_rows = by_day.get(key, [])
        age_days = max(0, (today_date - cur).days)

        completed_ct = 0
        open_ct      = 0
        for r in day_rows:
            sn = (r.get("statusNorm") or "").lower()
            if sn == "completed":
                completed_ct += 1
            elif sn in ("in_progress", "awaiting_response"):
                open_ct += 1
            else:
                # Missing status — infer from hours: healthy = completed,
                # otherwise treat as open so it's flagged for review.
                committed = float(r.get("committed") or 0)
                booked    = float(r.get("booked") or 0)
                if committed > 0 and booked >= committed * 0.75:
                    completed_ct += 1
                else:
                    open_ct += 1

        # Stack-bar age tiers for OPEN rows only (completed is its own tier
        # regardless of age — once it's done it's done).
        if age_days <= 2:
            fresh_ct, aging_ct, overdue_ct = open_ct, 0, 0
        elif age_days <= 7:
            fresh_ct, aging_ct, overdue_ct = 0, open_ct, 0
        else:
            fresh_ct, aging_ct, overdue_ct = 0, 0, open_ct
        total_today = completed_ct + open_ct

        # Pick the longest query text on this day as the preview (legacy field
        # used by the existing tooltip code path until the new one ships).
        queries = [str(r.get("queryText") or "").strip() for r in day_rows]
        queries = [q for q in queries if q]
        query_preview = ""
        if queries:
            query_preview = max(queries, key=len)

        # Per-day topQueries — open rows on this day with non-empty queryText,
        # sorted by length desc (within one day all rows share the same age,
        # so length stands in for "most informative"). Truncated to 100 chars
        # for the tooltip. Up to 3 entries.
        open_rows_today: list[dict] = []
        for r in day_rows:
            sn = (r.get("statusNorm") or "").lower()
            if sn == "completed":
                continue
            qt = (r.get("queryText") or "").strip().replace("\n", " ")
            if not qt:
                qt = (r.get("notes") or "").strip().replace("\n", " ")
            if not qt:
                continue
            open_rows_today.append((qt, r))
        open_rows_today.sort(key=lambda pair: -len(pair[0]))
        top_queries = [
            {"text": qt[:100], "ageDays": age_days, "client": ""}
            for qt, _r in open_rows_today[:3]
        ]

        # Per-day statusBreakdown — counts by normalized status for the
        # tooltip's color-coded dots row.
        status_breakdown = {"awaiting_response": 0, "in_progress": 0, "completed": 0}
        for r in day_rows:
            sn = (r.get("statusNorm") or "").lower()
            if sn in status_breakdown:
                status_breakdown[sn] += 1

        # Full per-row detail for the click-to-open modal. Untruncated — the
        # modal renders the entire queryText + notes.
        raised_date_formatted = cur.strftime("%m/%d/%Y")
        all_rows_payload: list[dict] = []
        for r in day_rows:
            sn = (r.get("statusNorm") or "").lower()
            is_completed = sn == "completed"
            row_payload = {
                "queryText":        (r.get("queryText") or ""),
                "notes":            (r.get("notes") or ""),
                "eodStatus":        (r.get("eodStatus") or ""),
                "statusNorm":       sn,
                "statusNormSource": (r.get("statusNormSource") or ""),
                "ageDays":          age_days,
                "raisedDate":       key,
                "raisedDateFormatted": raised_date_formatted,
                "isCompleted":      is_completed,
                "committed":        float(r.get("committed") or 0),
                "booked":           float(r.get("booked") or 0),
                "utilPct":          float(r.get("utilPct") or 0),
                "resolvedInDays":   None,
            }
            if is_completed:
                row_payload["resolvedInDays"] = _estimate_resolved_in_days(
                    r, eod_rows, cur,
                )
                # Derive a resolved-on date for the modal. raisedDate is
                # YYYY-MM-DD; offset by the estimated resolved-in-days.
                rid = row_payload.get("resolvedInDays")
                if rid is not None:
                    try:
                        raised_dt = datetime.strptime(key, "%Y-%m-%d")
                        resolved_dt = raised_dt + timedelta(days=int(rid))
                        row_payload["resolvedOnDate"]      = resolved_dt.strftime("%Y-%m-%d")
                        row_payload["resolvedOnFormatted"] = resolved_dt.strftime("%m/%d/%Y")
                    except Exception:
                        pass
            all_rows_payload.append(row_payload)

        delays_by_day.append({
            "date":             key,
            "total":            total_today,
            "completed":        completed_ct,
            "fresh":            fresh_ct,
            "aging":            aging_ct,
            "overdue":          overdue_ct,
            "topQueries":       top_queries,
            "statusBreakdown":  status_breakdown,
            "allRows":          all_rows_payload,
            # Legacy fields, kept for back-compat with the existing
            # delaysAgeSummary caller and any downstream consumers.
            "totalDelays":      total_today,
            "inProgress":       open_ct if age_days <= 7 else 0,
            "awaitingResponse": open_ct if age_days > 7 else 0,
            "hasQuery":         bool(query_preview),
            "queryPreview":     query_preview[:200],
            "ageDays":          age_days,
        })

        # Open count for the per-card buckets
        if open_ct > 0:
            if age_days == 0:
                today_count += open_ct
            elif age_days <= 2:
                bucket_1_2 += open_ct
            elif age_days <= 7:
                bucket_3_7 += open_ct
            else:
                bucket_8_plus += open_ct

            if age_days > oldest_days:
                oldest_days  = age_days
                oldest_query = query_preview[:200] if query_preview else ""

        cur += timedelta(days=1)

    total_open = today_count + bucket_1_2 + bucket_3_7 + bucket_8_plus

    return {
        "delaysAgeSummary": {
            "today":       today_count,
            "1to2days":    bucket_1_2,
            "3to7days":    bucket_3_7,
            "8plusDays":   bucket_8_plus,
            "totalOpen":   total_open,
            "oldestDays":  oldest_days,
            "oldestQuery": oldest_query,
        },
        "delaysByDay": delays_by_day,
    }


def get_committed_from_eod(sheet_id: str, start: str, end: str, gid: str | None = None) -> float:
    """Sum committed hours from EOD rows whose date falls in [start, end] (YYYY-MM-DD)."""
    if not sheet_id:
        return 0.0
    try:
        rows = get_eod_data(sheet_id, gid=gid)
    except Exception:
        return 0.0
    total = 0.0
    for r in rows:
        d = str(r.get("date") or "").strip()[:10]
        if not d:
            continue
        if start <= d <= end:
            total += float(r.get("committed") or 0)
    return round(total, 2)


def get_eod_delays_by_org(sheet_id: str) -> dict:
    """Fetch the 'ABS - Delay qsn' tab and count delay rows per client (org)."""
    if not sheet_id:
        return {}
    try:
        tab = "ABS - Delay qsn"
        res = sheets_client.fetch_csv(sheet_id, tab=tab)
        if res.status_code != 200:
            return {}
        reader = csv.reader(io.StringIO(res.text))
        rows = list(reader)
        counts: dict = {}
        for row in rows[1:]:
            if len(row) < 3:
                continue
            client = str(row[2]).strip()
            if not client or client.lower() in ("", "nan", "n/a", "client"):
                continue
            counts[client] = counts.get(client, 0) + 1
        return counts
    except Exception:
        return {}


# ── Timesheet helpers ─────────────────────────────────────────────
def ts_headers() -> dict:
    return {
        "apikey":              TIMESHEET_API_KEY,
        "x-ts-authorization": TIMESHEET_API_TOKEN,
    }


def _get_users_cached(max_age: float | None = None):
    """Return cached users list; fetch once per USERS_TTL_SECS (or max_age).

    On failure returns None and leaves the previous list in USERS_CACHE, with
    the reason in USERS_CACHE["last_error"]."""
    now = datetime.now()
    ttl = USERS_TTL_SECS if max_age is None else max_age
    if USERS_CACHE["data"] is not None and USERS_CACHE["at"] \
            and (now - USERS_CACHE["at"]).total_seconds() < ttl:
        return USERS_CACHE["data"]
    t0 = time.perf_counter()
    for attempt in range(2):
        try:
            resp = requests.get(
                "https://secure.timesheets.com/api/public/v1/users?maxrows=300",
                headers=ts_headers(),
                timeout=15,
            )
            if resp.status_code == 420:
                if attempt == 0:
                    print("[fetch_timesheet] users rate limited, waiting 60s...")
                    time.sleep(60)
                    continue
                USERS_CACHE["last_error"] = "HTTP 420 (rate limited)"
                return None
            if resp.status_code != 200:
                print(f"[fetch_timesheet] users API status={resp.status_code} body={resp.text[:200]}")
                USERS_CACHE["last_error"] = f"HTTP {resp.status_code}"
                return None
            users = resp.json()["data"]["users"]["Data"]
            USERS_CACHE["data"] = users
            USERS_CACHE["at"]   = now
            USERS_CACHE["last_error"] = None
            print(f"[PERF] users fetch {time.perf_counter()-t0:.2f}s (fresh for {int(ttl)}s)")
            return users
        except Exception as e:
            print(f"[fetch_timesheet] users error attempt {attempt}: {e}")
            USERS_CACHE["last_error"] = f"{type(e).__name__}: {e}"
            if attempt == 0:
                time.sleep(5)
    return None


def fetch_timesheet(start_date: str, end_date: str):
    """POST the report endpoint for a date range. Users list comes from cache."""
    users = _get_users_cached()
    if users is None:
        return None

    body = (
        f"StartDate={start_date}&EndDate={end_date}"
        "&AllAccountCodes=1&GroupType=None&ReportType=Detailed"
        "&AllCustomers=1&AllProjects=1&Signed=0,1&Approved=0,1"
        "&Billable=0,1&RecordStatus=0,1"
    )
    for u in users:
        body += f"&UserList={u['USERID']}"

    t0 = time.perf_counter()
    for attempt in range(2):
        try:
            report_resp = requests.post(
                "https://secure.timesheets.com/api/public/v1/report/project/customizable",
                headers={**ts_headers(), "Content-Type": "application/x-www-form-urlencoded"},
                data=body,
                timeout=60,
            )
            if report_resp.status_code == 420:
                if attempt == 0:
                    print("[fetch_timesheet] report rate limited, waiting 60s...")
                    time.sleep(60)
                    continue
                return None
            if report_resp.status_code != 200:
                print(f"[fetch_timesheet] report status={report_resp.status_code} body={report_resp.text[:200]}")
                return None
            print(f"[PERF] report fetch {time.perf_counter()-t0:.2f}s range={start_date}..{end_date}")
            return report_resp.json()
        except Exception as e:
            print(f"[fetch_timesheet] report error attempt {attempt}: {e}")
            if attempt == 0:
                time.sleep(5)
    return None


def get_cached_rows(start: str, end: str) -> list[dict]:
    """Shared parsed-rows cache. All team + client endpoints route through here.
    Coalesces concurrent fetches for the same key so the upstream sees at most
    one /report POST per (start, end) per TTL window."""
    key = f"{start}_{end}"
    now = datetime.now()

    entry = _rows_cache.get(key)
    if entry and (now - entry["at"]).total_seconds() < ROWS_CACHE_SECS:
        age = int((now - entry["at"]).total_seconds())
        print(f"[rows_cache] HIT  {key} age={age}s rows={len(entry['rows'])}")
        return entry["rows"]

    # Request coalescing — only one upstream POST per key at a time.
    with _rows_inflight_lock:
        ev = _rows_inflight.get(key)
        if ev is None:
            ev = _threading.Event()
            _rows_inflight[key] = ev
            do_fetch = True
        else:
            do_fetch = False

    if not do_fetch:
        print(f"[rows_cache] COALESCED {key} — waiting on in-flight fetch")
        ev.wait(timeout=180)
        entry = _rows_cache.get(key)
        if entry:
            print(f"[rows_cache] COALESCED resolved {key} rows={len(entry['rows'])}")
            return entry["rows"]
        print(f"[rows_cache] COALESCED resolved {key} but cache still empty")
        return []

    print(f"[rows_cache] MISS {key} — fetching upstream")
    try:
        t0 = time.perf_counter()
        data = fetch_timesheet(start, end)
        rows = parse_rows(data)
        print(f"[PERF] parse_rows {time.perf_counter()-t0:.2f}s rows={len(rows)} range={start}..{end}")
        if data is not None:  # don't cache outright failures
            _rows_cache[key] = {"rows": rows, "at": datetime.now()}
        return rows
    finally:
        with _rows_inflight_lock:
            _rows_inflight.pop(key, None)
        ev.set()


async def get_cached_rows_async(start: str, end: str) -> list[dict]:
    return await asyncio.to_thread(get_cached_rows, start, end)


def date_range_for_period(period: str):
    today = datetime.now()
    if period == "today":
        s = today.strftime("%Y-%m-%d")
        return s, s, today.strftime("%m/%d/%Y")
    if period == "weekly":
        start = today - timedelta(days=today.weekday())
        s = start.strftime("%Y-%m-%d")
        e = today.strftime("%Y-%m-%d")
        return s, e, f"{start.strftime('%m/%d/%Y')} - {today.strftime('%m/%d/%Y')}"
    start = today.replace(day=1)
    s = start.strftime("%Y-%m-%d")
    e = today.strftime("%Y-%m-%d")
    # Month-to-date as numeric dates (was "December 2026"; Penny: no month names).
    return s, e, f"{start.strftime('%m/%d/%Y')} - {today.strftime('%m/%d/%Y')}"


def full_period_range_for_period(period: str) -> tuple[str, str]:
    """Return the FULL period bounds — UNlike date_range_for_period, the end
    is the actual end of period, not today. Used as denominator for
    committed-hours helpers. Both bounds are ISO 'YYYY-MM-DD'.

      today    → (today, today)
      weekly   → (Monday, Sunday)        of this week
      monthly  → (1st, last day)         of this month
    """
    today = datetime.now()
    if period == "today":
        s = today.strftime("%Y-%m-%d")
        return s, s
    if period == "weekly":
        start = today - timedelta(days=today.weekday())
        end   = start + timedelta(days=6)
        return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")
    # monthly
    start = today.replace(day=1)
    # Last day of month — jump forward then snap back.
    if start.month == 12:
        next_month = start.replace(year=start.year + 1, month=1)
    else:
        next_month = start.replace(month=start.month + 1)
    end = next_month - timedelta(days=1)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def _working_days_between(start_date, end_date) -> int:
    """Count working days (Mon-Fri) inclusive of both endpoints. Accepts
    'YYYY-MM-DD' strings or date/datetime objects. Returns 0 for inverted or
    empty ranges (defensive — pro-rating callers must not divide by zero)."""
    def _coerce(d):
        if isinstance(d, str):
            return datetime.strptime(d[:10], "%Y-%m-%d").date()
        if isinstance(d, datetime):
            return d.date()
        return d
    s = _coerce(start_date)
    e = _coerce(end_date)
    if not s or not e or e < s:
        return 0
    days = 0
    cur = s
    while cur <= e:
        if cur.weekday() < 5:  # 0=Mon … 4=Fri
            days += 1
        cur += timedelta(days=1)
    return days


# Aliases used by the debug endpoint
def get_date_range(period: str):
    return date_range_for_period(period)


_FUZZY_STRIP = re.compile(r"[\s\-\.\(\)/,'_&]+")


def _normalize_for_match(s: str) -> str:
    """Lowercase + strip whitespace, dashes, dots, parens, slashes, commas,
    apostrophes, underscores, ampersands for fuzzy customer-name comparison.
    "24Hr Bookkeeper" → "24hrbookkeeper" matches "24hr-bookkeeper" →
    "24hrbookkeeper"."""
    return _FUZZY_STRIP.sub("", (s or "").lower())


def fuzzy_contains(haystack: str, needle: str) -> bool:
    """True iff `needle` appears in `haystack` after normalizing both
    (case-insensitive, punctuation-insensitive, whitespace-insensitive)."""
    n = _normalize_for_match(needle)
    if not n:
        return False
    return n in _normalize_for_match(haystack)


def _normalize_date(date_raw) -> str:
    """Normalize any reasonable date input to 'YYYY-MM-DD'.

    The Timesheets.com upstream returns WORKDATE as 'May, 06 2026 00:00:00'
    (abbreviated month, comma, day, year, optional HH:MM:SS). We accept that
    plus ISO, slash, and dash variants. Returns '' if nothing parses, so
    callers can distinguish a missing date from a silently mangled one.
    """
    s = str(date_raw or "").strip()
    if not s:
        return ""
    # ISO first (with or without time component) — fast path
    head = s[:10]
    if len(head) == 10 and head[4] == "-" and head[7] == "-":
        try:
            datetime.strptime(head, "%Y-%m-%d")
            return head
        except ValueError:
            pass
    # Numeric slash forms — could be M/D/YYYY or M/D/YY
    if "/" in s:
        parts = s.split(" ")[0].split("/")
        if len(parts) >= 3:
            try:
                mo = int(parts[0])
                dy = int(parts[1])
                yr = int(parts[2])
                if yr < 100:
                    yr += 2000
                return f"{yr:04d}-{mo:02d}-{dy:02d}"
            except ValueError:
                pass
    # Try strptime against common variants. Most-specific (with time) first.
    # Stripping any trailing time-of-day variant we don't recognize gives the
    # date-only variants a second chance.
    base = s.split(" ", 1)[0] if " " in s and "," not in s.split(" ", 1)[0] else s
    # If there's a comma after the month abbrev (e.g. "May, 06 2026 00:00:00")
    # the date piece runs up to the second space after the comma.
    date_only = s
    if "," in s:
        # "May, 06 2026 00:00:00" → split off the time-of-day if present
        parts = s.split(" ")
        if len(parts) >= 3:
            date_only = " ".join(parts[:3])  # "May, 06 2026"
    for fmt in (
        "%b, %d %Y %H:%M:%S",  # Timesheets.com WORKDATE short-month
        "%b, %d %Y",
        # Timesheets.com WORKDATE actually emits the full month name with the
        # same `"<Month>, <day> <year> <time>"` layout (`June, 10 2026 …`),
        # not the 3-letter abbreviation. Without these two formats every
        # parse_rows row gets date="" and the Projects modal renders "—".
        "%B, %d %Y %H:%M:%S",
        "%B, %d %Y",
        "%b %d, %Y %H:%M:%S",
        "%b %d, %Y",
        "%B %d, %Y %H:%M:%S",
        "%B %d, %Y",
        "%b %d %Y",
        "%B %d %Y",
        "%d-%b-%Y",
        "%d %b %Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%m/%d/%Y",
        "%m-%d-%Y",
        "%Y/%m/%d",
    ):
        for candidate in (s, date_only, base):
            try:
                return datetime.strptime(candidate, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return ""


def parse_rows(data) -> list[dict]:
    rows = []
    if not data or not data.get("report") or not data["report"].get("ReportData"):
        return rows
    # One lookup per parse, not per row. Resolves USERID → team label via admin chain.
    uid_to_team = get_userid_to_team_map()
    for group in data["report"]["ReportData"]:
        if not group.get("Records") or not group["Records"].get("Data"):
            continue
        for row in group["Records"]["Data"]:
            hours = float(row.get("HOURS", 0))
            if hours <= 0:
                continue
            userid = str(row.get("USERID", ""))
            date_raw = (
                row.get("WORKDATE")
                or row.get("DATE")
                or row.get("TIMESHEETDATE")
                or row.get("DATESHORT")
                or ""
            )
            # Admin-hierarchy takes precedence; legacy DEPARTMENT/GROUPNAME as fallback.
            team = (
                uid_to_team.get(userid)
                or row.get("DEPARTMENT")
                or row.get("GROUPNAME")
                or ""
            )
            # LASTCHANGEDATE is the only upstream field that carries real
            # HH:MM:SS precision (verified via /api/debug/upstream-time-fields).
            # We store the parsed datetime as a naive ISO string in IST since
            # that's where Timesheets.com data originates.
            last_changed_at = _parse_change_timestamp(row.get("LASTCHANGEDATE", ""))
            rows.append({
                "userId":         userid,
                "name":           row.get("FULLNAME", "Unknown"),
                "hours":          hours,
                "billable":       str(row.get("BILLABLE", "0")) == "1",
                "customer":       row.get("CUSTOMERNAME", ""),
                "project":        row.get("PROJECTNAME", ""),
                # Upstream service-item code, e.g. "000_OS_Admin", "888_OS_REVIEW".
                # Surfaced by the per-client Projects breakdown so TLs can see
                # what kind of work each entry represents (admin vs review vs
                # client work) at a glance.
                "accountCode":    row.get("ACCOUNTCODENAME", ""),
                "desc":           row.get("WORKDESCRIPTION", ""),
                "team":           team,
                "date":           _normalize_date(date_raw),
                "lastChangedAt":  last_changed_at,
            })
    return rows


_IST = ZoneInfo("Asia/Kolkata")
ACTIVE_WINDOW_MINUTES = 90


def _now_ist_naive() -> datetime:
    """Current time in Asia/Kolkata as a naive datetime, matching the naive
    ISO strings stored in row['lastChangedAt']."""
    return datetime.now(_IST).replace(tzinfo=None)


def _is_active_now(last_changed_iso: str) -> bool:
    """True iff the (naive-IST) ISO timestamp is within ACTIVE_WINDOW_MINUTES
    of current IST time."""
    if not last_changed_iso:
        return False
    try:
        then = datetime.fromisoformat(last_changed_iso)
    except (ValueError, TypeError):
        return False
    diff = (_now_ist_naive() - then).total_seconds() / 60
    return 0 <= diff <= ACTIVE_WINDOW_MINUTES


def _parse_change_timestamp(raw) -> str:
    """Parse a Timesheets.com LASTCHANGEDATE value into a naive ISO string.

    Upstream format observed: 'May, 08 2026 12:43:23'. Returns '' if blank
    or unparseable. The returned string omits the timezone suffix — callers
    treat it as Asia/Kolkata-local (where Timesheets.com data originates).
    """
    s = ("" if raw is None else str(raw)).strip()
    if not s:
        return ""
    for fmt in (
        "%b, %d %Y %H:%M:%S",
        "%b %d, %Y %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%y %H:%M:%S",
    ):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    return ""


def iter_rows(data) -> list[dict]:
    return parse_rows(data)


# ── Team membership / department mapping ─────────────────────────
# Display roster (TL marked "(TL)") — chatbot context strings, and the emergency
# fallback for the display roster. Regenerated from live data on 2026-09-28.
FALLBACK_TEAM_MEMBERS: dict[str, list[str]] = {
    "team_a": ["Kokila Ramachandran (TL)"],
    "team_b": [
        "Buelaangel T (TL)",
        "Ivanjalin Sofia Irudhayaraj",
        "Pavithra Srinivasan",
        "Varshini Natarajan",
    ],
    "team_c": [
        "Grace God's (TL)",
        "Jeevtha Santhira",
        "Keerthana Loganathan",
        "Mahalakshmi Thiruthanidiraviam",
    ],
    "team_d": [
        "Chandralekha Vijay Anand (TL)",
        "Abirami Radha",
        "Keethika Prakash",
        "Krithiga Dhandapani",
        "Sandhiya Jothi",
        "Sirisha Mallireddy",
        "Swetha Sagada",
        "Yamini Sathishkumar",
    ],
    "team_e": ["Shaalini Selvam (TL)", "Preethi Vkumar"],
    "team_f": ["Inbamozhi Nithyanandham (TL)", "Jeevitha Elumalai", "Sarika Mani", "Sharumathi Jawahar"],
    "team_t": [
        "Pragathi Selvaraj (TL)",
        "Akshaya Manojkumar",
        "Dharani Parthiban",
        "Fathima Saleem",
        "Prithvi Balu",
        "Reshma Hameeth",
        "Shiyamala Saravanan",
        "Swetha Subramaniyan",
    ],
    "team_g": [
        "Hema Narashiman (TL)",
        "Amala Bharathi Bernard",
        "Indra Vijayababu",
        "Nidishablessy Biju",
        "Pechiammal Selvam",
        "Uma Maheshwari Elumalai",
    ],
    "team_h": ["Deepali Vimalchand Jain (TL)", "Madumitha Loganadin", "Yashika Bhaskar"],
    "team_i": ["Krishna Narayanan (TL)", "Jayashree Boopathy"],
    "team_j": [
        "Logeshwari Balaji (TL)",
        "Dhanalakshmi Rukmangathan",
        "Monikaa Balaji",
        "Nisha Manikandan",
        "Sindhu Selvaraj",
    ],
    "team_k": [
        "Karthika Rajasekaran (TL)",
        "Abinaya Sureshbabu",
        "Janipriya Saravanan",
        "Kalpithaa Janarthanan",
        "Keerthana Sathiyaseelan",
        "Rohitha Pacharu",
    ],
    "team_l": ["Nasreen Fayashussain (TL)", "Afrin Begum", "Razia Hussain", "Swathi Yogeswaran"],
    "team_m": ["Pavithira Vinayaga Moorthy (TL)", "Bhuvaneswari Balaji", "Reshma Lakshmanaboopathi"],
    "team_n": ["Vinodhini Balaji (TL)", "Saniya Fathima", "Shivani Mohan", "Snega Murali"],
}

# ACTIVE display roster — replaced for ALL teams by _apply_dynamic_roster().
TEAM_MEMBERS: dict[str, list[str]] = {k: list(v) for k, v in FALLBACK_TEAM_MEMBERS.items()}

TEAM_DEPT_MAP: dict[str, str] = {
    "team_a": "Team A", "team_b": "Team B", "team_c": "Team C",
    "team_d": "Team D", "team_e": "Team E", "team_f": "Team F",
    "team_g": "Team G", "team_h": "Team H", "team_i": "Team I",
    "team_j": "Team J", "team_k": "Team K", "team_l": "Team L",
    "team_n": "Team N", "team_t": "Team T",
}


# ── Dynamic team discovery from timesheet user hierarchy ─────────
# Each user has ADMINUSERID pointing at their manager. For each team letter
# (A..N, T) we look up the lead by first-name in the live user list, then take
# their direct reports as the team roster.
USERS_CACHE: dict = {"data": None, "at": None, "last_error": None}
USERS_TTL_SECS = 3600  # 1 hour — users change rarely

TEAMS_CACHE: dict = {"data": None, "at": None}
TEAMS_TTL_SECS = 600  # 10 minutes


def _fetch_users_raw():
    """Cached /users fetch — uses the shared USERS_CACHE."""
    users = _get_users_cached()
    if users is None:
        raise RuntimeError("users fetch failed")
    return users


def _normalize_name(s: str) -> str:
    return (s or "").lower().replace(" ", "").replace("'", "")


def _find_lead(users: list[dict], lead_name: str) -> dict | None:
    """Find a user matching the given lead name. Strict-first matching:
       1) FIRSTNAME exact, 2) FIRSTNAME starts-with target,
       3) FULLNAME contains target. Never lets target be a prefix of FIRSTNAME
       (avoids 'Deepali' matching 'Deepa')."""
    target = _normalize_name(lead_name)
    if not target:
        return None
    for u in users:
        if _normalize_name(u.get("FIRSTNAME", "")) == target:
            return u
    for u in users:
        fn = _normalize_name(u.get("FIRSTNAME", ""))
        if fn and fn.startswith(target):
            return u
    for u in users:
        if target in _normalize_name(u.get("FULLNAME", "")):
            return u
    return None


def discover_teams() -> list[dict]:
    """Resolve the hardcoded letter→lead map against live timesheet users.

    For each TEAM_LETTER_MAP entry, find the lead user and collect every user
    whose ADMINUSERID points to that lead. Returns teams in TEAM_ORDER.
    """
    now = datetime.now()
    if TEAMS_CACHE["data"] is not None and TEAMS_CACHE["at"] \
            and (now - TEAMS_CACHE["at"]).total_seconds() < TEAMS_TTL_SECS:
        return TEAMS_CACHE["data"]

    try:
        users = _fetch_users_raw()
    except Exception as e:
        print(f"[discover_teams] users fetch failed: {e}")
        return []

    teams: list[dict] = []
    for team_id in TEAM_ORDER:
        cfg = TEAM_LETTER_MAP[team_id]
        lead = _find_lead(users, cfg["leadName"])
        if not lead:
            # Lead not found in live users — include team with empty roster so UI
            # still shows the card; filtering will produce 0 rows (honest failure).
            print(f"[discover_teams] WARN lead '{cfg['leadName']}' not found for {team_id}")
            teams.append({
                "id":            team_id,
                "label":         cfg["label"],
                "leadName":      cfg["leadName"],
                "leadFullName":  cfg["leadName"],
                "leadUserId":    None,
                "memberUserIds": [],
                "memberNames":   [],
                "memberCount":   0,
                "sheetId":       cfg["sheetId"],
                "gid":           cfg["gid"],
                "missingLead":   True,
            })
            continue
        lead_id = str(lead["USERID"])
        lead_full = lead.get("FULLNAME", cfg["leadName"])
        members = [u for u in users if str(u.get("ADMINUSERID") or "") == lead_id]
        # Include the lead in member set so the lead's own hours count toward the team
        member_users = [lead] + members
        teams.append({
            "id":            team_id,
            "label":         cfg["label"],
            "leadName":      cfg["leadName"],
            "leadFullName":  lead_full,
            "leadUserId":    lead_id,
            "memberUserIds": [str(u["USERID"]) for u in member_users],
            "memberNames":   [u.get("FULLNAME", "") for u in member_users],
            "memberCount":   len(member_users),
            "sheetId":       cfg["sheetId"],
            "gid":           cfg["gid"],
            "missingLead":   False,
        })

    TEAMS_CACHE["data"] = teams
    TEAMS_CACHE["at"]   = now
    return teams


def _teams_index() -> dict[str, dict]:
    """team_id → team dict, cached."""
    return {t["id"]: t for t in discover_teams()}


def rows_for_team(rows: list, team_id: str) -> tuple[list, str, dict | None]:
    """Per-team filter. STRICT — never falls back to "all rows".

    Returns (matched_rows, status, team_meta).
    status:
      - "userid":  filtered strictly by discovered USERID roster (real teams)
      - "unknown_team": team_id wasn't found in discovered teams → returns []
    """
    teams = _teams_index()
    team = teams.get(team_id)
    if not team:
        return [], "unknown_team", None
    member_ids = set(team.get("memberUserIds", []))
    matched = [r for r in rows if r.get("userId") in member_ids]
    return matched, "userid", team


# ── Report builders ───────────────────────────────────────────────
def build_team_report(rows: list, period_label: str, eod_rows: list) -> dict:
    orgs: dict = {}
    for r in rows:
        org = r["customer"] or "Internal"
        if org not in orgs:
            orgs[org] = {"committed": 0.0, "billable": 0.0, "nonBillable": 0.0}
        orgs[org]["committed"]  += r["hours"]
        if r["billable"]:
            orgs[org]["billable"] += r["hours"]
        else:
            orgs[org]["nonBillable"] += r["hours"]

    org_list = [
        {
            "org":        k,
            "committed":  round(v["committed"],  2),
            "billable":   round(v["billable"],   2),
            "nonBillable":round(v["nonBillable"],2),
        }
        for k, v in orgs.items()
    ]

    total_committed = sum(o["committed"]   for o in org_list)
    total_billable  = sum(o["billable"]    for o in org_list)
    total_non       = sum(o["nonBillable"] for o in org_list)
    overall_eff     = round(total_billable / total_committed * 100, 1) if total_committed > 0 else 0

    return {
        "period": period_label,
        "summary": {
            "totalCommitted":    round(total_committed, 2),
            "totalBillable":     round(total_billable,  2),
            "totalNonBillable":  round(total_non,       2),
            "overallEfficiency": overall_eff,
        },
        "organizations": org_list,
        "trend": eod_rows[-10:] if eod_rows else [],
    }


def build_client_report(rows: list, client_name: str, period_label: str) -> dict:
    is_client = client_customer_matcher(client_name)
    # Match on the CUSTOMER field ONLY (never the free-text desc) and drop
    # internal/S&N rows. Matching desc pulled in hours logged to "S&N" whose
    # description merely mentioned the client (e.g. Reshma's Core 4 work booked
    # to S&N showed up as Core 4 non-billable). Customer is the source of truth.
    client_rows = [
        r for r in rows
        if is_client(r["customer"]) and not is_internal_customer(r["customer"])
    ]

    # Deliberately NO team filter: the Client view counts every preparer who
    # logged time on this client, whatever their team, so its billable /
    # non-billable totals reconcile with Timesheets. (The Team view is the
    # strictly-isolated one — see _team_response.)
    staff: dict = {}
    first_row: dict = {}
    for r in client_rows:
        n = r["name"]
        first_row.setdefault(n, r)
        if n not in staff:
            staff[n] = {"billable": 0.0, "nonBillable": 0.0, "committed": 0.0, "notes": []}
        staff[n]["committed"] += r["hours"]
        if r["billable"]:
            staff[n]["billable"] += r["hours"]
        else:
            staff[n]["nonBillable"] += r["hours"]
        # collect up to 3 unique work notes, capped at 80 chars each
        note = r.get("desc", "").strip()
        if note and len(staff[n]["notes"]) < 3:
            trimmed = note[:80]
            if trimmed not in staff[n]["notes"]:
                staff[n]["notes"].append(trimmed)

    staff_list = [
        {
            "staff":       k,
            "committed":   round(v["committed"],   2),
            "billable":    round(v["billable"],    2),
            "nonBillable": round(v["nonBillable"], 2),
            "notes":       v["notes"],
        }
        for k, v in staff.items()
    ]

    total_committed = sum(s["committed"]   for s in staff_list)
    total_billable  = sum(s["billable"]    for s in staff_list)
    total_non       = sum(s["nonBillable"] for s in staff_list)
    overall_eff     = round(total_billable / total_committed * 100, 1) if total_committed > 0 else 0

    # Same people with their team, for context only (never a filter).
    preparers = []
    for s_ in sorted(staff_list, key=lambda x: -(x["billable"] + x["nonBillable"])):
        tid = assign_row_to_team(first_row[s_["staff"]])
        current = bool(tid) and staff_in_team(s_["staff"], TEAM_ROSTERS.get(tid) or [])
        preparers.append({
            "name":        s_["staff"],
            "team":        tid or "",
            "teamLabel":   (TEAM_LETTER_MAP.get(tid, {}).get("label", "") if tid else "")
                           + ("" if current or not tid else " (former)"),
            "billable":    s_["billable"],
            "nonBillable": s_["nonBillable"],
            "total":       round(s_["billable"] + s_["nonBillable"], 2),
        })

    return {
        "period": period_label,
        "summary": {
            "totalCommitted":    round(total_committed, 2),
            "totalBillable":     round(total_billable,  2),
            "totalNonBillable":  round(total_non,       2),
            "overallEfficiency": overall_eff,
        },
        "staff": staff_list,
        "preparers": preparers,
        "totalBillable":    round(total_billable, 2),
        "totalNonBillable": round(total_non, 2),
        "totalHours":       round(total_billable + total_non, 2),
        "note": "Includes all preparers regardless of team assignment",
    }


# ── Endpoints ─────────────────────────────────────────────────────

@app.get("/api/teams")
def list_teams(request: Request):
    """Configured teams in canonical order for the Home page.

    Non-admins get only their own team, so the Home grid and the admin team
    switcher have nothing else to offer. This is defence in depth — the
    per-team endpoints are scoped independently in require_auth.
    """
    teams = discover_teams()
    user = getattr(request.state, "user", None)
    if user and user.get("role") != "admin":
        allowed = set(_user_teams(user))
        teams = [t for t in teams if t["id"] in allowed]
    out = []
    for t in teams:
        # Roster is the single source of truth for member counts (TL included,
        # always the first keyword). "Executives" = preparers only = members − TL,
        # so a team card reads "1 Team Lead • N Executives" where N = members − 1.
        # Fall back to the Zoho hierarchy count for teams with no roster.
        roster_count = len(TEAM_ROSTERS.get(t["id"], []))
        member_count = roster_count if roster_count else t.get("memberCount", 0)
        lead_count = 1 if (t.get("leadUserId") or roster_count) else 0
        exec_count = max(member_count - lead_count, 0)
        st = TEAM_STATUS.get(t["id"])
        if st:
            # Card only: no lead, no members until the team has members again.
            out.append({
                "id": t["id"], "label": t["label"], "leadName": None, "leadFullName": None,
                "memberCount": 0, "leadCount": 0, "execCount": 0, "executiveCount": 0,
                "tlCount": 0, "hasSheet": bool(t.get("sheetId")), "missingLead": False,
                "teamStatus": st.get("status", "hold"),
                "statusLabel": st.get("label", "HOLD"),
                "statusReason": st.get("reason", ""),
                "statusSince": st.get("since"),
            })
            continue
        out.append({
            "id":           t["id"],
            "label":        t["label"],
            "leadName":     t.get("leadName"),
            "leadFullName": t.get("leadFullName"),
            "memberCount":  member_count,
            "leadCount":    lead_count,
            "execCount":    exec_count,
            "executiveCount": exec_count,
            "tlCount":      lead_count,
            "hasSheet":     bool(t.get("sheetId")),
            "missingLead":  t.get("missingLead", False),
        })
    return {"teams": out, "count": len(out)}


@app.get("/api/team-clients")
def team_clients():
    """Team → client mapping, for the Slack Home tab's cascading dropdowns.

    Reads the existing TEAM_LETTER_MAP + BOD_EOD_TAB_GIDS so the Slack bot
    never keeps its own copy of the roster. Teams come back in TEAM_ORDER,
    clients A-Z, with each team's TEAM_HIDDEN_CLIENTS filtered out.
    """
    out = []
    for team_id in TEAM_ORDER:
        cfg = TEAM_LETTER_MAP.get(team_id) or {}
        names = [
            name
            for name in (BOD_EOD_TAB_GIDS.get(team_id) or {})
            if not is_hidden_client_for_team(team_id, name)
        ]
        out.append({
            "id":       team_id,
            "label":    cfg.get("label") or team_id,
            "leadName": cfg.get("leadName") or "",
            "clients":  sorted(names),
        })
    return {
        "teams":       out,
        "count":       len(out),
        "clientCount": sum(len(t["clients"]) for t in out),
    }


_SHARED_HOURS_TTL = 300
_shared_hours_cache: dict = {"at": None, "map": {}}


def _teams_working_on_shared_clients() -> dict[str, set[str]]:
    """{canonical shared client -> {team_id, ...}} for the current period.

    SHARED_CLIENTS are unowned, so they render on every team that logs them —
    but they were also being offered to teams that log NONE (Team D was shown
    PREFLIGHT despite zero hours on it). The org table already behaves this way
    because it is built from rows; this brings the picker in line.
    """
    now = datetime.now()
    at = _shared_hours_cache["at"]
    if at and (now - at).total_seconds() < _SHARED_HOURS_TTL:
        return _shared_hours_cache["map"]
    out: dict[str, set[str]] = {}
    try:
        start, end, _ = date_range_for_period("monthly")
        for r in get_cached_rows(start, end):
            if float(r.get("hours") or 0) <= 0:
                continue
            canonical = resolve_shared_client((r.get("customer") or "").strip())
            if not canonical:
                continue
            tid = assign_row_to_team(r)
            if tid:
                out.setdefault(canonical, set()).add(tid)
    except Exception as e:
        print(f"[shared-clients] hours lookup failed, showing to all teams: {e}")
        return {}
    _shared_hours_cache["at"] = now
    _shared_hours_cache["map"] = out
    return out


def _accessible_client_entries(user: dict | None) -> list[dict]:
    """Clients this user may open, from CONFIGURED TEAM_CLIENTS (not activity).

    Deliberately not derived from logged hours: /api/active-clients only covers
    the last 30 days, so Team M's genuinely-quiet clients (MC Tax, SDC Group,
    Helvetica, Shane Butler, SYB-Sibylline ...) would be missing from the
    picker even though they are permanent clients.

    Admins get every team's clients; everyone else gets their own team's plus
    SHARED_CLIENTS. Deduped on the normalized name so a client configured under
    two spellings shows once.
    """
    role = (user or {}).get("role")
    my_teams = _user_teams(user)
    out: dict[str, dict] = {}

    def add(name: str, team_id: str | None, shared: bool = False):
        if not name:
            return
        key = _normalize_for_match(name)
        if not key or key in out:
            return
        out[key] = {
            "name": name,
            "team": team_id,
            "teamLabel": (TEAM_LETTER_MAP.get(team_id) or {}).get("label") if team_id else None,
            "shared": shared,
        }

    if user is None or role == "admin":
        for tid in TEAM_ORDER:
            for entry in (TEAM_CLIENTS.get(tid) or []):
                # Admins see every client, but not a duplicate of one that is
                # suppressed on the team that merely helped out.
                if is_hidden_client_for_team(tid, entry.get("name") or ""):
                    continue
                add(entry.get("name"), tid)
    else:
        for team in my_teams:
            for entry in (TEAM_CLIENTS.get(team) or []):
                if is_hidden_client_for_team(team, entry.get("name") or ""):
                    continue
                add(entry.get("name"), team)

    # Shared/unowned clients, but only for teams that actually work on them.
    # Admins still see every shared client. On a lookup failure the map is empty
    # and we fall back to showing them (fail open on visibility, not on access —
    # _client_visible_to_team still governs whether the page opens).
    working = _teams_working_on_shared_clients()
    for canonical in SHARED_CLIENTS:
        if user is None or role == "admin" or not working:
            add(canonical, None, shared=True)
        elif any(t in working.get(canonical, set()) for t in my_teams):
            add(canonical, None, shared=True)

    return sorted(out.values(), key=lambda c: (c["name"] or "").lower())


@app.get("/api/clients/accessible")
async def clients_accessible(request: Request):
    """Client picker source, scoped to the caller."""
    user = getattr(request.state, "user", None)
    entries = _accessible_client_entries(user)
    return {
        "clients": entries,
        "count": len(entries),
        "scope": "all" if (user is None or user.get("role") == "admin") else (user or {}).get("team"),
        "isAdmin": user is None or user.get("role") == "admin",
    }


@app.get("/api/active-clients")
async def active_clients(request: Request):
    user = getattr(request.state, "user", None)
    cached = cache_get("active_clients")
    if cached:
        return _scope_active_clients(cached, user)
    today = datetime.now()
    start = (today - timedelta(days=30)).strftime("%Y-%m-%d")
    end   = today.strftime("%Y-%m-%d")
    rows  = await asyncio.to_thread(get_cached_rows, start, end)
    client_hours: dict = {}
    for r in rows:
        c = r["customer"]
        if not c or c.strip() in ("", "N/A"):
            continue
        client_hours[c] = client_hours.get(c, 0) + r["hours"]
    clients = [
        {"name": name, "totalHours": round(hours, 2)}
        for name, hours in sorted(client_hours.items(), key=lambda x: -x[1])
    ]
    result = {"clients": clients, "count": len(clients)}
    # Cache the UNFILTERED list, then scope per request. Caching a filtered view
    # would let whoever warmed the cache first decide what everyone else sees.
    cache_set("active_clients", result)
    return _scope_active_clients(result, user)


def _scope_active_clients(result: dict, user: dict | None) -> dict:
    """Narrow the activity list to what `user` may open."""
    if user is None or user.get("role") == "admin":
        return result
    kept = [c for c in (result.get("clients") or [])
            if _client_visible_to_any(c.get("name") or "", user)]
    return {"clients": kept, "count": len(kept), "scope": user.get("team")}


async def _team_response(
    team_id: str,
    period: str,
    *,
    custom_window: tuple[str, str, str] | None = None,
):
    """Build a complete team response. Filter by staff roster (name keywords).
    If no roster is configured, return needsRosterSetup=True without scanning.
    EOD sheet + timesheet rows are fetched in parallel.

    custom_window=(start, end, label) overrides date_range_for_period — used
    by the /api/team/{id}/custom endpoint. In that mode period is "custom"
    and targets scale to the working days in the range.
    """
    t_total = time.perf_counter()
    cfg = TEAM_LETTER_MAP.get(team_id)
    if not cfg:
        return {"error": "Team not found", "teamId": team_id}
    if team_id in TEAM_STATUS:
        label = custom_window[2] if custom_window else date_range_for_period(period)[2]
        return _team_status_response(team_id, cfg, label, TEAM_STATUS[team_id])

    roster    = TEAM_ROSTERS.get(team_id, [])
    admin_id  = TEAM_ADMIN_MAP.get(team_id)
    sheet_id  = cfg.get("sheetId")
    sheet_gid = cfg.get("gid")
    if custom_window:
        start, end, label = custom_window
        full_start, full_end = start, end
    else:
        start, end, label = date_range_for_period(period)
        full_start, full_end = full_period_range_for_period(period)
    today_iso = datetime.now().strftime("%Y-%m-%d")
    team_label = cfg.get("label", team_id)
    # A team is "configured" if it has either a manual roster OR an admin-hierarchy entry.
    is_configured = bool(roster) or bool(admin_id)

    async def _eod_task():
        eod_rows: list = []
        eod_error: str | None = None
        eod_committed = 0.0
        if sheet_id:
            try:
                eod_rows = await asyncio.to_thread(get_eod_data, sheet_id, None, sheet_gid)
                eod_committed = await asyncio.to_thread(get_committed_from_eod, sheet_id, start, end, sheet_gid)
            except EodSheetError as e:
                eod_error = e.reason
            except Exception as e:
                eod_error = f"EOD fetch failed: {e}"
        else:
            eod_error = "EOD source not configured for this team."
        return eod_rows, eod_error, eod_committed

    # ── Not configured at all: skip the timesheet scan, only fetch EOD ────────
    if not is_configured:
        eod_rows, eod_error, eod_committed = await _eod_task()

        print(f"[_team_response] team={team_id} period={period} needsRosterSetup=True ({time.perf_counter()-t_total:.2f}s)")
        return {
            "team":             cfg.get("label", team_id),
            "teamId":           team_id,
            "teamLabel":        cfg.get("label", team_id),
            "lead":             cfg.get("leadName", ""),
            "leadName":         cfg.get("leadName", ""),
            "period":           label,
            "rosterCount":      0,
            "totalRows":        0,
            "matchedRows":      0,
            "needsRosterSetup": True,
            "unconfigured":     True,
            "message":          "Team Roster Not Configured",
            "detectUrl":        f"/api/team/{team_id}/detect-roster",
            "staffFound":       [],
            "clients":          [],
            "organizations":    [],
            "summary": {
                "totalCommitted":    round(eod_committed, 2),
                "totalBillable":     0,
                "totalNonBillable":  0,
                "overallEfficiency": 0,
                "totalDelays":       sum(int(e.get("delays") or 0) for e in eod_rows),
            },
            "eod":         eod_rows,
            "eodError":    eod_error,
            "lastUpdated": datetime.now().strftime("%Y-%m-%d %H:%M IST"),
            "filter": {
                "teamId":      team_id,
                "label":       cfg.get("label"),
                "leadName":    cfg.get("leadName", ""),
                "rosterCount": 0,
                "memberCount": 0,
                "rowsIn":      0,
                "rowsAfter":   0,
                "hasSheet":    bool(sheet_id),
                "eodRows":     len(eod_rows),
                "eodError":    eod_error,
                "status":      "no_roster",
                "unfiltered":  True,
            },
        }

    # ── Roster configured: fetch rows AND EOD in parallel ─────────
    rows_task = asyncio.create_task(get_cached_rows_async(start, end))
    eod_task  = asyncio.create_task(_eod_task())
    rows, (eod_rows, eod_error, eod_committed) = await asyncio.gather(rows_task, eod_task)
    fetch_failed = not rows and len(rows) == 0
    # Distinguish a real empty period from an upstream failure: only flag failure
    # if the rows cache is also empty (i.e. the latest fetch returned None).
    cache_entry = _rows_cache.get(f"{start}_{end}")
    fetch_failed = cache_entry is None
    if fetch_failed:
        print(f"[_team_response] team={team_id} FETCH FAILED — returning fetchError=True (not cached)")

    # ── Authoritative aggregation against TEAM_CLIENTS[team_id] ───
    # Seed every configured client with zero so they always appear in the table
    # (even if no time logged yet). Unmatched rows fall into "Internal / Other".
    team_client_cfg = TEAM_CLIENTS.get(team_id) or []
    orgs: dict = {}
    for cfg_entry in team_client_cfg:
        orgs[cfg_entry["name"]] = {
            "billable":    0.0,
            "nonBillable": 0.0,
            "staff":       set(),
            "estHrs":      cfg_entry.get("estHrs", 0),
            "billing":     cfg_entry.get("billing"),
            "tz":          cfg_entry.get("tz", ""),
            "meeting":     cfg_entry.get("meeting", "No scheduled meeting"),
            "tsMatch":     list(cfg_entry.get("tsMatch") or []),
            "matchedCustomers": set(),
            "rowsMatched": 0,
            "isConfig":    True,
            "entries":     [],
        }
    orgs["Internal / Other"] = {
        "billable":    0.0,
        "nonBillable": 0.0,
        "staff":       set(),
        "estHrs":      0,
        "tz":          "",
        "meeting":     "",
        "tsMatch":     [],
        "matchedCustomers": set(),
        "rowsMatched": 0,
        "isConfig":    False,
        "entries":     [],
    }

    total_rows = 0
    matched_rows = 0
    staff_names_found: set = set()

    # Internal-category hour totals tracked at row-time (Penny 2026-06-15).
    # Can't be derived from the "Internal / Other" org bucket later because
    # that bucket also catches UNMAPPED client customers — only the rows
    # that hit is_internal_code() are true internal work.
    total_internal_b  = 0.0
    total_internal_nb = 0.0

    # CLIENT-BASED TEAM VIEW (user decisions 2026-09-29):
    #   * Only the team's CONFIGURED clients appear (plus SHARED_CLIENTS and
    #     internal time) — never another team's client, never an ad-hoc row.
    #   * A configured client's row counts EVERY preparer's hours on it, so it
    #     reconciles with Timesheets (Kokila's SoCo hours show on Team F).
    #   * Each time entry is credited to exactly ONE team, so clients configured
    #     on two teams (Neve C+T, Tim Thompson N+T, Officeheads L+T, ...) are
    #     never double counted: the preparer's own team if that team has the
    #     client configured, otherwise the client's owning team
    #     (find_team_for_client).
    #   * Internal time and shared clients count only for the team's own
    #     current members; former members count only via the owner rule.
    # The Team Members table (leaderboard endpoint) is separate and unchanged.
    excluded_other_client_hours = 0.0      # members' hours on other teams' clients
    excluded_other_clients: set = set()
    included_rows: list[dict] = []         # rows this view counts — also feeds the trend
    member_team_cache: dict[str, str | None] = {}
    credit_cache: dict[tuple, str | None] = {}

    def _member_team(row: dict, fullname: str) -> str | None:
        """The preparer's CURRENT team (former members → None)."""
        if fullname not in member_team_cache:
            t = assign_row_to_team(row)
            if t and not staff_in_team(fullname, TEAM_ROSTERS.get(t) or []):
                t = None
            member_team_cache[fullname] = t
        return member_team_cache[fullname]

    def _credit_team(mt: str | None, customer: str) -> str | None:
        """Which single team's view counts this client row."""
        key = (mt, customer)
        if key not in credit_cache:
            credit = None
            if mt and not is_hidden_client_for_team(mt, customer) and (
                    _resolve_client_for_team(mt, customer)
                    or is_override_client_for_team(mt, customer)):
                credit = mt
            else:
                owner = find_team_for_client(customer)
                if owner and not is_hidden_client_for_team(owner, customer):
                    credit = owner
            credit_cache[key] = credit
        return credit_cache[key]

    for row in rows:
        h = float(row.get("hours", 0))
        if h <= 0:
            continue
        total_rows += 1

        fullname = (row.get("name") or "").strip()
        billable = bool(row.get("billable"))
        customer = (row.get("customer") or "").strip()
        desc     = (row.get("desc") or "").strip()

        # Churned/inactive clients (e.g. BKP Repair) never count.
        if is_inactive_client(customer):
            continue

        mt = _member_team(row, fullname)
        is_member = mt == team_id

        if is_internal_code(customer):
            # The team's own non-client time (SNMP / breaks / admin / training).
            if not is_member:
                continue
            bucket = orgs["Internal / Other"]
            resolved = None
            if billable:
                total_internal_b  += h
            else:
                total_internal_nb += h
        else:
            shared = resolve_shared_client(customer)
            if shared:
                # Unowned (PREFLIGHT): shown on each team for its own members,
                # except teams in SHARED_CLIENT_TEAM_BLOCKS.
                if not is_member:
                    continue
                if shared_client_blocked(shared, team_id):
                    # Counted in the excluded total but not named: a blocked
                    # client must not appear anywhere on this team's view.
                    excluded_other_client_hours += h
                    continue
                resolved = shared
            else:
                if _credit_team(mt, customer) != team_id:
                    if is_member:
                        excluded_other_client_hours += h
                        excluded_other_clients.add(customer)
                    continue
                resolved = (_resolve_client_for_team(team_id, customer, desc)
                            or (customer if is_override_client_for_team(team_id, customer) else None))
                if not resolved:
                    continue
            if resolved not in orgs:
                # Only a shared client or an override pin reaches here.
                orgs[resolved] = {
                    "billable": 0.0, "nonBillable": 0.0, "staff": set(),
                    "estHrs": 0, "tz": "", "meeting": "No scheduled meeting",
                    "tsMatch": [], "matchedCustomers": set(), "rowsMatched": 0,
                    "isConfig": False, "entries": [],
                }
            bucket = orgs[resolved]

        included_rows.append(row)
        matched_rows += 1
        if is_member:
            staff_names_found.add(fullname)
        else:
            bucket.setdefault("crossTeam", {})
            c = bucket["crossTeam"].setdefault(fullname, {"team": mt, "hours": 0.0})
            c["hours"] += h
        if billable:
            bucket["billable"] += h
        else:
            bucket["nonBillable"] += h
        bucket["staff"].add(fullname)
        bucket["rowsMatched"] += 1
        if customer:
            bucket["matchedCustomers"].add(customer)
        # Per-org drill-down rows powering the BarDetailModal — keep the
        # shape uniform with the employee `allEntries` payload so the modal
        # can render either source without per-call wiring.
        bucket["entries"].append({
            "date":        (row.get("date") or "")[:10],
            "employee":    fullname,
            "client":      customer or "",
            "project":     (row.get("project") or "").strip(),
            "accountCode": (row.get("accountCode") or "").strip(),
            "hours":       round(h, 2),
            "billable":    bool(billable),
            "desc":        (row.get("desc") or "").strip(),
        })

    # Per-preparer STAFF-CAPACITY target (8h/day over the whole period).
    # Drives only the team-level totalTarget / targetUtilPct — client committed
    # hours come from _fixed_committed_for_client.
    org_per_preparer_full = (
        _PER_PREPARER_DAILY * _working_days_between(full_start, full_end)
        if period == "custom"
        else _full_committed_for_period(period)
    )
    org_per_preparer = get_employee_committed_hours(
        team_id, period, period_start=full_start, period_end=full_end,
    )
    clients_data = []
    for org_name, h in orgs.items():
        actual = h["billable"] + h["nonBillable"]
        staff_count = len(h["staff"])
        org_member_count = staff_count
        # FIXED committed hours from the PDF's EST Hrs, for the whole month — status
        # compares actual against the full figure (user decision 2026-09-29,
        # superseding the earlier hybrid). Early-month rows read low by design.
        # Hourly / tax-season clients and unconfigured buckets carry estHrs 0 and
        # so have no commitment.
        committed = _fixed_committed_for_client(h.get("estHrs"), period, full_start, full_end)
        committed_source = "config_fixed" if committed else "none"
        # Performance (efficiency / gap / status) is measured against BILLABLE
        # hours only — non-billable time does not count toward a client's
        # committed target. `actual`/`total` still carry billable+non-billable
        # for the stacked bar + "total booked" reference displays.
        billable_h = round(h["billable"], 2)
        util = round(billable_h / committed * 100, 1) if committed > 0 else 0
        gap  = round(billable_h - committed, 2) if committed > 0 else 0.0
        billing = h.get("billing")
        if committed > 0:
            status = target_status_label(util)
        elif billing == "hourly":
            status = "HOURLY"
        elif billing == "tax":
            status = "TAX_SEASON"
        else:
            status = "PLACEHOLDER" if h["isConfig"] else "OTHER"
        clients_data.append({
            "name":        org_name,
            "org":         org_name,
            "committed":   round(committed, 2),   # fixed PDF figure; drives status
            "target":      round(committed, 2),   # same number, named for the UI
            "actual":      round(actual, 2),
            "billable":    round(h["billable"], 2),
            "nonBillable": round(h["nonBillable"], 2),
            "total":       round(actual, 2),
            "efficiency":  util,
            "utilPct":     util,
            "gap":         gap,
            "staffCount":  staff_count,
            "memberCount": org_member_count,
            "perPreparerTarget": org_per_preparer,
            "monthlyEstHrs":     h["estHrs"] or 0,
            "monthlyCommitted":  h["estHrs"] or 0,
            "committedSource":   committed_source,
            "billing":           billing,
            "rowsMatched":     h["rowsMatched"],
            "matchedCustomers": sorted(h["matchedCustomers"]),
            "delays":      0,
            "status":      status,
            "timezone":    h["tz"],
            "meeting":     h["meeting"],
            "isPlaceholder": h["isConfig"] and committed == 0 and actual == 0 and not billing,
            # Needed by the activity-label + keep/sort pass below.
            "isConfig":      bool(h["isConfig"]),
            "isCrossTeam":   bool(h.get("isCrossTeam")),
            # Only the catch-all bucket is "Internal / Other"; dynamically-surfaced
            # unmapped client customers (isConfig=False but real clients) must NOT
            # be hidden by the frontend's isInternalOther filter.
            "isInternalOther": org_name == "Internal / Other",
            # Preparers from other teams (or no current team) whose hours on
            # this client are included in the totals above.
            "crossTeamContributors": [
                f"{n} ({v['team']})" if v["team"] else f"{n} (no current team)"
                for n, v in sorted((h.get("crossTeam") or {}).items(), key=lambda kv: -kv[1]["hours"])
            ],
            "crossTeamHours": round(sum(v["hours"] for v in (h.get("crossTeam") or {}).values()), 2),
            "entries":     h["entries"],  # per-org drill-down rows
        })
        if h["isConfig"] and not _quiet_team_logs.get():
            print(f"[client-match] team={team_id} client={org_name!r} "
                  f"tsMatchTried={h['tsMatch']} "
                  f"customersMatched={sorted(h['matchedCustomers'])} "
                  f"rowsMatched={h['rowsMatched']} hours={round(actual, 1)}")

    # Activity label per client. Every CONFIGURED (permanent) client is kept
    # regardless of hours so a TL sees the full client roster at a glance —
    # previously a configured client with 0 actual AND 0 committed was dropped,
    # which hid 9 of Team M's 15 clients (they carry estHrs=0, so their committed
    # was 0 too, unlike Team G's Manzelli at estHrs=160).
    for c in clients_data:
        if c["isInternalOther"] or c.get("isCrossTeam"):
            c["activityStatus"] = "active"
            c["activityLabel"]  = None
            continue
        actual_h = c.get("actual") or 0
        if actual_h <= 0:
            c["activityStatus"] = "inactive"
            c["activityLabel"]  = "No activity this period"
        elif actual_h < HARDLY_WORKED_THRESHOLD_HOURS:
            c["activityStatus"] = "hardly"
            c["activityLabel"]  = "Hardly"
            c["hardlyThresholdHours"] = HARDLY_WORKED_THRESHOLD_HOURS
        else:
            c["activityStatus"] = "active"
            c["activityLabel"]  = None

    # Sort: active first (hours desc), then "hardly", then no-activity, with
    # Internal / Other and Cross-Team Help last.
    _ACTIVITY_RANK = {"active": 0, "hardly": 1, "inactive": 2}

    def _sort_key(c):
        if c["isInternalOther"] or c.get("isCrossTeam"):
            return (3, 0, -c["actual"])
        return (_ACTIVITY_RANK.get(c.get("activityStatus"), 0), 0, -c["actual"])

    # Only the catch-all buckets are hidden when empty. Configured clients always
    # stay; an UNconfigured ad-hoc bucket only exists because it had hours.
    def _keep_org(c) -> bool:
        if c["isInternalOther"] or c.get("isCrossTeam"):
            return c["actual"] > 0
        if c.get("isConfig"):
            return True
        return (c["actual"] or 0) > 0 or (c["committed"] or 0) > 0
    clients_data = [c for c in clients_data if _keep_org(c)]
    clients_data.sort(key=_sort_key)

    if not _quiet_team_logs.get():
        print(f"[DEBUG] team={team_id} roster={roster} staffFound={sorted(staff_names_found)[:10]}")

    # Subtract Internal-category hours so totalBillable / totalNonBillable
    # reflect ONLY client work (Penny 2026-06-15). The per-org bars in
    # clients_data still carry their unmodified billable / nonBillable so
    # the "Internal / Other" row (when visible to admins) still adds up.
    total_b_all  = sum(c["billable"]    for c in clients_data)
    total_nb_all = sum(c["nonBillable"] for c in clients_data)
    total_internal = round(total_internal_b + total_internal_nb, 2)
    total_b  = round(total_b_all  - total_internal_b,  2)
    total_nb = round(total_nb_all - total_internal_nb, 2)
    total    = round(total_b + total_nb + total_internal, 2)

    # EOD values came from the parallel asyncio.gather above; just count delays.
    total_delays = sum(int(e.get("delays") or 0) for e in eod_rows)
    delays_aging = compute_delays_aging(eod_rows, start, end)

    # Enrich each delaysByDay[i] with the matching delay-question rows from
    # the per-client "{Client} Delays" tab. We attach the questions to the
    # day they were datePosted on. Skipped for the admin-hour fan-out
    # (different code path) — only the team endpoint pays the probe cost.
    try:
        questions = await asyncio.to_thread(_get_team_delay_questions, team_id)
    except Exception as e:
        print(f"[delaysTab] team={team_id} aggregator failed: {e}")
        questions = []
    if questions:
        by_date: dict[str, list[dict]] = {}
        for q in questions:
            dp = (q.get("datePosted") or "")[:10]
            if dp:
                by_date.setdefault(dp, []).append(q)
        for day in delays_aging.get("delaysByDay") or []:
            d_key = (day.get("date") or "")[:10]
            day["delayQuestionsForDay"] = by_date.get(d_key, [])

    # ── Monthly trend from timesheet rows (team-matched) ──────────
    # Always populate this so Chart 1 has data even when no EOD sheet is configured.
    monthly_buckets: dict = {}
    for row in included_rows:   # same strict filter as the client table
        d = (row.get("date") or "")[:10]
        if len(d) < 7:
            continue
        # date strings are mostly YYYY-MM-DD; some upstream returns M/D/YYYY
        if "/" in d:
            parts = d.split("/")
            if len(parts) >= 3:
                yr = parts[2] if len(parts[2]) == 4 else "20" + parts[2][-2:]
                mo = parts[0].zfill(2)
                key = f"{yr}-{mo}"
            else:
                continue
        else:
            key = d[:7]
        h = float(row.get("hours", 0) or 0)
        billable = bool(row.get("billable"))
        b = monthly_buckets.setdefault(key, {"committed": 0.0, "utilized": 0.0})
        b["committed"] += h
        if billable:
            b["utilized"] += h
    monthly_trend = [
        {
            "monthKey":  k,
            "committed": round(v["committed"], 2),
            "utilized":  round(v["utilized"], 2),
        }
        for k, v in sorted(monthly_buckets.items())
    ]

    # Period-aware team-level target. The roster is the AUTHORITATIVE member
    # count (single source of truth) — not the max of logged-staff / Zoho
    # hierarchy / roster, which inflated counts with duplicates and ex-members.
    # Only when a team has no roster configured do we fall back to the hierarchy.
    team_member_count = len(roster) if roster else max(_team_member_count(team_id), 1)
    per_preparer_target      = org_per_preparer        # whole period; computed above
    per_preparer_target_full = org_per_preparer_full   # full period target, for context
    team_target      = round(per_preparer_target      * team_member_count, 2)
    team_target_full = round(per_preparer_target_full * team_member_count, 2)
    target_util_pct = round(total_b / team_target * 100, 1) if team_target > 0 else 0.0
    team_target_status = target_status_label(target_util_pct)
    total_fixed_committed = round(sum(c["committed"] or 0 for c in clients_data), 2)

    # Period-window metadata — drives the "Day 7/22 working" subhead in the
    # dashboard header and the side-by-side working-days line.
    wd_total   = _working_days_between(full_start, full_end)
    wd_elapsed = _working_days_between(full_start, min(today_iso, full_end))

    _elapsed = time.perf_counter() - t_total
    print(f"[_team_response] team={team_id} period={period} "
          f"rosterCount={len(roster)} totalRows={total_rows} matchedRows={matched_rows} "
          f"orgs={len(clients_data)} eodRows={len(eod_rows)} months={len(monthly_trend)} "
          f"members={team_member_count} perPreparer={per_preparer_target} target={team_target} "
          f"utilPct={target_util_pct}% status={team_target_status} ({_elapsed:.2f}s)")
    if _elapsed > 1.0:
        print(f"[PERF] team={team_id}/{period} response took {_elapsed:.2f}s (cold cache)")

    if roster and len(roster) == 1 and matched_rows == 0 and total_rows > 0:
        print(f"[WARN] {team_id} roster has only 1 entry {roster!r} but matched 0 rows. "
              f"This team may need additional preparers added to TEAM_ROSTERS.")

    return {
        "team":             cfg.get("label", team_id),
        "teamId":           team_id,
        "teamLabel":        cfg.get("label", team_id),
        "lead":             cfg.get("leadName", ""),
        "leadName":         cfg.get("leadName", ""),
        "period":           label,
        "rosterCount":      len(roster) if roster else len(staff_names_found),
        "totalRows":        total_rows,
        "matchedRows":      matched_rows,
        "needsRosterSetup": False,
        "fetchError":       fetch_failed,
        # Current roster only — see the former-members note in _build_leaderboard.
        "staffFound":       sorted(n for n in staff_names_found
                                   if not roster or staff_in_team(n, roster))[:20],
        "formerStaffFound": sorted(n for n in staff_names_found
                                   if roster and not staff_in_team(n, roster))[:20],
        "clients":          clients_data,
        "organizations":    [{**c, "org": c["name"]} for c in clients_data],
        # Atlas trainees with no email yet: on the roster, cannot sign in.
        "pendingEmailMembers": _atlas_pending_email_members(team_id),
        "summary": {
            # Sum of the clients' fixed PDF commitments — matches the total row
            # of the client table. The staff-capacity target (members × 8h/day)
            # is reported separately as totalTarget.
            "totalCommitted":        total_fixed_committed,
            "totalCommittedFull":    total_fixed_committed,
            "eodCommitted":          round(eod_committed, 2),
            "totalBillable":         total_b,         # excludes Internal categories
            "totalNonBillable":      total_nb,        # excludes Internal categories
            "totalInternal":         total_internal,  # SNMP / BREAKS / Training / Admin combined
            # Hours this team's members logged on clients that aren't this
            # team's — excluded from this view (see CLIENT-BASED TEAM VIEW above), and
            # counted on those clients' Client views instead.
            "excludedOtherClientHours":   round(excluded_other_client_hours, 2),
            "excludedOtherClients":       sorted(excluded_other_clients),
            "crossTeamHelpHours":         0,
            "crossTeamHelpClients":       0,
            "totalUtilized":         total_b,
            "totalTarget":           team_target,
            "totalTargetFull":       team_target_full,
            "perPreparerTarget":     per_preparer_target,
            "perPreparerTargetFull": per_preparer_target_full,
            "memberCount":           team_member_count,
            "targetUtilPct":         target_util_pct,
            "targetStatus":          team_target_status,
            "overallEfficiency":     target_util_pct,
            "totalDelays":           total_delays,
            # Period-window metadata for the "Day 7/22 working" subhead.
            "periodKey":             period,                # today | weekly | monthly | custom
            "periodStart":           full_start,
            "periodEnd":             full_end,
            "asOf":                  today_iso,
            "workingDaysTotal":      wd_total,
            "workingDaysElapsed":    wd_elapsed,
        },
        "monthlyTrend":       monthly_trend,
        "monthlyTrendSource": "timesheet",
        "matchSource":        "roster" if roster else "admin_hierarchy",
        "adminUserId":        admin_id,
        "eod":              eod_rows,
        "eodError":         eod_error,
        "hasEodSheet":      bool(sheet_id),
        "delaysAgeSummary": delays_aging["delaysAgeSummary"],
        "delaysByDay":      delays_aging["delaysByDay"],
        "lastUpdated": datetime.now().strftime("%Y-%m-%d %H:%M IST"),
        "filter": {
            "teamId":      team_id,
            "label":       cfg.get("label"),
            "leadName":    cfg.get("leadName", ""),
            "rosterCount": len(roster) if roster else len(staff_names_found),
            "memberCount": len(staff_names_found),
            "rowsIn":      total_rows,
            "rowsAfter":   matched_rows,
            "hasSheet":    bool(sheet_id),
            "eodRows":     len(eod_rows),
            "eodError":    eod_error,
            "status":      "userid",
            "matchSource": "roster" if roster else "admin_hierarchy",
            "unfiltered":  False,
        },
    }


# ── Roster endpoints (declared before /{period} so FastAPI doesn't shadow them) ─
@app.get("/api/team/{team_id}/roster")
def get_roster(team_id: str):
    roster = TEAM_ROSTERS.get(team_id, [])
    return {
        "team_id":    team_id,
        "roster":     roster,
        "configured": len(roster) > 0,
    }


@app.post("/api/team/{team_id}/roster")
async def update_roster(team_id: str, request: dict):
    names = request.get("names", [])
    TEAM_ROSTERS[team_id] = names
    for p in ("today", "weekly", "monthly"):
        _team_cache.pop(f"{team_id}_{p}", None)
    return {"team_id": team_id, "roster": names, "updated": True}


@app.get("/api/team/{team_id}/detect-roster")
def detect_roster(team_id: str):
    """Group last-30-days timesheet staff by their DEPARTMENT/GROUPNAME.
    Returns a best_match for the requested team plus every other department so
    the admin can pick manually when auto-match is unreliable."""
    today = datetime.now()
    start = (today - timedelta(days=30)).strftime("%Y-%m-%d")
    end   = today.strftime("%Y-%m-%d")
    rows  = get_cached_rows(start, end)

    # name -> {hours, departments: set}
    staff: dict = {}
    # department -> {name -> hours}
    by_dept: dict = {}

    for row in rows:
        h = float(row.get("hours", 0))
        if h <= 0:
            continue
        name = (row.get("name") or "").strip()
        if not name:
            continue
        dept = (row.get("team") or "").strip()
        entry = staff.setdefault(name, {"hours": 0.0, "departments": set()})
        entry["hours"] += h
        if dept:
            entry["departments"].add(dept)
            d = by_dept.setdefault(dept, {})
            d[name] = d.get(name, 0.0) + h

    def _dept_members(dept_staff: dict) -> list[dict]:
        return [
            {"name": n, "hours": round(h, 1)}
            for n, h in sorted(dept_staff.items(), key=lambda kv: -kv[1])
        ]

    all_departments = [
        {
            "department":   dept,
            "member_count": len(members),
            "total_hours":  round(sum(members.values()), 1),
            "members":      _dept_members(members),
        }
        for dept, members in sorted(by_dept.items(), key=lambda kv: -sum(kv[1].values()))
    ]

    expected = (TEAM_DEPT_MAP.get(team_id) or "").strip().lower()
    letter   = team_id.replace("team_", "").lower()  # e.g. "a"

    best_dept = None
    confidence = "low"
    # 1. exact match (case-insensitive)
    if expected:
        for d in all_departments:
            if d["department"].strip().lower() == expected:
                best_dept = d
                confidence = "high"
                break
    # 2. medium: contains "team <letter>" / starts with letter token
    if best_dept is None and letter:
        contains = f"team {letter}"
        for d in all_departments:
            dl = d["department"].strip().lower()
            if dl == letter or contains in dl or dl.startswith(letter + " ") or dl.endswith(" " + letter):
                best_dept = d
                confidence = "medium"
                break

    best_match = {
        "department": best_dept["department"] if best_dept else "",
        "confidence": confidence,
        "members":    best_dept["members"] if best_dept else [],
    }

    unassigned = [
        {"name": n, "hours": round(s["hours"], 1)}
        for n, s in sorted(staff.items(), key=lambda kv: -kv[1]["hours"])
        if not s["departments"]
    ]

    return {
        "team_id":         team_id,
        "currentRoster":   TEAM_ROSTERS.get(team_id, []),
        "best_match":      best_match,
        "all_departments": all_departments,
        "unassigned":      unassigned,
        "totalStaff":      len(staff),
        "howToFix":        "Copy names into TEAM_ROSTERS[team_id] in backend/main.py, then restart or POST /api/clear-cache.",
    }


# ── Team dashboard pre-warm + background refresh ───────────────────
# A cold team dashboard costs a Timesheets report pull (~15 s, shared by every
# team) plus that team's Google Sheets reads. Rather than let the first user
# after a restart or a cache expiry pay for it, every team's monthly view (the
# default) is built at startup and rebuilt on this interval, well inside
# TEAM_CACHE_SECS, so requests always hit a warm cache.
TEAM_CACHE_REFRESH_SECS = 300
# The shared Timesheets rows are re-pulled at most this often — the report API
# rate-limits (HTTP 420), so not on every refresh tick.
ROWS_REFRESH_AFTER_SECS = 600

# Set during background rebuilds to silence _team_response's per-client debug
# prints, which would otherwise add ~100 log lines every refresh.
_quiet_team_logs: contextvars.ContextVar[bool] = contextvars.ContextVar("quiet_team_logs", default=False)


def _refresh_rows_cache(start: str, end: str) -> None:
    """Re-pull the shared rows for (start, end) once they're older than
    ROWS_REFRESH_AFTER_SECS. A failed pull keeps serving the previous rows."""
    key = f"{start}_{end}"
    entry = _rows_cache.get(key)
    if entry is None:
        # Nothing cached yet (startup): go through get_cached_rows so this joins
        # the warmup's in-flight pull instead of starting a second one.
        get_cached_rows(start, end)
        return
    if (datetime.now() - entry["at"]).total_seconds() < ROWS_REFRESH_AFTER_SECS:
        return
    t0 = time.perf_counter()
    data = fetch_timesheet(start, end)
    if data is None:
        print(f"[cache-refresh] rows {key}: upstream fetch failed — keeping cached rows")
        return
    rows = parse_rows(data)
    _rows_cache[key] = {"rows": rows, "at": datetime.now()}
    print(f"[cache-refresh] rows {key}: {len(rows)} rows in {time.perf_counter()-t0:.1f}s")


async def _rebuild_team_caches(reason: str) -> None:
    """Build every team's monthly response and store it in _team_cache. An entry
    is replaced only by a successful build, so a failed rebuild keeps serving
    the last good data."""
    _quiet_team_logs.set(True)
    t0 = time.perf_counter()
    start, end, _ = date_range_for_period("monthly")
    try:
        await asyncio.to_thread(_refresh_rows_cache, start, end)
    except Exception as e:
        print(f"[cache-refresh] rows refresh failed: {e}")
    ok, failed = 0, []
    for team_id in TEAM_ORDER:
        try:
            result = await _team_response(team_id, "monthly")
            if result.get("fetchError") or result.get("error"):
                failed.append(team_id)
                continue
            _team_cache[f"{team_id}_monthly"] = {"data": result, "at": datetime.now()}
            ok += 1
        except Exception as e:
            failed.append(team_id)
            print(f"[cache-refresh] {team_id}: {type(e).__name__}: {e}")
    print(f"[cache-refresh] {reason}: {ok}/{len(TEAM_ORDER)} team monthly views cached "
          f"in {time.perf_counter()-t0:.1f}s" + (f"; failed: {failed}" if failed else ""))


async def _team_cache_refresh_loop() -> None:
    """Pre-warm on startup, then keep every team's monthly view fresh."""
    await asyncio.sleep(5)   # let _run_warmup_background start the shared rows pull
    print("[prewarm] building every team's monthly dashboard…")
    await _rebuild_team_caches("prewarm")
    while True:
        await asyncio.sleep(TEAM_CACHE_REFRESH_SECS)
        try:
            await _rebuild_team_caches("refresh")
        except Exception as e:
            print(f"[cache-refresh] tick failed: {type(e).__name__}: {e}")


async def _run_warmup_background():
    """Lightweight startup warmup: load users + monthly rows + all EOD sheets in parallel."""
    await asyncio.sleep(2)  # let server bind first
    print("[warmup] starting…")
    t0 = time.perf_counter()
    try:
        start, end, _ = date_range_for_period("monthly")
        rows_task = asyncio.to_thread(get_cached_rows, start, end)
        eod_tasks = []
        for team_id, cfg in TEAM_LETTER_MAP.items():
            sid = cfg.get("sheetId")
            gid = cfg.get("gid")
            if sid:
                eod_tasks.append(asyncio.to_thread(get_eod_data, sid, None, gid))
        await asyncio.gather(rows_task, *eod_tasks, return_exceptions=True)
        print(f"[warmup] done in {time.perf_counter()-t0:.2f}s")
    except Exception as e:
        print(f"[warmup] failed: {e}")


@app.post("/api/warmup")
async def warmup_endpoint():
    """Trigger a synchronous warmup of the rows cache + all EOD sheets."""
    t0 = time.perf_counter()
    start, end, _ = date_range_for_period("monthly")
    rows_task = asyncio.to_thread(get_cached_rows, start, end)
    eod_tasks = []
    for team_id, cfg in TEAM_LETTER_MAP.items():
        sid = cfg.get("sheetId")
        gid = cfg.get("gid")
        if sid:
            eod_tasks.append(asyncio.to_thread(get_eod_data, sid, None, gid))
    results = await asyncio.gather(rows_task, *eod_tasks, return_exceptions=True)
    rows_loaded = isinstance(results[0], list) and len(results[0]) > 0
    eod_ok = sum(1 for r in results[1:] if isinstance(r, list))
    return {
        "rowsLoaded":   rows_loaded,
        "rowsCount":    len(results[0]) if isinstance(results[0], list) else 0,
        "eodSheetsOk":  eod_ok,
        "eodSheets":    len(eod_tasks),
        "tookSeconds":  round(time.perf_counter() - t0, 2),
    }


@app.post("/api/team/{team_id}/set-roster")
async def set_roster(team_id: str, request: dict):
    names = request.get("names", [])
    TEAM_ROSTERS[team_id] = names
    for p in ("today", "weekly", "monthly"):
        _team_cache.pop(f"{team_id}_{p}", None)
    return {"team_id": team_id, "roster": names, "message": "Roster updated, cache cleared"}


@app.get("/api/team/{team_id}/debug")
def debug_team(team_id: str):
    cfg = TEAM_LETTER_MAP.get(team_id)
    start, end, label = get_date_range("monthly")
    rows = get_cached_rows(start, end)

    roster = TEAM_ROSTERS.get(team_id, [])
    team_rows = [r for r in rows if row_belongs_to_team(r, team_id)]
    team_customers: dict = {}
    for row in team_rows:
        c = (row.get("customer") or "").strip()
        h = float(row.get("hours", 0))
        if c and h > 0:
            team_customers[c] = team_customers.get(c, 0) + h

    return {
        "team":             team_id,
        "period":           label,
        "label":            (cfg or {}).get("label"),
        "leadName":         (cfg or {}).get("leadName"),
        "rosterCount":      len(roster),
        "roster":           roster,
        "totalRows":        len(rows),
        "teamRows":         len(team_rows),
        "sheetId":          (cfg or {}).get("sheetId"),
        "sheetGid":         (cfg or {}).get("gid"),
        "topTeamCustomers": sorted(team_customers.items(), key=lambda x: x[1], reverse=True)[:10],
    }


# ── DEBUG: dump raw upstream rows for field discovery ──────────────
def _debug_fetch_raw(start_date: str, end_date: str, group_type: str = "None"):
    """One-off upstream POST with configurable GroupType. Bypasses every cache."""
    users = _get_users_cached()
    if users is None:
        return {"error": "users fetch failed"}
    body_parts = [
        f"StartDate={start_date}",
        f"EndDate={end_date}",
        "AllAccountCodes=1",
        "ReportType=Detailed",
        f"GroupType={group_type}",
        "AllCustomers=1",
        "AllProjects=1",
        "Signed=0,1",
        "Approved=0,1",
        "Billable=0,1",
        "RecordStatus=0,1",
    ]
    body = "&".join(body_parts)
    for u in users:
        body += f"&UserList={u['USERID']}"
    try:
        resp = requests.post(
            "https://secure.timesheets.com/api/public/v1/report/project/customizable",
            headers={**ts_headers(), "Content-Type": "application/x-www-form-urlencoded"},
            data=body,
            timeout=60,
        )
        if resp.status_code != 200:
            return {"error": f"status={resp.status_code}", "body": resp.text[:400]}
        return resp.json()
    except Exception as e:
        return {"error": str(e)}


_TEAMISH_FIELDS = [
    # Common Timesheets.com fields
    "DEPARTMENT", "DEPARTMENTID", "DEPARTMENTNAME",
    "GROUPNAME", "GROUPVALUE", "GROUPID", "GROUP",
    "OFFICEID", "OFFICE", "OFFICENAME", "LOCATION", "LOCATIONNAME",
    "TEAM", "TEAMNAME", "TEAMID",
    "ADMINUSERID", "ADMINFULLNAME", "ADMINFIRSTNAME", "ADMINLASTNAME",
    "MANAGER", "MANAGERNAME", "MANAGERID",
    "DIVISION", "REGION", "BRANCH", "BRANCHNAME",
    "COSTCENTER", "COSTCENTERID", "BUSINESSUNIT", "BU",
    "CUSTOMFIELD1", "CUSTOMFIELD2", "CUSTOMFIELD3", "CUSTOMFIELD4", "CUSTOMFIELD5",
    "CATEGORY", "CATEGORYNAME",
]


def _summarize_raw(data) -> dict:
    """Return: (a) first raw row + its wrapping group, (b) every key seen on rows,
    (c) unique values for plausibly team-related fields (capped)."""
    if not isinstance(data, dict):
        return {"error": data.get("error") if isinstance(data, dict) else "no data"}
    if not data.get("report") or not data["report"].get("ReportData"):
        return {"error": "no report data", "topLevelKeys": sorted(data.keys())}

    first_row = None
    first_group_meta = None
    row_keys: set = set()
    group_keys: set = set()
    uniq: dict = {f: set() for f in _TEAMISH_FIELDS}
    row_count = 0
    group_count = 0

    for group in data["report"]["ReportData"]:
        group_count += 1
        # Every key on the group object except Records (which holds the rows)
        for k in group.keys():
            if k != "Records":
                group_keys.add(k)
        if first_group_meta is None:
            first_group_meta = {k: v for k, v in group.items() if k != "Records"}

        recs = group.get("Records") or {}
        rows = recs.get("Data") or []
        for row in rows:
            row_count += 1
            row_keys.update(row.keys())
            if first_row is None:
                first_row = row
            for f in _TEAMISH_FIELDS:
                v = row.get(f)
                if v is not None and v != "":
                    uniq[f].add(str(v))

    return {
        "groupCount":   group_count,
        "rowCount":     row_count,
        "groupKeys":    sorted(group_keys),
        "rowKeys":      sorted(row_keys),
        "firstGroup":   first_group_meta,
        "firstRow":     first_row,
        "uniqueValues": {
            f: sorted(list(v))[:25]
            for f, v in uniq.items() if v
        },
    }


def _collect_team_field_values(records: list, key_substrings: tuple) -> dict:
    """Return {field_key: sorted_unique_values[:25]} for any field whose key matches
    one of the explicit candidates OR contains one of the substrings (case-insensitive)."""
    explicit = (
        "DEPARTMENT", "DEPARTMENTID", "DEPARTMENTNAME",
        "GROUPNAME", "GROUPVALUE", "GROUPID", "GROUP",
        "OFFICEID", "OFFICE", "OFFICENAME",
        "LOCATIONNAME", "LOCATION",
        "TEAM", "TEAMNAME", "TEAMID",
        "DIVISION",
    )
    all_keys: set = set()
    for r in records:
        if isinstance(r, dict):
            all_keys.update(r.keys())
    matched: set = set(k for k in all_keys if k.upper() in explicit)
    for k in all_keys:
        ku = k.upper()
        if any(sub in ku for sub in key_substrings):
            matched.add(k)
    out: dict = {}
    for f in sorted(matched):
        vals: set = set()
        for r in records:
            if not isinstance(r, dict):
                continue
            v = r.get(f)
            if v is None or v == "":
                continue
            vals.add(str(v))
        if vals:
            out[f] = sorted(vals)[:25]
    return out


@app.get("/api/debug/raw-timesheet")
def debug_raw_timesheet():
    """One-shot diagnostic: fetch last 7 days, return first 3 raw timesheet rows + 3 raw user
    records UNTOUCHED, plus every key on each + unique values for any TEAM/DEPT/GROUP/OFFICE/DIVISION
    field. Used to identify which upstream field actually holds the team label."""
    today = datetime.now()
    start = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    end   = today.strftime("%Y-%m-%d")

    data = fetch_timesheet(start, end)

    timesheet_rows: list = []
    group_meta_samples: list = []
    group_keys: set = set()
    if isinstance(data, dict) and data.get("report") and data["report"].get("ReportData"):
        for group in data["report"]["ReportData"]:
            for k in group.keys():
                if k != "Records":
                    group_keys.add(k)
            if len(group_meta_samples) < 3:
                group_meta_samples.append({k: v for k, v in group.items() if k != "Records"})
            recs = (group.get("Records") or {}).get("Data") or []
            timesheet_rows.extend(recs)

    users = _get_users_cached() or []
    KEY_SUBSTRS = ("TEAM", "DEPT", "GROUP", "OFFICE", "DIVISION")

    return {
        "range":                  {"start": start, "end": end},
        "timesheet_sample_rows":  timesheet_rows[:3],
        "timesheet_row_count":    len(timesheet_rows),
        "timesheet_row_keys":     sorted({k for r in timesheet_rows for k in (r.keys() if isinstance(r, dict) else [])}),
        "timesheet_group_keys":   sorted(group_keys),
        "timesheet_group_samples": group_meta_samples,
        "timesheet_field_values": _collect_team_field_values(timesheet_rows, KEY_SUBSTRS),
        "user_sample_rows":       users[:3],
        "user_row_count":         len(users),
        "user_row_keys":          sorted({k for u in users for k in (u.keys() if isinstance(u, dict) else [])}),
        "user_field_values":      _collect_team_field_values(users, KEY_SUBSTRS),
        "hint": (
            "Look for a field in user_field_values OR timesheet_field_values whose values "
            "look like the team labels in TEAM_DEPT_MAP. If it's on users, parse_rows() will "
            "need a userid→team join from the cached users response."
        ),
    }


@app.get("/api/debug/admin-groups")
def debug_admin_groups():
    """Group every cached user by ADMINUSERID. Each group is a candidate team:
    the admin is the lead, the members are direct reports. Sorted by member count desc."""
    users = _get_users_cached() or []
    if not users:
        return {"error": "users fetch failed"}

    by_id = {str(u.get("USERID")): u for u in users}

    groups: dict = {}
    for u in users:
        raw = u.get("ADMINUSERID")
        admin_id = "" if raw is None else str(raw).strip()
        if not admin_id or admin_id.lower() in ("none", "null", "0"):
            admin_id = "(none)"
        groups.setdefault(admin_id, []).append({
            "userid":   str(u.get("USERID", "")),
            "fullname": u.get("FULLNAME", ""),
        })

    out = []
    for admin_id, members in groups.items():
        admin_user = by_id.get(admin_id) if admin_id != "(none)" else None
        out.append({
            "admin_userid":   admin_id,
            "admin_name":     (admin_user.get("FULLNAME", "") if admin_user else
                               ("(no admin set)" if admin_id == "(none)" else "(orphan / unresolved)")),
            "admin_resolved": admin_user is not None,
            "member_count":   len(members),
            "members":        sorted(members, key=lambda m: m["fullname"]),
        })

    out.sort(key=lambda g: -g["member_count"])

    return {
        "total_users":  len(users),
        "group_count":  len(out),
        "groups":       out,
        "hint": (
            "Each entry with admin_resolved=true is a candidate team. "
            "Tell me which admin_userid maps to which team_letter and I'll wire up TEAM_ADMIN_MAP."
        ),
    }


@app.get("/api/debug/upstream-time-fields")
def debug_upstream_time_fields():
    """Probe whether the Timesheets.com upstream returns any per-row
    timestamp field (clock-in, clock-out, last-changed, etc).

    Lists every field key from the first 3 rows of a one-week report, then
    isolates any field whose name contains TIME/DATE/CHANG/CLOCK/START/END/
    CREAT/UPDAT/STAMP — and shows a sample value so we can see whether the
    value carries HH:MM:SS precision or is date-only.

    This is the precondition check for the proposed "Currently Active" and
    "Daily Timeline" features. If no time-bearing field exists upstream,
    those features can't have per-row precision without fabricating data.
    """
    today = datetime.now()
    start = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    end   = today.strftime("%Y-%m-%d")
    data = _debug_fetch_raw(start, end, "None")
    if not isinstance(data, dict) or "error" in data:
        return {"error": data.get("error") if isinstance(data, dict) else "no data"}

    report = data.get("report") or {}
    report_data = report.get("ReportData") or []
    rows: list[dict] = []
    for group in report_data:
        recs = group.get("Records") or {}
        for row in (recs.get("Data") or []):
            rows.append(row)
            if len(rows) >= 3:
                break
        if len(rows) >= 3:
            break

    all_keys: set = set()
    for r in rows:
        all_keys.update(r.keys())

    time_tokens = ("TIME", "DATE", "CHANG", "CLOCK", "START", "END",
                   "CREAT", "UPDAT", "STAMP", "PUNCH")
    time_like_keys = sorted(k for k in all_keys
                            if any(tok in k.upper() for tok in time_tokens))

    # For each time-like key, sample values from the first 3 rows
    time_like_samples: dict = {}
    for k in time_like_keys:
        vals = []
        for r in rows:
            v = r.get(k)
            if v not in (None, ""):
                vals.append(str(v))
        time_like_samples[k] = vals[:3]

    # Heuristic: does any time-like field carry HH:MM:SS precision (not just
    # "00:00:00" trailing on a date)? Look for non-zero seconds.
    def _has_realtime(samples: list) -> bool:
        for s in samples:
            # Check for any "HH:MM:SS" pattern where time isn't 00:00:00
            m = re.search(r"\b(\d{1,2}):(\d{2}):(\d{2})\b", s)
            if m:
                hh, mm, ss = m.group(1), m.group(2), m.group(3)
                if not (hh == "00" and mm == "00" and ss == "00"):
                    return True
        return False

    realtime_fields = [k for k, vals in time_like_samples.items() if _has_realtime(vals)]

    return {
        "range":                  {"start": start, "end": end},
        "total_keys_per_row":     len(all_keys),
        "row_keys_sorted":        sorted(all_keys),
        "time_like_keys":         time_like_keys,
        "time_like_samples":      time_like_samples,
        "fields_with_real_clock": realtime_fields,
        "first_3_rows_full":      rows,
        "verdict": (
            "Upstream has per-row clock precision in: " + ", ".join(realtime_fields)
            if realtime_fields else
            "Upstream returns date-only values (all HH:MM:SS are 00:00:00 or absent). "
            "Per-minute features (live presence, timeline blocks) can't be built without "
            "fabricating times."
        ),
    }


@app.get("/api/debug/raw-row")
def debug_raw_row():
    """Probe the upstream report endpoint with three GroupType variants and dump
    the first raw row + every key seen + unique values for any plausibly
    team-related field. Helps identify which upstream key holds the team name."""
    today = datetime.now()
    start = (today - timedelta(days=7)).strftime("%Y-%m-%d")
    end   = today.strftime("%Y-%m-%d")

    t0 = time.perf_counter()
    data_none = _debug_fetch_raw(start, end, "None")
    t1 = time.perf_counter()
    data_dept = _debug_fetch_raw(start, end, "Department")
    t2 = time.perf_counter()
    data_cust = _debug_fetch_raw(start, end, "Customer")
    t3 = time.perf_counter()

    return {
        "range": {"start": start, "end": end},
        "timings": {
            "groupType_None":       round(t1 - t0, 2),
            "groupType_Department": round(t2 - t1, 2),
            "groupType_Customer":   round(t3 - t2, 2),
        },
        "groupType_None":       _summarize_raw(data_none),
        "groupType_Department": _summarize_raw(data_dept),
        "groupType_Customer":   _summarize_raw(data_cust),
        "hint": (
            "Inspect 'firstGroup', 'firstRow', 'rowKeys', and 'uniqueValues' to identify "
            "which upstream field carries the team/department label. Compare across the "
            "three GroupType variants — some fields only appear when the report is grouped."
        ),
    }


# ── Employee drill-down ───────────────────────────────────────────

def _team_member_count(team_id: str) -> int:
    """Count of staff associated with a team — used as the divisor for
    per-employee committed hours. Prefers the admin-hierarchy count when
    available, falls back to roster keyword count."""
    admin_id = TEAM_ADMIN_MAP.get(team_id)
    if admin_id:
        # Count from cached users: admin + everyone reporting to them.
        users = USERS_CACHE.get("data") or []
        if users:
            members = sum(
                1 for u in users
                if str(u.get("USERID", "")) == admin_id
                or str(u.get("ADMINUSERID") or "") == admin_id
            )
            if members > 0:
                return members
    roster = TEAM_ROSTERS.get(team_id, [])
    if roster:
        return len(roster)
    return 1  # Avoid div-by-zero downstream


# Fixed per-preparer utilization targets (in hours).
# Daily = 16h, Weekly = 16 × 5 working days = 80h, Monthly = 16 × 20 working days = 320h.
# 142h is the MAX cap per preparer per week (not a target) and is enforced elsewhere.
PER_PREPARER_TARGET: dict[str, float] = {
    "today":   8.0,
    "weekly":  40.0,
    "monthly": 160.0,
}

# Every member's MONTHLY target is a flat 160h (20 days × 8h) in every month,
# whatever the month's working-day count (user decision 2026-09-29).
MEMBER_MONTHLY_COMMITTED = 160.0

# Member status bands on the monthly 160h target (user-defined 2026-09-29):
#   < 100h CRITICAL · 100–130h ON TRACK · 130–160h GOOD · ≥ 160h EXCEEDED
# For week / today / custom views the same bands apply as fractions of that
# period's target (100/160, 130/160, 160/160).
_MEMBER_STATUS_BANDS = ((100.0, "CRITICAL"), (130.0, "ON TRACK"), (160.0, "GOOD"))


def member_status(hours: float, target: float) -> str:
    if not target or target <= 0:
        return "NO TARGET"
    scaled = hours * MEMBER_MONTHLY_COMMITTED / target
    for limit, label in _MEMBER_STATUS_BANDS:
        if scaled < limit:
            return label
    return "EXCEEDED"


def _full_committed_for_period(period: str) -> float:
    """Per-preparer target hours for the FULL period, before pro-rating.
    today=8, weekly=40, monthly=160 (one preparer × 8h/day × working days)."""
    return float(PER_PREPARER_TARGET.get(period, PER_PREPARER_TARGET["monthly"]))


# Daily per-preparer rate. Penny 2026-06-15: dropped from 16h (legacy 2-
# preparers-per-seat model) to 8h so every "Committed Hours" total across
# the dashboard reads as "8h × working days × members" — single source of
# truth for targets at every level (employee / org / team / leaderboard).
_PER_PREPARER_DAILY = 8.0

# Per-employee daily quota used by the Individual Employee Dashboard
# (_build_employee_response). Now numerically equal to _PER_PREPARER_DAILY
# but kept as a separate symbol — easier to dial one surface independently
# without retesting all team-level targets.
_EMPLOYEE_DAILY_QUOTA = 8.0


# Customer-name strings that the timesheet upstream uses for *internal* time
# (training, breaks, admin, allocation, etc.) — not client work. The employee
# dashboard splits these into their own "Internal" bucket so the
# Non-Billable bar reflects ONLY client non-billable work, which is what
# Penny wanted to see (2026-06-15). Match is lower-cased + stripped.
_INTERNAL_CATEGORY_NAMES = {
    "snmp",
    "breaks for teams",
    "choose customer",
    "internal",
    "internal / other",
    "training",
    "admin",
    "cleanup",
    "allocation",
}


def _is_internal_category(customer_name) -> bool:
    if not customer_name:
        return False
    return str(customer_name).strip().lower() in _INTERNAL_CATEGORY_NAMES


# Internal / non-client customer keywords used ONLY by the per-client view to
# keep S&N (MoneyPenny's own entity) and other internal time off a real
# client's dashboard. Substring match on a normalized name. Deliberately
# SEPARATE from INTERNAL_CODES so the TEAM view's bucketing is unchanged — the
# TL still sees internal hours in team totals.
_CLIENT_VIEW_INTERNAL_KEYWORDS = (
    "s&n", "s & n", "s@n", "sn enterprises", "sn internal", "s&n internal",
    "snmp", "internal", "training", "admin", "overhead", "breaks for teams",
    "choose customer", "allocation", "cleanup",
)


def is_internal_customer(customer_name) -> bool:
    """True iff the customer is an internal / non-client category, for the
    client-view filter only. Normalizes punctuation+spacing, then substring-
    matches the keyword list (so 'S&N Enterprises', 'S & N', 'SNMP Internal'
    all hit)."""
    if not customer_name:
        return False
    n = str(customer_name).lower().strip()
    # keep '&' and '@' (part of "s&n"/"s@n"); flatten other punctuation/space
    n = n.replace(".", " ").replace(",", " ").replace("-", " ").replace("/", " ")
    n = " ".join(n.split())
    n_compact = n.replace(" ", "")
    for kw in _CLIENT_VIEW_INTERNAL_KEYWORDS:
        if kw in n or kw.replace(" ", "") in n_compact:
            return True
    return False


# Working days in the month an estHrs figure covers (8h × 20 = 160h / preparer).
_COMMITTED_WORKING_DAYS_PER_MONTH = 20


def _fixed_committed_for_client(est_hrs, period: str, full_start: str, full_end: str) -> float:
    """A client's FIXED committed hours for the whole period (user decision
    2026-09-29). Status compares actual hours against this full figure.

    monthly  → estHrs exactly (the PDF's "EST Hrs").
    weekly / today / custom → that period's fixed share of the month:
               estHrs × working days in the whole period / 20.
    """
    try:
        est = float(est_hrs or 0)
    except (TypeError, ValueError):
        return 0.0
    if est <= 0:
        return 0.0
    if period == "monthly":
        return round(est, 2)
    days = _working_days_between(full_start, full_end) if period != "today" else 1
    return round(est * days / _COMMITTED_WORKING_DAYS_PER_MONTH, 2)


def get_employee_committed_hours(
    team_id: str,
    period:  str,
    *,
    period_start:   str | None = None,
    period_end:     str | None = None,
    daily_rate:     float | None = None,
) -> float:
    """Per-preparer target hours for the WHOLE period — never scaled down by days
    elapsed (user decision 2026-09-29: no pro-rating anywhere).

    For period="custom", caller must pass period_start + period_end; the target
    is the daily rate × working days in the range.

    daily_rate: when supplied, the target is daily_rate × working days in the
    period for EVERY period (today, weekly, monthly, custom). Used by the
    Individual Employee Dashboard for its 8h/day quota.

    team_id is accepted for signature compatibility but not used — the target
    is uniform across teams.
    """
    if period == "monthly":
        return MEMBER_MONTHLY_COMMITTED   # flat, never working days × 8h
    if not period_start or not period_end:
        if period == "custom":
            return 0.0
        period_start, period_end = full_period_range_for_period(period)
    if daily_rate is not None:
        full = daily_rate * _working_days_between(period_start, period_end)
    elif period == "custom":
        full = _PER_PREPARER_DAILY * _working_days_between(period_start, period_end)
    else:
        full = _full_committed_for_period(period)
    return round(full, 2)


def get_team_target_hours(
    team_id: str,
    period:  str,
    *,
    period_start: str | None = None,
    period_end:   str | None = None,
) -> float:
    """Team-level target = per-preparer target (whole period) × member count."""
    per_preparer = get_employee_committed_hours(
        team_id, period, period_start=period_start, period_end=period_end,
    )
    members = max(1, _team_member_count(team_id))
    return round(per_preparer * members, 2)


def target_status_label(util_pct: float) -> str:
    """Status thresholds (updated 2026-06-18): CRITICAL now means BADLY BEHIND,
    not over-performing. Exceeding target is positive (EXCEEDED), never red.
      <50%      → CRITICAL      (badly behind — urgent)
      50-80%    → BELOW TARGET
      80-100%   → ON TRACK
      100-120%  → ABOVE TARGET
      >120%     → EXCEEDED      (significantly over — info, not bad)
    """
    if util_pct < 50:
        return "CRITICAL"
    if util_pct < 80:
        return "BELOW TARGET"
    if util_pct <= 100:
        return "ON TRACK"
    if util_pct <= 120:
        return "ABOVE TARGET"
    return "EXCEEDED"


def _employee_match(row_name: str, query: str) -> bool:
    """Case-insensitive substring match either direction. Handles 'Buelaangel'
    matching 'Buelaangel T' (and vice-versa)."""
    r = (row_name or "").lower().strip()
    q = (query or "").lower().strip()
    if not r or not q:
        return False
    return q in r or r in q


def _match_employee_rows(rows: list, employee_name: str) -> tuple[list, str]:
    """Pick the rows belonging to `employee_name` using a cascade of strategies.

    Returns (matched_rows, strategy_label). Strategies tried in order:
      1. exact_full        — full-name token equality (case-insensitive)
      2. fullname_prefix   — every token in query is a prefix of some name token
                             (handles "Pavithra S" → "Pavithra Srinivasan")
      3. first_name_only   — only the first token of the query matches the first
                             name token (last-resort, only if 1 and 2 found nothing)
    """
    q = (employee_name or "").strip()
    if not q:
        return [], "empty_query"
    q_lower = q.lower()
    q_tokens = [t for t in re.split(r"[\s\-\.,]+", q_lower) if t]
    if not q_tokens:
        return [], "empty_query"

    # 1. Exact full-name equality (tokens equal)
    exact: list = []
    for r in rows:
        n = (r.get("name") or "").lower().strip()
        n_tokens = [t for t in re.split(r"[\s\-\.,]+", n) if t]
        if n_tokens == q_tokens:
            exact.append(r)
    if exact:
        return exact, "exact_full"

    # 2. Prefix-tokens: every token in query is a prefix of some token in name.
    prefix: list = []
    for r in rows:
        n = (r.get("name") or "").lower().strip()
        n_tokens = [t for t in re.split(r"[\s\-\.,]+", n) if t]
        if not n_tokens:
            continue
        if all(any(nt.startswith(qt) for nt in n_tokens) for qt in q_tokens):
            prefix.append(r)
    if prefix:
        return prefix, "fullname_prefix"

    # 3. First-name only fallback
    first = q_tokens[0]
    if len(first) < 3:
        return [], "no_match"
    first_only: list = []
    for r in rows:
        n = (r.get("name") or "").lower().strip()
        n_tokens = [t for t in re.split(r"[\s\-\.,]+", n) if t]
        if n_tokens and n_tokens[0].startswith(first):
            first_only.append(r)
    if first_only:
        return first_only, "first_name_only"
    return [], "no_match"


def _build_employee_response(
    team_id: str,
    employee_name: str,
    period: str,
    *,
    custom_window: tuple[str, str, str] | None = None,
) -> dict:
    cfg = TEAM_LETTER_MAP.get(team_id)
    if not cfg:
        return {"error": "Team not found", "teamId": team_id}

    if custom_window:
        start, end, label = custom_window
        full_start, full_end = start, end
    else:
        start, end, label = date_range_for_period(period)
        full_start, full_end = full_period_range_for_period(period)
    today_iso = datetime.now().strftime("%Y-%m-%d")
    rows = get_cached_rows(start, end)

    # Cascade name match (exact → prefix → first-name)
    emp_rows, strategy = _match_employee_rows(rows, employee_name)
    canonical_name = (emp_rows[0].get("name") if emp_rows else employee_name)

    # Three-bucket split (Penny 2026-06-15): Internal categories (SNMP,
    # BREAKS, Training, Admin, etc.) come out of the customer name and
    # become their own bucket — Non-Billable now reflects ONLY client
    # non-billable work, which is what she wants to read at a glance.
    # Billable rows from internal customers still count as Internal so
    # the bucket sum equals all time on internal activities.
    total_h    = sum(float(r.get("hours") or 0) for r in emp_rows)
    billable_h = 0.0
    nonbill_h  = 0.0   # client non-billable only
    internal_h = 0.0
    for r in emp_rows:
        h = float(r.get("hours") or 0)
        if h <= 0:
            continue
        if _is_internal_category(r.get("customer")):
            internal_h += h
            continue
        if r.get("billable"):
            billable_h += h
        else:
            nonbill_h += h
    bill_pct = round(billable_h / total_h * 100, 1) if total_h > 0 else 0.0

    # Individual Employee Dashboard uses an 8h/working-day quota — overrides
    # the team-level 16h-derived bucket totals so the target reflects what
    # one person can plausibly book in a day, not the per-seat staffing model.
    committed = get_employee_committed_hours(
        team_id, period, period_start=full_start, period_end=full_end,
        daily_rate=_EMPLOYEE_DAILY_QUOTA,
    )
    committed_full = committed   # no pro-rating: the target IS the full period
    util_pct  = round(billable_h / committed * 100, 1) if committed > 0 else 0.0

    # Top clients (by hours) — resolve via TEAM_CLIENTS where possible, else raw customer name.
    by_client: dict = {}
    for r in emp_rows:
        h = float(r.get("hours") or 0)
        if h <= 0:
            continue
        customer = (r.get("customer") or "").strip() or "Internal / Admin"
        canonical = _resolve_client_for_team(team_id, customer, r.get("desc") or "") or customer
        entry = by_client.setdefault(canonical, {"hours": 0.0, "billable": 0.0, "nonBillable": 0.0})
        entry["hours"] += h
        if r.get("billable"):
            entry["billable"] += h
        else:
            entry["nonBillable"] += h
    top_clients = [
        {
            "client":      name,
            "hours":       round(v["hours"], 2),
            "billable":    round(v["billable"], 2),
            "nonBillable": round(v["nonBillable"], 2),
        }
        for name, v in sorted(by_client.items(), key=lambda kv: -kv[1]["hours"])
    ][:5]

    # Non-billable breakdown by raw customer name (per Penny's 2026-06-10 ask),
    # split into CLIENT non-billable vs INTERNAL activities (2026-06-15) so the
    # Non-Billable chart shows only real client non-billable categories. Internal
    # hours (billable + non-billable) get their own bucket per category.
    nb_buckets: dict[str, float] = {}
    internal_buckets: dict[str, float] = {}
    for r in emp_rows:
        h = float(r.get("hours") or 0)
        if h <= 0:
            continue
        cat = (r.get("customer") or "").strip() or "Unspecified"
        if _is_internal_category(cat):
            internal_buckets[cat] = internal_buckets.get(cat, 0.0) + h
            continue
        if r.get("billable"):
            continue
        nb_buckets[cat] = nb_buckets.get(cat, 0.0) + h
    non_billable_breakdown = [
        {"category": k, "hours": round(v, 2)}
        for k, v in sorted(nb_buckets.items(), key=lambda kv: -kv[1])
    ]
    internal_breakdown = [
        {"category": k, "hours": round(v, 2)}
        for k, v in sorted(internal_buckets.items(), key=lambda kv: -kv[1])
    ]

    # Recent work — top 30 rows sorted by date desc
    def _row_date_key(r):
        d = (r.get("date") or "")[:10]
        return d if d else "0000-00-00"
    recent = sorted(emp_rows, key=_row_date_key, reverse=True)[:30]
    recent_out = [
        {
            "date":        (r.get("date") or "")[:10],
            "client":      r.get("customer") or "",
            "project":     r.get("project") or "",
            "accountCode": r.get("accountCode") or "",
            "hours":       round(float(r.get("hours") or 0), 2),
            "desc":        (r.get("desc") or "").strip(),
            "billable":    bool(r.get("billable")),
        }
        for r in recent
    ]

    # All entries — same shape as recent_out but every matched row, used by
    # the Billable / Non-Billable drill-down modal so its aggregations match
    # the chart bars exactly (not just the 30 most recent). Stripped down to
    # the columns the modal needs.
    all_entries_sorted = sorted(emp_rows, key=_row_date_key, reverse=True)
    all_entries_out = [
        {
            "date":        (r.get("date") or "")[:10],
            "client":      r.get("customer") or "",
            "project":     r.get("project") or "",
            "accountCode": r.get("accountCode") or "",
            "hours":       round(float(r.get("hours") or 0), 2),
            "desc":        (r.get("desc") or "").strip(),
            "billable":    bool(r.get("billable")),
        }
        for r in all_entries_sorted
    ]

    # Daily hours — fill every day in the period. Rows whose date can't be
    # normalized still count toward total hours, but can't be placed on a
    # specific day — they're tracked in undated_hours for the [employee] log.
    daily_buckets: dict = {}
    undated_hours = 0.0
    for r in emp_rows:
        d = _normalize_date(r.get("date"))
        h = float(r.get("hours") or 0)
        if not d:
            undated_hours += h
            continue
        bucket = daily_buckets.setdefault(d, {"hours": 0.0, "billable": 0.0, "nonBillable": 0.0})
        bucket["hours"] += h
        if r.get("billable"):
            bucket["billable"] += h
        else:
            bucket["nonBillable"] += h

    # Build a continuous date series start..min(end, today). Future days in the
    # period don't belong in the chart.
    daily_out = []
    try:
        start_d = datetime.strptime(start, "%Y-%m-%d")
        end_d   = datetime.strptime(end,   "%Y-%m-%d")
        today_d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        cap     = min(end_d, today_d)
        cur = start_d
        while cur <= cap:
            key = cur.strftime("%Y-%m-%d")
            b = daily_buckets.get(key, {"hours": 0.0, "billable": 0.0, "nonBillable": 0.0})
            daily_out.append({
                "date":        key,
                "hours":       round(b["hours"], 2),
                "billable":    round(b["billable"], 2),
                "nonBillable": round(b["nonBillable"], 2),
            })
            cur += timedelta(days=1)
    except Exception:
        daily_out = [
            {
                "date":        k,
                "hours":       round(v["hours"], 2),
                "billable":    round(v["billable"], 2),
                "nonBillable": round(v["nonBillable"], 2),
            }
            for k, v in sorted(daily_buckets.items())
        ]

    first_date = daily_out[0]["date"]  if daily_out else "—"
    last_date  = daily_out[-1]["date"] if daily_out else "—"
    print(f"[employee] name={employee_name!r} team={team_id} strategy={strategy} "
          f"matchedRows={len(emp_rows)} totalHours={round(total_h, 2)} "
          f"dailyHoursCount={len(daily_out)} firstDate={first_date} lastDate={last_date} "
          f"undatedHours={round(undated_hours, 2)}")
    # HOURS DEBUG — exact (2-dp) per-bucket + per-client breakdown so a reported
    # dashboard-vs-timesheet mismatch (e.g. 73.4 vs 72.88) can be traced to the
    # actual matched rows / date window rather than guessed at. period={period}.
    print(f"[HOURS DEBUG] {employee_name!r} window={start}..{end} matched={len(emp_rows)} "
          f"total={round(total_h, 2)} billable={round(billable_h, 2)} "
          f"nonbill={round(nonbill_h, 2)} internal={round(internal_h, 2)}")
    for tc in top_clients:
        print(f"[HOURS DEBUG]   client={tc['client']!r} total={tc['hours']} "
              f"billable={tc['billable']} nonbill={tc['nonBillable']}")

    # Last-activity fields — pulled from the row with the latest LASTCHANGEDATE
    last_row = None
    last_lc  = ""
    for r in emp_rows:
        lc = r.get("lastChangedAt") or ""
        if lc and lc > last_lc:
            last_lc  = lc
            last_row = r
    last_desc = (last_row.get("desc") if last_row else "") or ""
    last_desc = last_desc.strip().replace("\n", " ")

    wd_total   = _working_days_between(full_start, full_end)
    wd_elapsed = _working_days_between(full_start, min(today_iso, full_end))
    return {
        "name":                  canonical_name,
        "team_id":               team_id,
        "team_name":             cfg.get("label", team_id),
        "period":                label,
        "totalHours":            round(total_h, 2),
        "billableHours":         round(billable_h, 2),
        "nonBillableHours":      round(nonbill_h, 2),        # client non-billable only
        "internalHours":         round(internal_h, 2),
        "nonBillableBreakdown":  non_billable_breakdown,
        "internalBreakdown":     internal_breakdown,
        "billablePct":           bill_pct,                   # percentage — 1 dp
        "committedHours":        round(committed, 2),         # whole period
        "committedHoursFull":    round(committed_full, 2),    # full period target
        "utilizationPct":        util_pct,                   # percentage — 1 dp
        "topClients":            top_clients,
        "recentWork":            recent_out,
        "allEntries":            all_entries_out,
        "dailyHours":            daily_out,
        "rowCount":              len(emp_rows),
        "lastLoggedAt":          last_lc,
        "lastLoggedClient":      (last_row.get("customer") if last_row else "") or "",
        "lastLoggedProject":     (last_row.get("project")  if last_row else "") or "",
        "lastLoggedDesc":        last_desc[:80],
        "lastLoggedHours":       round(float(last_row.get("hours") or 0), 2) if last_row else 0,
        "activeNow":             _is_active_now(last_lc),
        # Period-window metadata — drives the "Day 7/22 working" subhead.
        "periodKey":             period,
        "periodStart":           full_start,
        "periodEnd":             full_end,
        "asOf":                  today_iso,
        "workingDaysTotal":      wd_total,
        "workingDaysElapsed":    wd_elapsed,
    }


@app.get("/api/team/{team_id}/employee/{employee_name}/custom")
async def employee_custom_range(
    team_id: str,
    employee_name: str,
    from_: str | None = Query(default=None, alias="from"),
    to:    str | None = Query(default=None, alias="to"),
):
    """Per-employee custom date-range view. Mirrors /api/team/{id}/custom.
    Committed hours for the whole range (per working day × range) applied via
    _build_employee_response's custom_window kwarg."""
    if not from_ or not to:
        return {"error": "Both 'from' and 'to' query params are required (YYYY-MM-DD)."}
    try:
        start_d = datetime.strptime(from_[:10], "%Y-%m-%d")
        end_d   = datetime.strptime(to[:10],    "%Y-%m-%d")
    except ValueError:
        return {"error": f"Invalid date(s). Use YYYY-MM-DD. Got from={from_!r}, to={to!r}."}
    if end_d < start_d:
        return {"error": f"'to' ({to}) must be on or after 'from' ({from_})."}
    start = start_d.strftime("%Y-%m-%d")
    end   = end_d.strftime("%Y-%m-%d")
    same_year = (start_d.year == end_d.year)
    label = (
        f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
        if same_year
        else f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
    )
    t0 = time.perf_counter()
    result = await asyncio.to_thread(
        _build_employee_response, team_id, employee_name, "custom",
        custom_window=(start, end, label),
    )
    print(f"[PERF] employee={employee_name} team={team_id} custom {start} -> {end} "
          f"total={time.perf_counter()-t0:.2f}s rows={result.get('rowCount', 0)}")
    return result


@app.get("/api/team/{team_id}/employee/{employee_name}/{period}")
async def employee_endpoint(team_id: str, employee_name: str, period: str):
    if period not in ("today", "weekly", "monthly"):
        return {"error": "Invalid period. Use today | weekly | monthly."}
    t0 = time.perf_counter()
    result = await asyncio.to_thread(_build_employee_response, team_id, employee_name, period)
    print(f"[PERF] employee={employee_name} team={team_id} {period} "
          f"total={time.perf_counter()-t0:.2f}s rows={result.get('rowCount', 0)}")
    return result


# ── Leaderboard ──────────────────────────────────────────────────

_leaderboard_cache: dict = {}
LEADERBOARD_CACHE_SECS = 60  # 1 min — short enough for auto-refresh to feel live


def _previous_period_range(period: str) -> tuple[str, str] | None:
    """Same shape as date_range_for_period but for the previous period.
    Used to compute the trend direction. Returns None for unsupported periods."""
    today = datetime.now()
    if period == "today":
        d = today - timedelta(days=1)
        s = d.strftime("%Y-%m-%d")
        return s, s
    if period == "weekly":
        cur_start = today - timedelta(days=today.weekday())
        prev_end  = cur_start - timedelta(days=1)
        prev_start = prev_end - timedelta(days=6)
        return prev_start.strftime("%Y-%m-%d"), prev_end.strftime("%Y-%m-%d")
    if period == "monthly":
        first_this = today.replace(day=1)
        last_prev  = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return first_prev.strftime("%Y-%m-%d"), last_prev.strftime("%Y-%m-%d")
    return None


def _build_leaderboard(
    team_id: str,
    period: str,
    *,
    custom_window: tuple[str, str, str] | None = None,
) -> dict:
    cfg = TEAM_LETTER_MAP.get(team_id)
    if not cfg:
        return {"error": "Team not found", "teamId": team_id}

    if custom_window:
        start, end, label = custom_window
        full_start, full_end = start, end
    else:
        start, end, label = date_range_for_period(period)
        full_start, full_end = full_period_range_for_period(period)
    today_iso = datetime.now().strftime("%Y-%m-%d")
    rows = get_cached_rows(start, end)
    team_label = cfg.get("label", team_id)
    roster     = TEAM_ROSTERS.get(team_id, [])
    # Per-preparer target for the active window — for custom_window
    # this is the daily rate × working days in the range (whole range, not
    # only the days elapsed). Was previously `get_employee_committed_hours(team, period)`
    # with no kwargs, which silently returned 0 for period='custom' (no
    # period_start/period_end) and a monthly value otherwise — driving the
    # 145.5h "monthly" committed shown in TeamMembersTable on Custom Range.
    # Per-period committed target per member = 8h × working days, computed
    # directly (NOT the old 160×elapsed/total formula, which gave 109.8h
    # instead of the expected 15×8=120h on Jun 19). today=8h, weekly=40h (full
    # week), monthly/custom = working-days-elapsed × 8h (month/range-to-date).
    if period == "today":
        committed = float(_PER_PREPARER_DAILY)
        committed_label = "8h/day target"
    elif period in ("weekly", "week"):
        committed = round(_PER_PREPARER_DAILY * _working_days_between(full_start, full_end), 2)
        committed_label = f"{round(committed)}h/week target"
    elif period == "monthly":
        committed = MEMBER_MONTHLY_COMMITTED
        committed_label = "160h monthly target"
    else:  # custom → every working day in the range × 8h
        _wd_total = _working_days_between(full_start, full_end)
        committed = round(_PER_PREPARER_DAILY * _wd_total, 2)
        committed_label = f"{round(committed)}h ({_wd_total} working days × 8h)"

    # Same logic _team_response uses: assign_row_to_team handles multi-team ambiguity.
    def _row_matches(row) -> bool:
        return row_belongs_to_team(row, team_id)

    by_emp: dict = {}
    for r in rows:
        if not _row_matches(r):
            continue
        name = (r.get("name") or "").strip()
        if not name:
            continue
        h = float(r.get("hours") or 0)
        entry = by_emp.setdefault(name, {
            "billable":      0.0,
            "total":         0.0,
            "lastChangedAt": "",
            "lastRow":       None,
        })
        entry["total"] += h
        if r.get("billable"):
            entry["billable"] += h
        # Track the row with the latest LASTCHANGEDATE for this employee
        lc = r.get("lastChangedAt") or ""
        if lc and lc > entry["lastChangedAt"]:
            entry["lastChangedAt"] = lc
            entry["lastRow"]       = r

    # Previous-period rows for trend (only if already cached — never re-fetch)
    prev_by_emp: dict = {}
    prev_range = _previous_period_range(period)
    if prev_range:
        prev_key = f"{prev_range[0]}_{prev_range[1]}"
        prev_entry = _rows_cache.get(prev_key)
        if prev_entry and isinstance(prev_entry.get("rows"), list):
            for r in prev_entry["rows"]:
                if not _row_matches(r):
                    continue
                name = (r.get("name") or "").strip()
                if not name:
                    continue
                h = float(r.get("hours") or 0)
                pe = prev_by_emp.setdefault(name, {"billable": 0.0, "total": 0.0})
                pe["total"] += h
                if r.get("billable"):
                    pe["billable"] += h

    members = []
    for name, v in by_emp.items():
        util = round(v["billable"] / committed * 100, 1) if committed > 0 else 0.0
        prev = prev_by_emp.get(name)
        if prev and committed > 0:
            prev_util = prev["billable"] / committed * 100
            delta = util - prev_util
            trend = "up" if delta > 5 else ("down" if delta < -5 else "flat")
        else:
            trend = "flat"
        # Last-activity fields, pulled from the row with the latest
        # LASTCHANGEDATE for this employee.
        last_changed   = v["lastChangedAt"]
        last_row       = v["lastRow"] or {}
        last_desc      = (last_row.get("desc") or "").strip().replace("\n", " ")
        active_now     = _is_active_now(last_changed)
        members.append({
            "name":             name,
            "billable":         round(v["billable"], 2),
            "committed":        round(committed, 2),
            "target":           round(committed, 2),
            "utilPct":          util,
            # Status on BILLABLE hours (same basis as utilPct) vs the target.
            "status":           member_status(v["billable"], committed),
            "totalHours":       round(v["total"], 2),
            "trend":            trend,
            "lastLoggedAt":     last_changed,
            "lastLoggedClient": (last_row.get("customer") or "").strip(),
            "lastLoggedProject": (last_row.get("project") or "").strip(),
            "lastLoggedDesc":   last_desc[:80],
            "lastLoggedHours":  round(float(last_row.get("hours") or 0), 2) if last_row else 0,
            "activeNow":        active_now,
        })

    # ── Former members ───────────────────────────────────────────────────
    # `members` is built from timesheet ROWS, and assign_row_to_team falls back
    # to TEAM_ROSTERS_HISTORICAL so a departed preparer's hours still credit the
    # team they were on. That is right for TOTALS but wrong for a PEOPLE list —
    # it left Aparna Subramanian (USERSTATUS=0, gone) listed as a Team I member
    # off 18.08h logged after she left. Filter the roster-less out here; their
    # hours remain in the team's client buckets, so nothing stops reconciling.
    former_members: list[str] = []
    if roster:
        kept = []
        for m in members:
            if staff_in_team(m["name"], roster):
                kept.append(m)
            else:
                former_members.append(m["name"])
        members = kept

    # Tag everyone built from timesheet rows as active.
    for m in members:
        m["hasActivity"] = (m.get("totalHours") or 0) > 0 or (m.get("billable") or 0) > 0

    # ── Surface roster members who logged ZERO hours this period ──────────
    # The table above is built only from timesheet rows, so a roster member who
    # didn't bill any time (e.g. a TL like Pavithra who manages but doesn't log)
    # would silently vanish. The roster is the source of truth — show everyone,
    # flagged with hasActivity=False so the UI can grey them out / badge "NO
    # ACTIVITY". Display names are resolved from the live user list when possible,
    # falling back to a prettified keyword.
    try:
        all_users = _get_users_cached() or []
    except Exception:
        all_users = []
    seen_names = {(m["name"] or "").strip().lower() for m in members}
    for kw in roster:
        if any(_kw_matches_name(kw, m["name"]) for m in members):
            continue  # already represented by a logged member
        display = next(
            (u.get("FULLNAME", "").strip() for u in all_users
             if (u.get("FULLNAME") or "").strip() and _kw_matches_name(kw, u.get("FULLNAME", ""))),
            "",
        ) or kw.title()
        key = display.strip().lower()
        if not key or key in seen_names:
            continue
        seen_names.add(key)
        members.append({
            "name":              display,
            "billable":          0.0,
            "committed":         round(committed, 2),
            "target":            round(committed, 2),
            "utilPct":           0.0,
            "status":            member_status(0.0, committed),
            "totalHours":        0.0,
            "trend":             "flat",
            "lastLoggedAt":      "",
            "lastLoggedClient":  "",
            "lastLoggedProject": "",
            "lastLoggedDesc":    "",
            "lastLoggedHours":   0,
            "activeNow":         False,
            "hasActivity":       False,
        })

    # Active members first (ranked by utilPct), inactive roster members at the end.
    members.sort(key=lambda m: (not m["hasActivity"], -m["utilPct"]))
    for i, m in enumerate(members):
        m["rank"] = i + 1

    inactive = sum(1 for m in members if not m["hasActivity"])
    print(f"[teamMembers] team={team_id} rosterCount={len(roster)} members={len(members)} "
          f"({inactive} no-activity) names={[m['name'] for m in members]}")

    return {
        "team_id":  team_id,
        "team_name": team_label,
        "period":   label,
        "members":  members,
        # Departed staff whose hours still land on this team via
        # TEAM_ROSTERS_HISTORICAL. Not shown as members; surfaced so a TL
        # can see why member hours may sum to less than the team total.
        "formerMembers": former_members,
        # Per-period committed target (same for every member) + human label, so
        # the Team Members table can show "vs 8h target" / "40h this week" etc.
        "committedPerPerson": round(committed, 2),
        "committedLabel":     committed_label,
        # Single source of truth: the count IS the length of the rendered list,
        # so the "N members" / "N executives" badge can never disagree with the
        # number of rows in the Team Members table.
        "memberCount":    len(members),
        "executiveCount": len(members),
    }


@app.get("/api/team/{team_id}/leaderboard/custom")
async def leaderboard_custom_range(
    team_id: str,
    from_: str | None = Query(default=None, alias="from"),
    to:    str | None = Query(default=None, alias="to"),
):
    """Per-member leaderboard for a user-picked date range. Drives
    TeamMembersTable when the Team Dashboard is in 📅 Custom Range mode —
    without this, the table falls back to the monthly leaderboard and shows
    monthly committed hours (145.5h on day 10/22) instead of the
    range-scaled value (e.g. 48h for a 3-day range)."""
    if not from_ or not to:
        return {"error": "Both 'from' and 'to' query params are required (YYYY-MM-DD)."}
    try:
        start_d = datetime.strptime(from_[:10], "%Y-%m-%d")
        end_d   = datetime.strptime(to[:10],    "%Y-%m-%d")
    except ValueError:
        return {"error": f"Invalid date(s). Use YYYY-MM-DD. Got from={from_!r}, to={to!r}."}
    if end_d < start_d:
        return {"error": f"'to' ({to}) must be on or after 'from' ({from_})."}
    start = start_d.strftime("%Y-%m-%d")
    end   = end_d.strftime("%Y-%m-%d")
    same_year = (start_d.year == end_d.year)
    label = (
        f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
        if same_year
        else f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
    )
    cache_key = f"{team_id}_custom_{start}_{end}"
    now = datetime.now()
    entry = _leaderboard_cache.get(cache_key)
    if entry and (now - entry["at"]).total_seconds() < LEADERBOARD_CACHE_SECS:
        cached = dict(entry["data"])
        cached["fromCache"] = True
        return cached
    t0 = time.perf_counter()
    result = await asyncio.to_thread(
        _build_leaderboard, team_id, "custom",
        custom_window=(start, end, label),
    )
    print(f"[PERF] leaderboard team={team_id} custom {start} -> {end} "
          f"total={time.perf_counter()-t0:.2f}s members={len(result.get('members', []))}")
    result["fromCache"] = False
    if not result.get("error"):
        _leaderboard_cache[cache_key] = {"data": result, "at": now}
    return result


@app.get("/api/team/{team_id}/leaderboard/{period}")
async def leaderboard_endpoint(team_id: str, period: str):
    if period not in ("today", "weekly", "monthly"):
        return {"error": "Invalid period. Use today | weekly | monthly."}

    cache_key = f"{team_id}_{period}"
    now = datetime.now()
    entry = _leaderboard_cache.get(cache_key)
    if entry and (now - entry["at"]).total_seconds() < LEADERBOARD_CACHE_SECS:
        cached = dict(entry["data"])
        cached["fromCache"] = True
        return cached

    t0 = time.perf_counter()
    result = await asyncio.to_thread(_build_leaderboard, team_id, period)
    print(f"[PERF] leaderboard team={team_id} {period} total={time.perf_counter()-t0:.2f}s "
          f"members={len(result.get('members', []))}")
    result["fromCache"] = False
    if not result.get("error"):
        _leaderboard_cache[cache_key] = {"data": result, "at": now}
    return result


# Registered BEFORE the /api/team/{team_id}/{period} catch-all below — otherwise
# the period placeholder would swallow "admin-review" and reject it as an
# invalid period.
@app.get("/api/team/{team_id}/admin-review")
async def admin_review_endpoint(team_id: str, week_offset: int = 0):
    """Per-team weekly admin-review payload for a given week_offset (0 = newest row).
    Tab name is matched against the team lead's name with several spelling
    variants — see _candidate_weekly_tab_names."""
    if team_id not in TEAM_LETTER_MAP:
        return {"error": f"unknown team_id {team_id}"}
    if week_offset < 0:
        week_offset = 0
    result = await asyncio.to_thread(get_weekly_review, team_id, week_offset)
    return result


def _debug_weekly_review(team_id: str) -> dict:
    """Returns the raw CSV grid alongside the parsed rows so we can see exactly
    which row the parser is picking and which rows it's skipping (title /
    section-headers / column-headers). Uses the same direct-probe resolver
    as the production endpoint, so it's subject to the same anti-fallback
    title-row guard."""
    cfg = TEAM_LETTER_MAP.get(team_id) or {}
    lead = (cfg.get("leadName") or "").strip()
    if not lead or not WEEKLY_REVIEW_SHEET_ID:
        return {"error": "team_id has no leadName or WEEKLY_REVIEW_SHEET_ID is unset",
                "team_id": team_id}

    matched_tab, csv_text, candidates = _resolve_weekly_tab(team_id)

    raw_rows: list[list[str]] = []
    if csv_text:
        try:
            reader = csv.reader(io.StringIO(csv_text))
            raw_rows = list(reader)
        except Exception:
            pass

    if not matched_tab:
        return {
            "team_id":          team_id,
            "lead_name":        lead,
            "sheet_id":         WEEKLY_REVIEW_SHEET_ID,
            "tab_used":         None,
            "tried_candidates": candidates,
        }

    parsed = []
    for i, raw in enumerate(raw_rows):
        col_a = (raw[0] if raw else "").strip()
        kept = _looks_like_week_range(col_a)
        parsed.append({
            "sheet_row":          i + 1,  # 1-indexed to match the sheet UI
            "col_a":               col_a,
            "kept_as_data_row":    kept,
            "is_filled":           False,
            "row_dict":            None,
            "raw":                 list(raw),
        })

    # Now fill in is_filled / row_dict for the rows we kept
    data_rows: list[dict] = []
    for entry in parsed:
        if not entry["kept_as_data_row"]:
            continue
        padded = list(entry["raw"]) + [""] * max(0, 25 - len(entry["raw"]))
        row_dict = {field: str(padded[idx] or "").strip()
                    for idx, field in _WEEKLY_REVIEW_COLUMNS}
        entry["row_dict"]  = row_dict
        entry["is_filled"] = _row_is_filled(row_dict)
        data_rows.append({"sheet_row": entry["sheet_row"], "row": row_dict})

    # Pick newest filled (sheet has newest at bottom → reverse)
    filled_newest_first = [d for d in reversed(data_rows) if _row_is_filled(d["row"])]
    picked = filled_newest_first[0] if filled_newest_first else None

    return {
        "team_id":             team_id,
        "lead_name":           lead,
        "sheet_id":            WEEKLY_REVIEW_SHEET_ID,
        "tab_used":            matched_tab,
        "total_rows_scanned":  len(raw_rows),
        "filled_rows_found":   len(filled_newest_first),
        "all_filled_weeks":    [d["row"]["weekRange"] for d in filled_newest_first],
        "picked_sheet_row":    picked["sheet_row"] if picked else None,
        "picked_row_raw":      next((p["raw"] for p in parsed
                                     if picked and p["sheet_row"] == picked["sheet_row"]),
                                    None),
        "parsed_data":         picked["row"] if picked else None,
        "row_3_for_comparison": parsed[2]["raw"] if len(parsed) >= 3 else None,
        "all_rows_summary":    [
            {"sheet_row": p["sheet_row"], "col_a": p["col_a"],
             "kept_as_data_row": p["kept_as_data_row"], "is_filled": p["is_filled"]}
            for p in parsed
        ],
    }


def _debug_weekly_review_tabs() -> dict:
    """Per-team weekly-review tab probe report. For each team, lists the
    candidate names tried, which one matched (if any), and a short sample
    of the matched tab's first row so we can confirm we got the right tab
    rather than gviz's silent fallback to the first sheet."""
    mapping = []
    matched_count = 0
    for tid in TEAM_ORDER:
        cfg  = TEAM_LETTER_MAP.get(tid) or {}
        lead = (cfg.get("leadName") or "").strip()
        matched_tab, csv_text, candidates = _resolve_weekly_tab(tid)
        sample = ""
        if csv_text:
            try:
                reader = csv.reader(io.StringIO(csv_text))
                rows = list(reader)
                if rows:
                    sample = " | ".join(c.strip() for c in rows[0][:5] if c.strip())[:160]
            except Exception:
                pass
        if matched_tab:
            matched_count += 1
        mapping.append({
            "team_id":          tid,
            "leadName":         lead,
            "candidates_tried": candidates,
            "matchedTab":       matched_tab,
            "status":           "matched" if matched_tab else "no_tab_for_this_team",
            "first_row_sample": sample,
        })
    return {
        "sheet_id":            WEEKLY_REVIEW_SHEET_ID,
        "matched_count":       matched_count,
        "total_teams":         len(TEAM_ORDER),
        "team_to_tab_mapping": mapping,
    }


@app.get("/api/debug/weekly-review-tabs")
async def debug_weekly_review_tabs_endpoint():
    """Lists every tab discovered in the weekly-review sheet and shows which
    team_id (if any) maps to each. Confirms unfilled teams don't silently
    inherit another lead's data."""
    return await asyncio.to_thread(_debug_weekly_review_tabs)


def _debug_delays_tab(team_id: str, client: str) -> dict:
    """Diagnostic dump of a single client's Delays tab probe. Returns a
    structured response even on failure — every exception is caught and
    surfaced in the response body so the caller sees a 200 with an `error`
    field instead of a 500."""
    base: dict = {
        "team_id":     team_id,
        "client_name": client,
    }
    try:
        if not team_id or team_id not in TEAM_LETTER_MAP:
            return {**base,
                    "error":        "unknown_team",
                    "error_detail": f"team_id {team_id!r} is not in TEAM_LETTER_MAP",
                    "known_teams":  list(TEAM_LETTER_MAP.keys())}
        if not client:
            return {**base,
                    "error":        "missing_client",
                    "error_detail": "client query param required, e.g. ?client=Bookkeeping%20Doctor"}

        cfg      = TEAM_LETTER_MAP.get(team_id) or {}
        sheet_id = cfg.get("sheetId")
        if not sheet_id:
            return {**base,
                    "error":        "no_sheet_id",
                    "error_detail": f"team {team_id!r} has no sheetId configured "
                                    f"(env SHEET_{team_id.upper()} unset?)"}
        base["sheet_id"] = sheet_id

        clients_cfg = TEAM_CLIENTS.get(team_id) or []
        aliases: list[str] = []
        client_match_found = False
        for c in clients_cfg:
            if (c.get("name") or "").lower() == client.lower():
                aliases = list(c.get("tsMatch") or [])
                client_match_found = True
                break
        base["client_aliases_used"]    = aliases
        base["client_in_TEAM_CLIENTS"] = client_match_found

        # Best-effort tab enumeration via htmlview. Failure is non-fatal.
        try:
            all_tabs = _list_team_sheet_tabs(sheet_id)
        except Exception as e:
            print(f"[debugDelaysTab] tab enumeration error: {e}")
            all_tabs = []
        base["all_tabs_in_sheet"] = all_tabs

        # Probe candidates with the resolver. The resolver itself never raises,
        # but wrap as belt-and-suspenders.
        try:
            matched_tab, csv_text, candidates = _resolve_delays_tab(team_id, client, aliases)
        except Exception as e:
            return {**base,
                    "error":            "resolver_error",
                    "error_detail":     f"{type(e).__name__}: {e}",
                    "tab_names_tried":  []}
        base["tab_names_tried"] = candidates

        if not matched_tab or not csv_text:
            return {**base,
                    "error":     "tab_not_found",
                    "error_detail": "No candidate tab returned a Delays-shaped "
                                    "CSV (header row missing 'question' / "
                                    "'query' / 'delay' / 'resolution' keywords).",
                    "tab_found": None,
                    "row_count": 0}
        base["tab_found"] = matched_tab

        # Read raw rows verbatim BEFORE structured parsing — so even if the
        # parser blows up we can still see what the sheet returned.
        raw_rows: list[list[str]] = []
        try:
            reader = csv.reader(io.StringIO(csv_text))
            for i, row in enumerate(reader):
                raw_rows.append([(c or "") for c in row])
                if i >= 30:
                    break
        except Exception as e:
            return {**base,
                    "error":        "csv_read_error",
                    "error_detail": f"{type(e).__name__}: {e}"}
        base["raw_row_count"]    = len(raw_rows)
        base["first_5_raw_rows"] = raw_rows[:5]

        # Structured parsing — also wrapped, because we want to keep the raw
        # data visible even on parser failure.
        try:
            parsed, mapping = _parse_delays_tab_csv(csv_text)
        except Exception as e:
            import traceback
            return {**base,
                    "error":           "parse_error",
                    "error_detail":    f"{type(e).__name__}: {e}",
                    "traceback_tail":  traceback.format_exc().splitlines()[-6:]}

        return {**base,
                "row_count":               len(parsed),
                "column_mapping_detected": mapping,
                "sample_rows":             parsed[:10]}
    except Exception as e:
        import traceback
        return {**base,
                "error":          "unhandled_exception",
                "error_detail":   f"{type(e).__name__}: {e}",
                "traceback_tail": traceback.format_exc().splitlines()[-6:]}


@app.get("/api/debug/delays-tab")
async def debug_delays_tab_endpoint(team_id: str | None = None, client: str | None = None):
    """Probes the team's main sheet for the '{client} Delays' tab and returns
    the discovered schema + first 10 parsed rows. Defensive: always returns
    a 200 JSON with a structured `error` field rather than a 500 — both the
    inner function AND this outer wrapper catch every exception."""
    try:
        if not team_id:
            return JSONResponse({"error": "missing_team_id",
                                 "error_detail": "team_id query param required"},
                                status_code=200)
        if not client:
            return JSONResponse({"error": "missing_client",
                                 "error_detail": "client query param required"},
                                status_code=200)
        result = await asyncio.to_thread(_debug_delays_tab, team_id, client)
        return result
    except Exception as e:
        import traceback
        return JSONResponse({
            "team_id":        team_id,
            "client_name":    client,
            "error":          "outer_unhandled",
            "error_class":    type(e).__name__,
            "error_message":  str(e),
            "traceback_tail": traceback.format_exc().splitlines()[-6:],
        }, status_code=200)


_DELAY_COMPLETION_KEYWORDS = ("done", "fixed", "closed", "completed", "resolved")


def _reply_indicates_completion(text: str) -> bool:
    """True iff a reply field starts with (or equals) one of the completion
    keywords. Conservative — long replies that merely *mention* 'done' in the
    middle of a sentence don't qualify."""
    s = (text or "").lower().strip()
    if not s:
        return False
    for kw in _DELAY_COMPLETION_KEYWORDS:
        if s == kw or s.startswith(kw + " ") or s.startswith(kw + "."):
            return True
    return False


# Status-column matching (Swathi, 2026-12-16). Substring, case-insensitive:
# TLs write "Completed on client end", "Resolved", "Coompleted", ... so exact
# matching counted done questions as open. Only the OPEN forms below count as
# open; any other text is "unknown" — logged for TL review, never counted open.
# Negations are checked first so "no response" / "not responded" stay open.
_DELAY_STATUS_NEGATED_OPEN = ("no response", "not respond", "no reply", "not replied",
                              "not received", "not yet", "not done", "not completed",
                              "not closed", "not resolved", "incomplet", "uncomplet")
_DELAY_STATUS_DONE_SUBSTR = ("omplet",     # completed / complete / "Coompleted"
                             "closed", "resolved", "resloved", "done", "fixed",
                             "responded", "responsed", "response received")
_DELAY_STATUS_OPEN_SUBSTR = ("waiting", "wating", "waitng", "await",
                             "pending", "no response", "open")
_DELAY_STATUS_DATE_RE = re.compile(r"^\s*(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{4}-\d{1,2}-\d{1,2})\s*$")
_delay_status_warned: set[tuple[str, str]] = set()


def _warn_delay_status(kind: str, raw: str, context: str) -> None:
    """Log each distinct (kind, status text, tab) once per process."""
    key = (kind, f"{raw.strip().lower()}|{context}")
    if key in _delay_status_warned:
        return
    _delay_status_warned.add(key)
    if kind == "date":
        print(f"[delayStatus] DATA ENTRY: date {raw!r} typed into the Status column "
              f"({context or 'unknown tab'}) — treated as unknown, not open")
    else:
        print(f"[delayStatus] UNKNOWN status {raw!r} ({context or 'unknown tab'}) — "
              f"not counted as open; TL to review")


def _normalize_delay_status(
    raw_status: str,
    close_date: str = "",
    client_reply: str = "",
    mp_reply: str = "",
    workflow_status: str = "",
    context: str = "",
) -> str:
    """Map a Delays-tab row → one of: completed / open / unknown.

    Priority order:
      1. close_date present → completed (most authoritative signal)
      2. Status says it is NOT done ("no response", "not resolved") → open
      3. Status CONTAINS a done word (completed, closed, resolved, done,
         fixed, responded; typos like "Coompleted") → completed
      4. Status contains an open word (waiting, awaiting, pending) → open
      5. workflow_status contains a done word → completed
      6. Client reply or MP reply starts with a completion keyword
      7. Status is a date (data-entry error) → unknown, logged
      8. Any other non-empty Status text → unknown, logged (NOT open)
      9. Blank Status → open
    """
    # 1. Closure date wins regardless of what the Status column says.
    if close_date and str(close_date).strip():
        return "completed"

    s = (raw_status or "").lower().strip()
    if s:
        # 2-4. Status column, substring match.
        if any(t in s for t in _DELAY_STATUS_NEGATED_OPEN):
            return "open"
        if any(t in s for t in _DELAY_STATUS_DONE_SUBSTR):
            return "completed"
        if any(t in s for t in _DELAY_STATUS_OPEN_SUBSTR):
            return "open"

    # 5. Workflow status column.
    ws = (workflow_status or "").lower().strip()
    if ws and not any(t in ws for t in _DELAY_STATUS_NEGATED_OPEN) \
            and any(t in ws for t in _DELAY_STATUS_DONE_SUBSTR):
        return "completed"

    # 6. Reply fields starting with a completion keyword.
    if _reply_indicates_completion(client_reply) or _reply_indicates_completion(mp_reply):
        return "completed"

    if s:
        # 7. A date typed into Status is a data-entry error.
        _warn_delay_status("date" if _DELAY_STATUS_DATE_RE.match(s) else "unknown",
                           raw_status, context)
        # 8. Unknown text: flagged for review, not counted as open.
        return "unknown"

    # 9. Blank Status → open.
    return "open"


_SHEET_FAIL_RETRY_SECS = 15
# Last successfully read CSV per (sheet, gid). Deliberately NOT cleared by
# /api/clear-cache, so a cache clear followed by a quota error still has data.
_sheet_last_good: dict[tuple[str, str], str] = {}


def _cached_sheet_csv(cache: dict, ttl: float, sheet_id: str, gid: str, tag: str) -> str:
    """CSV for one sheet tab with a TTL cache that survives Google's quota.

    The Sheets API allows 60 reads/min/user, which a restart's pre-warm can
    exceed. A read that returns 429 is retried once after a short pause; if it
    still fails, the LAST GOOD copy is served (TLs keep seeing their data
    instead of an empty tab), and with no good copy the failure is retried
    after _SHEET_FAIL_RETRY_SECS rather than cached as empty for the full TTL.
    """
    if not sheet_id or not gid:
        return ""
    key = (sheet_id, gid)
    entry = cache.get(key)
    now = datetime.now()
    if entry and (now - entry["at"]).total_seconds() < entry.get("ttl", ttl):
        return entry["csv"]
    res = sheets_client.fetch_csv(sheet_id, gid=gid)
    if res.status_code == 429:
        time.sleep(3)
        res = sheets_client.fetch_csv(sheet_id, gid=gid)
    if res.status_code != 200:
        last_good = _sheet_last_good.get(key, "")
        print(f"[{tag}] fetch gid={gid} returned {res.status_code}"
              + (" — serving last good copy" if last_good else ""))
        cache[key] = {"at": now, "csv": last_good,
                      "ttl": ttl if last_good else _SHEET_FAIL_RETRY_SECS}
        return last_good
    _sheet_last_good[key] = res.text
    cache[key] = {"at": now, "csv": res.text, "ttl": ttl}
    return res.text


def _delays_source(team_sheet_id: str | None, entry) -> tuple[str | None, str | None]:
    """(sheet_id, gid) for a DELAYS_TAB_GIDS value.

    Normally a bare gid string: a tab inside the team's own spreadsheet. It may
    instead be {"sheet_id": ..., "gid": ...} for a client tracked in its OWN
    spreadsheet (per-client sheets, Kacey pilot 2026-12). Same convention as
    _bod_eod_source; the document must be shared with the service account.
    """
    if isinstance(entry, dict):
        return (entry.get("sheet_id") or team_sheet_id), (str(entry["gid"]) if entry.get("gid") is not None else None)
    return team_sheet_id, entry


def _fetch_delays_csv(sheet_id: str, gid: str) -> str:
    """Cached CSV fetch for a specific Delays tab (sheet_id + gid). Returns
    the raw CSV text, or "" on any failure. 5-min cache per (sheet, gid).

    Decodes response bytes as UTF-8 explicitly — Google Sheets exports UTF-8
    but rarely sets a charset header, so `requests` would otherwise default
    to ISO-8859-1 and mangle smart quotes / em-dashes.
    """
    return _cached_sheet_csv(_delays_csv_cache, _DELAYS_CSV_TTL, sheet_id, gid, "delaysTab")


def _is_placeholder_delay_row(question: str, status_raw: str, workflow_status: str) -> bool:
    """Skip 'No query to post' style sentinel rows that leads use to keep
    the day's row count consistent. Matches any column where the token
    appears."""
    blob = " ".join((question or "", status_raw or "", workflow_status or "")).lower()
    return any(t in blob for t in _DELAYS_PLACEHOLDER_TOKENS)


def _client_display_name(client_key: str) -> str:
    """Convert the lowercase mapping key into the form shown in the UI.
    Conservative: only title-case lowercase entries; preserve mixed/upper
    spellings the TL supplied verbatim (e.g. '24HR Bookkeeper')."""
    if not client_key:
        return ""
    if any(c.isupper() for c in client_key):
        return client_key
    return client_key.title()


def _shape_delay_entry_fixed(row: list[str], client_name: str, tab_gid: str) -> dict:
    """Convert a raw CSV row (already validated to be a data row) into the
    public API shape. Column positions come from DELAYS_TAB_COLUMNS."""
    def col(name: str) -> str:
        idx = DELAYS_TAB_COLUMNS[name]
        return (row[idx] if idx < len(row) else "" or "").strip()

    serial_raw   = col("serial_no")
    date_posted  = col("date")
    reason       = col("reason")
    question     = col("question")
    client_reply = col("client_reply")
    mp_reply     = col("mp_reply")
    status_raw   = col("status")
    close_date   = col("close_date")
    workflow     = col("workflow_status")
    file_name    = col("file_name")

    posted_norm   = _normalize_eod_date(date_posted)
    closed_norm   = _normalize_eod_date(close_date)
    status_norm   = _normalize_delay_status(
        status_raw,
        close_date=close_date,
        client_reply=client_reply,
        mp_reply=mp_reply,
        workflow_status=workflow,
        context=f"{client_name} gid={tab_gid}",
    )

    # Aging: completed → closed - posted; else today - posted.
    days_aging = None
    try:
        posted_dt = _parse_eod_date(posted_norm) if posted_norm else None
        if posted_dt:
            if status_norm == "completed" and closed_norm:
                closed_dt = _parse_eod_date(closed_norm)
                if closed_dt:
                    days_aging = max(0, (closed_dt - posted_dt).days)
            if days_aging is None:
                days_aging = max(0, (datetime.now() - posted_dt).days)
    except Exception:
        days_aging = None

    try:
        serial_no = int(float(serial_raw)) if serial_raw else None
    except (ValueError, TypeError):
        serial_no = serial_raw or None

    return {
        "serial_no":       serial_no,
        "date_posted":     date_posted,
        "date_posted_iso": posted_norm or None,
        "reason":          reason,
        "question":        question,
        "client_reply":    client_reply,
        "mp_reply":        mp_reply,
        "status":          status_norm,
        "status_raw":      status_raw,
        "workflow_status": workflow,
        "file_name":       file_name,
        "close_date":      close_date,
        "close_date_iso":  closed_norm or None,
        "days_aging":      days_aging,
        "client_name":     client_name,
        "tab_gid":         tab_gid,
    }


def _parse_delays_csv_fixed(csv_text: str, client_name: str, tab_gid: str) -> list[dict]:
    """Parse a Delays tab CSV using the fixed column layout. Skips the first
    rows whose Question cell is empty / non-data (handles title rows AND the
    column-header row regardless of how many header rows precede the data)."""
    if not csv_text:
        return []
    reader = csv.reader(io.StringIO(csv_text))
    rows = list(reader)
    out: list[dict] = []
    for row in rows:
        if not row or not any((c or "").strip() for c in row):
            continue
        q_idx = DELAYS_TAB_COLUMNS["question"]
        question = (row[q_idx] if q_idx < len(row) else "").strip()
        if not question:
            continue
        # Skip the header row (case-insensitive match on "question posted" or
        # similar) — it has a question column but it's the label, not data.
        if question.lower() in ("question posted", "question", "questions posted", "query posted"):
            continue
        # Skip "No Questions"/"N/A"/too-short placeholder questions — TLs leave
        # these to preserve row numbering; they're not real delays.
        if question.lower() in _QUESTION_PLACEHOLDER_EXACT or len(question) < 3:
            continue
        date_idx = DELAYS_TAB_COLUMNS["date"]
        date_val = (row[date_idx] if date_idx < len(row) else "").strip()
        # Title rows put non-date strings ("Delays Log" etc.) in column 0.
        # Require either a parseable date OR a numeric serial number before
        # accepting the row.
        serial_idx = DELAYS_TAB_COLUMNS["serial_no"]
        serial_val = (row[serial_idx] if serial_idx < len(row) else "").strip()
        looks_like_data = False
        if date_val and _parse_eod_date(date_val):
            looks_like_data = True
        else:
            try:
                float(serial_val)
                looks_like_data = True
            except (ValueError, TypeError):
                pass
        if not looks_like_data:
            continue
        status_idx     = DELAYS_TAB_COLUMNS["status"]
        workflow_idx   = DELAYS_TAB_COLUMNS["workflow_status"]
        status_raw     = (row[status_idx]   if status_idx   < len(row) else "").strip()
        workflow_status = (row[workflow_idx] if workflow_idx < len(row) else "").strip()
        if _is_placeholder_delay_row(question, status_raw, workflow_status):
            continue
        entry = _shape_delay_entry_fixed(row, client_name, tab_gid)
        # Hide delays posted before the cutoff. Undated rows (no parseable
        # date_posted_iso) are kept — we can't judge their age.
        posted_iso = entry.get("date_posted_iso")
        if posted_iso and posted_iso < DELAYS_CUTOFF_ISO:
            continue
        out.append(entry)
    return out


_STATUS_SORT_ORDER = {"open": 0, "in_progress": 1, "unknown": 1, "completed": 2}


def _sort_delays(delays: list[dict]) -> list[dict]:
    """Spec sort order:
      1. Open delays first (oldest first by days_aging desc)
      2. In progress (oldest first by days_aging desc)
      3. Completed last (newest first by days_aging asc — recently-closed wins)
    """
    def key(d: dict):
        bucket = _STATUS_SORT_ORDER.get(d.get("status") or "open", 0)
        age = d.get("days_aging")
        age = age if isinstance(age, (int, float)) else 0
        # For open / in_progress: oldest first → invert age. For completed:
        # newest first → straight age (smaller age comes first).
        if bucket == 2:
            return (bucket, age)
        return (bucket, -age)
    return sorted(delays, key=key)


def _build_team_delays(team_id: str, date: str | None, client: str | None) -> dict:
    """Read every configured Delays tab for the team, filter to ?date and/or
    ?client, and return one section per client. Result shape per spec:

        {team_id, team_label, date_filter, totals: {...}, clients: [
            {client_name, tab_gid, delays: [...]}, ...
        ]}

    Always returns 200 with a structured `error` on misconfiguration so the
    modal renders a useful message instead of a generic 500.
    """
    cfg = TEAM_LETTER_MAP.get(team_id)
    if not cfg:
        return {
            "team_id":  team_id,
            "error":    "unknown_team",
            "error_detail": f"team_id {team_id!r} is not configured",
            "clients":  [],
            "totals":   {"total": 0, "open": 0, "in_progress": 0, "completed": 0},
        }
    sheet_id = cfg.get("sheetId")
    if not sheet_id:
        return {
            "team_id":     team_id,
            "team_label":  cfg.get("label", team_id),
            "error":       "no_sheet_id",
            "error_detail": (
                f"Team {team_id!r} has no Google Sheet configured. "
                f"Set SHEET_{team_id.upper()} env var or add sheetId in TEAM_LETTER_MAP."
            ),
            "clients":    [],
            "totals":     {"total": 0, "open": 0, "in_progress": 0, "completed": 0},
        }
    gid_map = DELAYS_TAB_GIDS.get(team_id) or {}
    if not gid_map:
        return {
            "team_id":     team_id,
            "team_label":  cfg.get("label", team_id),
            "sheet_id":    sheet_id,
            "error":       "no_delays_tabs_configured",
            "error_detail": (
                f"No Delays-tab GIDs registered for {team_id!r}. "
                f"Add an entry to DELAYS_TAB_GIDS in backend/main.py."
            ),
            "clients":    [],
            "totals":     {"total": 0, "open": 0, "in_progress": 0, "completed": 0},
        }

    norm_date = _normalize_eod_date(date) if date else ""
    client_filter_lc = (client or "").strip().lower()

    sections: list[dict] = []
    tab_errors: list[dict] = []
    grand_total = 0
    open_count = 0
    in_progress_count = 0
    completed_count = 0
    unknown_count = 0
    open_all_total = 0

    for client_key, entry in gid_map.items():
        display_name = _client_display_name(client_key)
        if client_filter_lc and (
            client_filter_lc != client_key.lower()
            and client_filter_lc != display_name.lower()
        ):
            continue
        src_sheet, gid = _delays_source(sheet_id, entry)
        csv_text = _fetch_delays_csv(src_sheet, gid) if src_sheet and gid else ""
        if not csv_text:
            tab_errors.append({
                "client_name": display_name,
                "tab_gid":     gid,
                "error":       "fetch_failed_or_empty",
            })
            continue
        try:
            parsed = _parse_delays_csv_fixed(csv_text, display_name, gid)
        except Exception as e:
            print(f"[delaysTab] parse {gid} error: {e}")
            tab_errors.append({
                "client_name": display_name,
                "tab_gid":     gid,
                "error":       f"parse_error: {type(e).__name__}",
            })
            continue

        full_sorted = _sort_delays(parsed)
        # Open questions across ALL dates (not date-scoped) — open + in_progress,
        # sorted oldest-first, capped to keep the payload reasonable. Powers the
        # modal's "Open questions — all dates" section so unanswered delays
        # surface even on a day with no newly-posted questions.
        # The COUNT is every open question; only the LIST is trimmed to the
        # 100 oldest for the UI (the count used to be len(list) → capped at 100).
        open_full = [d for d in full_sorted if d.get("status") in ("open", "in_progress")]
        open_all = open_full[:100]
        open_all_total += len(open_full)
        # Age buckets over every open question (same set as the count, so the
        # buckets always sum to open_all_count). Undated rows get their own
        # bucket rather than being guessed into one.
        open_buckets = {"today": 0, "1to2days": 0, "3to7days": 0, "8plusDays": 0, "undated": 0}
        for d in open_full:
            age = d.get("days_aging")
            if not isinstance(age, (int, float)):
                open_buckets["undated"] += 1
            elif age <= 0:
                open_buckets["today"] += 1
            elif age <= 2:
                open_buckets["1to2days"] += 1
            elif age <= 7:
                open_buckets["3to7days"] += 1
            else:
                open_buckets["8plusDays"] += 1

        day_rows = full_sorted
        if norm_date:
            day_rows = [
                d for d in full_sorted
                if (d.get("date_posted_iso") or "") == norm_date
            ]
        for d in day_rows:
            grand_total += 1
            s = d.get("status")
            if s == "open":          open_count += 1
            elif s == "in_progress": in_progress_count += 1
            elif s == "completed":   completed_count += 1
            elif s == "unknown":     unknown_count += 1
        sections.append({
            "client_name":    display_name,
            "tab_gid":        gid,
            "delays":         day_rows,
            "count":          len(day_rows),
            "open_all_dates": open_all,
            "open_all_count": len(open_full),      # true total
            "open_all_shown": len(open_all),       # rows in open_all_dates (≤ 100)
            "open_all_buckets": open_buckets,      # sums to open_all_count
        })

    return {
        "team_id":      team_id,
        "team_label":   cfg.get("label", team_id),
        "sheet_id":     sheet_id,
        "date_filter":  norm_date or None,
        "client_filter": client or None,
        "totals": {
            "total":        grand_total,
            "open":         open_count,
            "in_progress":  in_progress_count,
            "completed":    completed_count,
            "unknown":      unknown_count,
            "open_all_dates": open_all_total,
        },
        "clients":     sections,
        "tab_errors":  tab_errors,
    }


@app.get("/api/team/{team_id}/delays")
async def team_delays_endpoint(
    team_id: str,
    date: str | None = None,
    client: str | None = None,
):
    """Per-team question/answer feed pulled from the per-client `{Client} Delays`
    tabs on the team's Google Sheet. Optional filters: ?date=YYYY-MM-DD and
    ?client=<client-name>. Cached for 5 min via _DELAYS_QUESTIONS_TTL."""
    try:
        return await asyncio.to_thread(_build_team_delays, team_id, date, client)
    except Exception as e:
        import traceback
        return JSONResponse({
            "team_id":        team_id,
            "error":          "unhandled_exception",
            "error_class":    type(e).__name__,
            "error_detail":   str(e),
            "traceback_tail": traceback.format_exc().splitlines()[-6:],
            "delays":         [],
        }, status_code=200)


# ── Client-view delays lookup ──────────────────────────────────────
# The Client dashboard doesn't know which team owns the client it's
# rendering — its modal calls /api/client/{name}/delays and we route
# to the right team's Delays tab here. Matching is lenient: case-folded,
# punctuation-stripped, and common business suffixes (CPA, LLC, Inc, etc.)
# removed so "Portnoy CPA, P.C." resolves to "portnoy".
# Suffixes stripped during normalization. All entries are in
# punctuation-stripped lowercase form because _normalize_client_name removes
# punctuation BEFORE this list is consulted. Order matters within multi-token
# suffixes — longer phrases come first so "cpa pc" strips before "cpa".
_CLIENT_NAME_SUFFIXES = (
    # CPA / professional-corp combos
    " cpa pc", " cpa p c", " cpa", " pc", " p c", " pllc", " pa",
    # LLC / LLP / LP
    " llc", " llp", " lp",
    # Inc / Incorporated
    " incorporated", " inc",
    # Ltd / Limited
    " limited", " ltd",
    # Corp / Corporation
    " corporation", " corp",
    # Company
    " company", " co",
    # Generic descriptors leads add to client names
    " group", " advisors", " advisory", " accounting",
)


# Manually-curated overrides for UI labels that don't fuzzy-match cleanly to
# any DELAYS_TAB_GIDS key. Keys are pre-normalized (lowercase, punctuation
# stripped); values are the canonical DELAYS_TAB_GIDS key (also normalized).
# Add a row here whenever the user reports a "client not found" for a name
# that's actually in the sheet.
CLIENT_ALIASES: dict[str, str] = {
    "pokorny cpas":              "pokorny",
    "pokorny cpa":               "pokorny",
    "porkorny":                  "pokorny",   # legacy typo defensive entry
    "porkorny cpa":              "pokorny",
    "ollinbalance":              "ollin balance",
    "ollin balance llc":         "ollin balance",
    "24 hrs bookkeeper":         "24hr bookkeeper",
    "24 hours bookkeeper":       "24hr bookkeeper",
    "24hrs":                     "24hr bookkeeper",
    "portnoy cpa":               "portnoy",
    "portnoy cpas":              "portnoy",
    "portnoy cpa pc":            "portnoy",
    "modern cpas":               "modern cpa",
    "modern cpa pc":             "modern cpa",
    "empower accounting & tax":  "empower accounting",
    "empower tax":               "empower accounting",
}


_PUNCTUATION_RE = re.compile(r"[.,;:'\"()&]")


def _normalize_client_name(name: str) -> str:
    """Lowercase, strip punctuation, drop common business suffixes, collapse
    whitespace. Used as the canonical comparison key everywhere a free-form
    UI label needs to line up against a DELAYS_TAB_GIDS slot.
    """
    if not name:
        return ""
    n = _PUNCTUATION_RE.sub(" ", str(name).lower())
    n = " ".join(n.split())
    # Strip suffixes repeatedly so "Foo CPA, P.C." → "foo cpa pc" → "foo".
    changed = True
    while changed:
        changed = False
        for suf in _CLIENT_NAME_SUFFIXES:
            if n.endswith(suf):
                n = n[:-len(suf)].strip()
                changed = True
                break
    return n.strip()


def _find_team_for_client(client_name: str) -> tuple[str | None, str | None]:
    """Resolve a free-form client name → (team_id, client_key) by matching
    against DELAYS_TAB_GIDS.

    Four-tier strategy (each tier returns on first match):
      1. CLIENT_ALIASES hard-coded override.
      2. Exact normalized equality against DELAYS_TAB_GIDS keys.
      3. Substring containment (longer key wins so "Tim Thompson" doesn't
         shadow "Tim Thompson TX").
      4. difflib SequenceMatcher fuzzy match at ≥0.80 ratio — catches
         single-letter typos like "porkorny" / "pokorny" without
         needing a manual alias.

    All comparison runs against _normalize_client_name output so suffix
    differences ("Foo CPA, P.C." vs "foo") don't matter.
    """
    target = _normalize_client_name(client_name)
    if not target:
        return None, None

    # Tier 1: explicit alias override
    canonical_alias = CLIENT_ALIASES.get(target)
    if canonical_alias:
        for tid, cmap in DELAYS_TAB_GIDS.items():
            if not cmap:
                continue
            for key in cmap.keys():
                if _normalize_client_name(key) == canonical_alias:
                    return tid, key

    # Tier 2: exact normalized
    for tid, cmap in DELAYS_TAB_GIDS.items():
        if not cmap:
            continue
        for key in cmap.keys():
            if _normalize_client_name(key) == target:
                return tid, key

    # Tier 3: substring containment (longest match wins)
    candidates: list[tuple[int, str, str]] = []
    for tid, cmap in DELAYS_TAB_GIDS.items():
        if not cmap:
            continue
        for key in cmap.keys():
            nk = _normalize_client_name(key)
            if not nk:
                continue
            if len(target) >= 3 and len(nk) >= 3 and (target in nk or nk in target):
                candidates.append((len(nk), tid, key))
    if candidates:
        candidates.sort(key=lambda kv: -kv[0])
        _, tid, key = candidates[0]
        return tid, key

    # Tier 4: fuzzy match — typo tolerance (e.g. "porkorny" → "pokorny").
    # 0.80 keeps the false-positive rate negligible on the existing key set.
    try:
        from difflib import SequenceMatcher
        best_ratio = 0.0
        best_match: tuple[str, str] | tuple[None, None] = (None, None)
        for tid, cmap in DELAYS_TAB_GIDS.items():
            if not cmap:
                continue
            for key in cmap.keys():
                nk = _normalize_client_name(key)
                if not nk:
                    continue
                ratio = SequenceMatcher(None, target, nk).ratio()
                if ratio > best_ratio and ratio >= 0.80:
                    best_ratio = ratio
                    best_match = (tid, key)
        if best_match[0]:
            return best_match
    except Exception:
        pass

    # Tier 5 (fallback): TEAM_CLIENTS aliases via tsMatch overlap
    target_tokens = set(target.split())
    for tid, clients in (TEAM_CLIENTS or {}).items():
        if tid not in DELAYS_TAB_GIDS:
            continue
        for c in clients or []:
            aliases = [c.get("name") or ""] + list(c.get("tsMatch") or [])
            for alias in aliases:
                na = _normalize_client_name(alias)
                if not na:
                    continue
                if na == target:
                    return tid, _first_delays_key(tid, c.get("name") or alias) or alias
                if len(target_tokens & set(na.split())) >= 2:
                    return tid, _first_delays_key(tid, c.get("name") or alias) or alias
    return None, None


def _client_suggestions(client_name: str, n: int = 3) -> list[str]:
    """Return up to N close-match suggestions for a name we couldn't resolve.
    Uses difflib.get_close_matches against the union of DELAYS_TAB_GIDS keys
    and their normalized forms. Display values are the original keys (so the
    suggestion text matches what an admin would type into the alias table)."""
    try:
        from difflib import get_close_matches
        target = _normalize_client_name(client_name)
        if not target:
            return []
        haystack: list[tuple[str, str]] = []  # (normalized, display)
        for cmap in DELAYS_TAB_GIDS.values():
            for key in (cmap or {}).keys():
                haystack.append((_normalize_client_name(key), key))
        norm_to_display = {nk: disp for nk, disp in haystack if nk}
        norm_keys = list(norm_to_display.keys())
        hits = get_close_matches(target, norm_keys, n=n, cutoff=0.6)
        return [norm_to_display[h] for h in hits if h in norm_to_display]
    except Exception:
        return []


def _first_delays_key(team_id: str, hint: str) -> str | None:
    """Given a team_id and a client name hint, return the DELAYS_TAB_GIDS
    key that best matches — used by the alias path so we hand back a key
    the delays builder will actually recognize."""
    cmap = DELAYS_TAB_GIDS.get(team_id) or {}
    if not cmap:
        return None
    hint_norm = _normalize_client_name(hint)
    for key in cmap.keys():
        if _normalize_client_name(key) == hint_norm:
            return key
    for key in cmap.keys():
        nk = _normalize_client_name(key)
        if nk and (hint_norm in nk or nk in hint_norm):
            return key
    return next(iter(cmap.keys()), None)


@app.get("/api/client/{client_name}/delays")
async def client_delays_endpoint(client_name: str, date: str | None = None):
    """Client-view wrapper for the delays modal. Resolves the client to
    (team_id, client_key) via _find_team_for_client and forwards to
    _build_team_delays. Returns the same shape as the team endpoint so the
    DelayDetailModal can stay one component."""
    try:
        team_id, client_key = await asyncio.to_thread(_find_team_for_client, client_name)
        if not team_id or not client_key:
            suggestions = await asyncio.to_thread(_client_suggestions, client_name, 3)
            hint = (
                f"Did you mean: {', '.join(suggestions)}? Add an alias to "
                f"CLIENT_ALIASES in backend/main.py if this name is canonical."
                if suggestions
                else "Check DELAYS_TAB_GIDS / CLIENT_ALIASES in backend/main.py."
            )
            return {
                "client_name":  client_name,
                "error":        "client_not_found",
                "error_detail": (
                    f"No team's DELAYS_TAB_GIDS contains a client matching "
                    f"{client_name!r}. Update the mapping in backend/main.py."
                ),
                "suggestions": suggestions,
                "hint":         hint,
                "clients":      [],
                "tab_errors":   [],
                "totals":       {"total": 0, "open": 0, "in_progress": 0, "completed": 0},
                "available_weeks": [],
            }
        result = await asyncio.to_thread(_build_team_delays, team_id, date, client_key)
        result["client_name"] = client_name
        result["matched_to"]  = {"team_id": team_id, "client_key": client_key}
        return result
    except Exception as e:
        import traceback
        return JSONResponse({
            "client_name":    client_name,
            "error":          "unhandled_exception",
            "error_class":    type(e).__name__,
            "error_detail":   str(e),
            "traceback_tail": traceback.format_exc().splitlines()[-6:],
            "clients":        [],
            "tab_errors":     [],
            "totals":         {"total": 0, "open": 0, "in_progress": 0, "completed": 0},
        }, status_code=200)


def _build_team_checklist(team_id: str) -> dict:
    """Fetch + parse + summarize the Weekly Admin Checklist tab for a team.
    Returns a structured response (always 200, with `error` key on failure)."""
    cfg = TEAM_LETTER_MAP.get(team_id)
    if not cfg:
        return {
            "team_id": team_id,
            "error":   "unknown_team",
            "error_detail": f"team_id {team_id!r} is not configured",
            "weeks":   [],
            "summary": {},
        }
    sheet_id = cfg.get("sheetId")
    if not sheet_id:
        return {
            "team_id":     team_id,
            "team_label":  cfg.get("label", team_id),
            "error":       "no_sheet_id",
            "error_detail": f"Team {team_id!r} has no Google Sheet configured.",
            "weeks":       [],
            "summary":     {},
        }
    gid = WEEKLY_CHECKLIST_GIDS.get(team_id)
    if not gid:
        return {
            "team_id":     team_id,
            "team_label":  cfg.get("label", team_id),
            "sheet_id":    sheet_id,
            "error":       "no_checklist_tab_configured",
            "error_detail": (
                f"No Weekly Admin Checklist gid registered for {team_id!r}. "
                f"Add an entry to WEEKLY_CHECKLIST_GIDS in backend/main.py."
            ),
            "weeks":       [],
            "summary":     {},
        }
    # Try the rich Sheets API path first (preserves Whale-link Ctrl+K
    # hyperlinks). Falls back to CSV when GOOGLE_API_KEY is missing, the
    # metadata lookup fails, or any non-200. The fallback runs even after a
    # partial success — we never want the dashboard to go blank because the
    # API returned an empty page.
    source = "csv"
    rich = _fetch_weekly_checklist_rich(sheet_id, gid)
    if rich is not None and rich[0]:
        rich_rows, links_map = rich
        weeks = _parse_weekly_checklist(
            "", team_id, rich_rows=rich_rows, links_map=links_map,
        )
        source = "sheets_api"
    else:
        csv_text = _fetch_weekly_checklist_csv(sheet_id, gid)
        if not csv_text:
            return {
                "team_id":     team_id,
                "team_label":  cfg.get("label", team_id),
                "sheet_id":    sheet_id,
                "tab_gid":     gid,
                "error":       "fetch_failed_or_empty",
                "error_detail": (
                    f"Could not fetch checklist tab gid={gid} on {sheet_id}. "
                    f"Verify the sheet is shared 'anyone with link can view'."
                ),
                "weeks":       [],
                "summary":     {},
            }
        weeks = _parse_weekly_checklist(csv_text, team_id)
    summary = _compute_checklist_summary(weeks)
    return {
        "team_id":    team_id,
        "team_label": cfg.get("label", team_id),
        "sheet_id":   sheet_id,
        "tab_gid":    gid,
        "source":     source,
        "weeks":      weeks,
        "summary":    summary,
    }


def _sort_weeks_desc(week_labels: list[str]) -> list[str]:
    """Sort week labels newest → oldest by their parsed start date, dedup'd.
    Labels we can't parse fall to the end in their original order."""
    fallback_year = datetime.now().year
    seen: set[str] = set()
    parseable: list[tuple[str, str]] = []   # (iso_date, label)
    unparseable: list[str] = []
    for label in week_labels:
        if not label or label in seen:
            continue
        seen.add(label)
        iso = _parse_week_label_to_iso(label, fallback_year)
        if iso:
            parseable.append((iso, label))
        else:
            unparseable.append(label)
    parseable.sort(key=lambda kv: kv[0], reverse=True)
    return [lbl for _, lbl in parseable] + unparseable


def _filter_team_checklist_by_week(data: dict, week_filter: str | None) -> dict:
    """Apply ?week=… to a team checklist payload. Always populates
    `available_weeks` and `selected_week` so the dropdown can render even
    when the filter narrows the response to one week. Recomputes summary
    over the filtered subset."""
    weeks_all = data.get("weeks") or []
    available_weeks = _sort_weeks_desc([w.get("week") or "" for w in weeks_all if w.get("week")])
    if not week_filter or week_filter.lower() == "all":
        filtered = weeks_all
        selected = "all"
    else:
        wf_lc = week_filter.strip().lower()
        filtered = [w for w in weeks_all if (w.get("week") or "").strip().lower() == wf_lc]
        selected = week_filter
    summary = _compute_checklist_summary(filtered)
    return {
        **data,
        "weeks":            filtered,
        "summary":          summary,
        "available_weeks":  available_weeks,
        "selected_week":    selected,
    }


@app.get("/api/team/{team_id}/checklist")
async def team_checklist_endpoint(team_id: str, week: str | None = None):
    """Weekly Admin Checklist for one team — every week + the aggregated
    summary block. Cached server-side via _CHECKLIST_CSV_TTL (10 min).
    Optional ?week=Jun%2008%20-%2012 narrows the response to one week."""
    try:
        data = await asyncio.to_thread(_build_team_checklist, team_id)
        return _filter_team_checklist_by_week(data, week)
    except Exception as e:
        import traceback
        return JSONResponse({
            "team_id":        team_id,
            "error":          "unhandled_exception",
            "error_class":    type(e).__name__,
            "error_detail":   str(e),
            "traceback_tail": traceback.format_exc().splitlines()[-6:],
            "weeks":          [],
            "summary":        {},
            "available_weeks": [],
            "selected_week":   week or "all",
        }, status_code=200)


@app.get("/api/team/{team_id}/checklist/summary")
async def team_checklist_summary_endpoint(team_id: str):
    """Just the aggregated summary block — drops the per-week entries so the
    payload is small enough to fan out across all 15 teams for the cross-team
    compliance heatmap."""
    try:
        data = await asyncio.to_thread(_build_team_checklist, team_id)
        return {
            "team_id":    data.get("team_id", team_id),
            "team_label": data.get("team_label"),
            "tab_gid":    data.get("tab_gid"),
            "error":      data.get("error"),
            "summary":    data.get("summary") or {},
        }
    except Exception as e:
        return JSONResponse({
            "team_id":      team_id,
            "error":        "unhandled_exception",
            "error_detail": str(e),
            "summary":      {},
        }, status_code=200)


# Cross-team aggregate (10-min cache, keyed by ?week filter so each
# distinct query gets its own slot)
_checklist_cross_team_cache: dict[str, dict] = {}
_CHECKLIST_CROSS_TTL = 600


def _checklist_grade_color(pct: float) -> str:
    if pct >= 80:   return "green"
    if pct >= 50:   return "yellow"
    return "red"


@app.get("/api/checklist/cross-team")
async def cross_team_checklist_endpoint(week: str | None = None):
    """Aggregate Weekly Admin Checklist data across every team. Optional
    ?week=Jun%2001%20-%2005 narrows each team's data to just that week
    before aggregating. Always returns the full available_weeks list (union
    across teams, deduped, sorted newest-first) so the dropdown stays
    populated regardless of filter."""
    cache_key = (week or "all").strip().lower()
    cached = _checklist_cross_team_cache.get(cache_key)
    now = datetime.now()
    if cached and (now - cached["at"]).total_seconds() < _CHECKLIST_CROSS_TTL:
        return cached["data"]

    async def _one(tid: str) -> dict:
        return await asyncio.to_thread(_build_team_checklist, tid)

    results = await asyncio.gather(*[_one(t) for t in TEAM_LETTER_MAP.keys()])

    # Build the union of available weeks (across every team, regardless of
    # whether the current filter excludes them) so the dropdown always lists
    # everything the user could pick.
    all_week_labels: list[str] = []
    for r in results:
        for w in r.get("weeks") or []:
            wk = w.get("week")
            if wk:
                all_week_labels.append(wk)
    available_weeks = _sort_weeks_desc(all_week_labels)

    selected = (week or "all").strip()
    week_filter_lc = selected.lower() if selected.lower() != "all" else ""

    team_rows: list[dict] = []
    agg_total_clients = 0
    agg_total_weeks   = 0
    agg_total_flags   = 0
    agg_total_whale   = 0
    teams_with_data   = 0
    teams_compliance: list[float] = []

    for r in results:
        cfg = TEAM_LETTER_MAP.get(r.get("team_id") or "") or {}
        weeks_all = r.get("weeks") or []
        if week_filter_lc:
            weeks_filt = [w for w in weeks_all
                          if (w.get("week") or "").strip().lower() == week_filter_lc]
        else:
            weeks_filt = weeks_all
        team_summary = _compute_checklist_summary(weeks_filt)
        weeks_filled = len(weeks_filt)
        has_data = weeks_filled > 0 and not r.get("error")
        training_topics_count = (
            len(team_summary.get("training_preparers") or [])
            + len(team_summary.get("training_myself") or [])
        )

        if has_data:
            teams_with_data += 1
            teams_compliance.append(float(team_summary.get("compliance_pct") or 0))
            agg_total_clients += int(team_summary.get("total_clients_reviewed") or 0)
            agg_total_weeks   += weeks_filled
            agg_total_flags   += int(team_summary.get("open_flags") or 0)
            agg_total_whale   += int(team_summary.get("whale_links_count") or 0)

        team_rows.append({
            "team_id":               r.get("team_id"),
            "team_label":            r.get("team_label") or cfg.get("label"),
            "lead":                  cfg.get("leadName") or "",
            "has_data":              has_data,
            "error":                 r.get("error"),
            "weeks_filled":          weeks_filled,
            "compliance_pct":        float(team_summary.get("compliance_pct") or 0),
            "open_flags":            int(team_summary.get("open_flags") or 0),
            "whale_updates":         int(team_summary.get("whale_links_count") or 0),
            "clients_reviewed":      int(team_summary.get("total_clients_reviewed") or 0),
            "training_topics_count": training_topics_count,
        })

    average_compliance = round(sum(teams_compliance) / len(teams_compliance), 1) if teams_compliance else 0.0

    payload = {
        "available_weeks":  available_weeks,
        "selected_week":    selected,
        "summary": {
            "total_teams":            len(team_rows),
            "teams_with_data":        teams_with_data,
            "total_weeks_tracked":    agg_total_weeks,
            "total_clients_reviewed": agg_total_clients,
            "average_compliance_pct": average_compliance,
            "total_flags":            agg_total_flags,
            "total_whale_updates":    agg_total_whale,
        },
        "teams": team_rows,
    }
    _checklist_cross_team_cache[cache_key] = {"at": now, "data": payload}
    return payload


@app.get("/api/checklist/cross-team-summary")
async def cross_team_checklist_summary_endpoint():
    """Compliance matrix: one row per team, one column per boolean checklist
    field, plus an overall compliance %. Used by the admin heatmap. Teams
    without a configured tab are included with `error: not_configured`."""
    async def _one(team_id: str) -> dict:
        return await asyncio.to_thread(_build_team_checklist, team_id)

    results = await asyncio.gather(*[_one(t) for t in TEAM_LETTER_MAP.keys()])
    rows: list[dict] = []
    for r in results:
        summary = r.get("summary") or {}
        rows.append({
            "team_id":              r.get("team_id"),
            "team_label":           r.get("team_label"),
            "error":                r.get("error"),
            "compliance_pct":       summary.get("compliance_pct", 0.0),
            "open_flags":           summary.get("open_flags", 0),
            "total_weeks":          summary.get("total_weeks", 0),
            "total_clients_reviewed": summary.get("total_clients_reviewed", 0),
            "whale_links_count":    summary.get("whale_links_count", 0),
            "field_compliance":     summary.get("field_compliance", {}),
        })
    return {"teams": rows}


@app.get("/api/checklist/flags")
async def cross_team_checklist_flags_endpoint():
    """Every non-NIL flag across all teams. One entry per flagged item with
    team, week, client, and flag text. Sorted newest-first by week label
    when parseable, else by team."""
    async def _one(team_id: str) -> dict:
        return await asyncio.to_thread(_build_team_checklist, team_id)

    results = await asyncio.gather(*[_one(t) for t in TEAM_LETTER_MAP.keys()])
    out: list[dict] = []
    for r in results:
        for f in (r.get("summary") or {}).get("flags") or []:
            out.append({
                "team_id":    r.get("team_id"),
                "team_label": r.get("team_label"),
                "week":       f.get("week"),
                "client":     f.get("client"),
                "flag":       f.get("flag"),
            })
    return {"count": len(out), "flags": out}


@app.get("/api/checklist/training-needs")
async def cross_team_training_needs_endpoint():
    """Aggregate training topics across all teams.
      - preparers: topics TLs assigned to their preparers
      - tls:       topics TLs flagged for their own learning
    Each topic carries (topic, count, teams[]) so admin can route trainers."""
    async def _one(team_id: str) -> dict:
        return await asyncio.to_thread(_build_team_checklist, team_id)

    results = await asyncio.gather(*[_one(t) for t in TEAM_LETTER_MAP.keys()])
    preparer_agg: dict[str, dict] = {}
    tl_agg:       dict[str, dict] = {}
    for r in results:
        summary = r.get("summary") or {}
        team_id = r.get("team_id")
        team_label = r.get("team_label")
        for source, bucket in (("training_preparers", preparer_agg),
                               ("training_myself",    tl_agg)):
            for item in summary.get(source) or []:
                topic = item.get("topic")
                count = int(item.get("count") or 0)
                if not topic:
                    continue
                entry = bucket.setdefault(topic, {"topic": topic, "count": 0, "teams": []})
                entry["count"] += count
                if team_id not in [t["team_id"] for t in entry["teams"]]:
                    entry["teams"].append({"team_id": team_id, "team_label": team_label, "count": count})
    return {
        "preparers": sorted(preparer_agg.values(), key=lambda r: -r["count"]),
        "tls":       sorted(tl_agg.values(),       key=lambda r: -r["count"]),
    }


def _debug_commitment_counts(team_id: str, week_offset: int) -> dict:
    """Diagnostic for Bug 3 — surfaces the raw commitment text per field
    alongside what _count_commitments produced. If a field shows substantive
    text but count=0, the counter rules need tuning."""
    base = {"team_id": team_id, "week_offset": week_offset}
    try:
        if team_id not in TEAM_LETTER_MAP:
            return {**base, "error": "unknown_team",
                    "error_detail": f"team_id {team_id!r} not in TEAM_LETTER_MAP"}
        payload = get_weekly_review(team_id, week_offset)
        if not payload.get("isFilled"):
            return {**base,
                    "isFilled":  False,
                    "weekRange": payload.get("weekRange"),
                    "note":      "Row is not marked filled, so no commitments to count."}
        sections    = payload.get("sections") or {}
        commitments = sections.get("commitments") or {}
        fields      = ("iOweClients", "iOweStaff", "iOweUS")
        raw_values  = {f: _section_field_text(commitments.get(f)) for f in fields}
        counts      = {f: _count_commitments(raw_values[f]) for f in fields}
        return {**base,
                "isFilled":         True,
                "weekRange":        payload.get("weekRange"),
                "matchedTab":       payload.get("matchedTab"),
                "raw_values":       raw_values,
                "computed_counts":  counts,
                "backend_payload":  payload.get("commitmentCounts"),
                "total":            sum(counts.values()),
                "interpretation":   {
                    f: (
                        "empty"            if not raw_values[f]
                        else "dash_only"   if raw_values[f].strip() in ("-", "—", "—-")
                        else "no_only"     if raw_values[f].strip().lower() in ("no", "none", "n/a", "na")
                        else f"counted_{counts[f]}"
                    ) for f in fields
                }}
    except Exception as e:
        import traceback
        return {**base,
                "error":          "unhandled_exception",
                "error_detail":   f"{type(e).__name__}: {e}",
                "traceback_tail": traceback.format_exc().splitlines()[-6:]}


@app.get("/api/debug/commitment-counts")
async def debug_commitment_counts_endpoint(team_id: str | None = None, week_offset: int = 0):
    """Returns the raw I-owe text + computed counts so we can see why a
    counter is showing 0 despite the section card being filled. Defensive:
    always returns 200 JSON."""
    try:
        if not team_id:
            return JSONResponse({"error": "missing_team_id",
                                 "error_detail": "team_id query param required"},
                                status_code=200)
        result = await asyncio.to_thread(_debug_commitment_counts, team_id, week_offset)
        return result
    except Exception as e:
        import traceback
        return JSONResponse({
            "team_id":        team_id,
            "week_offset":    week_offset,
            "error":          "outer_unhandled",
            "error_class":    type(e).__name__,
            "error_message":  str(e),
            "traceback_tail": traceback.format_exc().splitlines()[-6:],
        }, status_code=200)


@app.get("/api/debug/weekly-review")
async def debug_weekly_review_endpoint(team_id: str):
    """Diagnostic dump of the weekly-review sheet for a given team. Shows every
    sheet row plus which ones the parser kept and which one it picked."""
    if team_id not in TEAM_LETTER_MAP:
        return {"error": f"unknown team_id {team_id}"}
    return await asyncio.to_thread(_debug_weekly_review, team_id)


@app.get("/api/team/{team_id}/custom")
async def get_team_custom_range(
    team_id: str,
    from_: str | None = Query(default=None, alias="from"),
    to:    str | None = Query(default=None, alias="to"),
):
    """Custom date-range view. Same response shape as weekly/monthly but the
    committed/target hours are scaled to the user-picked range (per working
    day × range). Penny's 2026-06-10 feedback wanted ad-hoc windows like
    "Jun 01 - 07" for spot-checks.

    Query params:
      from=YYYY-MM-DD  inclusive start
      to=YYYY-MM-DD    inclusive end
    """
    if not from_ or not to:
        return {"error": "Both 'from' and 'to' query params are required (YYYY-MM-DD)."}
    try:
        start_d = datetime.strptime(from_[:10], "%Y-%m-%d")
        end_d   = datetime.strptime(to[:10],    "%Y-%m-%d")
    except ValueError:
        return {"error": f"Invalid date(s). Use YYYY-MM-DD. Got from={from_!r}, to={to!r}."}
    if end_d < start_d:
        return {"error": f"'to' ({to}) must be on or after 'from' ({from_})."}
    start = start_d.strftime("%Y-%m-%d")
    end   = end_d.strftime("%Y-%m-%d")
    same_year = (start_d.year == end_d.year)
    label = (
        f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
        if same_year
        else f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
    )

    cache_key = f"{team_id}_custom_{start}_{end}"
    now = datetime.now()
    entry = _team_cache.get(cache_key)
    if entry and (now - entry["at"]).total_seconds() < TEAM_CACHE_SECS:
        cached = dict(entry["data"])
        cached["fromCache"] = True
        cached["cacheAge"]  = int((now - entry["at"]).total_seconds())
        return cached

    t0 = time.perf_counter()
    result = await _team_response(team_id, "custom", custom_window=(start, end, label))
    print(f"[PERF] team={team_id} custom {start} -> {end} total={time.perf_counter()-t0:.2f}s")
    result["fromCache"] = False
    result["cacheAge"]  = 0
    if not result.get("fetchError"):
        _team_cache[cache_key] = {"data": result, "at": now}
    return result


# NOTE: Must register BEFORE the `/api/team/{team_id}/{period}` catch-all
# below — FastAPI matches routes in registration order, and the catch-all
# would otherwise swallow `bod-eod` as a "period" and return Invalid period.
# Same trap caught the /admin-review endpoint earlier (see the docstring at
# get_admin_review). Keep new team-scoped endpoints above this comment block.
@app.get("/api/team/{team_id}/meeting-status")
def get_meeting_status(team_id: str):
    """Dynamic recurring-meeting reminder for a team, computed against the
    current IST weekday. Returns has_meeting=False when no cadence is configured."""
    meeting = TEAM_MEETINGS.get(team_id)
    if not meeting:
        return {"has_meeting": False}
    today = _ist_now()
    today_idx = today.weekday()  # Monday=0
    try:
        meeting_idx = _WEEKDAYS.index(meeting["day"])
    except ValueError:
        return {"has_meeting": False}
    days_until = (meeting_idx - today_idx) % 7
    desc = meeting["description"]
    tm = meeting["time"]
    if days_until == 0:
        message = f"📅 Today is meeting day! {desc} at {tm}"
        urgency = "today"
    elif days_until == 1:
        message = f"⏰ Tomorrow ({meeting['day']}) — {desc} at {tm}"
        urgency = "tomorrow"
    elif days_until <= 3:
        message = f"📆 {meeting['day']} ({days_until} days away) — {desc} at {tm}"
        urgency = "soon"
    else:
        message = f"Next meeting: {meeting['day']} at {tm}"
        urgency = "normal"
    return {
        "has_meeting": True,
        "message":     message,
        "urgency":     urgency,
        "day":         meeting["day"],
        "time":        tm,
        "client":      meeting.get("client"),
        "days_until":  days_until,
    }


@app.get("/api/team/{team_id}/bod-eod")
def get_bod_eod_review(team_id: str):
    """Per-client BOD vs EOD comparison for a team.
    Always 200s — surfaces config gaps via the `error` key so the UI can
    render a friendly empty state instead of throwing on a 4xx."""
    cfg = TEAM_LETTER_MAP.get(team_id)
    if not cfg:
        return {"team_id": team_id, "error": "unknown_team", "clients": [], "summary": {}}
    sheet_id = cfg.get("sheetId")
    clients_gid_map = BOD_EOD_TAB_GIDS.get(team_id) or {}
    if not sheet_id:
        return {
            "team_id":      team_id,
            "team_label":   cfg.get("label", team_id),
            "error":        "no_sheet_id",
            "error_detail": f"Team {team_id!r} has no Google Sheet configured in TEAM_LETTER_MAP.",
            "clients":      [],
            "summary":      {},
        }
    if not clients_gid_map:
        return {
            "team_id":      team_id,
            "team_label":   cfg.get("label", team_id),
            "sheet_id":     sheet_id,
            "error":        "no_bod_eod_mapping",
            "error_detail": (
                f"No BOD/EOD client-tab gids registered for {team_id!r}. "
                f"Add an entry to BOD_EOD_TAB_GIDS in backend/main.py."
            ),
            "clients":      [],
            "summary":      {},
        }
    # Fetch + parse every client tab CONCURRENTLY — the CSV exports are the
    # slow part (network I/O), so a team with 9 tabs went from ~9× sequential
    # round-trips to ~1×. ThreadPoolExecutor.map preserves input order.
    import concurrent.futures

    def _fetch_and_parse(item):
        client_name, entry = item
        # A client in its own spreadsheet carries {"sheet_id", "gid"}.
        src_sheet, gid = _bod_eod_source(team_id, entry)
        try:
            csv_text = _fetch_bod_eod_csv(src_sheet or sheet_id, gid)
            return _bod_eod_parse_rows(client_name, csv_text)
        except Exception as e:
            print(f"[bod-eod] parse {client_name} gid={gid} error: {e}")
            return {
                "client_name": client_name,
                "error":       str(e),
                "entries":     [],
                "summary":     {"total_committed": 0, "total_booked": 0, "total_variance": 0, "days_tracked": 0},
            }

    items = list(clients_gid_map.items())
    if len(items) <= 1:
        clients = [_fetch_and_parse(it) for it in items]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(items))) as _ex:
            clients = list(_ex.map(_fetch_and_parse, items))
    return {
        "team_id":    team_id,
        "team_label": cfg.get("label", team_id),
        "sheet_id":   sheet_id,
        "clients":    clients,
        "summary":    _bod_eod_build_team_summary(clients),
    }


@app.get("/api/team/{team_id}/{period}")
async def get_team_data(team_id: str, period: str):
    if period not in ("today", "weekly", "monthly"):
        return {"error": "Invalid period. Use today | weekly | monthly."}

    cache_key = f"{team_id}_{period}"
    now = datetime.now()
    entry = _team_cache.get(cache_key)
    if entry and (now - entry["at"]).total_seconds() < TEAM_CACHE_SECS:
        cached = dict(entry["data"])
        cached["fromCache"] = True
        cached["cacheAge"]  = int((now - entry["at"]).total_seconds())
        return cached

    t0 = time.perf_counter()
    result = await _team_response(team_id, period)
    print(f"[PERF] team={team_id} {period} total={time.perf_counter()-t0:.2f}s")
    result["fromCache"] = False
    result["cacheAge"]  = 0
    # Don't poison the cache with failed upstream fetches — let the next request retry.
    if not result.get("fetchError"):
        _team_cache[cache_key] = {"data": result, "at": now}
    return result


async def _with_open_questions(client_name: str, data):
    """Internal client view: attach the Delays-tab open questions (count, age
    buckets, oldest-first list) the portal already gets. Copies the dict so a
    cached _client_data result is never mutated."""
    if not isinstance(data, dict) or data.get("error"):
        return data
    questions = await asyncio.to_thread(_portal_open_questions, client_name)
    return {**data, "openQuestions": questions}


@app.get("/api/client/{client_name}/today")
async def client_today(client_name: str):
    return await _with_open_questions(client_name, await _client_data(client_name, "today"))


@app.get("/api/client/{client_name}/weekly")
async def client_weekly(client_name: str):
    return await _with_open_questions(client_name, await _client_data(client_name, "weekly"))


@app.get("/api/client/{client_name}/monthly")
async def client_monthly(client_name: str):
    return await _with_open_questions(client_name, await _client_data(client_name, "monthly"))


@app.get("/api/client/{client_name}/custom")
async def client_custom_range(
    client_name: str,
    from_: str | None = Query(default=None, alias="from"),
    to:    str | None = Query(default=None, alias="to"),
):
    """Per-client custom date-range view. Mirrors /api/team/{id}/custom.
    Target hours (estHrs scaled to the working days in the range)
    flow through _client_data's custom_window kwarg.
    """
    if not from_ or not to:
        return {"error": "Both 'from' and 'to' query params are required (YYYY-MM-DD)."}
    try:
        start_d = datetime.strptime(from_[:10], "%Y-%m-%d")
        end_d   = datetime.strptime(to[:10],    "%Y-%m-%d")
    except ValueError:
        return {"error": f"Invalid date(s). Use YYYY-MM-DD. Got from={from_!r}, to={to!r}."}
    if end_d < start_d:
        return {"error": f"'to' ({to}) must be on or after 'from' ({from_})."}
    start = start_d.strftime("%Y-%m-%d")
    end   = end_d.strftime("%Y-%m-%d")
    same_year = (start_d.year == end_d.year)
    label = (
        f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
        if same_year
        else f"{start_d.strftime('%m/%d/%Y')} - {end_d.strftime('%m/%d/%Y')}"
    )
    return await _with_open_questions(
        client_name, await _client_data(client_name, "custom", custom_window=(start, end, label)))


_trend_cache: dict = {}
TREND_CACHE_SECS = 600  # 10 min


@app.get("/api/client/{client_name}/trend")
async def client_trend(client_name: str):
    cache_key = f"trend:{client_name}"
    now = datetime.now()
    entry = _trend_cache.get(cache_key)
    if entry and (now - entry["at"]).total_seconds() < TREND_CACHE_SECS:
        return entry["data"]
    today = datetime.now()
    trend = []
    for i in range(5, -1, -1):
        month_start = (today.replace(day=1) - timedelta(days=i * 28)).replace(day=1)
        next_month  = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end   = next_month - timedelta(days=1)
        if month_end > today:
            month_end = today
        s = month_start.strftime("%Y-%m-%d")
        e = month_end.strftime("%Y-%m-%d")
        rows = await asyncio.to_thread(get_cached_rows, s, e)
        # Same customer-only matching as the client summary — the notes-text
        # match here could count rows the summary deliberately excludes.
        is_client   = client_customer_matcher(client_name)
        client_rows = [r for r in rows if is_client(r["customer"])]
        # Per-month rollups that power the Monthly-Hours-Trend click-through
        # modal (Penny 2026-06-15): without these the modal would only have
        # one number to show for past months, since the dashboard's
        # `allEntries` only covers the currently selected period.
        billable_h = 0.0
        non_h      = 0.0
        by_emp:  dict[str, float] = {}
        by_proj: dict[str, float] = {}
        for r in client_rows:
            h = float(r.get("hours") or 0)
            if h <= 0:
                continue
            if r.get("billable"):
                billable_h += h
            else:
                non_h += h
            emp  = (r.get("name") or "").strip() or "Unknown"
            proj = (r.get("project") or "").strip() or "(no project)"
            by_emp[emp]   = by_emp.get(emp, 0.0)   + h
            by_proj[proj] = by_proj.get(proj, 0.0) + h
        trend.append({
            "month":       month_start.strftime("%m/%Y"),
            "yearMonth":   month_start.strftime("%Y-%m"),
            "hours":       round(billable_h, 2),     # kept for back-compat (billable only)
            "billable":    round(billable_h, 2),
            "nonBillable": round(non_h, 2),
            "total":       round(billable_h + non_h, 2),
            "byEmployee": sorted(
                [{"name": k, "hours": round(v, 2)} for k, v in by_emp.items() if v > 0],
                key=lambda x: -x["hours"],
            ),
            "byProject": sorted(
                [{"name": k, "hours": round(v, 2)} for k, v in by_proj.items() if v > 0],
                key=lambda x: -x["hours"],
            ),
        })
    result = {"trend": trend}
    _trend_cache[cache_key] = {"data": result, "at": datetime.now()}
    return result


def _build_projects_breakdown(rows: list[dict], client_name: str) -> list[dict]:
    """Group this client's timesheet rows by PROJECTNAME (sub-customer) and
    emit a sorted list with hours + every underlying entry for the
    click-through modal. Matches the same client-filter `build_client_report`
    uses, so the projects' totals reconcile with the per-client summary.

    Each entry carries:
      date, employee, serviceCode (upstream ACCOUNTCODENAME — '000_OS_Admin',
      '888_OS_REVIEW', etc.), notes, hours, billable.
    """
    is_client = client_customer_matcher(client_name or "")
    buckets: dict[str, dict] = {}
    for r in rows:
        # Customer-field match only + exclude internal/S&N — mirrors
        # build_client_report so the projects totals reconcile with the summary.
        customer = r.get("customer") or ""
        if not is_client(customer) or is_internal_customer(customer):
            continue
        try:
            h = float(r.get("hours") or 0)
        except (TypeError, ValueError):
            h = 0.0
        if h <= 0:
            continue
        project = (r.get("project") or "").strip() or (r.get("customer") or "").strip() or "(General)"
        billable = bool(r.get("billable"))
        b = buckets.setdefault(project, {
            "hours": 0.0, "billableHours": 0.0, "nonBillableHours": 0.0,
            "entries": [], "uniqueEmployees": set(),
        })
        b["hours"] += h
        if billable:
            b["billableHours"] += h
        else:
            b["nonBillableHours"] += h
        emp = (r.get("name") or "").strip()
        if emp:
            b["uniqueEmployees"].add(emp)
        b["entries"].append({
            "date":        (r.get("date") or "")[:10],
            "employee":    emp,
            "serviceCode": (r.get("accountCode") or "").strip(),
            "notes":       (r.get("desc") or "").strip(),
            "hours":       round(h, 2),
            "billable":    "BILLABLE" if billable else "NON-BILL",
        })
    out: list[dict] = []
    for name, b in buckets.items():
        out.append({
            "projectName":          name,
            "hours":                round(b["hours"], 2),
            "billableHours":        round(b["billableHours"], 2),
            "nonBillableHours":     round(b["nonBillableHours"], 2),
            "entriesCount":         len(b["entries"]),
            "uniqueEmployeesCount": len(b["uniqueEmployees"]),
            "entries":              sorted(b["entries"], key=lambda e: e.get("date") or "", reverse=True),
        })
    out.sort(key=lambda p: -p["hours"])
    return out


async def _client_data(
    client_name: str,
    period: str,
    *,
    custom_window: tuple[str, str, str] | None = None,
):
    cache_key = f"client:{client_name}:{period}"
    if custom_window:
        cache_key = f"client:{client_name}:custom:{custom_window[0]}:{custom_window[1]}"
    cached = cache_get(cache_key)
    if cached:
        return cached
    t0 = time.perf_counter()
    if custom_window:
        start, end, label = custom_window
        full_start, full_end = start, end
    else:
        start, end, label = date_range_for_period(period)
        full_start, full_end = full_period_range_for_period(period)
    today_iso = datetime.now().strftime("%Y-%m-%d")
    rows   = await asyncio.to_thread(get_cached_rows, start, end)
    result = build_client_report(rows, client_name, label)
    # Per-project breakdown for the new Projects bar chart + drill-down modal.
    # Filter mirrors build_client_report's so the totals reconcile with the
    # summary row.
    result["projectsBreakdown"] = _build_projects_breakdown(rows, client_name)

    # Committed target — overlay on top of build_client_report's actual-hours
    # summary. We resolve estHrs by walking TEAM_CLIENTS for the parent team
    # and finding the entry whose name OR tsMatch keyword matches client_name.
    # FIXED (user decision 2026-09-29): the client's PDF figure from its owning
    # team, for the whole month — the same number the team view shows.
    parent_team_for_target = find_team_for_client(client_name)
    est_hrs_monthly = 0.0
    if parent_team_for_target:
        for ce in TEAM_CLIENTS.get(parent_team_for_target) or []:
            ce_name  = (ce.get("name") or "").strip().lower()
            cn_low   = client_name.lower()
            tsMatch  = [(t or "").strip().lower() for t in (ce.get("tsMatch") or [])]
            if ce_name == cn_low or cn_low in ce_name or ce_name in cn_low or any(t and t in cn_low for t in tsMatch):
                est_hrs_monthly = float(ce.get("estHrs") or 0)
                break
    target_full = _fixed_committed_for_client(est_hrs_monthly, period, full_start, full_end)
    actual_billable = float(result.get("summary", {}).get("totalBillable") or 0)
    target_util_pct = round(actual_billable / target_full * 100, 1) if target_full > 0 else 0.0
    target_status   = target_status_label(target_util_pct) if target_full > 0 else "NO_TARGET"
    wd_total   = _working_days_between(full_start, full_end)
    wd_elapsed = _working_days_between(full_start, min(today_iso, full_end))
    result.setdefault("summary", {}).update({
        "targetHours":         round(target_full, 2),
        "targetHoursFull":     round(target_full, 2),
        "estHrsMonthly":       round(est_hrs_monthly, 2),
        "targetUtilPct":       target_util_pct,
        "targetStatus":        target_status,
        "periodKey":           period,
        "periodStart":         full_start,
        "periodEnd":           full_end,
        "asOf":                today_iso,
        "workingDaysTotal":    wd_total,
        "workingDaysElapsed":  wd_elapsed,
    })

    # Attach the parent team's EOD sheet data so ClientDashboard can render
    # the Daily Delays chart filtered to this client.
    parent_team = find_team_for_client(client_name)
    print(f"[findTeam] client={client_name!r} resolved={parent_team}")
    eod_rows: list = []
    eod_error: str | None = None
    has_eod_sheet = False
    sid_present = False
    matched_tab: str = "none"
    if parent_team:
        cfg = TEAM_LETTER_MAP.get(parent_team) or {}
        sid = cfg.get("sheetId")
        sid_present = bool(sid)
        if sid:
            has_eod_sheet = True
            try:
                eod_rows, matched_tab = await asyncio.to_thread(
                    _resolve_eod_rows_for_client, parent_team, client_name
                )
            except EodSheetError as e:
                eod_error = e.reason
            except Exception as e:
                eod_error = f"EOD fetch failed: {e}"
            if has_eod_sheet and not eod_rows and not eod_error:
                eod_error = f"EOD sheet exists but no tab matches client '{client_name}'."
    aging = compute_delays_aging(eod_rows, start, end) if eod_rows else {
        "delaysAgeSummary": {
            "today": 0, "1to2days": 0, "3to7days": 0, "8plusDays": 0,
            "totalOpen": 0, "oldestDays": 0, "oldestQuery": "",
        },
        "delaysByDay": [],
    }
    result["parentTeamId"]     = parent_team
    result["hasEodSheet"]      = has_eod_sheet
    result["eod"]              = eod_rows
    result["eodError"]         = eod_error
    result["delaysAgeSummary"] = aging["delaysAgeSummary"]
    result["delaysByDay"]      = aging["delaysByDay"]

    print(f"[PERF] client={client_name} {period} total={time.perf_counter()-t0:.2f}s "
          f"parent={parent_team} sidConfigured={sid_present} eodRows={len(eod_rows)} eodError={eod_error}")
    cache_set(cache_key, result)
    return result


# ── Client portal (Phase 1) ──────────────────────────────────────
# What a client sees: their own client only, picked by the 3-letter code on
# the SESSION (never from the URL), with no staff names, per-preparer hours,
# non-billable/internal hours or internal notes. /api/client/{name}/* is NOT
# opened to clients: its payload lists every preparer with their hours and
# the EOD notes. Admins see the same payload through "View as Client".
_PORTAL_PERIODS = ("weekly", "monthly")


def _portal_client_entry(code: str) -> tuple[str | None, dict | None]:
    """The TEAM_CLIENTS entry for a client code. Atlas entries carry the code
    (atlas.code); legacy entries are named "GFA" or "GFA-Go Figure …", or list
    the code in tsMatch. Most specific match first."""
    code = (code or "").strip().upper()
    if not code:
        return None, None
    entries = [(t, c) for t in TEAM_ORDER for c in (TEAM_CLIENTS.get(t) or [])]
    passes = (
        lambda c: ((c.get("atlas") or {}).get("code") or "").upper() == code,
        lambda c: re.match(rf"^{re.escape(code)}\s*-", (c.get("name") or "").strip().upper()),
        lambda c: (c.get("name") or "").strip().upper() == code,
        lambda c: code in [(t or "").strip().upper() for t in (c.get("tsMatch") or [])],
    )
    for test in passes:
        for t, c in entries:
            if test(c):
                return t, c
    return None, None


def _portal_clients() -> list[dict]:
    """Every client with a code, for the admin "View as Client" picker."""
    out, seen = [], set()
    for t in TEAM_ORDER:
        for c in TEAM_CLIENTS.get(t) or []:
            name = (c.get("name") or "").strip()
            code = ((c.get("atlas") or {}).get("code") or "").upper()
            if not code:
                m = re.match(r"^([A-Z0-9]{2,6})\s*-", name)
                code = m.group(1) if m else (name.upper() if re.fullmatch(r"[A-Z0-9]{2,6}", name) else "")
            if code and code not in seen:
                seen.add(code)
                out.append({"code": code, "name": name, "team": t,
                            "teamLabel": (TEAM_LETTER_MAP.get(t) or {}).get("label", t)})
    return sorted(out, key=lambda x: x["name"].lower())


def _portal_open_questions(client_name: str) -> dict:
    """Open questions (Delays tab: open + in progress) with how long each has
    been waiting. Question text, dates, status and age only."""
    try:
        team_id, client_key = _find_team_for_client(client_name)
        if not team_id or not client_key:
            return {"available": False, "items": [], "count": 0}
        d = _build_team_delays(team_id, None, client_key)
    except Exception as e:
        print(f"[portal] open questions for {client_name!r} failed: {type(e).__name__}: {e}")
        return {"available": False, "items": [], "count": 0}
    items = []
    total_open = 0
    buckets = {"today": 0, "1to2days": 0, "3to7days": 0, "8plusDays": 0, "undated": 0}
    for sec in d.get("clients") or []:
        total_open += int(sec.get("open_all_count") or 0)
        for k, v in (sec.get("open_all_buckets") or {}).items():
            buckets[k] = buckets.get(k, 0) + int(v or 0)
        for q in sec.get("open_all_dates") or []:
            items.append({"question": (q.get("question") or "")[:500],
                          "postedOn": q.get("date_posted_iso") or q.get("date_posted"),
                          "daysPending": q.get("days_aging"),
                          "status": q.get("status")})
    items.sort(key=lambda x: -(x["daysPending"] if isinstance(x["daysPending"], (int, float)) else 0))
    # count = every open question (true total); items = the 100 oldest per tab.
    # The list is oldest-first, so the oldest item is in it.
    return {"available": not d.get("error"), "items": items,
            "count": total_open, "shown": len(items), "buckets": buckets,
            "oldestDays": max([i["daysPending"] for i in items
                               if isinstance(i["daysPending"], (int, float))] or [0])}


async def _portal_progress(name: str, s: dict) -> list[dict]:
    """Daily cumulative billable hours vs the pro-rated commitment."""
    start, as_of = s.get("periodStart"), s.get("asOf") or datetime.now().strftime("%Y-%m-%d")
    end = s.get("periodEnd") or as_of
    # Daily billable hours on this client for the progress chart.
    daily: dict[str, float] = {}
    if start:
        rows = await asyncio.to_thread(get_cached_rows, start, min(as_of, end))
        is_client = client_customer_matcher(name)
        for r in rows:
            if r.get("billable") and is_client(r.get("customer") or ""):
                d = (r.get("date") or "")[:10]
                daily[d] = daily.get(d, 0.0) + float(r.get("hours") or 0)
    progress, cum = [], 0.0
    target = float(s.get("targetHours") or 0)
    if start:
        cur, last = datetime.strptime(start, "%Y-%m-%d"), datetime.strptime(end, "%Y-%m-%d")
        wd_total = max(int(s.get("workingDaysTotal") or 0), 1)
        wd = 0
        today_d = datetime.strptime(as_of, "%Y-%m-%d")
        while cur <= last:
            key = cur.strftime("%Y-%m-%d")
            if cur.weekday() < 5:
                wd += 1
            point = {"date": key, "committed": round(target * min(wd, wd_total) / wd_total, 1)}
            if cur <= today_d:
                cum += daily.get(key, 0.0)
                point["actual"] = round(cum, 1)
            progress.append(point)
            cur += timedelta(days=1)
    return progress


async def _portal_payload(code: str, firm_name: str | None, period: str) -> dict:
    team_id, entry = _portal_client_entry(code)
    if not entry:
        return {"clientCode": code, "firmName": firm_name, "error": "client_not_found",
                "message": f"No client with code {code} is configured."}
    name = entry["name"]
    data = await _client_data(name, period)
    s = data.get("summary") or {}
    start, as_of = s.get("periodStart"), s.get("asOf") or datetime.now().strftime("%Y-%m-%d")
    end = s.get("periodEnd") or as_of
    progress = await _portal_progress(name, s)
    questions = await asyncio.to_thread(_portal_open_questions, name)
    aging = data.get("delaysAgeSummary") or {}
    return {
        "clientCode": code,
        "firmName": firm_name or re.sub(r"^[A-Z0-9]{2,6}\s*-\s*", "", name),
        "clientName": name,
        "period": period,
        "periodLabel": data.get("period"),
        "periodStart": start, "periodEnd": end, "asOf": as_of,
        "hours": {
            "committedMonthly": s.get("estHrsMonthly"),
            "committedForPeriod": s.get("targetHours"),
            "actual": round(float(s.get("totalBillable") or 0), 1),
            "pctOfCommitment": s.get("targetUtilPct"),
            "workingDaysTotal": s.get("workingDaysTotal"),
            "workingDaysElapsed": s.get("workingDaysElapsed"),
        },
        "progress": progress,
        "openQuestions": questions,
        "delays": {
            "available": bool(data.get("hasEodSheet")) and not data.get("eodError"),
            "open": aging.get("totalOpen", 0),
            "oldestDays": aging.get("oldestDays", 0),
            "byAge": {k: aging.get(k, 0) for k in ("today", "1to2days", "3to7days", "8plusDays")},
        },
        # No task-queue source is wired to the dashboard yet.
        "tasksInQueue": {"available": False, "count": None},
    }


@app.get("/api/portal/summary")
async def portal_summary(request: Request, period: str = "monthly"):
    """The signed-in client's own dashboard. The client comes from the
    session; there is no client parameter to tamper with."""
    user = getattr(request.state, "user", None)
    if not user or user.get("role") != "client":
        return JSONResponse({"error": "forbidden", "message": "Client accounts only. "
                             "Admins: use View as Client."}, status_code=403)
    if period not in _PORTAL_PERIODS:
        period = "monthly"
    return await _portal_payload(user["client_code"], user.get("firm_name"), period)


def _admin_actor(request: Request) -> str:
    u = getattr(request.state, "user", None)
    return (u or {}).get("email") or "shared-password session"


@app.get("/api/admin/view-as")
def admin_view_as_list():
    """Clients an admin can view as (code + name)."""
    return {"clients": _portal_clients()}


@app.get("/api/admin/view-as/{client_code}")
async def admin_view_as(client_code: str, request: Request, period: str = "monthly"):
    """Admin impersonation, read-only: exactly the payload the client would
    get. The admin's session is unchanged. Every call is audit-logged."""
    code = (client_code or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{2,6}", code):
        return JSONResponse({"error": "bad_code"}, status_code=400)
    if period not in _PORTAL_PERIODS:
        period = "monthly"
    client_accounts.audit("view_as_client", by=_admin_actor(request), client_code=code,
                          period=period, ip=_request_ip(request))
    firm = next((a.get("firm_name") for a in client_accounts.list_accounts()
                 if a.get("client_code") == code and a.get("firm_name")), None)
    return {**await _portal_payload(code, firm, period), "viewAs": True}


# ── Client portal: rich dashboard (same layout as the TL Client View) ──
# These four endpoints feed ClientDashboard in portal mode. They reuse the
# same builders as /api/client/{name}/* but return ALLOWLISTED fields only:
# no staff/preparer names, no per-person hours, no timesheet notes, no TL
# notes, no sheet ids. The client comes from the session; an admin passes
# ?as=CODE (View as Client) and every such call is audit-logged.

def _portal_target(request: Request, as_code: str | None, what: str):
    """(code, firm, team_id, entry, None) or (.., JSONResponse) on refusal."""
    user = getattr(request.state, "user", None) or {}
    if user.get("role") == "client":
        code, firm = (user.get("client_code") or "").upper(), user.get("firm_name")
    else:
        if user.get("role") and user.get("role") != "admin":
            return None, None, None, None, JSONResponse({"error": "forbidden"}, status_code=403)
        code = (as_code or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9]{2,6}", code):
            return None, None, None, None, JSONResponse(
                {"error": "bad_code", "message": "Admins: pass ?as=CLIENTCODE."}, status_code=400)
        client_accounts.audit("view_as_client", by=_admin_actor(request), client_code=code,
                              endpoint=what, ip=_request_ip(request))
        firm = next((a.get("firm_name") for a in client_accounts.list_accounts()
                     if a.get("client_code") == code and a.get("firm_name")), None)
    team_id, entry = _portal_client_entry(code)
    if not entry:
        return code, firm, None, None, JSONResponse(
            {"error": "client_not_found", "message": f"No client with code {code} is configured."},
            status_code=404)
    return code, firm, team_id, entry, None


def _pick(d: dict | None, keys) -> dict:
    d = d or {}
    return {k: d[k] for k in keys if k in d}


_PORTAL_SUMMARY_KEYS = (
    "totalBillable", "totalNonBillable", "overallEfficiency", "targetHours", "targetHoursFull",
    "estHrsMonthly", "targetUtilPct", "targetStatus", "periodKey", "periodStart", "periodEnd",
    "asOf", "workingDaysTotal", "workingDaysElapsed",
)
_PORTAL_AGE_KEYS = ("today", "1to2days", "3to7days", "8plusDays", "totalOpen", "oldestDays", "oldestQuery")
_PORTAL_DAY_KEYS = ("date", "total", "completed", "fresh", "aging", "overdue", "topQueries",
                    "statusBreakdown", "totalDelays", "inProgress", "awaitingResponse",
                    "hasQuery", "queryPreview", "ageDays")
_PORTAL_DAY_ROW_KEYS = ("queryText", "statusNorm", "ageDays", "raisedDate", "raisedDateFormatted",
                        "isCompleted", "resolvedInDays", "resolvedOnDate", "resolvedOnFormatted")
# No "reason" / "workflow_status": those columns are MoneyPenny's internal triage.
_PORTAL_DELAY_ROW_KEYS = ("serial_no", "date_posted", "date_posted_iso", "question",
                          "client_reply", "mp_reply", "status", "status_raw",
                          "file_name", "close_date", "close_date_iso", "days_aging")


def _portal_display_name(entry: dict, firm: str | None) -> str:
    return firm or re.sub(r"^[A-Z0-9]{2,6}\s*-\s*", "", entry.get("name") or "")


def _portal_lead_names() -> set[str]:
    """Normalized full names of every team lead (for the client's staff table)."""
    try:
        return {_normalize_name(t.get("leadFullName") or "") for t in discover_teams()} - {""}
    except Exception as e:
        print(f"[portal] lead lookup failed: {type(e).__name__}: {e}")
        return set()


def _portal_staff(data: dict, lead_names: set[str]) -> list[dict]:
    """Who worked on this client in the period: name, role, billable and
    non-billable hours. Approved for clients 2026-12-14. Deliberately NOT
    included: committed hours, gap/utilisation (performance metrics), the
    per-person notes, or any breakdown of a person's non-billable time."""
    out = []
    for st in data.get("staff") or []:
        name = (st.get("staff") or "").strip()
        bill, non = float(st.get("billable") or 0), float(st.get("nonBillable") or 0)
        if not name or bill + non <= 0:
            continue
        out.append({"name": name,
                    "role": "Team Lead" if _normalize_name(name) in lead_names else "Preparer",
                    "billable": round(bill, 2), "nonBillable": round(non, 2),
                    "total": round(bill + non, 2)})
    return sorted(out, key=lambda x: -x["total"])


def _portal_clean_client_data(data: dict, code: str, firm: str | None, entry: dict,
                              lead_names: set[str] | None = None) -> dict:
    s = _pick(data.get("summary"), _PORTAL_SUMMARY_KEYS)
    bill, non = float(s.get("totalBillable") or 0), float(s.get("totalNonBillable") or 0)
    projects = []
    for p in data.get("projectsBreakdown") or []:
        projects.append({
            **_pick(p, ("projectName", "hours", "billableHours", "nonBillableHours", "entriesCount")),
            "entries": [_pick(e, ("date", "serviceCode", "hours", "billable")) for e in p.get("entries") or []],
        })
    by_day = []
    for d in data.get("delaysByDay") or []:
        row = _pick(d, _PORTAL_DAY_KEYS)
        row["topQueries"] = [{"text": q.get("text"), "ageDays": q.get("ageDays"), "client": ""}
                             for q in d.get("topQueries") or []]
        row["allRows"] = [_pick(r, _PORTAL_DAY_ROW_KEYS) for r in d.get("allRows") or []]
        by_day.append(row)
    return {
        "clientCode": code,
        "firmName": _portal_display_name(entry, firm),
        "period": data.get("period"),
        "summary": s,
        "totalBillable": round(bill, 2), "totalNonBillable": round(non, 2),
        "totalHours": round(bill + non, 2),
        "projectsBreakdown": projects,
        # The UI only tests these for truthiness; never expose the team id.
        "parentTeamId": "portal" if data.get("parentTeamId") else None,
        "hasEodSheet": bool(data.get("hasEodSheet")),
        "delaysAgeSummary": _pick(data.get("delaysAgeSummary"), _PORTAL_AGE_KEYS),
        "delaysByDay": by_day,
        "staff": _portal_staff(data, lead_names or set()),
        "error": data.get("error"),
    }


@app.get("/api/portal/data")
async def portal_data(request: Request, period: str = "monthly", as_: str | None = Query(default=None, alias="as"),
                      from_: str | None = Query(default=None, alias="from"), to: str | None = None):
    """Rich client dashboard payload: today | weekly | monthly | custom."""
    code, firm, _team, entry, refusal = _portal_target(request, as_, f"data:{period}")
    if refusal:
        return refusal
    name = entry["name"]
    if period == "custom":
        try:
            a = datetime.strptime((from_ or "")[:10], "%Y-%m-%d")
            b = datetime.strptime((to or "")[:10], "%Y-%m-%d")
        except ValueError:
            return JSONResponse({"error": "bad_range", "message": "Use from/to as YYYY-MM-DD."}, status_code=400)
        if b < a or (b - a).days > 400:
            return JSONResponse({"error": "bad_range", "message": "Pick a range of up to 400 days."}, status_code=400)
        data = await client_custom_range(name, a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d"))
    elif period in ("today", "weekly", "monthly"):
        data = await _client_data(name, period)
    else:
        return JSONResponse({"error": "bad_period"}, status_code=400)
    leads = await asyncio.to_thread(_portal_lead_names)
    out = _portal_clean_client_data(data or {}, code, firm, entry, leads)
    # The commitment is a monthly figure, so the progress chart always shows
    # the current month whatever period the tiles use.
    month = data if period == "monthly" else await _client_data(name, "monthly")
    out["progress"] = await _portal_progress(name, (month or {}).get("summary") or {})
    out["progressLabel"] = (month or {}).get("period")
    out["openQuestions"] = await asyncio.to_thread(_portal_open_questions, name)
    return out


@app.get("/api/portal/trend")
async def portal_trend(request: Request, as_: str | None = Query(default=None, alias="as")):
    """6-month billable trend, with per-project (never per-person) rollups."""
    _code, _firm, _team, entry, refusal = _portal_target(request, as_, "trend")
    if refusal:
        return refusal
    data = await client_trend(entry["name"])
    return {"trend": [
        {**_pick(t, ("month", "yearMonth", "hours", "billable", "nonBillable", "total")),
         "byProject": t.get("byProject") or []}
        for t in (data or {}).get("trend") or []
    ]}


@app.get("/api/portal/delays")
async def portal_delays(request: Request, date: str | None = None,
                        as_: str | None = Query(default=None, alias="as")):
    """Delay rows for one day (the aging chart's click-through), this client only."""
    _code, firm, _team, entry, refusal = _portal_target(request, as_, "delays")
    if refusal:
        return refusal
    empty = {"clients": [], "tab_errors": [], "totals": {"total": 0, "open": 0, "in_progress": 0, "completed": 0}}
    team_id, client_key = await asyncio.to_thread(_find_team_for_client, entry["name"])
    if not team_id or not client_key:
        return {**empty, "error": "not_available", "error_detail": "No questions log is set up for your account yet."}
    try:
        d = await asyncio.to_thread(_build_team_delays, team_id, date, client_key)
    except Exception as e:
        print(f"[portal] delays failed for {entry['name']!r}: {type(e).__name__}: {e}")
        return {**empty, "error": "unavailable", "error_detail": "Could not load questions right now."}
    shown = _portal_display_name(entry, firm)
    return {
        "date_filter": d.get("date_filter"),
        "totals": d.get("totals") or empty["totals"],
        "available_weeks": d.get("available_weeks") or [],
        "tab_errors": [],
        "error": "unavailable" if d.get("error") else None,
        "error_detail": "Could not load questions right now." if d.get("error") else None,
        "clients": [{
            "client_name": shown,
            "delays": [{**_pick(r, _PORTAL_DELAY_ROW_KEYS), "client_name": shown} for r in sec.get("delays") or []],
            "open_all_count": sec.get("open_all_count", 0),
        } for sec in d.get("clients") or []],
    }


@app.get("/api/portal/bod-eod")
async def portal_bod_eod(request: Request, as_: str | None = Query(default=None, alias="as")):
    """BOD/EOD review for this client only: committed vs booked hours and the
    planned vs actual file counts. TL notes, MPLLC replies, training, staff
    coverage and the raw sheet grid are left out."""
    _code, firm, team_id, entry, refusal = _portal_target(request, as_, "bod-eod")
    if refusal:
        return refusal
    shown = _portal_display_name(entry, firm)
    base = {"team_id": "portal", "team_label": shown, "clients": [], "summary": {}}
    gid_ref = None
    for nm in [entry.get("name")] + list(entry.get("tsMatch") or []) + [firm]:
        if nm and team_id:
            gid_ref = _resolve_bod_eod_gid(team_id, nm)
            if gid_ref:
                break
    # Team T's sheet uses a free-text layout the structured view can't read.
    if not gid_ref or team_id == "team_t":
        return {**base, "error": "no_bod_eod_mapping",
                "error_detail": "BOD/EOD review isn't set up for your account yet."}
    sheet_id, gid = _bod_eod_source(team_id, gid_ref)
    try:
        csv_text = await asyncio.to_thread(_fetch_bod_eod_csv, sheet_id, gid)
        parsed = _bod_eod_parse_rows(shown, csv_text)
    except Exception as e:
        print(f"[portal] bod-eod failed for {entry['name']!r}: {type(e).__name__}: {e}")
        return {**base, "error": "unavailable", "error_detail": "Could not load the BOD/EOD review right now."}
    entries = []
    for e in parsed.get("entries") or []:
        entries.append({
            **_pick(e, ("date", "committed_hours", "booked_hours", "efficiency_pct", "daily_committed",
                        "daily_booked", "cumulative_committed", "cumulative_booked", "variance_hours",
                        "comparison", "committed_label", "no_work", "status_text")),
            "bod": _pick(e.get("bod"), ("monthly_plan", "daily_plan", "weekly_plan", "special_task_plan")),
            "eod": _pick(e.get("eod"), ("monthly_actual", "daily_actual", "weekly_actual", "special_task_actual")),
        })
    client = {"client_name": shown, "entries": entries,
              "heatmap": _bod_eod_build_heatmaps(entries),
              "summary": parsed.get("summary") or {}}
    return {**base, "clients": [client], "summary": _bod_eod_build_team_summary([client])}


@app.get("/api/admin/client-accounts")
def admin_client_accounts():
    """Client accounts (no password hashes), portal switch, recent audit."""
    return {"portal_enabled": client_accounts.enabled(),
            "accounts": client_accounts.list_accounts(),
            "recent_audit": client_accounts.recent_audit(100)}


@app.post("/api/admin/client-accounts")
def admin_client_accounts_create(request: Request, req: dict = None):
    """Create a client account, or reset its password with "reset": true.
    Body: {email, client_code, name, firm_name, mfa_required?}. Returns the
    generated first password ONCE; only its hash is kept. The client must
    change it at first sign-in."""
    body = req or {}
    code = (body.get("client_code") or "").strip().upper()
    if not body.get("reset") and code and not _portal_client_entry(code)[1]:
        return JSONResponse({"error": f"No client with code {code} is configured."}, status_code=400)
    staff = {e for e in access_control.effective_access()} | set(access_control.USER_ACCESS)
    acc, pw, err = client_accounts.create_or_reset(
        body.get("email") or "", client_code=code, name=body.get("name"),
        firm_name=body.get("firm_name"),
        mfa_required=body.get("mfa_required") if "mfa_required" in body else None,
        by=_admin_actor(request), reset=bool(body.get("reset")), staff_emails=staff)
    if err:
        return JSONResponse({"error": err}, status_code=400)
    return {"ok": True, "account": acc, "one_time_password": pw,
            "portal_enabled": client_accounts.enabled(),
            "note": "Shown once. Send it to the user over a different channel than the email "
                    "address; they must change it at first sign-in."}


@app.post("/api/admin/client-accounts/disable")
def admin_client_accounts_disable(request: Request, req: dict = None):
    """{email, disabled: true|false}. Disabling ends the account's sessions."""
    body = req or {}
    acc = client_accounts.set_disabled(body.get("email") or "", body.get("disabled", True),
                                       _admin_actor(request))
    if not acc:
        return JSONResponse({"error": "no such account"}, status_code=404)
    return {"ok": True, "account": acc}


@app.get("/api/debug/unmapped-clients")
def debug_unmapped_clients():
    """Aggregate hours from this month's timesheet rows by customer name and
    flag the ones that don't resolve to any team in TEAM_CLIENTS. Use this to
    discover clients that need to be added to the per-team config."""
    start, end, _ = date_range_for_period("monthly")
    try:
        rows = get_cached_rows(start, end)
    except Exception as e:
        return {"error": str(e), "rows": []}

    agg: dict[str, dict] = {}
    for r in rows:
        cust = (r.get("customer") or "").strip()
        if not cust:
            continue
        # Internal/admin/breaks/training rows aren't unmapped — they're
        # explicitly categorized as internal work. Skip them here.
        if is_internal_code(cust):
            continue
        team_id = find_team_for_client(cust)
        entry = agg.setdefault(cust, {
            "clientName": cust,
            "totalHours": 0.0,
            "rowCount":   0,
            "teamId":     team_id,
        })
        entry["totalHours"] += float(r.get("hours") or 0)
        entry["rowCount"]   += 1

    unmapped = [
        {**v, "totalHours": round(v["totalHours"], 1)}
        for v in agg.values() if v["teamId"] is None
    ]
    unmapped.sort(key=lambda x: -x["totalHours"])
    return {
        "range":   {"start": start, "end": end},
        "count":   len(unmapped),
        "rows":    unmapped,
    }


@app.get("/api/debug/client-eod")
def debug_client_eod(name: str, period: str = "monthly"):
    """Diagnostic dump for the Client view's "No open delays" bug.

    Walks the same flow the client endpoint uses:
      1. Resolve parent team via find_team_for_client
      2. Look up sheetId + gid from TEAM_LETTER_MAP
      3. Try every candidate tab — including the client's tsMatch aliases —
         and report what each one returned BEFORE _resolve_eod_rows_for_client
         picks one. This exposes whether the picker is grabbing an empty
         per-client tab instead of the populated team-wide tab.
      4. Sample the first 5 rows from the picked tab
      5. Compute the aging summary from those rows

    No side effects, no state changes.
    """
    if period not in ("today", "weekly", "monthly"):
        return {"error": "Invalid period. Use today | weekly | monthly."}

    parent_team_id = find_team_for_client(name)
    out: dict = {
        "client_name":               name,
        "period":                    period,
        "parent_team_id":            parent_team_id,
        "team_sheet_id":             None,
        "team_sheet_gid":            None,
        "ts_match_aliases":          [],
        "candidates_attempted":      [],
        "tab_matching_strategy_used": None,
        "matched_tab_label":         None,
        "raw_eod_rows_in_picked_tab": 0,
        "first_5_raw_rows":          [],
        "rows_after_client_filter":  None,
        "filter_criteria_tried":     "none (current code does not row-filter by client — all team-EOD rows are passed through to compute_delays_aging)",
        "delaysAgeSummary_computed": None,
        "delaysByDay_nonempty_days": 0,
    }
    if not parent_team_id:
        out["note"] = ("find_team_for_client returned None — client not "
                       "resolved to any team. /api/debug/unmapped-clients shows "
                       "the customer name as it appears in timesheets.")
        return out

    cfg = TEAM_LETTER_MAP.get(parent_team_id) or {}
    sid = cfg.get("sheetId")
    gid = cfg.get("gid")
    out["team_sheet_id"]  = (sid[:8] + "…") if sid else None
    out["team_sheet_gid"] = gid
    if not sid:
        out["note"] = f"TEAM_LETTER_MAP[{parent_team_id}] has no sheetId — "\
                       f"set SHEET_{parent_team_id.upper()} env var or hardcode."
        return out

    # Gather every tab candidate that _resolve_eod_rows_for_client uses, PLUS
    # the tsMatch aliases for this client (which the picker doesn't currently
    # try — that's the suspect).
    aliases: list[str] = []
    for client_cfg in (TEAM_CLIENTS.get(parent_team_id) or []):
        if (client_cfg.get("name") or "").strip() == name.strip():
            aliases = list(client_cfg.get("tsMatch") or [])
            break
        # Fuzzy match the canonical client name too
        if name and fuzzy_contains(client_cfg.get("name") or "", name):
            aliases = list(client_cfg.get("tsMatch") or [])
            break
    out["ts_match_aliases"] = aliases

    candidates: list[tuple[str, dict]] = []
    candidates.append((f"tab='{name}'",          {"tab": name}))
    candidates.append((f"tab='{name} Delays'",  {"tab": f"{name} Delays"}))
    for alias in aliases:
        candidates.append((f"tab='{alias}'",         {"tab": alias}))
        candidates.append((f"tab='{alias} Delays'", {"tab": f"{alias} Delays"}))
    if gid:
        candidates.append((f"gid={gid}",            {"gid": gid}))
    candidates.append(("default-first-tab",         {}))

    # Walk every candidate. Capture raw CSV + parsed-row counts + URL used,
    # so the response shows whether truncation is happening at the gviz/export
    # layer (raw CSV is short) or further down in our parser (raw CSV is long
    # but parsed rows aren't).
    today_d = datetime.now()
    recent_cutoff = today_d - timedelta(days=90)
    attempts: list[dict] = []
    picked: dict | None = None
    picked_rows: list[dict] = []
    picked_label: str | None = None
    picked_csv: str = ""
    best_score: tuple[int, int] = (-1, -1)

    for label, kwargs in candidates:
        attempt: dict = {
            "candidate":  label,
            "url":        None,
            "csv_bytes":  0,
            "csv_lines":  0,
            "totalRows":  0,
            "recentRows": 0,
            "error":      None,
        }
        try:
            csv_text, url_used = _fetch_eod_csv(sid, **kwargs)
            attempt["url"]       = url_used
            attempt["csv_bytes"] = len(csv_text)
            attempt["csv_lines"] = csv_text.count("\n") + (1 if csv_text else 0)
            # Parse via the same logic get_eod_data uses, so attempts mirror live behavior
            rows = get_eod_data(sid, **kwargs) if csv_text else []
            attempt["totalRows"] = len(rows)
            for r in rows:
                d = _parse_eod_date(r.get("date") or r.get("dateRaw") or "")
                if d and d >= recent_cutoff:
                    attempt["recentRows"] += 1
            score = (attempt["recentRows"], attempt["totalRows"])
            if score > best_score:
                best_score = score
                picked = attempt
                picked_rows = rows
                picked_label = label
                picked_csv = csv_text
        except EodSheetError as e:
            attempt["error"] = e.reason
        except Exception as e:
            attempt["error"] = f"{type(e).__name__}: {e}"
        attempts.append(attempt)

    out["candidates_attempted"]      = attempts
    out["attempts"]                  = attempts  # alias the user asked for
    out["tab_matching_strategy_used"] = picked_label or "none"
    out["matched_tab_label"]          = picked_label
    out["picked_url"]                 = picked.get("url") if picked else None
    out["raw_eod_rows_in_picked_tab"] = len(picked_rows)
    out["first_5_raw_rows"]           = picked_rows[:5]
    out["last_5_raw_rows"]            = picked_rows[-5:] if len(picked_rows) > 5 else []
    out["raw_csv_total_bytes"]        = len(picked_csv)
    out["raw_csv_first_500_chars"]    = picked_csv[:500]
    out["raw_csv_last_500_chars"]     = picked_csv[-500:] if len(picked_csv) > 500 else picked_csv

    # Now run compute_delays_aging exactly as the live endpoint does
    start, end, _ = date_range_for_period(period)
    aging = compute_delays_aging(picked_rows, start, end)
    summary = aging["delaysAgeSummary"]
    by_day = aging["delaysByDay"]
    out["delaysAgeSummary_computed"] = summary
    out["delaysByDay_nonempty_days"] = sum(
        1 for d in by_day if d.get("total", 0) > 0
    )
    out["period_window"] = {"start": start, "end": end}

    # ── Diagnostic counters ────────────────────────────────────────
    # Reports how every row was classified so we can see which path fired
    # (explicit column-L, notes heuristic, or blank).
    status_dist: dict[str, int] = {}
    status_norm_dist: dict[str, int] = {}
    status_source_dist: dict[str, int] = {}
    raw_status_sample: list[str] = []
    period_start_d = _parse_eod_date(start)
    period_end_d   = _parse_eod_date(end)
    period_filtered: list[dict] = []
    open_in_period: list[dict] = []
    completed_in_period = 0
    in_progress_in_period = 0
    awaiting_in_period = 0
    blank_status_in_period = 0
    for r in picked_rows:
        raw = (r.get("eodStatus") or "").strip()
        norm = (r.get("statusNorm") or "")
        src  = (r.get("statusNormSource") or "blank")
        status_dist[raw or "<blank>"] = status_dist.get(raw or "<blank>", 0) + 1
        status_norm_dist[norm or "<blank>"] = status_norm_dist.get(norm or "<blank>", 0) + 1
        status_source_dist[src] = status_source_dist.get(src, 0) + 1
        if raw and len(raw_status_sample) < 10 and raw not in raw_status_sample:
            raw_status_sample.append(raw)
        # Period filter
        d = _parse_eod_date(r.get("date") or r.get("dateRaw") or "")
        if not d or not period_start_d or not period_end_d:
            continue
        if d < period_start_d or d > period_end_d:
            continue
        period_filtered.append(r)
        if norm == "completed":
            completed_in_period += 1
        elif norm == "in_progress":
            in_progress_in_period += 1
            open_in_period.append(r)
        elif norm == "awaiting_response":
            awaiting_in_period += 1
            open_in_period.append(r)
        else:
            blank_status_in_period += 1

    total_rows  = len(picked_rows)
    blank_count = status_dist.get("<blank>", 0)
    data_quality_warning: str | None = None
    if total_rows and blank_count / total_rows >= 0.20:
        pct = round(blank_count * 100 / total_rows)
        data_quality_warning = (
            f"{blank_count} of {total_rows} rows ({pct}%) have blank EOD "
            f"Status (column L). Classifying via notes heuristic. Recommend "
            f"{parent_team_id or 'the team'} fill column L for accurate aging."
        )

    out["status_distribution"]        = status_dist
    out["statusNorm_distribution"]    = status_norm_dist
    out["statusNormSource_distribution"] = status_source_dist
    out["raw_status_distinct_sample"] = raw_status_sample
    out["data_quality_warning"]       = data_quality_warning
    out["period_filtered_row_count"]  = len(period_filtered)
    out["period_filter_breakdown"]    = {
        "completed":             completed_in_period,
        "in_progress":           in_progress_in_period,
        "awaiting_response":     awaiting_in_period,
        "blank_status":          blank_status_in_period,
    }
    out["open_rows_in_period"]        = len(open_in_period)
    out["first_3_open_rows_in_period"] = open_in_period[:3]
    out["first_3_in_period_rows_full"] = period_filtered[:3]

    return out


@app.get("/api/debug/employee-raw")
def debug_employee_raw(team_id: str, name: str, period: str = "monthly"):
    """Diagnostic dump for the Daily Hours chart bug. Returns the raw rows the
    employee endpoint sees, what format their `date` field is in, which match
    strategy fired, and what dailyHours[] would compute to. Read-only — does
    not change any state. Hit this when totals show real hours but Daily Hours
    renders empty."""
    if period not in ("today", "weekly", "monthly"):
        return {"error": "Invalid period. Use today | weekly | monthly."}
    if team_id not in TEAM_LETTER_MAP:
        return {"error": f"unknown team_id {team_id}"}

    start, end, label = date_range_for_period(period)
    try:
        rows = get_cached_rows(start, end)
    except Exception as e:
        return {"error": f"get_cached_rows failed: {e}", "team_id": team_id}

    emp_rows, strategy = _match_employee_rows(rows, name)

    # Sample the first 5 matched rows verbatim (everything parse_rows produced).
    # Strip the cached `_assignedTeam` helper field if present, but keep
    # everything else so the user can see what the upstream returned.
    def _sanitize(r: dict) -> dict:
        return {k: v for k, v in r.items() if not k.startswith("_")}

    sample = [_sanitize(r) for r in emp_rows[:5]]

    # Distinct date values seen, capped at 10
    seen_dates: list = []
    seen_set: set = set()
    empty_count = 0
    for r in emp_rows:
        d = r.get("date")
        if not d:
            empty_count += 1
            continue
        if d in seen_set:
            continue
        seen_set.add(d)
        if len(seen_dates) < 10:
            seen_dates.append(d)

    date_field_present = any(("date" in r) for r in emp_rows)

    # Re-run the daily-buckets logic from _build_employee_response so we can
    # report dailyHours_returned without round-tripping through the endpoint.
    daily_buckets: dict = {}
    undated_hours = 0.0
    for r in emp_rows:
        d = _normalize_date(r.get("date"))
        h = float(r.get("hours") or 0)
        if not d:
            undated_hours += h
            continue
        bucket = daily_buckets.setdefault(d, {"hours": 0.0, "billable": 0.0, "nonBillable": 0.0})
        bucket["hours"] += h
        if r.get("billable"):
            bucket["billable"] += h
        else:
            bucket["nonBillable"] += h

    daily_out: list = []
    try:
        start_d = datetime.strptime(start, "%Y-%m-%d")
        end_d   = datetime.strptime(end,   "%Y-%m-%d")
        today_d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        cap     = min(end_d, today_d)
        cur = start_d
        while cur <= cap:
            key = cur.strftime("%Y-%m-%d")
            b = daily_buckets.get(key, {"hours": 0.0, "billable": 0.0, "nonBillable": 0.0})
            daily_out.append({
                "date":        key,
                "hours":       round(b["hours"], 1),
                "billable":    round(b["billable"], 1),
                "nonBillable": round(b["nonBillable"], 1),
            })
            cur += timedelta(days=1)
    except Exception as e:
        daily_out = [{"error": f"date loop failed: {e}"}]

    nonzero_count = sum(1 for d in daily_out if d.get("hours", 0) > 0)
    total_h = round(sum(float(r.get("hours") or 0) for r in emp_rows), 1)

    # Also probe _normalize_date on each unique date string so the user can see
    # which raw formats survive normalization and which collapse to "".
    norm_probe = []
    for d in seen_dates:
        norm_probe.append({"raw": d, "normalized": _normalize_date(d)})

    return {
        "name_searched":                name,
        "name_matching_strategy_used":  strategy,
        "matched_rows_count":           len(emp_rows),
        "first_5_matched_rows":         sample,
        "date_field_values_sample":     seen_dates,
        "date_field_present_in_rows":   date_field_present,
        "date_field_empty_count":       empty_count,
        "normalize_date_probe":         norm_probe,
        "period_start":                 start,
        "period_end":                   end,
        "period_label":                 label,
        "today":                        datetime.now().strftime("%Y-%m-%d"),
        "dailyHours_returned":          daily_out,
        "dailyHours_nonzero_count":     nonzero_count,
        "totalHours_computed":          total_h,
        "undated_hours":                round(undated_hours, 1),
        "total_rows_in_period":         len(rows),
    }


@app.get("/api/debug/client-coverage")
def debug_client_coverage(team_id: str):
    """Per-configured-client coverage report for one team.

    For every entry in TEAM_CLIENTS[team_id]: list the timesheet customer
    names that fuzzy-matched its tsMatch, how many rows hit, and total hours.
    Also lists unmapped customers (rows whose customer didn't fuzzy-match any
    of this team's configured clients but DO belong to one of the team's
    members per row_belongs_to_team).
    """
    if team_id not in TEAM_LETTER_MAP:
        return {"error": f"unknown team_id {team_id}"}
    start, end, _ = date_range_for_period("monthly")
    try:
        rows = get_cached_rows(start, end)
    except Exception as e:
        return {"error": str(e), "team_id": team_id}

    cfg_list = TEAM_CLIENTS.get(team_id) or []
    per_client: dict[str, dict] = {
        c["name"]: {
            "name":             c["name"],
            "tsMatch":          list(c.get("tsMatch") or []),
            "matchedCustomers": set(),
            "rowsMatched":      0,
            "hours":            0.0,
        }
        for c in cfg_list
    }
    unmapped: dict[str, dict] = {}

    for r in rows:
        if not row_belongs_to_team(r, team_id):
            continue
        cust = (r.get("customer") or "").strip()
        if not cust:
            continue
        h = float(r.get("hours") or 0)
        if h <= 0:
            continue
        resolved = _resolve_client_for_team(team_id, cust, r.get("desc") or "")
        if resolved and resolved in per_client:
            entry = per_client[resolved]
            entry["matchedCustomers"].add(cust)
            entry["rowsMatched"] += 1
            entry["hours"]       += h
        else:
            u = unmapped.setdefault(cust, {
                "customerName": cust, "hours": 0.0, "rowCount": 0,
            })
            u["hours"]    += h
            u["rowCount"] += 1

    configured_out = []
    for name, e in per_client.items():
        configured_out.append({
            "name":             name,
            "tsMatch":          e["tsMatch"],
            "matchedCustomers": sorted(e["matchedCustomers"]),
            "rowsMatched":      e["rowsMatched"],
            "hours":            round(e["hours"], 1),
        })
    configured_out.sort(key=lambda x: -x["hours"])

    unmapped_out = [
        {**v, "hours": round(v["hours"], 1)}
        for v in unmapped.values()
    ]
    unmapped_out.sort(key=lambda x: -x["hours"])

    return {
        "team_id":             team_id,
        "team_label":          TEAM_LETTER_MAP[team_id].get("label", team_id),
        "range":               {"start": start, "end": end},
        "configured_clients":  configured_out,
        "unmapped_customers":  unmapped_out,
    }


@app.get("/api/admin-hour")
async def admin_hour_endpoint(week_offset: int = 0):
    """Aggregated weekly-review view across every team in TEAM_ORDER.

    Returns one entry per team with isFilled + review payload, plus a summary
    that the AdminHourPage uses for the cards and compliance chart. Fetches
    each team's review in parallel via asyncio.gather so total latency is
    bounded by the slowest single fetch, not the sum.
    """
    if week_offset < 0:
        week_offset = 0
    team_ids = list(TEAM_ORDER)

    async def _one(tid: str) -> dict:
        try:
            review = await asyncio.to_thread(get_weekly_review, tid, week_offset)
        except Exception as e:
            return {"teamId": tid, "isFilled": False, "review": None, "error": str(e)}
        return {
            "teamId":     tid,
            "teamLabel":  TEAM_LETTER_MAP.get(tid, {}).get("label", tid),
            "leadName":   TEAM_LETTER_MAP.get(tid, {}).get("leadName", ""),
            "isFilled":   bool(review.get("isFilled")),
            "review":     review,
        }

    teams = await asyncio.gather(*(_one(tid) for tid in team_ids))

    teams_filled = sum(1 for t in teams if t["isFilled"])
    total_teams  = len(teams)
    compliance   = round(teams_filled * 100 / total_teams) if total_teams else 0

    # Rough cross-team aggregates: count how many sections-with-any-text
    # appear in the patterns / commitments / quality buckets. Best-effort
    # signal; not a strict definition.
    # NOTE: each section field is now {text, lines}, not a plain string, so
    # we go through _section_field_text() instead of calling .strip() on it.
    issues_found    = 0
    sop_gaps        = 0
    commitments_ct  = 0
    for t in teams:
        review = t.get("review") or {}
        sections = review.get("sections") or {}
        patterns = sections.get("patterns") or {}
        if _section_field_text(patterns.get("sopGap")):
            sop_gaps += 1
        if _section_field_text(patterns.get("complaintTheme")):
            issues_found += 1
        if _section_field_text(patterns.get("singlePointFailure")):
            issues_found += 1
        for _field, txt in (sections.get("commitments") or {}).items():
            if _section_field_text(txt):
                commitments_ct += 1

    # Use the first filled team's weekRange as the cross-team range label,
    # since all leads ought to be writing about the same calendar week.
    week_range_label = ""
    for t in teams:
        if t["isFilled"] and (t.get("review") or {}).get("weekRange"):
            week_range_label = t["review"]["weekRange"]
            break

    return {
        "weekRange":   week_range_label,
        "weekOffset":  week_offset,
        "summary": {
            "teamsFilled":       teams_filled,
            "totalTeams":        total_teams,
            "compliancePct":     compliance,
            "totalIssuesFound":  issues_found,
            "totalCommitments":  commitments_ct,
            "totalSopGaps":      sop_gaps,
        },
        "teams":       teams,
    }


# ── Whale (usewhale.io) SOPs ──────────────────────────────────
# Auth: protected by the global require_auth middleware on /api/* —
# no explicit Depends(verify_token) needed. Graceful errors: every
# endpoint returns a structured JSON `error` field on failure rather
# than raising HTTPException, so the frontend banner can stay parseable.

@app.get("/api/whale/status")
async def whale_status_endpoint():
    """Reports whether the Whale API credentials are set and reachable."""
    api = WhaleAPI()
    configured = api._is_configured()
    if not configured:
        return {
            "configured":       False,
            "token_set":        api.token        not in ("", "PENDING", None),
            "workspace_id_set": api.workspace_id not in ("", "PENDING", None),
            "message":          "WHALE_API_TOKEN and WHALE_WORKSPACE_ID env vars not set on the server. Awaiting credentials.",
        }
    try:
        health = await asyncio.to_thread(api.get_health)
        return {"configured": True, "reachable": True, "health": health}
    except WhaleAPIError as e:
        return {"configured": True, "reachable": False, "error": str(e)}
    except Exception as e:
        return {"configured": True, "reachable": False, "error": f"{type(e).__name__}: {e}"}


@app.get("/api/whale/boards")
async def whale_boards_endpoint():
    """Lists all Whale boards (root containers of libraries → playbooks → cards)."""
    api = WhaleAPI()
    try:
        boards = await asyncio.to_thread(api.get_boards)
        return {"boards": boards, "count": len(boards)}
    except WhaleAPIError as e:
        return {"error": "whale_api_error", "error_detail": str(e), "boards": [], "count": 0}
    except Exception as e:
        return {"error": "unhandled", "error_detail": f"{type(e).__name__}: {e}", "boards": [], "count": 0}


@app.get("/api/whale/sops")
async def whale_sops_endpoint(refresh: bool = False):
    """Returns the flattened list of every SOP card across every board/library/
    playbook. Cached for 1 h; pass ?refresh=true to bust the cache."""
    try:
        sops = await asyncio.to_thread(get_all_sops_cached, refresh)
        return {"sops": sops, "count": len(sops), "cached": not refresh}
    except WhaleAPIError as e:
        return {"error": "whale_api_error", "error_detail": str(e), "sops": [], "count": 0}
    except Exception as e:
        return {"error": "unhandled", "error_detail": f"{type(e).__name__}: {e}", "sops": [], "count": 0}


@app.get("/api/whale/audit/outdated")
async def whale_audit_outdated_endpoint(months: int = 6):
    """Returns SOPs whose last_updated is older than `months` ago. Sorted by
    days_old desc. Cached via the shared SOPs cache."""
    try:
        all_sops = await asyncio.to_thread(get_all_sops_cached, False)
    except WhaleAPIError as e:
        return {"error": "whale_api_error", "error_detail": str(e),
                "outdated_sops": [], "count": 0, "cutoff_months": months}
    except Exception as e:
        return {"error": "unhandled", "error_detail": f"{type(e).__name__}: {e}",
                "outdated_sops": [], "count": 0, "cutoff_months": months}

    cutoff = datetime.now() - timedelta(days=max(1, months) * 30)
    outdated: list[dict] = []
    for sop in all_sops:
        ts = sop.get("last_updated")
        if not ts:
            continue
        try:
            last_updated = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            # strip tz so we can compare with a naive datetime.now()
            last_updated_naive = last_updated.replace(tzinfo=None)
            if last_updated_naive < cutoff:
                outdated.append({
                    **sop,
                    "days_old": (datetime.now() - last_updated_naive).days,
                })
        except (ValueError, TypeError):
            continue
    outdated.sort(key=lambda s: -(s.get("days_old") or 0))
    return {
        "outdated_sops": outdated,
        "count":         len(outdated),
        "cutoff_months": months,
    }


@app.post("/api/whale/refresh-cache")
async def whale_refresh_cache_endpoint():
    """Force-refresh the SOPs cache. Returns the new count."""
    try:
        clear_sops_cache()
        sops = await asyncio.to_thread(get_all_sops_cached, True)
        return {"refreshed": True, "count": len(sops)}
    except WhaleAPIError as e:
        return {"refreshed": False, "error": "whale_api_error", "error_detail": str(e)}
    except Exception as e:
        return {"refreshed": False, "error": "unhandled", "error_detail": f"{type(e).__name__}: {e}"}


_DEPARTURE_ANALYSIS_TIMEOUT_SECS = 45.0


@app.get("/api/analysis/client-departure/{client_slug}")
async def client_departure_endpoint(client_slug: str):
    """AI-driven root-cause analysis for a departing client. Aggregates ~6
    months of timesheet hours, EOD entries, weekly-review mentions, and
    delay history, then asks Groq to identify root causes, missed warnings,
    recovery options, and prevention rules. Cached 1 h per slug.

    Always returns 200; structured `error` field on any failure path.

    Wrapped in asyncio.wait_for because the cold-start 6-month timesheet
    fetch can hit upstream rate limits (timesheets.com returns 420 and
    fetch_timesheet sleeps 60s before retrying). Without a hard ceiling the
    frontend gets stuck on the loading spinner indefinitely. The underlying
    sync work continues after timeout — the next request reuses the cache."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(analyze_client_departure, client_slug),
            timeout=_DEPARTURE_ANALYSIS_TIMEOUT_SECS,
        )
    except asyncio.TimeoutError:
        return JSONResponse({
            "client_slug":  client_slug,
            "error":        "analysis_timeout",
            "error_detail": (
                f"Aggregating 6 months of timesheet + EOD + weekly-review data "
                f"took longer than {int(_DEPARTURE_ANALYSIS_TIMEOUT_SECS)}s. "
                "This usually means the timesheet upstream is rate-limited — "
                "the fetch is still running in the background and the result "
                "will land in the cache shortly. Retry in 1-2 minutes; "
                "subsequent calls hit the warm cache and complete in <5s."
            ),
        }, status_code=200)
    except Exception as e:
        import traceback
        return JSONResponse({
            "client_slug":    client_slug,
            "error":          "outer_unhandled",
            "error_class":    type(e).__name__,
            "error_message":  str(e),
            "traceback_tail": traceback.format_exc().splitlines()[-6:],
        }, status_code=200)


# ── BOD/EOD Review fetch + parse ─────────────────────────────────────
_bod_eod_csv_cache: dict[tuple[str, str], dict] = {}
_BOD_EOD_CSV_TTL = 60  # match Weekly Checklist — TLs edit these live


def _fetch_bod_eod_csv(sheet_id: str, gid: str) -> str:
    """Cached CSV export for a BOD/EOD client tab. 60s TTL per (sheet, gid).
    Returns '' on any failure so downstream parsing yields an empty client
    (the endpoint still 200s with a friendly entries=[] shape)."""
    return _cached_sheet_csv(_bod_eod_csv_cache, _BOD_EOD_CSV_TTL, sheet_id, gid, "bod-eod")


_BOD_EOD_DATE_RE = re.compile(r"^\d{1,2}[/-]\d{1,2}[/-]\d{2,4}$")


def _bod_eod_is_data_row(date_str: str) -> bool:
    """Accept rows whose first cell looks like a date. Rejects header rows,
    blanks, and Penny's 'sample row' marker (0/0/00)."""
    if not date_str:
        return False
    s = date_str.strip()
    if not s or s.lower() in {"date", "0/0/00", "0/0/0000"}:
        return False
    return bool(_BOD_EOD_DATE_RE.match(s))


# Canonical status-block category keys. Real sheets use variants like
# "Total no. of files", "Not yet started", "Review pending", "Posted Query
# (Client)" — we normalize so the heatmap aligns BOD vs EOD on the same
# category rows regardless of TL phrasing.
_BOD_EOD_CATEGORY_RULES = (
    # (canonical key, list of lowercased substrings any of which matches)
    ("Total Files",      ("total no", "total file", "no. of files", "number of files")),
    ("Not Started",      ("not yet started", "not started", "yet to start")),
    ("In Process",       ("in process", "in progress", "in-process")),
    ("Review",           ("review pending", "review")),
    # "posted qu" also catches the "Posted quey" typo on Team D's AIS tab.
    ("Posted Query",     ("posted query", "posted qu", "query posted", " query")),
    ("Client Responded", ("client responded", "client response", "responded")),
    ("Completed",        ("completed", "done")),
    ("Est Hours",        ("est hour", "est hrs", "est. hours", "estimated hour")),
    ("Booked Hours",     ("booked hour", "booked hrs")),
    ("Daily Tasks",      ("daily task",)),
    ("Payroll",          ("payroll",)),
    ("Allocation",       ("allocation",)),
)

# Whole-word matches: "AP" / "AR" / "MB" are common 2-letter task codes the
# substring rule would over-match (e.g. "AP" hits "approved"). Handled
# separately below.
_BOD_EOD_EXACT_RULES = (
    ("AP", "ap"),
    ("AR", "ar"),
    ("MB", "mb"),
)

# Tighter than the spec's regex — accepts an "X - 5" / "X: 5" pair where the
# value is the first standalone number on the line, ignoring suffix notes
# like "3 (On Hold)" or "5 files".
_BOD_EOD_STATUS_RE = re.compile(
    r"^\s*([^\-:]+?)\s*[-:]\s*([\d.,]+)"
)


def _bod_eod_canonical_key(label: str) -> str:
    """Map a TL's free-text label to one of the canonical category keys so
    the heatmap can stack BOD vs EOD on the same row. Falls back to the raw
    label (title-cased) when nothing matches — that lets new categories
    surface without dropping data."""
    if not label:
        return label
    s = label.strip().lower()
    s_compact = s.replace(" ", "")
    # Whole-word matches first (so "AP" doesn't get swallowed by a substring
    # rule below).
    for canon, exact in _BOD_EOD_EXACT_RULES:
        if s == exact:
            return canon
    for canon, needles in _BOD_EOD_CATEGORY_RULES:
        for n in needles:
            # Match with and without spaces — TLs occasionally type
            # "Bookedhours" or "totalfiles" with collapsed spacing.
            if n in s or n.replace(" ", "") in s_compact:
                return canon
    return label.strip()


def _bod_eod_parse_status_block(text: str) -> dict:
    """Parse a multi-line status block.

    Real cells look like:
        Total no. of files - 10
        Not yet started - 3 (On Hold)
        In process: 6
        Completed - 3

    Returns the canonical-key map: {'Total Files': 10, 'Not Started': 3,
    'In Process': 6, 'Completed': 3}. Lines we can't parse are dropped —
    descriptive notes ("Awaiting QC review") would pollute heatmap columns
    otherwise. Numeric coercion strips commas."""
    if not text:
        return {}
    out: dict = {}
    master_total_files = False  # a "Total no. of files" line locks the count
    for raw in str(text).split("\n"):
        line = raw.strip()
        if not line:
            continue
        # TLs append a "Prior Month" section (last month's leftovers). It is
        # NOT this month's status — summing it in inflated Review / Posted
        # Query (AIS: Review 4 + 1 shown as 5) and made the statuses add up to
        # more than Total Files. Everything from that line on is ignored.
        if line.lower().replace(" ", "").startswith("priormonth"):
            break
        m = _BOD_EOD_STATUS_RE.match(line)
        if not m:
            continue
        label_raw = m.group(1).strip()
        num_raw   = m.group(2).strip().replace(",", "")
        try:
            value = float(num_raw)
        except ValueError:
            continue
        if value != value:  # NaN check
            continue
        key = _bod_eod_canonical_key(label_raw)
        if not key:
            continue
        # "Total Files" must NOT be summed: a sheet has ONE master total
        # ("Total no. of files - 62"), often followed by per-week breakdowns
        # ("Total Files - 27" / "18" / "17") that would otherwise add up to a
        # bogus 124. The master ("no. of files"/"number of files") wins and
        # locks the value; absent a master, take the MAX (never the sum).
        if key == "Total Files":
            ll = label_raw.lower()
            is_master = ("no" in ll and "file" in ll) or "number of file" in ll
            if is_master:
                out["Total Files"] = value
                master_total_files = True
            elif not master_total_files:
                out["Total Files"] = max(out.get("Total Files", 0.0), value)
            continue
        # Sum duplicate rows for other keys (rare — sometimes TLs split
        # "In process - 2" across two lines).
        out[key] = out.get(key, 0.0) + value
    return out


# Status values TLs write in words instead of a count. "Total no. of files -
# No Work" means the client had no work that day: shown as-is, never as 0.
_BOD_EOD_TEXT_STATUS_RE = re.compile(r"^\s*([^\-:]+?)\s*[-:]\s*([A-Za-z][A-Za-z .'/]{1,38})\s*$")


def _bod_eod_status_text(text: str) -> dict:
    """{canonical key: text} for status lines whose value is words, not a
    number ("Total no. of files - No Work"). Companion to
    _bod_eod_parse_status_block, which keeps only the numeric lines."""
    out: dict = {}
    for raw in str(text or "").split("\n"):
        line = raw.strip()
        if line.lower().replace(" ", "").startswith("priormonth"):
            break
        if not line or _BOD_EOD_STATUS_RE.match(line):
            continue
        m = _BOD_EOD_TEXT_STATUS_RE.match(line)
        if m:
            key = _bod_eod_canonical_key(m.group(1).strip())
            if key:
                out.setdefault(key, m.group(2).strip())
    return out


def _bod_eod_is_no_work(*texts: dict) -> bool:
    return any(str(v).strip().lower() == "no work" for t in texts for v in (t or {}).values())


def _bod_eod_committed_label(raw: str) -> str:
    """'Hrly' (or any other non-numeric Committed Hours value) as written,
    for a badge; "" when the cell is a number or blank. Hourly clients have
    no fixed target, so the numeric committed stays 0 and is never summed."""
    s = (raw or "").strip()
    if not s:
        return ""
    try:
        float(s.replace(",", ""))
        return ""
    except ValueError:
        return s[:20]


def _bod_eod_cell(row: list[str], idx: int) -> str:
    """Safe row[idx] with whitespace strip — sheets pad short rows so we
    can't rely on len(row)."""
    if idx < len(row):
        v = row[idx]
        return v.strip() if isinstance(v, str) else (str(v) if v is not None else "")
    return ""


def _bod_eod_float(row: list[str], idx: int) -> float:
    raw = _bod_eod_cell(row, idx).replace(",", "").strip()
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _bod_eod_build_comparison(bod: dict, eod: dict) -> dict:
    """Plan-vs-actual for the rows we can chart. Walks the UNION of keys
    that appeared on either side so descriptive labels added later still
    surface — but only numeric pairs make it into the comparison."""
    plan = bod.get("monthly_plan") or {}
    act  = eod.get("monthly_actual") or {}
    keys = []
    seen = set()
    for k in list(plan.keys()) + list(act.keys()):
        if k not in seen:
            seen.add(k)
            keys.append(k)
    out: dict = {}
    for k in keys:
        p = plan.get(k, 0)
        a = act.get(k, 0)
        if isinstance(p, (int, float)) and isinstance(a, (int, float)):
            out[k] = {"planned": float(p), "actual": float(a), "diff": float(a) - float(p)}
    return out


def _bod_eod_parse_rows(client_name: str, csv_text: str) -> dict:
    """Drive the parse: skip the 2 header rows the sheet template ships with,
    then turn each data row into a structured entry."""
    entries: list[dict] = []
    # Verbatim column grid (header row + data rows), independent of the
    # position-based structured parse below. Teams whose sheet layout diverges
    # from the standard template (e.g. Team T, whose status columns sit at
    # different indices and use a free-text format) render this grid directly
    # so every real column is visible even when the structured parse can't
    # align it. Header is taken from the first row of the tab.
    raw_headers: list[str] = []
    raw_rows: list[list[str]] = []
    prev_row_dt: datetime | None = None   # for the backwards-year typo repair
    if csv_text:
        reader = csv.reader(io.StringIO(csv_text))
        rows = list(reader)
        if rows:
            raw_headers = [(h or "").strip() for h in rows[0]]
        ncols = len(raw_headers)
        # Header rows: typical sheet template has 2 header rows. We
        # tolerate variance by detecting the first data row (date-looking
        # first cell) rather than hard-coded skip.
        for raw in rows:
            if not raw:
                continue
            date_str = _bod_eod_cell(raw, 0)
            if not _bod_eod_is_data_row(date_str):
                continue
            row_dt = _parse_eod_date(date_str)
            # Rows only move forward in time. A year that jumps backwards is a
            # typo ("9/29/06" on AIS) — take the previous row's year so the row
            # isn't filed under 2006 and dropped from this month's views.
            if row_dt and prev_row_dt and row_dt.year < prev_row_dt.year:
                try:
                    fixed = row_dt.replace(year=prev_row_dt.year)
                except ValueError:
                    fixed = None
                if fixed and fixed >= prev_row_dt:
                    row_dt = fixed
                    date_str = f"{fixed.month}/{fixed.day}/{fixed.year}"
            if row_dt:
                prev_row_dt = row_dt
            # TLs pre-fill tomorrow's date row. Skip rows dated after today
            # (IST, the TLs' day) — otherwise the "Today" view, which takes the
            # last row, shows that blank row's zeros.
            if row_dt and row_dt.date() > _ist_now().date():
                continue
            raw_rows.append([_bod_eod_cell(raw, i) for i in range(ncols)])
            committed = _bod_eod_float(raw, 1)
            booked    = _bod_eod_float(raw, 2)
            bod = {
                "practice_protect":   _bod_eod_cell(raw, 3),
                "email_checked":      _bod_eod_cell(raw, 4),
                "staff_coverage":     _bod_eod_cell(raw, 5),
                "monthly_plan":       _bod_eod_parse_status_block(_bod_eod_cell(raw, 6)),
                "daily_plan":         _bod_eod_parse_status_block(_bod_eod_cell(raw, 7)),
                "weekly_plan":        _bod_eod_parse_status_block(_bod_eod_cell(raw, 8)),
                "special_task_plan":  _bod_eod_cell(raw, 9),
            }
            eod = {
                "whale_updates":        _bod_eod_cell(raw, 10),
                "timesheets":           _bod_eod_cell(raw, 11),
                "review":               _bod_eod_cell(raw, 12),
                "workflow":             _bod_eod_cell(raw, 13),
                "monthly_actual":       _bod_eod_parse_status_block(_bod_eod_cell(raw, 14)),
                "daily_actual":         _bod_eod_parse_status_block(_bod_eod_cell(raw, 15)),
                "weekly_actual":        _bod_eod_parse_status_block(_bod_eod_cell(raw, 16)),
                "special_task_actual":  _bod_eod_cell(raw, 17),
            }
            # Some TLs keep the file counts in the DAILY column and leave Monthly
            # as "NIL" (Team C's Financial Synergy). The dashboard's file-status
            # row reads monthly_plan / monthly_actual, so fall back to the daily
            # block when the monthly one carries no counts.
            if not bod["monthly_plan"] and bod["daily_plan"]:
                bod["monthly_plan"] = dict(bod["daily_plan"])
            if not eod["monthly_actual"] and eod["daily_actual"]:
                eod["monthly_actual"] = dict(eod["daily_actual"])
            # Worded statuses ("Total no. of files - No Work") the numeric
            # parse drops. Kept separately so the counts stay numbers.
            status_text = {
                "bod": _bod_eod_status_text(_bod_eod_cell(raw, 6)),
                "eod": _bod_eod_status_text(_bod_eod_cell(raw, 14)),
            }
            no_work = _bod_eod_is_no_work(
                status_text["bod"], status_text["eod"],
                _bod_eod_status_text(_bod_eod_cell(raw, 7)),
                _bod_eod_status_text(_bod_eod_cell(raw, 15)))
            committed_label = _bod_eod_committed_label(_bod_eod_cell(raw, 1))
            efficiency = (booked / committed * 100.0) if committed > 0 else 0.0
            # Columns B/C on the sheet are CUMULATIVE running totals
            # (Day 1 = 8/X, Day 2 = 16/Y, Day 3 = 24/Z ...). We expose both
            # the cumulative number (line chart growth) and the daily delta
            # (Daily Variance bar chart, day modal "today's variance").
            # Daily values get computed in a second pass below since each
            # row needs the PREVIOUS row's cumulative.
            entries.append({
                "date":            date_str,
                "committed_hours": round(committed, 2),  # cumulative
                "committed_label": committed_label,      # e.g. "Hrly"; "" when numeric
                "no_work":         no_work,              # TL wrote "No Work" for the day
                "status_text":     status_text,          # worded monthly statuses, BOD/EOD
                "booked_hours":    round(booked, 2),     # cumulative
                "efficiency_pct":  round(efficiency, 1),
                "bod":             bod,
                "eod":             eod,
                "notes":           _bod_eod_cell(raw, 18),
                "mpllc_reply":     _bod_eod_cell(raw, 19),
                "training":        _bod_eod_cell(raw, 20),
                "comparison":      _bod_eod_build_comparison(bod, eod),
            })

    # ── Second pass: daily deltas ─────────────────────────────────────
    # First row's prev is 0 so daily == cumulative — that's correct ("this
    # is day 1's contribution"). max(0, ...) guards against rare cases
    # where TLs typo a cumulative that drops below the prior row.
    prev_c = 0.0
    prev_b = 0.0
    for e in entries:
        c = float(e.get("committed_hours") or 0)
        b = float(e.get("booked_hours") or 0)
        daily_c = max(0.0, c - prev_c)
        daily_b = max(0.0, b - prev_b)
        e["daily_committed"]      = round(daily_c, 2)
        e["daily_booked"]         = round(daily_b, 2)
        e["cumulative_committed"] = round(c, 2)
        e["cumulative_booked"]    = round(b, 2)
        # variance_hours now means TODAY'S variance, not cumulative —
        # matches the user-facing day modal mental model. The cumulative
        # variance comes from cumulative_booked − cumulative_committed.
        e["variance_hours"] = round(daily_b - daily_c, 2)
        prev_c = c
        prev_b = b

    # For the per-client summary, prefer the latest row that actually has
    # booked hours filled in — `today` is usually mid-day, the EOD column
    # still 0, and reporting "0 booked vs 88 committed" looks like a
    # parser bug. Total_* values are the CUMULATIVE month-to-date numbers
    # (latest cumulative — NOT a sum of cumulative rows).
    last = entries[-1] if entries else {}
    latest_complete = next(
        (e for e in reversed(entries) if float(e.get("cumulative_booked", 0)) > 0),
        None,
    )
    summary_row = latest_complete or last
    cum_c = float(summary_row.get("cumulative_committed", summary_row.get("committed_hours", 0)) or 0)
    cum_b = float(summary_row.get("cumulative_booked",    summary_row.get("booked_hours",    0)) or 0)
    return {
        "client_name": client_name,
        "entries":     entries,
        "heatmap":     _bod_eod_build_heatmaps(entries),
        "raw_grid":    {"headers": raw_headers, "rows": raw_rows},
        "summary": {
            "total_committed": cum_c,                  # cumulative MTD
            "total_booked":    cum_b,                  # cumulative MTD
            "total_variance":  round(cum_b - cum_c, 2),# cumulative MTD diff
            "days_tracked":    len(entries),
            # Hourly client ("Hrly" in Committed Hours): no fixed target, so
            # committed/variance are not meaningful. UI shows the label instead.
            "committed_label": (last.get("committed_label") or "") if entries else "",
        },
    }


def _bod_eod_source(team_id: str, entry) -> tuple[str | None, str | None]:
    """(sheet_id, gid) for a BOD_EOD_TAB_GIDS value.

    A value is normally a bare gid string, meaning "a tab inside this team's own
    spreadsheet". It may instead be {"sheet_id": ..., "gid": ...} for a client
    whose BOD/EOD tab lives in a DIFFERENT document — some clients are tracked in
    their own sheet rather than the team's.

    Any such external document must also be shared with the service account, or
    the fetch 404s once SHEETS_USE_API is on.
    """
    default_sheet = (TEAM_LETTER_MAP.get(team_id) or {}).get("sheetId")
    if isinstance(entry, dict):
        return (entry.get("sheet_id") or default_sheet), entry.get("gid")
    return default_sheet, entry


def _resolve_bod_eod_gid(team_id: str, org_name: str) -> str | None:
    """Match an org/client name to a BOD_EOD_TAB_GIDS key for the team.
    The org names (TEAM_CLIENTS / raw timesheet customers) don't always equal
    the BOD/EOD tab key spelling (e.g. "Neve" vs "Neve Group", "Modern CPAs" vs
    "Modern CPA"), so match on normalized name (lowercase, no spaces/apostrophes)
    with exact-first then substring-either-direction."""
    gmap = BOD_EOD_TAB_GIDS.get(team_id) or {}
    target = _normalize_name(org_name)
    if not gmap or not target:
        return None
    for k, gid in gmap.items():
        if _normalize_name(k) == target:
            return gid
    for k, gid in gmap.items():
        nk = _normalize_name(k)
        if nk and (nk in target or target in nk):
            return gid
    return None


def _prewarm_bod_eod_for_orgs(team_id: str, org_names: list[str]) -> None:
    """Concurrently fetch + cache the BOD/EOD CSV for every org that resolves to
    a tab, so the subsequent per-org _eod_committed_for_org calls hit warm cache
    instead of N sequential network round-trips. Best-effort; failures are
    swallowed (the per-org call retries / falls back). The ThreadPoolExecutor
    context waits for all fetches before returning, populating _bod_eod_csv_cache."""
    cfg = TEAM_LETTER_MAP.get(team_id)
    sheet_id = cfg.get("sheetId") if cfg else None
    if not sheet_id:
        return
    sources = set()   # (sheet_id, gid): a client may be in its own spreadsheet
    for name in org_names:
        ref = _resolve_bod_eod_gid(team_id, name)
        if ref:
            src_sheet, gid = _bod_eod_source(team_id, ref)
            if src_sheet and gid:
                sources.add((src_sheet, str(gid)))
    if len(sources) <= 1:
        return  # nothing to parallelize — the single call will warm it
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(sources))) as ex:
        for src_sheet, gid in sources:
            ex.submit(_fetch_bod_eod_csv, src_sheet, gid)


def _eod_committed_for_org(team_id: str, org_name: str, win_start: str, win_end: str) -> float | None:
    """Committed hours for an org from its BOD/EOD "Committed Hours" column —
    the AUTHORITATIVE source. That column is a CUMULATIVE running total, so the
    period committed is the cumulative delta across [win_start, win_end]:
        cum(latest row ≤ win_end) − cum(latest row < win_start)
    which yields, by choice of window:
        month  → latest cumulative   (nothing logged before month start)
        today  → today's daily increment
        week   → week-to-date increment
        custom → end cumulative − pre-start cumulative
    Returns None when the org has no BOD/EOD tab or no parseable rows, so the
    caller falls back to the member×per-preparer formula."""
    cfg = TEAM_LETTER_MAP.get(team_id)
    sheet_id = cfg.get("sheetId") if cfg else None
    if not sheet_id:
        return None
    ref = _resolve_bod_eod_gid(team_id, org_name)
    if not ref:
        return None
    src_sheet, gid = _bod_eod_source(team_id, ref)   # may be the client's own sheet
    if not gid:
        return None
    try:
        csv_text = _fetch_bod_eod_csv(src_sheet or sheet_id, gid)
        parsed = _bod_eod_parse_rows(org_name, csv_text)
    except Exception as e:
        print(f"[eodCommitted] team={team_id} org={org_name!r} gid={gid} error: {e}")
        return None
    # Normalize each row's raw sheet date to ISO for window comparisons.
    series: list[tuple[str, float]] = []
    for e in parsed.get("entries") or []:
        iso = _normalize_eod_date(e.get("date"))
        if iso:
            series.append((iso, float(e.get("cumulative_committed") or 0)))
    if not series:
        return None
    series.sort(key=lambda x: x[0])
    end_cap = min(win_end, series[-1][0])
    cum_at_end = next((c for d, c in reversed(series) if d <= end_cap), 0.0)
    cum_before_start = next((c for d, c in reversed(series) if d < win_start), 0.0)
    delta = cum_at_end - cum_before_start
    if delta < 0:
        # The docstring above assumed one continuous running total with
        # "nothing logged before month start". The sheets actually RESET the
        # Committed Hours column each month, so the previous month's closing
        # figure is not a baseline — subtracting it went negative and the
        # max(0.0, ...) clamp turned it into 0. That is why every client whose
        # tab had prior-month rows reported committed=0 and status PLACEHOLDER
        # (AIS Solutions read 280.0 cumulative on 2026-08-18 yet showed 0).
        # A decrease across the window boundary means a reset, so the
        # month-to-date figure is simply the latest cumulative value.
        delta = cum_at_end
    return round(max(0.0, delta), 2)


# Canonical row ordering for the heatmap so BOD/EOD/Diff line up regardless
# of which categories actually appeared in each client's sheet.
_BOD_EOD_HEATMAP_ROW_ORDER = (
    "Total Files",
    "Not Started",
    "In Process",
    "Review",
    "Posted Query",
    "Client Responded",
    "Completed",
    "Daily Tasks",
    "Payroll",
    "AP",
    "AR",
    "MB",
    "Allocation",
    "Est Hours",
    "Booked Hours",
)


def _bod_eod_build_heatmaps(entries: list[dict]) -> dict:
    """Build BOD / EOD / Diff heatmap data from a client's daily entries.

    Shape: {dates: [d1,d2,...], categories: [c1,c2,...],
            bod:  {cat: {date: value}},
            eod:  {cat: {date: value}},
            diff: {cat: {date: actual - planned}}}
    """
    if not entries:
        return {"dates": [], "categories": [], "bod": {}, "eod": {}, "diff": {}}

    dates = [e.get("date") for e in entries if e.get("date")]

    # Collect every category that appeared on either side across the whole
    # date range — same category set drives all 3 heatmaps so they line up.
    seen: set[str] = set()
    for e in entries:
        seen.update((e.get("bod") or {}).get("monthly_plan", {}).keys())
        seen.update((e.get("eod") or {}).get("monthly_actual", {}).keys())

    ordered: list[str] = [c for c in _BOD_EOD_HEATMAP_ROW_ORDER if c in seen]
    ordered.extend(sorted([c for c in seen if c not in _BOD_EOD_HEATMAP_ROW_ORDER]))

    bod:  dict[str, dict[str, float]] = {c: {} for c in ordered}
    eod:  dict[str, dict[str, float]] = {c: {} for c in ordered}
    diff: dict[str, dict[str, float]] = {c: {} for c in ordered}

    for e in entries:
        date = e.get("date")
        if not date:
            continue
        plan   = (e.get("bod") or {}).get("monthly_plan", {})
        actual = (e.get("eod") or {}).get("monthly_actual", {})
        for cat in ordered:
            p = plan.get(cat)
            a = actual.get(cat)
            # Only chart numeric values; descriptive strings are dropped so
            # the cell rendering math stays clean.
            p_num = float(p) if isinstance(p, (int, float)) else None
            a_num = float(a) if isinstance(a, (int, float)) else None
            if p_num is not None:
                bod[cat][date] = p_num
            if a_num is not None:
                eod[cat][date] = a_num
            if p_num is not None and a_num is not None:
                diff[cat][date] = a_num - p_num

    return {"dates": dates, "categories": ordered, "bod": bod, "eod": eod, "diff": diff}


def _bod_eod_build_team_summary(clients: list[dict]) -> dict:
    """Cross-client roll-up. Each client contributes the LATEST row that
    actually has booked hours filled in — skipping today's row when the
    EOD column is still blank prevents the dashboard from reading 'team
    efficiency 0%' just because nobody's done EOD yet."""
    total_committed = 0.0
    total_booked    = 0.0
    days_tracked    = 0
    for c in clients:
        ents = c.get("entries") or []
        if not ents:
            continue
        days_tracked = max(days_tracked, len(ents))
        latest_complete = next(
            (e for e in reversed(ents) if float(e.get("booked_hours", 0)) > 0),
            ents[-1],
        )
        total_committed += float(latest_complete.get("committed_hours", 0))
        total_booked    += float(latest_complete.get("booked_hours", 0))
    variance = total_booked - total_committed
    efficiency = (total_booked / total_committed * 100.0) if total_committed > 0 else 0.0
    return {
        "total_committed": round(total_committed, 2),
        "total_booked":    round(total_booked, 2),
        "variance":        round(variance, 2),
        "efficiency_pct":  round(efficiency, 1),
        "days_tracked":    days_tracked,
        "clients_count":   len(clients),
    }


# ── Dynamic roster wiring ─────────────────────────────────────────
# dynamic_roster.py owns the Timesheets.com → team-structure derivation and the
# three-tier resolution (live → stale cache → hardcoded fallback). It never
# imports this module; everything it needs is injected here.

def _log_auth_mode() -> None:
    h = otp_auth.health()
    s = access_control.summarize()
    print("=" * 70)
    print(f"AUTH MODE: {'EMAIL + OTP' if h['otp_auth_enabled'] else 'legacy shared password'}"
          f"   (OTP_AUTH_ENABLED={'1' if h['otp_auth_enabled'] else 'unset'})")
    print("=" * 70)
    print(f"  whitelist: {s['total_users']} users — {s['admins']} admins across "
          f"{s['teams']} teams")
    print(f"  session secret ok: {h['session_secret_ok']}"
          + (f"  ({h['session_secret_error']})" if not h['session_secret_ok'] else ""))
    print(f"  boto3: {h['boto3_installed']}   SES: {h['ses_from']} @ {h['ses_region']}")
    if not h["otp_auth_enabled"]:
        print("  password login is still active; OTP endpoints work for testing.")
        print("  flip with OTP_AUTH_ENABLED=1 + pm2 restart backend --update-env")
    if not h["session_secret_ok"] or not h["boto3_installed"]:
        print("  !! OTP LOGIN WOULD FAIL — fix the above before enabling")
    print("=" * 70)


def _roster_users_fetcher():
    """Users for the roster sync. Capped at the roster's own 5-minute TTL: going
    through the 1-hour USERS_TTL_SECS meant a team move in Timesheets.com took
    up to an hour to reach the dashboard despite the 5-minute sync loop."""
    users = _get_users_cached(max_age=dynamic_roster.CACHE_TTL_SECONDS)
    if not users:
        raise RuntimeError(f"Timesheets.com /users failed: "
                           f"{USERS_CACHE.get('last_error') or 'no users returned'}")
    return users


def _configure_dynamic_roster() -> None:
    dynamic_roster.configure(
        team_letter_map=TEAM_LETTER_MAP,
        team_admin_map=TEAM_ADMIN_MAP,
        team_order=TEAM_ORDER,
        fallback_rosters=FALLBACK_TEAM_ROSTERS,
        fallback_members=FALLBACK_TEAM_MEMBERS,
        fallback_clients=FALLBACK_TEAM_CLIENTS,
        # Reuse the existing cached fetcher — it already handles the 420
        # rate-limit backoff and shares USERS_CACHE with discover_teams().
        users_fetcher=_roster_users_fetcher,
        rows_fetcher=get_cached_rows,
        is_internal_code=is_internal_code,
        is_inactive_client=is_inactive_client,
        is_hidden_for_team=is_hidden_client_for_team,
        # Shared clients must never be auto-assigned to a single team's list —
        # they're deliberately unowned and render on every team that logs them.
        is_shared_client=is_shared_client,
        normalize_match=_normalize_for_match,
    )


def _apply_dynamic_roster(payload: dict) -> dict:
    """Replace the ACTIVE config in place from a dynamic-roster payload.

    Mutates rather than rebinds so every existing reader of TEAM_ROSTERS /
    TEAM_CLIENTS / TEAM_MEMBERS / TEAM_ADMIN_MAP picks the change up without
    touching their ~30 call sites.
    """
    if _ATLAS_STATE["full"]["active"]:
        # After the full cutover Atlas is the roster source. The pre-cutover
        # backup is what a rollback restores; the next sync after that
        # refreshes it from Timesheets.
        return {"applied": False, "reason": "Atlas full cutover is active"}
    rosters = payload.get("TEAM_ROSTERS") or {}
    if not rosters:
        return {"applied": False, "reason": "empty roster payload"}

    TEAM_ROSTERS.clear()
    TEAM_ROSTERS.update({k: list(v) for k, v in rosters.items()})

    TEAM_ROSTERS_HISTORICAL.clear()
    TEAM_ROSTERS_HISTORICAL.update(
        {k: list(v) for k, v in (payload.get("TEAM_ROSTERS_HISTORICAL") or {}).items()}
    )

    TEAM_MEMBERS.clear()
    TEAM_MEMBERS.update({k: list(v) for k, v in (payload.get("TEAM_MEMBERS") or {}).items()})

    TEAM_EXPECTED_COUNTS.clear()
    TEAM_EXPECTED_COUNTS.update(payload.get("TEAM_EXPECTED_COUNTS") or {})

    clients = payload.get("TEAM_CLIENTS") or {}
    if clients:
        TEAM_CLIENTS.clear()
        TEAM_CLIENTS.update({k: [dict(e) for e in v] for k, v in clients.items()})

    admin_map = payload.get("TEAM_ADMIN_MAP") or {}
    if admin_map:
        TEAM_ADMIN_MAP.clear()
        TEAM_ADMIN_MAP.update(admin_map)
        # Keyed off USERS_CACHE["at"], which hasn't changed — force a rebuild so
        # parse_rows() stops stamping rows with the previous team labels.
        _USERID_TEAM_MAP_CACHE["users_at"] = None

    # discover_teams() and every per-team aggregate are now stale.
    TEAMS_CACHE["data"] = None
    TEAMS_CACHE["at"] = None
    _team_cache.clear()
    _cache.clear()

    # Teams already switched to Atlas must not be overwritten by Timesheets.
    _atlas_after_dynamic_apply()

    return {
        "applied": True,
        "teams": len(TEAM_ROSTERS),
        "members": sum(len(v) for v in TEAM_ROSTERS.values()),
        "clients": sum(len(v) for v in TEAM_CLIENTS.values()),
    }


def _startup_load_roster() -> None:
    """Load the dynamic roster at boot and report what happened.

    Always fetches (so /api/roster/diff has live data to compare against), but
    only APPLIES when DYNAMIC_ROSTER_ENABLED is set.
    """
    try:
        env = dynamic_roster.get_dynamic_roster(force_refresh=True)
    except Exception as e:
        print(f"[STARTUP] dynamic roster failed, using hardcoded fallback: {e}")
        return

    payload, source = env["data"], env["source"]
    enabled = dynamic_roster.is_enabled()

    print("=" * 70)
    print(f"DYNAMIC ROSTER — source={source} enabled={enabled} "
          f"users={payload.get('user_count', 0)}")
    print("=" * 70)

    if enabled and source in ("live", "stale_cache"):
        res = _apply_dynamic_roster(payload)
        print(f"  applied: {res}")
        for tid in TEAM_ORDER:
            if tid not in TEAM_ROSTERS:
                continue
            members = TEAM_ROSTERS.get(tid, [])
            clients = TEAM_CLIENTS.get(tid, [])
            print(f"  {tid}: {len(members)} members, {len(clients)} clients")
    else:
        why = ("DYNAMIC_ROSTER_ENABLED is off — serving the hardcoded roster. "
               "GET /api/roster/diff to preview the cutover."
               if not enabled else
               f"source={source} — not applying.")
        print(f"  NOT APPLIED. {why}")
        for tid in TEAM_ORDER:
            live = len((payload.get("TEAM_ROSTERS") or {}).get(tid, []))
            cur  = len(TEAM_ROSTERS.get(tid, []))
            flag = "  <-- differs" if live != cur else ""
            print(f"  {tid}: hardcoded={cur} timesheets={live}{flag}")

    for t in payload.get("unmapped_teams") or []:
        print(f"  [unmapped team] {t['lead_name']} ({t['job_title']}) "
              f"has {t['member_count']} active reports but no TEAM_LETTER_MAP entry")
    # Manual placements diverge from Timesheets on purpose — always log them so a
    # future engineer sees why a roster doesn't match the ADMINUSERID hierarchy.
    for ov in payload.get("member_overrides") or []:
        print(f"  [MEMBER OVERRIDE] {ov['name']} (USERID {ov['userid']}) forced into "
              f"{ov['team_id']} as {ov['role']} (is_tl={ov['is_tl']}); Timesheets has "
              f"ADMINUSERID={ov['timesheet_admin_id']} JOBTITLE={ov['timesheet_job_title']!r}"
              + (f", removed from {ov['moved_from']}" if ov.get("moved_from") else ""))
        print(f"      reason: {ov['reason']}")
    print("=" * 70)


async def _roster_refresh_loop() -> None:
    """Re-sync the roster on the cache TTL so an ops change in Timesheets.com
    lands on the dashboard within ~5 minutes with no restart and no deploy.

    On failure dynamic_roster keeps serving the last good payload and applies
    its own retry ladder (60s, then every 5 min), so this loop just ticks.
    """
    await asyncio.sleep(30)  # let startup + warmup settle first
    while True:
        try:
            env = await asyncio.to_thread(dynamic_roster.get_dynamic_roster)
            if dynamic_roster.is_enabled() and env["source"] in ("live", "stale_cache"):
                before = {k: list(v) for k, v in TEAM_ROSTERS.items()}
                _apply_dynamic_roster(env["data"])
                if before != TEAM_ROSTERS:
                    changed = sorted(
                        tid for tid in set(list(before) + list(TEAM_ROSTERS))
                        if before.get(tid) != TEAM_ROSTERS.get(tid)
                    )
                    print(f"[roster-sync] roster changed for {changed} "
                          f"(source={env['source']})")
        except Exception as e:
            print(f"[roster-sync] tick failed: {e}")
        await asyncio.sleep(dynamic_roster.CACHE_TTL_SECONDS)


async def _atlas_poll_loop() -> None:
    """Keep the Atlas feed current. atlas_client.get_feed() decides whether a
    fetch is due (5-min cache, retry ladder, Retry-After, stop on 401), so this
    loop just ticks often enough to honour those times. A restart within 5 min
    of the last fetch reuses the disk snapshot instead of spending a request."""
    await asyncio.sleep(10)
    while True:
        try:
            env = await asyncio.to_thread(atlas_client.get_feed)
            if env["source"] != "live":
                print(f"[atlas-sync] source={env['source']} age={env['age_seconds']}s")
            # Build in a worker thread; change the live tables here, on the
            # event-loop thread, as the Timesheets roster sync does.
            prepared = await asyncio.to_thread(_atlas_prepare, env)
            if prepared:
                _atlas_commit(prepared, env)
            await _atlas_maybe_reconcile()
        except Exception as e:
            print(f"[atlas-sync] tick failed: {type(e).__name__}: {e}")
        await asyncio.sleep(30)


@app.post("/api/auth/ses-test")
async def auth_ses_test(request: Request, req: dict = None):
    """Send a test email. Admin-only — guarded explicitly because /api/auth/* is
    public to the middleware (the login endpoints must be reachable), so this one
    cannot rely on the default-deny classifier."""
    user = otp_auth.verify_session_token(extract_bearer(request) or "")
    is_legacy_admin = not otp_auth.enabled() and verify_token(extract_bearer(request) or "")
    if not ((user and user["role"] == "admin") or is_legacy_admin or NO_AUTH_CONFIGURED):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    to = ((req or {}).get("to") or (user or {}).get("email") or "")
    if not to:
        return JSONResponse({"error": "no_recipient", "message": "Pass {\"to\": \"...\"}"},
                            status_code=400)
    return otp_auth.ses_selftest(to)


@app.get("/api/debug/otp-status")
async def debug_otp_status(request: Request):
    """Outcome of recent OTP requests (whitelisted? throttled? SES MessageId?).
    The login screen shows the same message in every case, so this is where to
    look when someone says the code never arrived. Emails only, never codes.
    /api/debug/* is admin-only in the classifier; checked again here so it
    stays closed in legacy auth mode too."""
    user = getattr(request.state, "user", None)
    is_legacy_admin = not otp_auth.enabled() and verify_token(extract_bearer(request) or "")
    if not ((user and user["role"] == "admin") or is_legacy_admin or NO_AUTH_CONFIGURED):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return {**otp_auth.otp_status(),
            "whitelist_size": access_control.summarize()["total_users"]}


@app.get("/api/audit/shared-clients")
def audit_shared_clients(period: str = "monthly", days: int = 0):
    """Per SHARED_CLIENTS entry: hours by team and by preparer.

    Shared clients are unowned by design, so this is the only place the full
    picture exists — each team's dashboard shows only its own slice.
    """
    if days and days > 0:
        end_d = datetime.now()
        start, end = ((end_d - timedelta(days=days)).strftime("%Y-%m-%d"),
                      end_d.strftime("%Y-%m-%d"))
        label = f"last {days} days"
    else:
        start, end, label = date_range_for_period(period)
    rows = get_cached_rows(start, end)

    agg: dict[str, dict] = {
        canonical: {"canonical": canonical, "aliases": aliases, "totalHours": 0.0,
                    "billable": 0.0, "nonBillable": 0.0,
                    "byTeam": {}, "byPreparer": {}, "spellingsSeen": {}}
        for canonical, aliases in SHARED_CLIENTS.items()
    }

    for r in rows:
        customer = (r.get("customer") or "").strip()
        canonical = resolve_shared_client(customer)
        if not canonical:
            continue
        h = float(r.get("hours") or 0)
        if h <= 0:
            continue
        e = agg[canonical]
        e["totalHours"] += h
        if r.get("billable"):
            e["billable"] += h
        else:
            e["nonBillable"] += h
        e["spellingsSeen"][customer] = round(e["spellingsSeen"].get(customer, 0.0) + h, 2)
        tid = assign_row_to_team(r)
        tlabel = (TEAM_LETTER_MAP.get(tid) or {}).get("label", tid or "unassigned")
        e["byTeam"][tlabel] = round(e["byTeam"].get(tlabel, 0.0) + h, 2)
        nm = (r.get("name") or "").strip() or "Unknown"
        e["byPreparer"][nm] = round(e["byPreparer"].get(nm, 0.0) + h, 2)

    out = []
    for e in agg.values():
        out.append({
            **e,
            "totalHours": round(e["totalHours"], 2),
            "billable": round(e["billable"], 2),
            "nonBillable": round(e["nonBillable"], 2),
            "teamCount": len(e["byTeam"]),
            "byTeam": dict(sorted(e["byTeam"].items(), key=lambda kv: -kv[1])),
            "byPreparer": dict(sorted(e["byPreparer"].items(), key=lambda kv: -kv[1])),
        })

    return {
        "period": label,
        "range": {"start": start, "end": end},
        "note": ("Shared clients are unowned: they render as a normal client entry "
                 "on every team that logs hours, and are excluded from "
                 "activity-based team assignment."),
        "clients": sorted(out, key=lambda c: -c["totalHours"]),
    }


@app.get("/api/audit/cross-team-help")
def audit_cross_team_help(period: str = "monthly", days: int = 0):
    """Per team: its permanent (assigned) clients, and every other client its
    members logged hours on — i.e. exactly what PERMANENT_CLIENTS_ONLY moves
    into the Cross-Team Help bucket.

    Run this BEFORE enabling the flag. A client appearing under
    `cross_team_help` with `owned_by: null` and substantial hours is usually a
    gap in that team's TEAM_CLIENTS config, not real cross-team work — hiding it
    would lose a genuine client from the team view.

    `days` overrides the period with a rolling window (e.g. days=90).
    """
    if days and days > 0:
        end_d = datetime.now()
        start, end = ((end_d - timedelta(days=days)).strftime("%Y-%m-%d"),
                      end_d.strftime("%Y-%m-%d"))
        label = f"last {days} days"
    else:
        start, end, label = date_range_for_period(period)
    rows = get_cached_rows(start, end)

    out = []
    grand_help = 0.0
    for team_id in TEAM_ORDER:
        cfg = TEAM_LETTER_MAP.get(team_id) or {}
        permanent = [e.get("name", "") for e in (TEAM_CLIENTS.get(team_id) or [])]

        own: dict[str, float] = {}
        help_: dict[str, float] = {}
        for r in rows:
            if not row_belongs_to_team(r, team_id):
                continue
            h = float(r.get("hours") or 0)
            if h <= 0:
                continue
            customer = (r.get("customer") or "").strip()
            if not customer or is_internal_code(customer) or is_inactive_client(customer):
                continue
            if is_hidden_client_for_team(team_id, customer):
                continue
            resolved = _resolve_client_for_team(team_id, customer, (r.get("desc") or ""))
            if not resolved and is_override_client_for_team(team_id, customer):
                resolved = customer
            if resolved:
                own[resolved] = own.get(resolved, 0.0) + h
            else:
                help_[customer] = help_.get(customer, 0.0) + h

        help_rows = []
        for customer, h in sorted(help_.items(), key=lambda kv: -kv[1]):
            owner = find_team_for_client(customer)
            help_rows.append({
                "client": customer,
                "hours": round(h, 1),
                "owned_by": owner,
                "owned_by_label": (TEAM_LETTER_MAP.get(owner) or {}).get("label") if owner else None,
                # The signal that matters: real hours that no team claims are
                # far more likely a config gap than genuine helping-out.
                "likely_config_gap": owner is None and h >= 20,
            })
        help_total = round(sum(help_.values()), 1)
        grand_help += help_total

        out.append({
            "team_id": team_id,
            "team": cfg.get("label", team_id),
            "lead": cfg.get("leadName", ""),
            "permanent_clients": permanent,
            "permanent_hours": round(sum(own.values()), 1),
            "cross_team_help_hours": help_total,
            "cross_team_help": help_rows,
            "config_gap_candidates": [r for r in help_rows if r["likely_config_gap"]],
        })

    return {
        "period": label,
        "range": {"start": start, "end": end},
        "permanent_clients_only": _permanent_clients_only(),
        "note": ("Enable with PERMANENT_CLIENTS_ONLY=1. Review "
                 "config_gap_candidates first — those are unowned clients with "
                 ">=20h that would be hidden from a team view despite probably "
                 "belonging to it."),
        "grand_total_cross_team_hours": round(grand_help, 1),
        "teams": out,
    }


@app.get("/api/sheets/health")
def sheets_health():
    """Service-account readiness for the Sheets migration. Key-file level only —
    use /api/sheets/health/{team_id} to prove an actual authorised read."""
    return sheets_client.health_check()


@app.get("/api/sheets/health/{team_id}")
def sheets_health_probe(team_id: str):
    """Same check, but actually reads that team's sheet metadata — this is what
    distinguishes 'key loads' from 'service account has Viewer access'."""
    sid = (TEAM_LETTER_MAP.get(team_id) or {}).get("sheetId")
    if not sid:
        return {"error": f"no sheetId configured for {team_id}",
                "known": sorted(TEAM_LETTER_MAP.keys())}
    return sheets_client.health_check(probe_sheet_id=sid)


@app.get("/api/sheets/inventory")
def sheets_inventory():
    """Every distinct sheet the backend actually reads, resolved from live
    config (env overrides included). This is the list to share with the service
    account in Phase 0.3."""
    seen: dict[str, list[str]] = {}

    def add(sid, label):
        if sid:
            seen.setdefault(sid, []).append(label)

    # BOD_EOD_TAB_GIDS / DELAYS_TAB_GIDS / WEEKLY_CHECKLIST_GIDS are
    # {team_id: {client: gid}} — those gids are TABS INSIDE the team's own
    # spreadsheet, so TEAM_LETTER_MAP already covers their documents. Sharing is
    # per-document, so there is nothing extra to grant for them.
    for tid, cfg in TEAM_LETTER_MAP.items():
        add(cfg.get("sheetId"), tid)
    add(WEEKLY_REVIEW_SHEET_ID, "weekly_review")
    add(os.getenv("ABS_SHEET_ID"), "abs_sheet")
    add(os.getenv("SHEET_ID"), "eod_sheet_default")

    return {
        "count": len(seen),
        "note": ("Share each of these with the service account as Viewer "
                 "(Phase 0.3) BEFORE setting any of them to Restricted."),
        "sheets": [
            {"sheet_id": sid,
             "url": f"https://docs.google.com/spreadsheets/d/{sid}",
             "used_by": sorted(set(labels))}
            for sid, labels in sorted(seen.items(), key=lambda kv: sorted(kv[1]))
        ],
    }


@app.get("/api/roster/status")
def roster_status():
    """Health of the Timesheets.com roster sync — drives the dashboard banner."""
    return dynamic_roster.get_roster_status()


@app.get("/api/roster/diff")
def roster_diff():
    """Preview: what changes if the dynamic roster replaces the hardcoded one."""
    return dynamic_roster.build_diff()


@app.get("/api/roster/health")
def roster_health():
    """Sync health, per-team live vs fallback counts, recent-change summary."""
    return dynamic_roster.get_roster_health()


@app.get("/api/roster/recent-changes")
def roster_recent_changes(limit: int = 100):
    """Member adds / removals / moves and lead changes, newest first."""
    return dynamic_roster.get_recent_changes(
        min(max(limit, 1), dynamic_roster.CHANGE_HISTORY_MAX))


@app.get("/api/roster/fallback-drift")
def roster_fallback_drift():
    """How far FALLBACK_TEAM_ROSTERS lags live data, with a replacement to paste."""
    return dynamic_roster.build_fallback_drift()


@app.post("/api/roster/test-alert")
def roster_test_alert():
    """Post a test message to ROSTER_ALERT_WEBHOOK_URL (admin-only by default)."""
    return dynamic_roster.send_test_alert()


# ── Atlas feed (admin-only: none of these paths is in access_control's
# allowlists, so the default-deny policy keeps them admin-only) ────
@app.get("/api/atlas/status")
def atlas_status():
    """Atlas sync health: source tier, last success/error, counts. No key."""
    return atlas_client.get_status()


@app.get("/api/atlas/recent-changes")
def atlas_recent_changes(limit: int = 100):
    """Team / member / client changes seen between polls, newest first."""
    return atlas_client.get_recent_changes(min(max(limit, 1), atlas_client.CHANGE_HISTORY_MAX))


@app.post("/api/atlas/refresh")
def atlas_refresh():
    """Fetch now. Also accepts a big reorg the implausibility guard rejected,
    and resumes polling after a 401 once a new key is in place."""
    env = atlas_client.get_feed(force_refresh=True)
    _ATLAS_STATE["sig"] = None      # rebuild + re-apply on the next tick (~30 s)
    return {"source": env["source"], "fetched_at": env["fetched_at"],
            "generated_at": env["generated_at"], "status": atlas_client.get_status()}


@app.post("/api/atlas/test-alert")
def atlas_test_alert():
    """Post a test message to the Atlas outage webhook."""
    return atlas_client.send_test_alert()


_ATLAS_DIFF_CACHE: dict = {"key": None, "at": None, "data": None}
_ATLAS_DIFF_TTL = 300


def _atlas_cfg_from_tables(name: str, tabs: dict, *, multi: bool = False):
    return atlas_diff.Cfg(
        name,
        rosters={t: list(r) for t, r in tabs["TEAM_ROSTERS"].items()},
        clients=dict(tabs["TEAM_CLIENTS"]),    # dict order = find_team_for_client tie order
        labels=tabs["TEAM_LETTER_MAP"],
        hidden=tabs["TEAM_HIDDEN_CLIENTS"], overrides=tabs["TEAM_CLIENT_OVERRIDES"],
        shared_blocks=tabs["SHARED_CLIENT_TEAM_BLOCKS"],
        multi_team_by_client=multi,
    )


def _atlas_diff_cfgs(built: dict):
    """(current, atlas) replay configs. `current` is the pre-Atlas config:
    the live globals, with any team switched to Atlas read from its backup.
    Client entries are not copied, so nothing live is mutated."""
    atlas_diff.configure(
        norm=_normalize_for_match, reverse_match=_reverse_match,
        kw_matches_name=_kw_matches_name, is_internal_code=is_internal_code,
        is_inactive_client=is_inactive_client, resolve_shared_client=resolve_shared_client,
    )
    current = _atlas_cfg_from_tables("current", _atlas_baseline())
    atlas = atlas_diff.Cfg(
        "atlas",
        rosters=built["TEAM_ROSTERS"],
        clients={s: built["TEAM_CLIENTS"][s] for s in built["TEAM_ORDER"]},
        labels=built["TEAM_LETTER_MAP"],
        hidden=built["TEAM_HIDDEN_CLIENTS"], overrides=built["TEAM_CLIENT_OVERRIDES"],
        shared_blocks=built["SHARED_CLIENT_TEAM_BLOCKS"],
        multi_team_by_client=True,
    )
    return current, atlas


def _atlas_build_report(built: dict, overlay: dict, users, days: int, team: str | None = None) -> dict:
    current, atlas = _atlas_diff_cfgs(built)
    end = datetime.now()
    start = end - timedelta(days=days)
    rows = get_cached_rows(start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    return atlas_diff.build_report(
        rows=rows, current=current, atlas=atlas, atlas_cfg=built, overlay=overlay,
        user_access=access_control.USER_ACCESS, days=days, team_filter=team,
        timesheets_emails=({(u.get("EMAILADDRESS") or "").strip().lower() for u in users}
                           if users else None),
    )


@app.get("/api/atlas/diff")
def atlas_diff_report(days: int = 90, team: str | None = None, refresh: int = 0):
    """What the dashboard would show if the Atlas config replaced today's:
    per Atlas team, members added / removed, clients kept / moved / new /
    leaving with hours / time zone / billing differences, missing tabs, login
    changes, and a replay of the last `days` of timesheet hours under both
    configs. Read-only; ATLAS_INTEGRATION_ENABLED is not consulted.

    ?team=team_d narrows the per-team sections; ?refresh=1 skips the 5-min cache.
    """
    days = min(max(int(days), 7), 120)
    env = atlas_client.peek()
    if not env["feed"]:
        return JSONResponse({"error": "no_atlas_data", "status": atlas_client.get_status()},
                            status_code=503)
    key = (env["fetched_at"], days, team)
    now = datetime.now()
    c = _ATLAS_DIFF_CACHE
    if not refresh and c["key"] == key and c["at"] and (now - c["at"]).total_seconds() < _ATLAS_DIFF_TTL:
        return c["data"]

    users = _get_users_cached()
    overlay = atlas_mapping.load_overlay()
    built = atlas_mapping.build(env["feed"], overlay, users)
    _atlas_fill_hours_from_eod(built, overlay)
    report = _atlas_build_report(built, overlay, users, days, team)
    overview = [{
        "team": t["slug"], "atlas_name": t["atlas_name"], "lead": t["lead"],
        "today": (f"{t['today']['label']} ({t['today']['team']})" if t["today"] else "new team"),
        "identical_to_today": t["identical_to_today"], "ready_for_pilot": t["ready_for_pilot"],
        "members": f"{t['members']['today_count']} -> {t['members']['atlas_count']}",
        "client_hours_today_same_customers": t["replay"]["client_hours_today_same_customers"],
        "client_hours_atlas": t["replay"]["client_hours_atlas"],
        "blockers": t["blockers"],
    } for t in report["teams"]]
    data = {
        "generated_at": now.isoformat(timespec="seconds"),
        "integration_enabled": atlas_client.is_enabled(),
        "atlas": {k: env[k] for k in ("source", "generated_at", "fetched_at", "age_seconds")},
        "timesheets_users_available": users is not None,
        "mapping_summary": built["summary"],
        "overview": overview,
        **report,
    }
    _ATLAS_DIFF_CACHE.update({"key": key, "at": now, "data": data})
    return data


# ── Atlas apply: staged team cutover + login whitelist sync ───────
# ATLAS_INTEGRATION_ENABLED=1 with ATLAS_TEAMS=team_d,...  switches those teams
#   to Atlas, if atlas_rollout.safe_partial_set allows each one alone. Team
#   tables are changed in place for that team only; the previous values are
#   kept so removing it from ATLAS_TEAMS (or turning the flag off) restores it.
# ATLAS_INTEGRATION_ENABLED=1 with ATLAS_TEAMS=all  the full cutover: every
#   Atlas team at once, once the pre-cutover gate passes (see
#   atlas_rollout.cutover_gate and GET /api/atlas/cutover). All team tables
#   are backed up and replaced in one step on the event-loop thread, so no
#   request ever sees a mix of old and new teams. Rollback restores every
#   table at once: POST /api/atlas/cutover/rollback (instant; held across
#   restarts until POST /api/atlas/cutover/resume), or set ATLAS_TEAMS to
#   anything else / turn the flag off. ~2 min after the cutover the hours are
#   reconciled per team (±5%) and the result is sent to Slack.
# ATLAS_ACCESS_SYNC_ENABLED=1  takes the login whitelist from Atlas (see
#   atlas_rollout.effective_access and access_control's synced layer).
# Built in a worker thread; tables are changed on the event-loop thread, as
# the Timesheets roster sync does.
import copy as _copy

_ATLAS_KEEP = object()      # leave the current value alone
_ATLAS_ABSENT = object()    # the team has no entry in this table

_ATLAS_STATE: dict = {
    "sig": None, "built": None, "overlay": None, "applied": [], "refused": {},
    "requested": None, "backup": {}, "last_apply_at": None, "last_error": None,
    "access": {"missing_since": {}, "accept_once": False, "last_sync_at": None,
               "pending": [], "refused": None, "recent": []},
    # full cutover (ATLAS_TEAMS=all)
    "full": {"active": False, "since": None, "backup": None, "gate": None, "gate_at": None,
             "gate_logged": None, "reconcile": None, "reconcile_due": None,
             "reconcile_running": False, "last_rollback": None},
}

_ATLAS_CUTOVER_TOLERANCE = 0.05
_ATLAS_CUTOVER_REPLAY_DAYS = 30
_ATLAS_RECONCILE_DELAY = 120


def _atlas_hold_path() -> str:
    # backend/logs/ is gitignored
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "atlas_cutover_hold.json")


def _atlas_hold() -> dict | None:
    """Set by POST /api/atlas/cutover/rollback; survives restarts so a
    rolled-back cutover does not come straight back on the next deploy."""
    try:
        with open(_atlas_hold_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _atlas_set_hold(hold: dict | None) -> None:
    p = _atlas_hold_path()
    if hold is None:
        try:
            os.remove(p)
        except OSError:
            pass
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(hold, f)


# ── Admin acceptance of known gate blockers ─────────────────────────
# POST /api/atlas/cutover/accept {"teams": [...], "reason": "..."}: the
# blockers the gate shows NOW for those teams stop blocking (pre-cutover
# gate and post-cutover hours check, so ATLAS_CUTOVER_AUTO_ROLLBACK does not
# undo it either). A blocker is matched with its numbers blanked out, so an
# accepted hours mismatch stays accepted as the % drifts; any new blocker
# still blocks. Preconditions the switch needs to be safe are never
# acceptable. Stored in backend/logs/ (gitignored), survives restarts.
_ATLAS_UNACCEPTABLE = ("no Atlas data", "Atlas data is ", "ATLAS_ACCESS_SYNC_ENABLED is off",
                       "Timesheets user list unavailable", "hours replay not run")


def _atlas_accept_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "atlas_cutover_accept.json")


def _atlas_accepted() -> dict | None:
    try:
        with open(_atlas_accept_path(), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _atlas_set_accepted(acc: dict | None) -> None:
    p = _atlas_accept_path()
    if acc is None:
        try:
            os.remove(p)
        except OSError:
            pass
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(acc, f, indent=1)


def _atlas_blocker_key(b: str) -> str:
    return re.sub(r"[-+±]?\d+(?:\.\d+)?", "#", b)


def _atlas_blocker_team(b: str) -> str | None:
    m = re.match(r"\[(team_[a-z]+)\]", b)
    return m.group(1) if m else None


def _atlas_acceptable(b: str) -> bool:
    return _atlas_blocker_team(b) is not None and not any(b.startswith(p) for p in _ATLAS_UNACCEPTABLE)


def _atlas_apply_acceptance(result: dict, key: str = "blockers") -> dict:
    """Move admin-accepted entries of result[key] to accepted_blockers and
    recompute ok."""
    acc = _atlas_accepted()
    if not acc or not result or key not in result:
        return result
    keys = set(acc.get("keys") or [])
    remaining, accepted = [], []
    for b in result[key]:
        (accepted if _atlas_acceptable(b) and _atlas_blocker_key(b) in keys else remaining).append(b)
    result[key] = remaining
    result["accepted_blockers"] = accepted
    result["accepted_by_admin"] = {"at": acc.get("at"), "reason": acc.get("reason"),
                                   "teams": acc.get("teams")}
    result["ok"] = not remaining
    return result


def _atlas_full_requested() -> bool:
    """ATLAS_TEAMS=all, spelled out (unset is not enough for the full switch)."""
    return (atlas_client.is_enabled()
            and os.getenv("ATLAS_TEAMS", "").strip().lower() == "all")


def _atlas_full_wanted() -> bool:
    return _atlas_full_requested() and not _atlas_hold()


def _atlas_access_sync_enabled() -> bool:
    return os.getenv("ATLAS_ACCESS_SYNC_ENABLED", "").strip().lower() in ("1", "true", "yes")


def _atlas_tables() -> dict:
    return {
        # refreshed by the Timesheets roster sync every 5 min
        "TEAM_ROSTERS": TEAM_ROSTERS, "TEAM_ROSTERS_HISTORICAL": TEAM_ROSTERS_HISTORICAL,
        "TEAM_MEMBERS": TEAM_MEMBERS, "TEAM_EXPECTED_COUNTS": TEAM_EXPECTED_COUNTS,
        "TEAM_ADMIN_MAP": TEAM_ADMIN_MAP, "TEAM_CLIENTS": TEAM_CLIENTS,
        # static config
        "BOD_EOD_TAB_GIDS": BOD_EOD_TAB_GIDS, "DELAYS_TAB_GIDS": DELAYS_TAB_GIDS,
        "WEEKLY_CHECKLIST_GIDS": WEEKLY_CHECKLIST_GIDS,
        "TEAM_HIDDEN_CLIENTS": TEAM_HIDDEN_CLIENTS, "TEAM_CLIENT_OVERRIDES": TEAM_CLIENT_OVERRIDES,
        "TEAM_STATUS": TEAM_STATUS, "TEAM_MEETINGS": TEAM_MEETINGS,
    }


_ATLAS_DYNAMIC_KEYS = ("TEAM_ROSTERS", "TEAM_ROSTERS_HISTORICAL", "TEAM_MEMBERS",
                       "TEAM_EXPECTED_COUNTS", "TEAM_ADMIN_MAP", "TEAM_CLIENTS")


def _atlas_full_tables() -> dict:
    """Every team-keyed table the full cutover replaces (TEAM_ORDER is a list)."""
    return {**_atlas_tables(), "TEAM_LETTER_MAP": TEAM_LETTER_MAP,
            "SHARED_CLIENT_TEAM_BLOCKS": SHARED_CLIENT_TEAM_BLOCKS,
            "TEAM_DEPT_MAP": TEAM_DEPT_MAP, "TEAM_ORDER": TEAM_ORDER}


def _atlas_full_snapshot() -> dict:
    return {k: _copy.deepcopy(v) for k, v in _atlas_full_tables().items()}


def _atlas_full_write(values: dict) -> bool:
    """Replace the contents of every table with `values` (same objects, so
    every reader sees the change). Synchronous: no request runs in between.
    True if anything changed."""
    changed = False
    for name, table in _atlas_full_tables().items():
        new = values[name]
        if table == new:
            continue
        changed = True
        if isinstance(table, list):
            table[:] = _copy.deepcopy(new)
        else:
            table.clear()
            table.update(_copy.deepcopy(new))
    return changed


def _atlas_full_values(built: dict, before: dict) -> dict:
    """Every team table as Atlas has it. `before` (the pre-cutover snapshot)
    supplies the two lookups an unlinked lead would otherwise blank."""
    order = list(built["TEAM_ORDER"])

    def per_team(table, keep_empty=True):
        return {s: built[table][s] for s in order
                if s in built[table] and (keep_empty or built[table][s])}

    letters = {}
    admin = {}
    for s in order:
        tl = built["TEAM_LETTER_MAP"][s]
        legacy = tl.get("legacyTeam")
        prev = before["TEAM_LETTER_MAP"].get(legacy) or {}
        letters[s] = {"label": tl["label"],
                      # a Timesheets lookup key: keep the old team's value if
                      # Atlas's lead is not linked to a Timesheets user
                      "leadName": tl["leadName"] or prev.get("leadName") or "",
                      "atlasLeadName": tl["atlasLeadName"], "sheetId": tl["sheetId"],
                      "gid": tl["gid"], "atlasTeamId": tl.get("atlasTeamId"),
                      "legacyTeam": legacy}
        a = built["TEAM_ADMIN_MAP"].get(s) or (before["TEAM_ADMIN_MAP"].get(legacy) if legacy else None)
        if a:
            admin[s] = a
    shared = {n: set() for n in before["SHARED_CLIENT_TEAM_BLOCKS"]}
    for n, teams in built["SHARED_CLIENT_TEAM_BLOCKS"].items():
        shared[n] = {t for t in teams if t in letters}
    return {
        "TEAM_ROSTERS": per_team("TEAM_ROSTERS"),
        "TEAM_ROSTERS_HISTORICAL": per_team("TEAM_ROSTERS_HISTORICAL"),
        "TEAM_MEMBERS": per_team("TEAM_MEMBERS"),
        "TEAM_EXPECTED_COUNTS": per_team("TEAM_EXPECTED_COUNTS"),
        "TEAM_ADMIN_MAP": admin,
        "TEAM_CLIENTS": per_team("TEAM_CLIENTS"),
        "BOD_EOD_TAB_GIDS": per_team("BOD_EOD_TAB_GIDS"),
        "DELAYS_TAB_GIDS": per_team("DELAYS_TAB_GIDS"),
        "WEEKLY_CHECKLIST_GIDS": {s: v for s, v in per_team("WEEKLY_CHECKLIST_GIDS").items()
                                  if v is not None},
        "TEAM_HIDDEN_CLIENTS": per_team("TEAM_HIDDEN_CLIENTS", keep_empty=False),
        "TEAM_CLIENT_OVERRIDES": per_team("TEAM_CLIENT_OVERRIDES", keep_empty=False),
        "TEAM_STATUS": per_team("TEAM_STATUS", keep_empty=False),
        "TEAM_MEETINGS": per_team("TEAM_MEETINGS", keep_empty=False),
        "TEAM_LETTER_MAP": letters,
        "SHARED_CLIENT_TEAM_BLOCKS": shared,
        "TEAM_DEPT_MAP": {s: letters[s]["label"] for s in order},
        "TEAM_ORDER": order,
    }


def _atlas_baseline() -> dict:
    """The pre-Atlas config as a set of tables: the full-cutover backup, or
    the live tables with partially switched teams read from their backups.
    Shallow: entries are shared with the live tables; do not mutate."""
    full = _ATLAS_STATE["full"]
    if full["active"] and full["backup"]:
        return full["backup"]
    tabs = {k: (list(v) if isinstance(v, list) else dict(v)) for k, v in _atlas_full_tables().items()}
    tabs["SHARED_CLIENT_TEAM_BLOCKS"] = {n: set(t) for n, t in SHARED_CLIENT_TEAM_BLOCKS.items()}
    for s, b in _ATLAS_STATE["backup"].items():
        for name in _atlas_tables():
            v = b.get(name, _ATLAS_KEEP)
            if v is _ATLAS_ABSENT:
                tabs[name].pop(s, None)
            elif v is not _ATLAS_KEEP:
                tabs[name][s] = v
        letter = b.get("_LETTER", _ATLAS_KEEP)
        if letter is _ATLAS_ABSENT:
            tabs["TEAM_LETTER_MAP"].pop(s, None)
        elif letter is not _ATLAS_KEEP:
            tabs["TEAM_LETTER_MAP"][s] = letter
        for n, teams in tabs["SHARED_CLIENT_TEAM_BLOCKS"].items():
            teams.discard(s)
        for n in b.get("_SHARED") or ():
            tabs["SHARED_CLIENT_TEAM_BLOCKS"].setdefault(n, set()).add(s)
    return tabs


def _atlas_values_for(built: dict, s: str) -> dict:
    def opt(table):
        v = built[table].get(s)
        return v if v else _ATLAS_ABSENT
    tl = built["TEAM_LETTER_MAP"][s]
    return {
        "TEAM_ROSTERS": built["TEAM_ROSTERS"][s],
        "TEAM_ROSTERS_HISTORICAL": built["TEAM_ROSTERS_HISTORICAL"][s],
        "TEAM_MEMBERS": built["TEAM_MEMBERS"][s],
        "TEAM_EXPECTED_COUNTS": built["TEAM_EXPECTED_COUNTS"][s],
        # An unlinked lead would blank the Timesheets admin map; keep today's.
        "TEAM_ADMIN_MAP": built["TEAM_ADMIN_MAP"].get(s) or _ATLAS_KEEP,
        "TEAM_CLIENTS": built["TEAM_CLIENTS"][s],
        "BOD_EOD_TAB_GIDS": built["BOD_EOD_TAB_GIDS"][s],
        "DELAYS_TAB_GIDS": built["DELAYS_TAB_GIDS"][s],
        "WEEKLY_CHECKLIST_GIDS": built["WEEKLY_CHECKLIST_GIDS"].get(s),
        "TEAM_HIDDEN_CLIENTS": opt("TEAM_HIDDEN_CLIENTS"),
        "TEAM_CLIENT_OVERRIDES": opt("TEAM_CLIENT_OVERRIDES"),
        "TEAM_STATUS": opt("TEAM_STATUS"),
        "TEAM_MEETINGS": opt("TEAM_MEETINGS"),
        # leadName only when Atlas's lead is linked to a Timesheets first name;
        # otherwise today's value stays (it is a Timesheets lookup key).
        "_LETTER": {"label": tl["label"], "sheetId": tl["sheetId"], "gid": tl["gid"],
                    "atlasLeadName": tl["atlasLeadName"],
                    **({"leadName": tl["leadName"]} if tl["leadName"] else {})},
        "_SHARED": {n for n, teams in built["SHARED_CLIENT_TEAM_BLOCKS"].items() if s in teams},
    }


def _atlas_dc(v):
    """deepcopy, except the sentinels: a copy of _ATLAS_ABSENT is a new object
    that no longer means "absent", and would be written into the table."""
    return v if v is _ATLAS_ABSENT or v is _ATLAS_KEEP else _copy.deepcopy(v)


def _atlas_current_values(s: str) -> dict:
    out = {name: _atlas_dc(t.get(s, _ATLAS_ABSENT)) for name, t in _atlas_tables().items()}
    out["_LETTER"] = _atlas_dc(TEAM_LETTER_MAP.get(s, _ATLAS_ABSENT))
    out["_SHARED"] = {n for n, teams in SHARED_CLIENT_TEAM_BLOCKS.items() if s in teams}
    return out


def _atlas_write(s: str, values: dict) -> bool:
    """Set team `s` in every table to `values`. True if anything changed."""
    changed = False
    for name, table in _atlas_tables().items():
        new = values.get(name, _ATLAS_KEEP)
        if new is _ATLAS_KEEP:
            continue
        if new is _ATLAS_ABSENT:
            if s in table:
                del table[s]
                changed = True
        elif table.get(s, _ATLAS_ABSENT) != new:
            table[s] = _copy.deepcopy(new)
            changed = True
    letter = values.get("_LETTER", _ATLAS_KEEP)
    if letter is _ATLAS_ABSENT:
        if s in TEAM_LETTER_MAP:
            del TEAM_LETTER_MAP[s]
            changed = True
    elif letter is not _ATLAS_KEEP:
        cur = TEAM_LETTER_MAP.setdefault(s, {})
        for k, v in letter.items():
            if cur.get(k) != v:
                cur[k] = v
                changed = True
    shared = values.get("_SHARED", _ATLAS_KEEP)
    if shared is not _ATLAS_KEEP:
        for name in set(SHARED_CLIENT_TEAM_BLOCKS) | set(shared):
            teams = SHARED_CLIENT_TEAM_BLOCKS.setdefault(name, set())
            if name in shared and s not in teams:
                teams.add(s)
                changed = True
            elif name not in shared and s in teams:
                teams.discard(s)
                changed = True
    return changed


def _atlas_invalidate() -> None:
    TEAMS_CACHE["data"] = None
    TEAMS_CACHE["at"] = None
    _USERID_TEAM_MAP_CACHE["users_at"] = None
    _delays_tab_match_cache.clear()
    _team_cache.clear()
    _cache.clear()
    _ATLAS_DIFF_CACHE["key"] = None


def _atlas_prepare(env: dict):
    """Worker thread: build the Atlas config when its inputs changed.
    Returns (built, overlay, gate) to apply, or None for "nothing to do".
    gate is the pre-cutover check, run only while a full cutover is wanted
    and not yet active."""
    enabled, sync = atlas_client.is_enabled(), _atlas_access_sync_enabled()
    full = _ATLAS_STATE["full"]
    if not (enabled or sync or _ATLAS_STATE["applied"] or full["active"]
            or access_control.synced_active()):
        return None
    if not env.get("feed"):
        return None
    try:
        mtime = os.path.getmtime(atlas_mapping.overlay_path())
    except OSError:
        mtime = None
    teams = atlas_client.enabled_teams()
    want_full = _atlas_full_wanted()
    sig = (env["fetched_at"], mtime, USERS_CACHE.get("at"), enabled, sync,
           tuple(sorted(teams)) if teams else teams, want_full, full["active"])
    if sig == _ATLAS_STATE["sig"]:
        return None
    users = _get_users_cached()
    if not users:
        _ATLAS_STATE["last_error"] = ("Timesheets user list unavailable — not applying, "
                                      "members could not be linked to their hours")
        return None
    overlay = atlas_mapping.load_overlay()
    built = atlas_mapping.build(env["feed"], overlay, users)
    _atlas_fill_hours_from_eod(built, overlay)
    gate = None
    if want_full and not full["active"]:
        gate = _atlas_cutover_check(built, overlay, users, env)
    _ATLAS_STATE["sig"] = sig
    return built, overlay, gate


# ── Estimated hours from the EOD sheet when Atlas has none ─────────
# User rule 2026-12-07: TLs keep a client's committed hours in its BOD/EOD
# tab, not in Atlas. When a fixed-price client has no hours in Atlas (and the
# dashboard had none), read the monthly figure from the EOD tab (see
# atlas_mapping.eod_monthly_estimate) and flag it for the TL to add in Atlas.
_ATLAS_EOD_EST_CACHE: dict = {}   # (sheet_id, gid) -> (time, estimate or None)
_ATLAS_EOD_EST_TTL = 3600


def _atlas_eod_estimate(sheet_id: str, gid: str, today) -> tuple[dict | None, bool]:
    """(estimate or None, whether the tab could be read)."""
    key = (sheet_id, str(gid))
    hit = _ATLAS_EOD_EST_CACHE.get(key)
    if hit and time.time() - hit[0] < _ATLAS_EOD_EST_TTL:
        return hit[1], True
    try:
        text = _fetch_bod_eod_csv(sheet_id, str(gid))
        est = atlas_mapping.eod_monthly_estimate(list(csv.reader(io.StringIO(text))), today) if text else None
    except Exception as e:
        print(f"[atlas-eod-hours] {sheet_id}/{gid}: {type(e).__name__}: {e}")
        return None, False      # not cached: try again next time
    if not text:
        return None, False
    _ATLAS_EOD_EST_CACHE[key] = (time.time(), est)
    return est, True


def _atlas_eod_tab_candidates(built: dict, overlay: dict, slug: str, entry: dict) -> list[tuple]:
    """(sheet_id, gid, label) for a client's EOD tab: the Atlas team's own tab,
    then the tab on its pre-reorg team's sheet, then any team's tab for it."""
    out = []
    sheet = built["TEAM_LETTER_MAP"][slug].get("sheetId")
    g = (built["BOD_EOD_TAB_GIDS"].get(slug) or {}).get(entry["name"])
    if isinstance(g, dict) and g.get("sheet_id") and g.get("gid"):
        out.append((g["sheet_id"], str(g["gid"]), f"{slug} tab"))
    elif g and sheet:
        out.append((sheet, str(g), f"{slug} tab"))
    base = _atlas_baseline()
    aid = (entry.get("atlas") or {}).get("assignment_id")
    m = ((overlay.get("assignments") or {}).get(aid) or {}).get("matched")
    code = (entry.get("atlas") or {}).get("code")
    names = {atlas_mapping.norm(x) for x in
             [entry["name"], atlas_mapping.strip_code(entry["name"], code), *(entry.get("tsMatch") or [])]}
    names.discard("")
    order = ([m["legacy_team"]] if m else []) + [t for t in base["BOD_EOD_TAB_GIDS"]
                                                 if not m or t != m["legacy_team"]]
    for t in order:
        tsheet = (base["TEAM_LETTER_MAP"].get(t) or {}).get("sheetId")
        for key, gid in (base["BOD_EOD_TAB_GIDS"].get(t) or {}).items():
            if not tsheet or not isinstance(gid, str):
                continue
            k = atlas_mapping.norm(key)
            if k and (k == atlas_mapping.norm(code or "") or
                      any(k == n or (min(len(k), len(n)) >= 4 and (k in n or n in k)) for n in names)):
                cand = (tsheet, gid, f"{t} tab {key!r}")
                if cand[:2] not in [c[:2] for c in out]:
                    out.append(cand)
    return out


def _atlas_fill_hours_from_eod(built: dict, overlay: dict) -> None:
    """Worker thread (fetches sheets). Mutates `built`: fills estHrs for
    fixed-price clients Atlas has no hours for, and rewrites their issues."""
    today = _ist_now().date()
    # client_id -> [(team label, hours)] for assignments that have hours. An
    # EOD tab is per client, so another team's tab for a client that team
    # already holds with hours is THAT team's commitment: copying it would
    # count the same hours twice.
    held: dict[str, list] = {}
    for s in built["TEAM_ORDER"]:
        for c in built["TEAM_CLIENTS"][s]:
            cid = (c.get("atlas") or {}).get("client_id")
            if cid and (c.get("estHrs") or 0) > 0:
                held.setdefault(cid, []).append((s, built["TEAM_LETTER_MAP"][s]["label"], c["estHrs"]))
    out = []
    for i in built["issues"]:
        if i["kind"] != "hours_missing":
            out.append(i)
            continue
        slug = i.get("team")
        entry = next((c for c in built["TEAM_CLIENTS"].get(slug, [])
                      if (c.get("atlas") or {}).get("assignment_id") == i.get("assignment_id")), None)
        others = [h for h in held.get((entry or {}).get("atlas", {}).get("client_id"), []) if h[0] != slug]
        tried, unreadable, shared, est = [], [], [], None
        for sheet, gid, label in (_atlas_eod_tab_candidates(built, overlay, slug, entry) if entry else []):
            if others and not label.startswith(f"{slug} tab"):
                shared.append(label)
                continue
            est, readable = _atlas_eod_estimate(sheet, gid, today)
            (tried if readable else unreadable).append(label)
            if est:
                est = {**est, "tab": label}
                break
        team = built["TEAM_LETTER_MAP"].get(slug, {}).get("label", slug)
        if est:
            entry["estHrs"] = est["hours"]
            entry["estHrsSource"] = "eod"
            entry["estHrsFrom"] = f"{est['month']} month-end Committed Hours, {est['tab']}"
            out.append({**i, "severity": "warn", "kind": "hours_from_eod", "hours": est["hours"],
                        "message": f"{entry['name']} on {team}: {est['hours']:g}h/month — est hours "
                                   f"from EOD sheet, not Atlas ({entry['estHrsFrom']}). TL can add "
                                   f"in Atlas later for consistency."})
        else:
            parts = []
            if others:
                parts.append("also on " + ", ".join(f"{lab} ({h:g}h in Atlas)" for _, lab, h in others)
                             + (f"; its EOD tab ({'; '.join(shared)}) is that team's commitment, "
                                f"so it is not copied here" if shared else "")
                             + ": TL to enter this team's share in Atlas (0 if it is tax-only)")
            if tried:
                parts.append(f"its EOD tab has no complete month of Committed Hours ({'; '.join(tried)})")
            if unreadable:
                parts.append(f"EOD tab could not be read ({'; '.join(unreadable)})")
            why = "; ".join(parts) or "no EOD tab found: TL to create the client's EOD tab"
            out.append({**i, "eod_tabs_tried": tried, "eod_tabs_unreadable": unreadable,
                        "also_held_by": [s for s, _, _ in others],
                        "message": f"{entry['name'] if entry else i.get('assignment_id')} on {team}: "
                                   f"fixed-price, no estimated hours in Atlas; {why}. Committed "
                                   f"shows 0h until then."})
    built["issues"][:] = out


def _atlas_cutover_check(built: dict, overlay: dict, users, env: dict, *,
                         apply_accept: bool = True) -> dict:
    """The pre-cutover gate, with a replay of the last 30 days of hours under
    today's config vs Atlas's. Admin-accepted blockers are moved to
    accepted_blockers unless apply_accept is False. Blocking I/O: call from
    a worker thread."""
    try:
        report = _atlas_build_report(built, overlay, users, _ATLAS_CUTOVER_REPLAY_DAYS)
    except Exception as e:
        print(f"[atlas-cutover] hours replay failed: {type(e).__name__}: {e}")
        report = None
    gate = atlas_rollout.cutover_gate(
        built, overlay, report, atlas_source=env.get("source"),
        atlas_age_seconds=env.get("age_seconds"), access_sync_on=_atlas_access_sync_enabled(),
        tolerance=_ATLAS_CUTOVER_TOLERANCE)
    gate["checked_at"] = datetime.now().isoformat(timespec="seconds")
    gate["atlas_fetched_at"] = env.get("fetched_at")
    gate["replay_days"] = _ATLAS_CUTOVER_REPLAY_DAYS
    return _atlas_apply_acceptance(gate) if apply_accept else gate


def _atlas_apply_teams(built: dict, overlay: dict, keep_only: set | None = None) -> None:
    """Partial rollout. keep_only: re-apply just these teams (the pilot stays
    on while a requested full cutover waits for its gate)."""
    st = _ATLAS_STATE
    enabled = atlas_client.is_enabled()
    requested = atlas_client.enabled_teams() if enabled else set()
    pre_refused = {}
    if keep_only is not None:
        requested = set(keep_only)
    elif enabled and requested is None:
        hold = _atlas_hold() if _atlas_full_requested() else None
        pre_refused = {"all": [
            f"full cutover rolled back at {hold.get('at')} ({hold.get('reason')}); "
            f"POST /api/atlas/cutover/resume to allow it again" if hold else
            "ATLAS_TEAMS is unset: set ATLAS_TEAMS=all for the full cutover, "
            "or ATLAS_TEAMS=team_d,... for single teams"]}
        requested = set()
    # Judge safety against TODAY's config, i.e. the pre-Atlas values of teams
    # that are already switched.
    cur_r = {t: (st["backup"][t]["TEAM_ROSTERS"] if t in st["backup"] else r)
             for t, r in TEAM_ROSTERS.items()}
    cur_c = {t: (st["backup"][t]["TEAM_CLIENTS"] if t in st["backup"] else c)
             for t, c in TEAM_CLIENTS.items()}
    applied, refused = atlas_rollout.safe_partial_set(built, overlay, cur_r, cur_c, set(requested))
    refused.update(pre_refused)

    changed = False
    for s in [t for t in st["applied"] if t not in applied]:
        changed |= _atlas_write(s, st["backup"].pop(s))
        print(f"[atlas-apply] {s} switched back to the pre-Atlas config")
    for s in applied:
        if s not in st["backup"]:
            st["backup"][s] = _atlas_current_values(s)
        if _atlas_write(s, _atlas_values_for(built, s)):
            changed = True
            print(f"[atlas-apply] {s} now from Atlas: {len(built['TEAM_ROSTERS'][s])} members, "
                  f"{len(built['TEAM_CLIENTS'][s])} clients")
    for s, why in refused.items():
        if s not in (st["refused"] or {}):
            print(f"[atlas-apply] {s} NOT switched: {'; '.join(why)}")
    if changed:
        _atlas_invalidate()
    st.update({"built": built, "overlay": overlay, "applied": applied, "refused": refused,
               "requested": sorted(requested) if requested else [],
               "last_apply_at": datetime.now().isoformat(timespec="seconds"), "last_error": None})


def _atlas_pending_email_members(team_id: str) -> list[dict]:
    """Trainees on this team (as Atlas has it, once the team is on Atlas)
    whose email HR has not created yet. Shown with a badge in the team view."""
    st = _ATLAS_STATE
    if team_id not in st["applied"] or not st["built"]:
        return []
    return [{"name": d["name"], "role": d["role"], "badge": "Trainee - email pending"}
            for d in st["built"]["MEMBER_DETAILS"].get(team_id, [])
            if d.get("trainee_email_pending")]


def _atlas_after_dynamic_apply() -> None:
    """The Timesheets roster sync just rewrote every roster. Keep its fresh
    values as the switched teams' fallback, then put the Atlas values back."""
    st = _ATLAS_STATE
    if st["full"]["active"] or not st["applied"] or not st["built"]:
        return
    for s in st["applied"]:
        for k in _ATLAS_DYNAMIC_KEYS:
            st["backup"][s][k] = _atlas_dc(_atlas_tables()[k].get(s, _ATLAS_ABSENT))
        _atlas_write(s, _atlas_values_for(st["built"], s))


def _atlas_sync_access(built: dict, env: dict) -> None:
    acc = _ATLAS_STATE["access"]
    if not _atlas_access_sync_enabled():
        if access_control.synced_active():
            access_control.clear_synced()
            print("[atlas-access] sync turned off — back to the static whitelist")
        return
    if env.get("source") not in ("live", "stale_cache"):
        return
    static_admins = {e for e, v in access_control.USER_ACCESS.items() if v.get("role") == "admin"}
    entries, pending = atlas_rollout.effective_access(
        built, access_control.USER_ACCESS, set(_ATLAS_STATE["applied"]))
    entries = {e: v for e, v in entries.items() if e not in static_admins}
    prev = {e: v for e, v in access_control.effective_access().items() if e not in static_admins}
    res = atlas_rollout.guard_removals(set(prev), entries, prev, acc["missing_since"],
                                       env["fetched_at"], acc["accept_once"])
    now = datetime.now().isoformat(timespec="seconds")
    if res["refused"]:
        if acc["refused"] != res["refused"]:
            print(f"[atlas-access] REFUSED: would remove {len(res['refused']['would_remove'])} logins "
                  f"at once (limit {res['refused']['limit']}). POST /api/atlas/access/accept to allow.")
            atlas_client._alert(
                "access_mass_removal",
                f":warning: MoneyPenny Dashboard: Atlas would remove "
                f"{len(res['refused']['would_remove'])} dashboard logins at once (limit "
                f"{res['refused']['limit']}). Nothing removed; an admin can accept with "
                f"POST /api/atlas/access/accept.", atlas_client._now())
    if res["removed"] and acc["accept_once"]:
        acc["accept_once"] = False
    acc["refused"] = res["refused"]
    acc["pending"] = pending
    new = res["entries"]
    changes = []
    for e in sorted(set(new) - set(prev)):
        changes.append({"at": now, "type": "login_added", "email": e, "teams": new[e]["teams"],
                        "role": new[e]["role"]})
    for e in res["removed"]:
        changes.append({"at": now, "type": "login_removed", "email": e,
                        "was": prev[e].get("teams") or prev[e].get("team")})
    for e in sorted(set(new) & set(prev)):
        if (new[e].get("teams"), new[e]["role"]) != (access_control.user_teams(prev[e]), prev[e]["role"]):
            changes.append({"at": now, "type": "login_changed", "email": e,
                            "from": [prev[e]["role"], access_control.user_teams(prev[e])],
                            "to": [new[e]["role"], new[e]["teams"]]})
    if changes or not access_control.synced_active():
        access_control.apply_synced(new, {"synced_at": now, "atlas_fetched_at": env["fetched_at"],
                                          "applied_teams": list(_ATLAS_STATE["applied"])})
    for c in changes:
        print(f"[atlas-access] {c['type']}: {c['email']} "
              f"{c.get('teams') or c.get('was') or c.get('to')}")
    acc["recent"] = (changes + acc["recent"])[:200]
    acc["last_sync_at"] = now
    if res["deferred"]:
        print(f"[atlas-access] {len(res['deferred'])} login(s) missing from Atlas; removed if still "
              f"missing at the next fetch: {res['deferred']}")


def _atlas_alert(kind: str, text: str) -> None:
    atlas_client._alert(kind, text, atlas_client._now(), cooldown=1)


def _atlas_apply_full(built: dict, overlay: dict, gate: dict | None) -> None:
    """Full cutover (ATLAS_TEAMS=all). Event-loop thread, no awaits: the
    switch from every old table to every Atlas table is one step."""
    st, full = _ATLAS_STATE, _ATLAS_STATE["full"]
    now = datetime.now()
    if not full["active"]:
        if gate is not None:
            full["gate"], full["gate_at"] = gate, gate["checked_at"]
        gate = full["gate"]
        if not gate or not gate["ok"]:
            blockers = (gate or {}).get("blockers") or ["gate not run yet"]
            if full["gate_logged"] != blockers:
                full["gate_logged"] = blockers
                print(f"[atlas-cutover] BLOCKED — {len(blockers)} blocker(s); "
                      f"see GET /api/atlas/cutover")
                for b in blockers:
                    print(f"    - {b}")
            # The pilot teams stay on Atlas while the cutover waits.
            _atlas_apply_teams(built, overlay, keep_only=set(st["applied"]))
            st["last_error"] = f"full cutover blocked: {len(blockers)} blocker(s)"
            return
        # Partially switched teams go back first, so the backup is the
        # complete pre-Atlas config.
        for s in list(st["applied"]):
            _atlas_write(s, st["backup"].pop(s))
        st["applied"] = []
        backup = _atlas_full_snapshot()
        _atlas_full_write(_atlas_full_values(built, backup))
        full.update({"active": True, "since": now.isoformat(timespec="seconds"), "backup": backup,
                     "reconcile": None, "gate_logged": None,
                     "reconcile_due": (now + timedelta(seconds=_ATLAS_RECONCILE_DELAY)).isoformat(
                         timespec="seconds")})
        _atlas_invalidate()
        msg = (f"Atlas full cutover DONE: {len(TEAM_ORDER)} teams "
               f"({', '.join(TEAM_LETTER_MAP[s]['label'] for s in TEAM_ORDER)}), "
               f"{sum(len(r) for r in TEAM_ROSTERS.values())} members, "
               f"{sum(len(c) for c in TEAM_CLIENTS.values())} clients. "
               f"Hours reconcile in ~{_ATLAS_RECONCILE_DELAY // 60} min.")
        print(f"[atlas-cutover] {msg}")
        _atlas_alert("cutover_done", f":rocket: MoneyPenny Dashboard: {msg}")
    else:
        # Already on Atlas: later Atlas changes flow straight through.
        if _atlas_full_write(_atlas_full_values(built, full["backup"])):
            _atlas_invalidate()
            print("[atlas-cutover] Atlas changed — team tables updated")
    st.update({"built": built, "overlay": overlay, "applied": list(TEAM_ORDER), "refused": {},
               "requested": ["all"], "last_apply_at": now.isoformat(timespec="seconds"),
               "last_error": None})


def _atlas_full_rollback(reason: str) -> bool:
    """Every table back to its pre-cutover value, at once. Event-loop thread."""
    st, full = _ATLAS_STATE, _ATLAS_STATE["full"]
    if not full["active"]:
        return False
    _atlas_full_write(full["backup"])
    full.update({"active": False, "backup": None, "reconcile_due": None,
                 "last_rollback": {"at": datetime.now().isoformat(timespec="seconds"),
                                   "reason": reason}})
    st["applied"] = []
    st["sig"] = None
    _atlas_invalidate()
    # Recompute the Timesheets roster under the restored team map.
    try:
        dynamic_roster.clear_roster_cache()
    except Exception:
        pass
    msg = f"Atlas full cutover ROLLED BACK ({reason}): {len(TEAM_ORDER)} teams on the previous config."
    print(f"[atlas-cutover] {msg}")
    _atlas_alert("cutover_rollback", f":rewind: MoneyPenny Dashboard: {msg}")
    return True


def _atlas_commit(prepared, env: dict) -> None:
    """Event-loop thread: apply a prepared build to the live tables."""
    built, overlay, gate = prepared
    if _atlas_full_wanted():
        _atlas_apply_full(built, overlay, gate)
    else:
        if _ATLAS_STATE["full"]["active"]:
            _atlas_full_rollback("ATLAS_TEAMS is no longer 'all'" if atlas_client.is_enabled()
                                 else "ATLAS_INTEGRATION_ENABLED turned off")
        _atlas_apply_teams(built, overlay)
    _atlas_sync_access(built, env)


def _atlas_reconcile_now() -> dict:
    """Post-cutover check: replay the last 30 days of hours under the backup
    (pre-cutover) tables and under the LIVE tables, per team, ±5%.
    Worker thread; reads only."""
    full, st = _ATLAS_STATE["full"], _ATLAS_STATE
    if not full["active"]:
        return {"ok": None, "error": "full cutover is not active"}
    atlas_diff.configure(
        norm=_normalize_for_match, reverse_match=_reverse_match,
        kw_matches_name=_kw_matches_name, is_internal_code=is_internal_code,
        is_inactive_client=is_inactive_client, resolve_shared_client=resolve_shared_client,
    )
    before = _atlas_cfg_from_tables("before", full["backup"])
    live = {k: (list(v) if isinstance(v, list) else dict(v)) for k, v in _atlas_full_tables().items()}
    live["SHARED_CLIENT_TEAM_BLOCKS"] = {n: set(t) for n, t in live["SHARED_CLIENT_TEAM_BLOCKS"].items()}
    after = _atlas_cfg_from_tables("live", live, multi=True)
    end = datetime.now()
    start = end - timedelta(days=_ATLAS_CUTOVER_REPLAY_DAYS)
    rows = get_cached_rows(start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
    built = dict(st["built"])
    built["TEAM_ORDER"] = list(live["TEAM_ORDER"])
    report = atlas_diff.build_report(
        rows=rows, current=before, atlas=after, atlas_cfg=built, overlay=st["overlay"],
        user_access=access_control.USER_ACCESS, days=_ATLAS_CUTOVER_REPLAY_DAYS)
    rec = atlas_rollout.reconcile_hours(report, tolerance=_ATLAS_CUTOVER_TOLERANCE)
    predicted = {t["team"]: t for t in (full["gate"] or {}).get("teams") or []}
    for t in rec["teams"]:
        p = predicted.get(t["team"])
        t["predicted_by_gate"] = p["hours_after"] if p else None
    rec.update({"checked_at": end.isoformat(timespec="seconds"),
                "replay_days": _ATLAS_CUTOVER_REPLAY_DAYS,
                "totals_before": report["hours"]["totals_today"],
                "totals_after": report["hours"]["totals_atlas"]})
    return _atlas_apply_acceptance(rec, "problems")


def _atlas_reconcile_report(rec: dict) -> None:
    """Event-loop thread: store, log and send the post-cutover check."""
    full = _ATLAS_STATE["full"]
    full["reconcile"] = rec
    if rec.get("ok") is None:
        return
    lines = [f"{'ok ' if t['ok'] else 'BAD'} {t['atlas_name']}: {t['hours_before']}h -> "
             f"{t['hours_after']}h ({t['delta_pct']:+.1f}%)" for t in rec["teams"]]
    head = ("hours reconcile for every team (±5%)" if rec["ok"]
            else f"hours do NOT reconcile: {len(rec['problems'])} problem(s)")
    print(f"[atlas-cutover] post-cutover check: {head}")
    for line in lines + rec["problems"]:
        print(f"    {line}")
    auto = os.getenv("ATLAS_CUTOVER_AUTO_ROLLBACK", "").strip().lower() in ("1", "true", "yes")
    tail = ""
    if not rec["ok"]:
        tail = ("\nRolling back automatically (ATLAS_CUTOVER_AUTO_ROLLBACK)." if auto else
                "\nTo undo: POST /api/atlas/cutover/rollback")
    _atlas_alert("cutover_reconcile",
                 f"{':white_check_mark:' if rec['ok'] else ':x:'} MoneyPenny Dashboard Atlas cutover: "
                 f"{head} (last {rec['replay_days']} days)\n" + "\n".join(lines[:20])
                 + ("\n" + "\n".join(rec["problems"][:10]) if rec["problems"] else "") + tail)
    if not rec["ok"] and auto:
        _atlas_full_rollback("post-cutover hours did not reconcile")
        _atlas_set_hold({"at": datetime.now().isoformat(timespec="seconds"),
                         "reason": "post-cutover hours did not reconcile (automatic)"})


async def _atlas_maybe_reconcile() -> None:
    full = _ATLAS_STATE["full"]
    due = full["reconcile_due"]
    if (not full["active"] or full["reconcile"] or full["reconcile_running"] or not due
            or datetime.now().isoformat(timespec="seconds") < due):
        return
    full["reconcile_running"] = True
    try:
        rec = await asyncio.to_thread(_atlas_reconcile_now)
        if full["active"]:
            _atlas_reconcile_report(rec)
    except Exception as e:
        print(f"[atlas-cutover] post-cutover check failed: {type(e).__name__}: {e}")
        full["reconcile"] = {"ok": None, "error": f"{type(e).__name__}: {e}"}
    finally:
        full["reconcile_running"] = False


@app.get("/api/atlas/cutover")
def atlas_cutover_status():
    """Full cutover: whether it is wanted / active / held, the last gate
    result (blockers, per-team hours replay) and the post-cutover check."""
    full = _ATLAS_STATE["full"]
    return {
        "requested": _atlas_full_requested(),
        "held_after_rollback": _atlas_hold(),
        "active": full["active"],
        "since": full["since"],
        "teams": list(TEAM_ORDER) if full["active"] else None,
        "gate": full["gate"],
        "post_cutover_check": full["reconcile"],
        "post_cutover_check_due": full["reconcile_due"],
        "last_rollback": full["last_rollback"],
        "access_sync_enabled": _atlas_access_sync_enabled(),
    }


@app.post("/api/atlas/cutover/check")
async def atlas_cutover_check():
    """Run the pre-cutover gate now (dry run; changes nothing). Works with the
    integration off, so blockers can be cleared before the switch."""
    env = atlas_client.peek()
    if not env["feed"]:
        return JSONResponse({"error": "no_atlas_data"}, status_code=503)
    gate = await asyncio.to_thread(_atlas_gate_now, env)
    if not _ATLAS_STATE["full"]["active"]:
        _ATLAS_STATE["full"]["gate"] = gate
        _ATLAS_STATE["full"]["gate_at"] = gate.get("checked_at")
    return gate


def _atlas_gate_now(env: dict, apply_accept: bool = True) -> dict:
    """Worker thread: build from the cached feed and run the gate."""
    users = _get_users_cached()
    if not users:
        return {"ok": False, "blockers": ["Timesheets user list unavailable"], "warnings": [],
                "teams": []}
    overlay = atlas_mapping.load_overlay()
    built = atlas_mapping.build(env["feed"], overlay, users)
    _atlas_fill_hours_from_eod(built, overlay)
    return _atlas_cutover_check(built, overlay, users, env, apply_accept=apply_accept)


@app.post("/api/atlas/cutover/accept")
async def atlas_cutover_accept(req: dict = None):
    """Admin override: accept the blockers the gate shows NOW for the given
    teams, so the full cutover goes ahead with them (next poll, ~30 s).
    Body: {"teams": ["team_k", ...], "reason": "..."}; {"clear": true}
    withdraws it. Never accepts: no/stale Atlas data, no Timesheets users,
    access sync off, or blockers not tied to a team."""
    req = req or {}
    if req.get("clear"):
        _atlas_set_accepted(None)
        _ATLAS_STATE["sig"] = None
        print("[atlas-cutover] admin acceptance withdrawn")
        return {"ok": True, "cleared": True}
    teams = [str(t).strip().lower() for t in (req.get("teams") or []) if str(t).strip()]
    reason = str(req.get("reason") or "").strip()[:300]
    if not teams or not reason:
        return JSONResponse({"error": 'give "teams" (e.g. ["team_k"]) and a "reason"'},
                            status_code=400)
    env = atlas_client.peek()
    if not env["feed"]:
        return JSONResponse({"error": "no_atlas_data"}, status_code=503)
    slugs = {t.get("slug") for t in (atlas_mapping.load_overlay().get("teams") or {}).values()}
    unknown = [t for t in teams if t not in slugs]
    if unknown:
        return JSONResponse({"error": f"unknown team(s): {unknown}"}, status_code=400)
    raw = await asyncio.to_thread(_atlas_gate_now, env, False)
    take = [b for b in raw["blockers"] if _atlas_acceptable(b) and _atlas_blocker_team(b) in teams]
    acc = {"at": datetime.now().isoformat(timespec="seconds"), "reason": reason, "teams": teams,
           "blockers": take, "keys": sorted({_atlas_blocker_key(b) for b in take})}
    _atlas_set_accepted(acc if take else None)
    gate = _atlas_apply_acceptance(dict(raw, blockers=list(raw["blockers"])))
    if not _ATLAS_STATE["full"]["active"]:
        _ATLAS_STATE["full"]["gate"] = gate
        _ATLAS_STATE["full"]["gate_at"] = gate.get("checked_at")
    _ATLAS_STATE["sig"] = None
    print(f"[atlas-cutover] admin accepted {len(take)} blocker(s) for {teams}: {reason}")
    for b in take:
        print(f"    - {b}")
    if take:
        _atlas_alert("cutover_accept",
                     f":warning: MoneyPenny Dashboard: admin accepted {len(take)} Atlas cutover "
                     f"blocker(s) ({reason}):\n" + "\n".join(take[:20]))
    still = gate["blockers"]
    return {
        "ok": True,
        "accepted": take,
        "still_blocking": still,
        "cutover_will_run": not still and _atlas_full_wanted() and not _ATLAS_STATE["full"]["active"],
        "full_cutover_requested": _atlas_full_requested(),
        "held_after_rollback": _atlas_hold(),
        "message": ("Accepted. With ATLAS_TEAMS=all the cutover runs on the next poll (~30 s); "
                    "GET /api/atlas/cutover to watch." if not still else
                    f"{len(still)} blocker(s) remain and cannot be accepted for these teams: "
                    f"fix them or add their team."),
    }


@app.post("/api/atlas/cutover/reconcile")
async def atlas_cutover_reconcile():
    """Run the post-cutover hours check now."""
    if not _ATLAS_STATE["full"]["active"]:
        return JSONResponse({"error": "full cutover is not active"}, status_code=409)
    rec = await asyncio.to_thread(_atlas_reconcile_now)
    _ATLAS_STATE["full"]["reconcile"] = rec
    return rec


@app.post("/api/atlas/cutover/rollback")
def atlas_cutover_rollback(req: dict = None):
    """Undo the full cutover: every team table back to its pre-cutover value
    in one step, logins re-synced to the old teams. Stays rolled back, across
    restarts, until POST /api/atlas/cutover/resume."""
    reason = ((req or {}).get("reason") or "admin rollback")[:200]
    _atlas_set_hold({"at": datetime.now().isoformat(timespec="seconds"), "reason": reason})
    done = _atlas_full_rollback(reason)
    st = _ATLAS_STATE
    if done and st["built"]:
        _atlas_sync_access(st["built"], atlas_client.peek())
    return {"ok": True, "rolled_back": done, "held": True,
            "teams": list(TEAM_ORDER),
            "message": ("Rolled back." if done else "The full cutover was not active; it is now held.")
                       + " POST /api/atlas/cutover/resume to allow it again."}


@app.post("/api/atlas/cutover/resume")
def atlas_cutover_resume():
    """Clear the rollback hold. With ATLAS_TEAMS=all the cutover happens again
    on the next poll (~30 s), if the gate passes."""
    _atlas_set_hold(None)
    _ATLAS_STATE["sig"] = None
    _ATLAS_STATE["full"]["gate"] = None
    return {"ok": True, "full_cutover_requested": _atlas_full_requested()}


@app.get("/api/atlas/rollout")
def atlas_rollout_status():
    """Which teams are on Atlas, which were refused and why, and the login sync."""
    st, acc = _ATLAS_STATE, _ATLAS_STATE["access"]
    return {
        "integration_enabled": atlas_client.is_enabled(),
        "requested_teams": st["requested"],
        "applied_teams": st["applied"],
        "refused_teams": st["refused"],
        "last_apply_at": st["last_apply_at"],
        "last_error": st["last_error"],
        "access_sync": {
            "enabled": _atlas_access_sync_enabled(),
            "active": access_control.synced_active(),
            "meta": access_control.synced_meta(),
            "summary": access_control.summarize(),
            "pending_until_team_view_exists": acc["pending"],
            "removals_waiting_for_second_fetch": sorted(acc["missing_since"]),
            "refused_mass_removal": acc["refused"],
            "recent_changes": acc["recent"][:50],
            "last_sync_at": acc["last_sync_at"],
        },
    }


@app.post("/api/atlas/access/accept")
def atlas_access_accept():
    """Allow one large batch of login removals that the guard refused."""
    _ATLAS_STATE["access"]["accept_once"] = True
    _ATLAS_STATE["sig"] = None      # re-evaluate on the next tick (~30 s)
    return {"ok": True, "message": "The next Atlas sync may remove the refused logins.",
            "refused": _ATLAS_STATE["access"]["refused"]}


@app.post("/api/roster/refresh")
def refresh_roster():
    """Force an immediate re-sync, bypassing the 5-minute cache."""
    dynamic_roster.clear_roster_cache()
    env = dynamic_roster.get_dynamic_roster(force_refresh=True)
    payload, source = env["data"], env["source"]

    applied = {"applied": False, "reason": "DYNAMIC_ROSTER_ENABLED is off"}
    if dynamic_roster.is_enabled() and source in ("live", "stale_cache"):
        applied = _apply_dynamic_roster(payload)

    return {
        "status": "refreshed",
        "source": source,
        "last_updated": env["last_updated"],
        "enabled": dynamic_roster.is_enabled(),
        "applied": applied,
        "teams": len(payload.get("TEAM_ROSTERS") or {}),
        "total_members": sum(len(m) for m in (payload.get("TEAM_ROSTERS") or {}).values()),
        "total_clients": sum(len(c) for c in (payload.get("TEAM_CLIENTS") or {}).values()),
        "unmapped_teams": len(payload.get("unmapped_teams") or []),
        "client_note": payload.get("client_note"),
    }


@app.get("/api/clear-cache")
@app.post("/api/clear-cache")
async def clear_cache():
    _cache.clear()
    _team_cache.clear()
    _rows_cache.clear()
    _trend_cache.clear()
    _leaderboard_cache.clear()
    _weekly_review_cache.clear()
    _weekly_tab_match_cache.clear()
    _weekly_review_tab_resolved.clear()
    _action_items_cache.clear()
    _delays_tab_match_cache.clear()
    _team_delay_questions_cache.clear()
    _delays_csv_cache.clear()
    _checklist_csv_cache.clear()
    _checklist_cross_team_cache.clear()
    _bod_eod_csv_cache.clear()
    _departure_analysis_cache.clear()
    return {"ok": True, "status": "all caches cleared", "time": datetime.now().isoformat()}


@app.post("/api/checklist/clear-cache")
async def clear_checklist_cache():
    """Targeted cache clear for the Weekly Admin Checklist + Delays Q&A tabs.
    Wired to the ⟳ Refresh button in WeeklyChecklistSection so TLs can force a
    fetch mid-edit without nuking every cache in the app."""
    n_checklist  = len(_checklist_csv_cache)
    n_delays     = len(_delays_csv_cache)
    n_xteam      = len(_checklist_cross_team_cache)
    _checklist_csv_cache.clear()
    _delays_csv_cache.clear()
    _checklist_cross_team_cache.clear()
    return {
        "ok": True,
        "cleared": {
            "checklist_csv":         n_checklist,
            "delays_csv":            n_delays,
            "checklist_cross_team":  n_xteam,
        },
        "time": datetime.now().isoformat(),
    }


@app.post("/api/team/{team_id}/refresh")
async def refresh_team(team_id: str):
    """Force-clear all caches that affect this team's dashboard so the next
    fetch hits the timesheet API fresh. Used by the dashboard's Refresh button
    when displayed hours diverge from the source timesheet."""
    if team_id not in TEAM_LETTER_MAP:
        return {"ok": False, "error": f"unknown team_id {team_id}"}
    cleared: list[str] = []
    for p in ("today", "weekly", "monthly"):
        if _team_cache.pop(f"{team_id}_{p}", None) is not None:
            cleared.append(f"team:{p}")
        if _leaderboard_cache.pop(f"{team_id}_{p}", None) is not None:
            cleared.append(f"leaderboard:{p}")
    # Rows cache is shared across teams; nuking it forces a re-fetch on the
    # next request for any team, which is the only way to pick up newly-edited
    # timesheet entries.
    rows_keys = list(_rows_cache.keys())
    _rows_cache.clear()
    cleared.extend(f"rows:{k}" for k in rows_keys)
    return {
        "ok":      True,
        "team_id": team_id,
        "cleared": cleared,
        "time":    datetime.now().isoformat(),
    }


@app.get("/api/debug/user-lookup")
def debug_user_lookup(name: str = ""):
    """Find timesheet users whose name partially matches `name`. Returns the
    matching user records + which team_id (if any) they map to via roster or
    admin hierarchy. Used to diagnose missing-from-team-list bugs."""
    q = (name or "").strip().lower()
    if not q:
        return {"error": "missing ?name= parameter"}
    users = _get_users_cached() or []
    q_squashed = q.replace(" ", "")
    matches: list[dict] = []
    for u in users:
        fn = (u.get("FULLNAME", "") or "").strip()
        first = (u.get("FIRSTNAME", "") or "").strip()
        last  = (u.get("LASTNAME", "") or "").strip()
        haystack = f"{fn} {first} {last}".lower()
        if q in haystack or q_squashed in haystack.replace(" ", ""):
            admin_id = str(u.get("ADMINUSERID") or "").strip()
            user_id  = str(u.get("USERID") or "").strip()
            team_via_admin: str | None = None
            for tid, aid in TEAM_ADMIN_MAP.items():
                if admin_id == aid or user_id == aid:
                    team_via_admin = tid
                    break
            teams_via_roster: list[str] = []
            for tid, roster in TEAM_ROSTERS.items():
                for kw in roster or []:
                    if _kw_matches_name(kw, fn):
                        teams_via_roster.append(f"{tid} (kw={kw!r})")
                        break
            matches.append({
                "USERID":            user_id,
                "FULLNAME":          fn,
                "FIRSTNAME":         first,
                "LASTNAME":          last,
                "EMAIL":             u.get("EMAIL", ""),
                "ADMINUSERID":       admin_id,
                "ACTIVE":            u.get("ACTIVE", u.get("STATUS", "")),
                "team_via_admin":    team_via_admin,
                "teams_via_roster":  teams_via_roster,
            })
    return {
        "query":   name,
        "userCount":  len(users),
        "matchCount": len(matches),
        "matches":    matches,
        "hint":       (
            "If a user appears with team_via_admin=null and teams_via_roster=[], "
            "they are not assigned to any team. Add their FULLNAME (or a unique "
            "prefix) to TEAM_ROSTERS[team_id] in backend/main.py and call "
            "/api/team/{team_id}/refresh."
        ),
    }


@app.get("/api/debug/user-hours")
def debug_user_hours(user: str = "", date: str = ""):
    """Raw timesheet entries for a single user on a specific date (YYYY-MM-DD).
    Used to verify whether dashboard numbers match the upstream timesheet."""
    q = (user or "").strip().lower()
    d = (date or "").strip()
    if not q or not d:
        return {"error": "usage: /api/debug/user-hours?user=<name>&date=YYYY-MM-DD"}
    try:
        datetime.strptime(d, "%Y-%m-%d")
    except ValueError:
        return {"error": f"date must be YYYY-MM-DD, got {date!r}"}
    rows = get_cached_rows(d, d)
    q_tokens = [t for t in re.split(r"[\s\-\.,]+", q) if t]
    matches: list[dict] = []
    total = 0.0
    billable_total = 0.0
    for r in rows:
        nm = (r.get("name") or "").lower().strip()
        n_tokens = [t for t in re.split(r"[\s\-\.,]+", nm) if t]
        if not all(any(nt.startswith(qt) for nt in n_tokens) for qt in q_tokens):
            continue
        h = float(r.get("hours") or 0)
        total += h
        if r.get("billable"):
            billable_total += h
        matches.append({
            "name":          r.get("name"),
            "date":          r.get("date"),
            "hours":         h,
            "billable":      bool(r.get("billable")),
            "customer":      r.get("customer"),
            "project":       r.get("project"),
            "desc":          (r.get("desc") or "")[:200],
            "lastChangedAt": r.get("lastChangedAt"),
            "userid":        r.get("userid"),
        })
    return {
        "query":         user,
        "date":          d,
        "rowsScanned":   len(rows),
        "matchedRows":   len(matches),
        "totalHours":    round(total, 2),
        "billableHours": round(billable_total, 2),
        "entries":       matches,
        "hint":          (
            "If matchedRows differs from what the user expects, the missing "
            "entries either (a) were edited after the rows cache last refreshed "
            "— call POST /api/team/{team_id}/refresh, or (b) are missing from "
            "the upstream timesheet itself — instruct the user to re-log."
        ),
    }


# ── EOD Sheet endpoints ───────────────────────────────────────────

@app.get("/api/eod/{team_id}/verify")
def verify_eod(team_id: str):
    team = _teams_index().get(team_id)
    if not team or not team.get("sheetId"):
        return {"status": "error", "message": f"No sheet configured for {team_id}"}
    try:
        rows = get_eod_data(team["sheetId"], gid=team.get("gid"))
        return {
            "status":     "connected",
            "sheetId":    team["sheetId"],
            "gid":        team.get("gid"),
            "rowCount":   len(rows),
            "latestDate": rows[-1]["date"] if rows else None,
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.get("/api/eod/{team_id}/data")
def eod_data(team_id: str):
    team = _teams_index().get(team_id)
    if not team or not team.get("sheetId"):
        return {"rows": [], "error": "No sheet configured"}
    cache_key = f"eod:{team_id}"
    cached = cache_get(cache_key)
    if cached:
        return cached
    try:
        rows   = get_eod_data(team["sheetId"], gid=team.get("gid"))
        result = {"rows": rows[-30:], "total": len(rows)}
        cache_set(cache_key, result)
        return result
    except Exception as e:
        return {"rows": [], "error": str(e)}


# ── AI Chat ───────────────────────────────────────────────────────

def _build_chat_rows_block(view_hint: dict | None) -> str:
    """If the user is viewing a specific team / client / employee, pull cached
    rows for the current month and emit a date-stamped, per-row listing the LLM
    can cite. Returns "" if no hint is provided or no rows match."""
    if not view_hint or not isinstance(view_hint, dict):
        return ""

    team_id        = (view_hint.get("teamId") or "").strip()
    client_name    = (view_hint.get("clientName") or "").strip()
    employee_name  = (view_hint.get("employeeName") or "").strip()
    period         = view_hint.get("period") or "monthly"
    if period not in ("today", "weekly", "monthly"):
        period = "monthly"

    if not (team_id or client_name or employee_name):
        return ""

    try:
        start, end, label = date_range_for_period(period)
        rows = _rows_cache.get(f"{start}_{end}", {}).get("rows")
        if rows is None:
            # Don't block the chat on an upstream fetch — only use cached rows.
            return ""
    except Exception:
        return ""

    # Decide which rows to keep based on the hint precedence.
    matched = []
    if employee_name:
        # Employee scope wins — single person's rows across all clients.
        emp_match_rows, _strategy = _match_employee_rows(rows, employee_name)
        matched.extend(emp_match_rows)
        scope_label = f"employee {employee_name}"
    elif client_name:
        cn = client_name.lower()
        is_client = client_customer_matcher(client_name)
        for r in rows:
            desc = (r.get("desc") or "").lower()
            if is_client(r.get("customer") or "") or cn in desc:
                matched.append(r)
        scope_label = f"client {client_name}"
    elif team_id:
        cfg        = TEAM_LETTER_MAP.get(team_id) or {}
        team_label = cfg.get("label", team_id)
        roster     = TEAM_ROSTERS.get(team_id, [])
        for r in rows:
            if roster:
                if row_belongs_to_team(r, team_id):
                    matched.append(r)
            else:
                if (r.get("team") or "").strip().lower() == team_label.strip().lower():
                    matched.append(r)
        scope_label = f"team {team_label}"
    else:
        return ""

    if not matched:
        return ""

    # Sort by date desc, separate billable / non-billable so LLM can answer
    # "why did X get N non-billable hours" without missing the obscure ones.
    def _key(r):
        return (r.get("date") or "")[:10]
    matched.sort(key=_key, reverse=True)

    nonbill = [r for r in matched if not r.get("billable")]
    bill    = [r for r in matched if r.get("billable")]

    def _fmt(r):
        date = (r.get("date") or "unknown")[:10]
        emp  = (r.get("name") or "—").strip()
        cust = (r.get("customer") or "—").strip()
        hrs  = float(r.get("hours") or 0)
        desc = (r.get("desc") or "").strip().replace("\n", " ")
        bflag = "billable" if r.get("billable") else "non-billable"
        return f"- {date}: {emp} | {cust} | {hrs:.2f}h | {bflag} | {desc[:120]}"

    blocks = [f"\nRECENT TIMESHEET ENTRIES for {scope_label} ({label}):"]
    if nonbill:
        blocks.append(f"\nNON-BILLABLE entries ({len(nonbill)} total, showing top {min(len(nonbill), 30)}):")
        blocks.extend(_fmt(r) for r in nonbill[:30])
    if bill:
        blocks.append(f"\nBILLABLE entries ({len(bill)} total, showing top {min(len(bill), 30)} most recent):")
        blocks.extend(_fmt(r) for r in bill[:30])
    return "\n".join(blocks)


DELAY_KEYWORDS = (
    "delay", "delays", "question", "queries", "query", "open", "pending",
    "eod", "awaiting", "blocker", "blocked", "non-billable", "nonbillable",
    "non billable", "billable hours", "billable hour", " why ", " why?", "why ",
    "overdue", "stuck", "oldest", "longest", "older than", "days old",
)


def _user_query_mentions_delays(messages: list) -> bool:
    """Look at the most recent user message and decide if we should pull EOD."""
    last = ""
    for m in reversed(messages or []):
        if m.get("role") == "user":
            last = (m.get("content") or "").lower()
            break
    if not last:
        return False
    return any(k.strip() in last for k in DELAY_KEYWORDS)


def _build_chat_eod_block(view_hint: dict | None) -> str:
    """Surface recent EOD rows for the relevant team so the LLM can answer
    delay/age/status questions. Rows are sorted by ageDays desc (oldest first)
    and capped at 50 to stay within the token budget."""
    if not view_hint or not isinstance(view_hint, dict):
        return ""

    team_id     = (view_hint.get("teamId") or "").strip()
    client_name = (view_hint.get("clientName") or "").strip()

    # Resolve team
    if not team_id and client_name:
        team_id = find_team_for_client(client_name) or ""
    if not team_id:
        return ""

    cfg = TEAM_LETTER_MAP.get(team_id)
    if not cfg or not cfg.get("sheetId"):
        return ""

    # For client scope, route through the flexible-tab picker so we get the
    # correct populated tab (matches the live client endpoint exactly).
    try:
        if client_name:
            eod_rows, _label = _resolve_eod_rows_for_client(team_id, client_name)
        else:
            eod_rows = get_eod_data(cfg["sheetId"], gid=cfg.get("gid"))
    except Exception as e:
        return f"\nEOD SHEET ROWS: (fetch failed: {e})"
    if not eod_rows:
        return ""

    today_d = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff  = today_d - timedelta(days=60)  # 60-day lookback so "older than 30 days" queries can answer

    # Decorate each row with ageDays. Drop rows we can't date or that fall
    # outside the lookback window.
    decorated: list[tuple[int, dict]] = []
    for r in eod_rows:
        d = _parse_eod_date(r.get("date") or r.get("dateRaw") or "")
        if not d:
            continue
        if d < cutoff:
            continue
        age = max(0, (today_d - d).days)
        decorated.append((age, r))

    # Sort oldest first so the LLM sees the most-aged items at the top of the
    # context — "what's the oldest open question" can be answered from row 1.
    decorated.sort(key=lambda pair: -pair[0])
    capped = decorated[:50]
    if not capped:
        return ""

    def _status_label(sn: str) -> str:
        sn = (sn or "").lower()
        if sn == "awaiting_response":
            return "awaiting_response"
        if sn == "in_progress":
            return "in_progress"
        if sn == "completed":
            return "completed"
        return "unknown"

    attribution = client_name or cfg.get("label") or team_id

    def _fmt(age: int, r: dict) -> str:
        date  = (r.get("date") or "unknown")[:10]
        stat  = _status_label(r.get("statusNorm") or "")
        qtext = (r.get("queryText") or "").strip().replace("\n", " ")
        if not qtext:
            qtext = (r.get("notes") or "").strip().replace("\n", " ")
        return f'- [{date}] {attribution} | status: {stat} | age: {age} days | query: "{qtext[:200]}"'

    header = (
        f"\nEOD SHEET ROWS for {attribution} "
        f"(last 60 days, {len(capped)} entries, OLDEST FIRST):"
    )
    return "\n".join([header, *(_fmt(age, r) for age, r in capped)])


@app.post("/api/chat")
async def chat(request: dict):
    messages   = request.get("messages", [])
    context    = request.get("context", "")
    view_hint  = request.get("viewHint")
    include_eod = _user_query_mentions_delays(messages)

    rows_block, eod_block = await asyncio.gather(
        asyncio.to_thread(_build_chat_rows_block, view_hint),
        asyncio.to_thread(_build_chat_eod_block, view_hint) if include_eod else asyncio.sleep(0, result=""),
    )

    system_prompt = f"""You are MoneyPenny AI analyzing real timesheet and EOD data.

REAL DATA RIGHT NOW:
{context}
{rows_block}
{eod_block}

Answer questions directly using ONLY this data.

GENERAL RULES:
- ALWAYS cite the date (YYYY-MM-DD) and the source (timesheet entry vs EOD sheet).
  Never say "I don't have the date" — the date IS in the data above.
- If asked "why" a person or client has a value, list each contributing entry
  with date, hours, and a brief description. If many, show the top 5 by hours
  or recency.
- Format dates as YYYY-MM-DD. Sum hours when there are multiple entries.
- Give specific numbers, not generic advice. Keep response under 180 words.
- Use bullet points when listing multiple entries.

EOD / DELAY RULES (when the user asks about delays, questions, pending items,
overdue items, oldest items, or anything similar):
- Each EOD row has format: [date] team_or_client | status: STATE | age: N days | query: "..."
- The rows are pre-sorted OLDEST FIRST. Use that order.
- ALWAYS state the age in days when describing an open item (e.g. "12 days old").
- ALWAYS include the EOD Status (Awaiting Response / In Progress / Completed).
- If user asks "older than N days" or "over N days" or "more than N days":
  filter to ageDays >= N and list every matching row.
- If user asks for "oldest" / "longest pending" / "stale": return the row(s)
  with the highest age.
- If user asks "show all delays": list every OPEN row (status != completed)
  with date, age, status, and query text.

Status thresholds: CRITICAL <50% | BELOW TARGET 50-80% | ON TRACK 80-100% | ABOVE TARGET 100-120% | EXCEEDED >120%"""

    response = groq_client.chat.completions.create(
        model="llama-3.1-8b-instant",
        messages=[{"role": "system", "content": system_prompt}, *messages],
        max_tokens=320,
        temperature=0.2,
    )
    return {"reply": response.choices[0].message.content}


if __name__ == "__main__":
    import os
    import uvicorn
    # reload=True runs uvicorn's StatReload file-watcher, which is a DEV-only
    # feature: on this 1 GB prod box it adds a watcher process AND, every time it
    # fires, restarts the worker — wiping all in-memory caches (team/rows/BOD-EOD)
    # and forcing a fresh 60s timesheet re-parse (the cold-load storm seen in
    # [PERF] logs). Default to OFF in prod; opt back in with DEV_RELOAD=1 locally.
    _reload = os.environ.get("DEV_RELOAD", "0") == "1"
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=_reload)
