"""Email + OTP authentication over AWS SES.

Flow:
  1. POST /api/auth/request-otp  → 6-digit code, hashed and stored, emailed
  2. POST /api/auth/verify-otp   → validates, issues a 30-day session token
  3. every API call             → Bearer token verified, user context attached

Deviations from the original sketch, all deliberate:

  * The response to request-otp is ALWAYS the same generic message. The sketch
    returned "rate_limited" only for whitelisted addresses, which turns the
    endpoint into an email-enumeration oracle: ask twice and a "please wait"
    reply confirms the address is authorized while an unknown one keeps saying
    "sent". Rate limiting now applies to every address and never changes the
    reply. `retryAfter` is included in both cases so the UI can still show a
    countdown without disclosing anything.

  * SESSION_SECRET is read at call time and validated. An empty secret would
    make HMAC keyed on b"" and every session token trivially forgeable, so
    auth refuses to operate rather than failing open.

  * The OTP store is swept on access so abandoned codes cannot accumulate.

The store is in-process: a backend restart invalidates pending (unverified)
OTPs, and users simply request a new code. Issued session tokens are unaffected
because they are stateless HMACs.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from access_control import get_user_access, is_authorized, normalize_email, user_teams

SESSION_TTL_DAYS = 30
OTP_TTL_MINUTES = 10
OTP_LENGTH = 6
MAX_OTP_ATTEMPTS = 5
OTP_RATE_LIMIT_SECONDS = 60

SES_REGION = os.getenv("AWS_REGION", "ap-southeast-2")
SES_FROM_EMAIL = os.getenv("SES_FROM_EMAIL", "no-reply@beyond-numbers.com")

_GENERIC_SENT = "If your email is authorized, a login code has been sent."

_lock = threading.Lock()
# {email: {"code_hash", "expires", "attempts"}}
_otp_store: dict[str, dict] = {}
# {email: last_request_epoch} — populated for EVERY address, authorized or not.
_otp_rate_limit: dict[str, float] = {}
# Last N request outcomes, for /api/debug/otp-status. Never holds codes.
_recent_attempts: deque = deque(maxlen=50)

_ses_client = None


def enabled() -> bool:
    """Whether OTP auth replaces the password login. Read at call time so
    `pm2 restart --update-env` applies it."""
    return os.getenv("OTP_AUTH_ENABLED", "").strip().lower() in ("1", "true", "yes")


def _session_secret() -> bytes:
    secret = (os.getenv("DASHBOARD_SESSION_SECRET") or "").strip()
    if len(secret) < 16:
        # Refuse rather than sign with an empty/weak key — an attacker who can
        # guess it can mint tokens for any email, including admins.
        raise RuntimeError(
            "DASHBOARD_SESSION_SECRET is missing or too short (<16 chars). "
            "Generate one with: python3 -c \"import secrets; print(secrets.token_hex(32))\""
        )
    return secret.encode()


def _ses():
    global _ses_client
    if _ses_client is None:
        import boto3  # imported lazily so the module loads without boto3
        _ses_client = boto3.client("ses", region_name=SES_REGION)
    return _ses_client


# ── OTP issue ─────────────────────────────────────────────────────
def generate_otp() -> str:
    return f"{secrets.randbelow(10 ** OTP_LENGTH):0{OTP_LENGTH}d}"


def _hash_otp(code: str, email: str) -> str:
    return hmac.new(_session_secret(), f"{code}:{email}".encode(), hashlib.sha256).hexdigest()


def _sweep(now_epoch: float) -> None:
    """Drop expired OTPs and stale rate-limit marks. Called under _lock."""
    dead = [e for e, v in _otp_store.items() if v["expires"].timestamp() < now_epoch]
    for e in dead:
        _otp_store.pop(e, None)
    stale = [e for e, t in _otp_rate_limit.items()
             if now_epoch - t > max(OTP_RATE_LIMIT_SECONDS, OTP_TTL_MINUTES * 60) * 2]
    for e in stale:
        _otp_rate_limit.pop(e, None)


def _debug_codes() -> bool:
    """DEBUG_OTP=1 prints issued codes to the backend log. Troubleshooting only
    — anyone with log access can then log in as any user. Leave unset."""
    return os.getenv("DEBUG_OTP", "").strip() == "1"


def _record(email: str, outcome: str, **extra) -> None:
    """Log one request outcome and keep it for /api/debug/otp-status. The user
    always sees the same reply, so this log is the only place the real outcome
    (unauthorized / throttled / SES accepted / SES failed) is visible."""
    detail = " ".join(f"{k}={v}" for k, v in extra.items())
    print(f"[OTP-REQUEST] {outcome} email={email!r} {detail}".rstrip())
    with _lock:
        _recent_attempts.append({"at": datetime.now().isoformat(timespec="seconds"),
                                 "email": email, "outcome": outcome, **extra})


def request_otp(email: str) -> dict:
    """Generate + email an OTP. The reply is identical for every address."""
    email = normalize_email(email)
    now = time.time()

    if not email or "@" not in email:
        _record(email, "INVALID_EMAIL")
        return {"status": "sent", "message": _GENERIC_SENT, "retryAfter": OTP_RATE_LIMIT_SECONDS}

    with _lock:
        _sweep(now)
        last = _otp_rate_limit.get(email, 0.0)
        throttled = (now - last) < OTP_RATE_LIMIT_SECONDS
        retry_after = int(OTP_RATE_LIMIT_SECONDS - (now - last)) if throttled else OTP_RATE_LIMIT_SECONDS
        if not throttled:
            _otp_rate_limit[email] = now

    # Same shape whether or not the address is authorized, and whether or not it
    # was throttled — only the countdown differs.
    reply = {"status": "sent", "message": _GENERIC_SENT, "retryAfter": retry_after}

    if throttled:
        _record(email, "RATE_LIMITED", wait=f"{retry_after}s")
        return reply
    if not is_authorized(email):
        _record(email, "NOT_WHITELISTED")
        return reply

    access = get_user_access(email)
    if access.get("role") == "client":
        # Client accounts sign in with their password (POST /api/auth/client-login);
        # an emailed code must not become a way around it.
        _record(email, "CLIENT_ACCOUNT_NO_OTP")
        return reply
    code = generate_otp()
    try:
        code_hash = _hash_otp(code, email)
    except RuntimeError as e:
        _record(email, "MISCONFIGURED", error=str(e)[:80])
        return {"status": "error", "message": "Login is misconfigured on the server."}

    with _lock:
        _otp_store[email] = {
            "code_hash": code_hash,
            "expires": datetime.now() + timedelta(minutes=OTP_TTL_MINUTES),
            "attempts": 0,
        }

    if _debug_codes():
        print(f"[OTP-DEBUG] email={email} code={code}")

    ok, info = _send_otp_email(email, access["name"], code)
    if not ok:
        _record(email, "SES_FAILED", error=info)
        with _lock:
            _otp_store.pop(email, None)
            _otp_rate_limit.pop(email, None)
        return {"status": "error", "message": "Could not send the code. Please contact an admin."}
    _record(email, "SES_ACCEPTED", messageId=info)
    return reply


def _send_otp_email(email: str, name: str, code: str) -> tuple[bool, str]:
    """Returns (True, SES MessageId) or (False, error summary)."""
    subject = "MoneyPenny Dashboard — Your Login Code"
    body_text = (
        f"Hi {name},\n\n"
        f"Your MoneyPenny Dashboard login code is:\n\n    {code}\n\n"
        f"This code expires in {OTP_TTL_MINUTES} minutes. Do not share it with anyone.\n\n"
        f"If you didn't request this code, you can ignore this email.\n\n"
        f"--\nMoneyPenny LLC Dashboard\n"
    )
    body_html = f"""
    <div style="font-family:-apple-system,Segoe UI,sans-serif;max-width:500px;margin:0 auto">
      <h2 style="color:#FF8403;margin-bottom:4px">MoneyPenny Dashboard</h2>
      <p>Hi {name},</p>
      <p>Your login code is:</p>
      <div style="background:#f5f5f5;padding:20px;text-align:center;font-size:32px;
                  font-weight:700;letter-spacing:8px;color:#3C3C3C;border-radius:8px;margin:20px 0">
        {code}
      </div>
      <p style="color:#666">This code expires in {OTP_TTL_MINUTES} minutes.<br>
      Do not share it with anyone.</p>
      <p style="color:#999;font-size:12px">If you didn't request this code, ignore this email.</p>
    </div>
    """
    try:
        resp = _ses().send_email(
            Source=SES_FROM_EMAIL,
            Destination={"ToAddresses": [email]},
            Message={
                "Subject": {"Data": subject},
                "Body": {"Text": {"Data": body_text}, "Html": {"Data": body_html}},
            },
        )
        return True, resp.get("MessageId", "")
    except Exception as e:
        # Never log the code itself.
        code_name = getattr(e, "response", {}).get("Error", {}).get("Code") or type(e).__name__
        return False, f"{code_name}: {e}"[:200]


# ── OTP verify + session tokens ───────────────────────────────────
_VERIFY_OUTCOMES = {
    "Invalid or expired code.": "NO_PENDING_CODE",   # unknown email, or none issued
    "Code expired. Request a new one.": "EXPIRED",
    "Too many attempts. Request a new code.": "TOO_MANY_ATTEMPTS",
    "Invalid code.": "WRONG_CODE",
    "Login is misconfigured on the server.": "MISCONFIGURED",
}


def verify_otp_and_issue_token(email: str, code: str) -> tuple[dict, str | None]:
    """Verify, and log the outcome — the access log only shows 200/401, not
    whose login it was or why it failed. Never logs the code."""
    result, token = _verify_otp(email, code)
    outcome = "SUCCESS" if token else _VERIFY_OUTCOMES.get(result.get("message"), "FAILED")
    extra = ({"attemptsRemaining": result["attemptsRemaining"]}
             if "attemptsRemaining" in result else {})
    _record(normalize_email(email), f"VERIFY_{outcome}", **extra)
    return result, token


def _verify_otp(email: str, code: str) -> tuple[dict, str | None]:
    email = normalize_email(email)
    code = (code or "").strip()
    generic = {"status": "error", "message": "Invalid or expired code."}

    if not is_authorized(email) or (get_user_access(email) or {}).get("role") == "client":
        return generic, None

    with _lock:
        entry = _otp_store.get(email)
        if not entry:
            return generic, None
        if datetime.now() > entry["expires"]:
            _otp_store.pop(email, None)
            return {"status": "error", "message": "Code expired. Request a new one."}, None
        if entry["attempts"] >= MAX_OTP_ATTEMPTS:
            _otp_store.pop(email, None)
            return {"status": "error", "message": "Too many attempts. Request a new code."}, None
        entry["attempts"] += 1
        stored_hash = entry["code_hash"]
        attempts_left = MAX_OTP_ATTEMPTS - entry["attempts"]

    try:
        candidate = _hash_otp(code, email)
    except RuntimeError:
        return {"status": "error", "message": "Login is misconfigured on the server."}, None

    if not hmac.compare_digest(stored_hash, candidate):
        return {"status": "error", "message": "Invalid code.",
                "attemptsRemaining": max(attempts_left, 0)}, None

    with _lock:
        _otp_store.pop(email, None)
        _otp_rate_limit.pop(email, None)

    token = issue_session_token(email)
    access = get_user_access(email)
    return {
        "status": "success",
        "token": token,
        "user": {"email": email, "name": access["name"],
                 "role": access["role"], "team": access["team"],
                 "teams": user_teams(access)},
        "expiresInSecs": SESSION_TTL_DAYS * 24 * 3600,
    }, token


CLIENT_SESSION_TTL_DAYS = 7


def issue_session_token(email: str, *, client_pwv: int | None = None) -> str:
    """client_pwv: set for a client-portal session. The token then carries
    kind=client and the account's password version; verify_session_token
    rejects it once the password changes or is reset."""
    ttl_days = SESSION_TTL_DAYS if client_pwv is None else CLIENT_SESSION_TTL_DAYS
    payload = {
        "email": email,
        "iat": int(time.time()),
        "exp": int(time.time()) + ttl_days * 24 * 3600,
        "jti": secrets.token_hex(8),
    }
    if client_pwv is not None:
        payload.update({"kind": "client", "pwv": int(client_pwv)})
    payload_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True).encode()).decode().rstrip("=")
    sig = hmac.new(_session_secret(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def verify_session_token(token: str) -> dict | None:
    """Return the user context, or None. Never raises."""
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig = token.rsplit(".", 1)
        expected = hmac.new(_session_secret(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if int(payload["exp"]) < time.time():
            return None
        email = payload["email"]
        access = get_user_access(email)
        if not access:
            # Revoked by removal from the whitelist since the token was issued.
            return None
        if access["role"] == "client" or payload.get("kind") == "client":
            # Both must agree: a staff token for an address that is now a client
            # account (or the reverse) is not accepted.
            import client_accounts
            if (access["role"] != "client" or payload.get("kind") != "client"
                    or int(payload.get("pwv", -1)) != access["pwv"]
                    or access.get("disabled") or not client_accounts.enabled()):
                return None
            return {"email": email, "role": "client", "team": None, "teams": [],
                    "name": access["name"], "client_code": access["client_code"],
                    "firm_name": access["firm_name"],
                    "must_change_password": not access["password_changed"]}
        return {"email": email, "role": access["role"],
                "team": access["team"], "teams": user_teams(access),
                "name": access["name"]}
    except (ValueError, KeyError, TypeError, json.JSONDecodeError,
            binascii.Error, RuntimeError):
        return None


def ses_selftest(to_email: str) -> dict:
    """Send a plain test email. Admin-only diagnostic."""
    try:
        resp = _ses().send_email(
            Source=SES_FROM_EMAIL,
            Destination={"ToAddresses": [normalize_email(to_email)]},
            Message={"Subject": {"Data": "MoneyPenny Dashboard — SES test"},
                     "Body": {"Text": {"Data": "SES is configured correctly."}}},
        )
        return {"ok": True, "messageId": resp.get("MessageId"),
                "from": SES_FROM_EMAIL, "region": SES_REGION}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "from": SES_FROM_EMAIL, "region": SES_REGION}


def otp_status() -> dict:
    """Admin diagnostic: what happened to recent OTP requests. Emails only."""
    with _lock:
        _sweep(time.time())
        return {
            "pending_otps": sorted(_otp_store),
            "rate_limited_emails": sorted(_otp_rate_limit),
            "recent_attempts": list(reversed(_recent_attempts)),
            "debug_codes_enabled": _debug_codes(),
        }


def health() -> dict:
    secret_ok = True
    secret_err = None
    try:
        _session_secret()
    except RuntimeError as e:
        secret_ok, secret_err = False, str(e)
    try:
        import boto3  # noqa: F401
        boto3_ok = True
    except ImportError:
        boto3_ok = False
    with _lock:
        pending = len(_otp_store)
    return {
        "otp_auth_enabled": enabled(),
        "session_secret_ok": secret_ok,
        "session_secret_error": secret_err,
        "boto3_installed": boto3_ok,
        "ses_region": SES_REGION,
        "ses_from": SES_FROM_EMAIL,
        "pending_otps": pending,
        "session_ttl_days": SESSION_TTL_DAYS,
        "otp_ttl_minutes": OTP_TTL_MINUTES,
        "rate_limit_seconds": OTP_RATE_LIMIT_SECONDS,
        "max_attempts": MAX_OTP_ATTEMPTS,
    }
