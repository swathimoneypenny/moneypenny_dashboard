"""Client portal accounts (Phase 1: email + password, no MFA).

A client account is an email that may sign in with a password and see ONE
client's data, identified by its 3-letter code (the Atlas client_code, e.g.
"GFA"). Staff (admins, team leads, team members) keep the OTP login; nothing
here changes it.

WHY THE ACCOUNTS ARE NOT IN access_control.USER_ACCESS
------------------------------------------------------
This repo is public. USER_ACCESS is source code, so a client's email, firm and
password hash put there would be published. Accounts live in a JSON file on the
server instead (CLIENT_ACCOUNTS_PATH, default backend/logs/client_accounts.json;
backend/logs/ is gitignored and survives deploys, which only `git pull`). They
are created by an admin through POST /api/admin/client-accounts, which returns
the generated first password once; only its hash is stored.

Passwords: hashlib.scrypt (stdlib; no new dependency on a server whose
requirements.txt must not be regenerated from Windows). The first password is
temporary: until the client changes it, the session may only change it.
Changing or resetting a password bumps "pwv", which every session token
carries, so older sessions stop working at once.

MFA: an account with mfa_required=true cannot sign in with a password alone.
No second factor exists yet (Phase 1), so such an account is refused (fails
closed) rather than let in without one.

Kill switch: CLIENT_PORTAL_ENABLED must be 1/true/yes for any client to sign
in or for an existing client session to work.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime

_lock = threading.Lock()

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 200
MAX_FAILS = 5                   # per email, then locked
LOCK_SECONDS = 15 * 60
IP_MAX_FAILS = 30               # per source address within IP_WINDOW
IP_WINDOW = 15 * 60
CODE_RE = re.compile(r"^[A-Z0-9]{2,6}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# In-memory throttles: a restart clears them, which is acceptable for Phase 1.
_fails: dict[str, dict] = {}            # email -> {"n", "locked_until"}
_ip_fails: dict[str, list[float]] = {}  # ip -> [epoch, ...]


def enabled() -> bool:
    return os.getenv("CLIENT_PORTAL_ENABLED", "").strip().lower() in ("1", "true", "yes")


def _logs_dir() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")


def store_path() -> str:
    return os.getenv("CLIENT_ACCOUNTS_PATH") or os.path.join(_logs_dir(), "client_accounts.json")


def audit_path() -> str:
    return os.path.join(_logs_dir(), "client_portal_audit.jsonl")


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def normalize_code(code: str) -> str:
    return (code or "").strip().upper()


# ── Store ─────────────────────────────────────────────────────────
_cache: dict = {"key": None, "data": {}}


def _load() -> dict:
    """The accounts, re-read only when the file changes (every request looks
    an email up here). Returns a copy the caller may modify."""
    p = store_path()
    try:
        st = os.stat(p)
        key = (p, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _cache["key"] != key:
        try:
            with open(p, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return {}
        _cache.update(key=key, data=data if isinstance(data, dict) else {})
    return json.loads(json.dumps(_cache["data"]))


def _save(accounts: dict) -> None:
    p = store_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(accounts, f, indent=1, sort_keys=True)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, p)


def get(email: str) -> dict | None:
    """The account, or None. Includes the hash: never return it to a caller
    outside this module (use public())."""
    return _load().get(normalize_email(email))


def public(acc: dict) -> dict:
    return {k: v for k, v in acc.items() if k not in ("password_hash",)}


def list_accounts() -> list[dict]:
    return [public({"email": e, **a}) for e, a in sorted(_load().items())]


# ── Audit ─────────────────────────────────────────────────────────
def audit(event: str, **fields) -> None:
    """Append one line to the audit log (and the backend log). Never pass a
    password or token here."""
    rec = {"at": datetime.now().isoformat(timespec="seconds"), "event": event, **fields}
    print(f"[client-portal] {event} " + " ".join(f"{k}={v!r}" for k, v in fields.items()))
    try:
        os.makedirs(_logs_dir(), exist_ok=True)
        with _lock, open(audit_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError as e:
        print(f"[client-portal] audit write failed: {e}")


def recent_audit(limit: int = 200) -> list[dict]:
    try:
        with open(audit_path(), encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


# ── Passwords ─────────────────────────────────────────────────────
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    b = lambda x: base64.b64encode(x).decode()
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b(salt)}${b(dk)}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        cand = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r),
                              p=int(p), dklen=len(base64.b64decode(dk)))
        return hmac.compare_digest(cand, base64.b64decode(dk))
    except (ValueError, TypeError):
        return False


# Spent on unknown emails so a miss takes as long as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_hex(16))

_PW_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def generate_password() -> str:
    """4 groups of 5 from an unambiguous alphabet: ~117 bits, easy to read out."""
    return "-".join("".join(secrets.choice(_PW_ALPHABET) for _ in range(5)) for _ in range(4))


def password_problem(new: str, email: str, current: str | None = None) -> str | None:
    if not isinstance(new, str) or len(new) < MIN_PASSWORD_LEN:
        return f"Use at least {MIN_PASSWORD_LEN} characters."
    if len(new) > MAX_PASSWORD_LEN:
        return "That password is too long."
    if current is not None and new == current:
        return "Choose a password different from the current one."
    local = normalize_email(email).split("@")[0]
    if local and len(local) >= 4 and local in new.lower():
        return "Don't include your email address in the password."
    return None


# ── Throttling ────────────────────────────────────────────────────
def _ip_blocked(ip: str, now: float) -> bool:
    hits = [t for t in _ip_fails.get(ip, []) if now - t < IP_WINDOW]
    _ip_fails[ip] = hits
    return len(hits) >= IP_MAX_FAILS


def _note_fail(email: str, ip: str, now: float) -> None:
    f = _fails.setdefault(email, {"n": 0, "locked_until": 0.0})
    f["n"] += 1
    if f["n"] >= MAX_FAILS:
        f["locked_until"] = now + LOCK_SECONDS
        f["n"] = 0
    _ip_fails.setdefault(ip, []).append(now)


# ── Login ─────────────────────────────────────────────────────────
GENERIC_FAIL = "Invalid email or password."


def authenticate(email: str, password: str, ip: str = "?") -> tuple[dict | None, str]:
    """(account, "") on success, else (None, message for the user). Unknown
    emails, wrong passwords, disabled accounts and locked accounts all get the
    same wording except the lock, which is also applied to unknown emails so it
    reveals nothing."""
    email = normalize_email(email)
    now = time.time()
    if not enabled():
        audit("login_refused_portal_off", email=email, ip=ip)
        return None, "Client sign-in is not available yet."
    with _lock:
        if _ip_blocked(ip, now):
            locked = True
        else:
            locked = _fails.get(email, {}).get("locked_until", 0) > now
    if locked:
        audit("login_locked", email=email, ip=ip)
        return None, "Too many attempts. Try again in 15 minutes."
    acc = get(email) if email and _EMAIL_RE.match(email) else None
    ok = check_password(password or "", acc["password_hash"] if acc else _DUMMY_HASH) and bool(acc)
    if not ok or acc.get("disabled"):
        with _lock:
            _note_fail(email, ip, now)
        audit("login_failed", email=email, ip=ip,
              reason="disabled" if acc and acc.get("disabled") and ok else "bad_credentials")
        return None, GENERIC_FAIL
    if acc.get("mfa_required"):
        audit("login_refused_mfa_unavailable", email=email, ip=ip)
        return None, "This account requires two-step sign-in, which is not available yet. Contact MoneyPenny."
    with _lock:
        _fails.pop(email, None)
    audit("login_success", email=email, ip=ip, client_code=acc.get("client_code"),
          must_change_password=not acc.get("password_changed"))
    return {"email": email, **acc}, ""


def change_password(email: str, current: str, new: str) -> tuple[dict | None, str]:
    email = normalize_email(email)
    with _lock:
        accounts = _load()
        acc = accounts.get(email)
        if not acc or acc.get("disabled"):
            return None, GENERIC_FAIL
        if not check_password(current or "", acc["password_hash"]):
            return None, "Your current password is not correct."
        problem = password_problem(new, email, current)
        if problem:
            return None, problem
        acc["password_hash"] = hash_password(new)
        acc["password_changed"] = True
        acc["pwv"] = int(acc.get("pwv") or 0) + 1
        acc["password_changed_at"] = datetime.now().isoformat(timespec="seconds")
        _save(accounts)
    audit("password_changed", email=email)
    return {"email": email, **acc}, ""


# ── Admin ─────────────────────────────────────────────────────────
def create_or_reset(email: str, *, client_code: str | None = None, name: str | None = None,
                    firm_name: str | None = None, mfa_required: bool | None = None,
                    by: str, reset: bool = False, staff_emails: set[str] = frozenset()
                    ) -> tuple[dict | None, str | None, str]:
    """Create an account, or reset its password (reset=True). Returns
    (public account, one-time password, error). The password is returned
    exactly once and never stored or logged."""
    email = normalize_email(email)
    if not _EMAIL_RE.match(email):
        return None, None, "Give a valid email."
    if email in staff_emails:
        return None, None, "That email is a staff login; a client account must use another address."
    pw = generate_password()
    with _lock:
        accounts = _load()
        acc = accounts.get(email)
        if acc and not reset:
            return None, None, "Account exists. Pass reset=true to issue a new password."
        if not acc and reset:
            return None, None, "No such account to reset."
        if not acc:
            code = normalize_code(client_code)
            if not CODE_RE.match(code):
                return None, None, "Give the client's code (e.g. GFA)."
            if not (name or "").strip() or not (firm_name or "").strip():
                return None, None, "Give a name and a firm_name."
            acc = {"role": "client", "client_code": code, "name": name.strip()[:120],
                   "firm_name": firm_name.strip()[:160], "mfa_required": bool(mfa_required),
                   "created_at": datetime.now().isoformat(timespec="seconds"), "created_by": by,
                   "pwv": 0, "disabled": False}
        acc["password_hash"] = hash_password(pw)
        acc["password_changed"] = False
        acc["pwv"] = int(acc.get("pwv") or 0) + 1
        acc["password_issued_at"] = datetime.now().isoformat(timespec="seconds")
        acc["password_issued_by"] = by
        if mfa_required is not None:
            acc["mfa_required"] = bool(mfa_required)
        accounts[email] = acc
        _save(accounts)
    with _lock:
        _fails.pop(email, None)
    audit("password_reset" if reset else "account_created", email=email, by=by,
          client_code=acc["client_code"])
    return public({"email": email, **acc}), pw, ""


def set_disabled(email: str, disabled: bool, by: str) -> dict | None:
    email = normalize_email(email)
    with _lock:
        accounts = _load()
        acc = accounts.get(email)
        if not acc:
            return None
        acc["disabled"] = bool(disabled)
        acc["pwv"] = int(acc.get("pwv") or 0) + 1   # end open sessions either way
        _save(accounts)
    audit("account_disabled" if disabled else "account_enabled", email=email, by=by)
    return public({"email": email, **acc})
