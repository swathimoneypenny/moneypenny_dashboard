"""Atlas Integration API client — the Teams feed.

Atlas (atlas.moneypennyllc.com) is becoming the source of truth for teams,
members and clients. This module owns ONLY the transport and resilience side:
fetching GET /teams, validating it, keeping the last good copy (in memory and
on disk), detecting changes between polls, and alerting on outages. Turning the
feed into dashboard config (team_x ids, tsMatch, sheet GIDs, the login
whitelist) is a separate layer, so this module never imports main.py.

Spec: Atlas-Integration-API-Teams-feed.md (2026-12-06). Key points it enforces:

  * Auth is the X-Integration-Key header, from ATLAS_API_KEY. The key is never
    logged, never put in a URL, never returned by any status call.
  * 60 requests per rolling hour per key. Polling every 5 min uses 12. Retries
    and manual refreshes are throttled so the budget can't be blown.
  * 401  -> stop polling and alert. Retrying can't help; an admin must issue a
           new key. Polling resumes on POST /api/atlas/refresh or a restart.
    429  -> wait Retry-After, then resume.
    5xx  -> keep the last good data, retry, alert after several failures.
  * Each response is the complete picture. Match by id / assignment_id /
    client_id, never by name.

Resolution, same three tiers as dynamic_roster.get_dynamic_roster():
    live         fresh fetch (younger than POLL_SECONDS)
    stale_cache  last good feed, any age — survives restarts via the snapshot
    fallback     no Atlas data at all; the caller uses the hardcoded config

ATLAS_INTEGRATION_ENABLED controls whether the dashboard APPLIES the feed. The
client polls either way ("shadow mode"), so status and diff have real data to
show before the cutover.
"""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from datetime import datetime, timedelta, timezone

import requests

ATLAS_DEFAULT_BASE = "https://atlas.moneypennyllc.com/api/integrations/v1"

# ── Tunables ──────────────────────────────────────────────────────
POLL_SECONDS          = 300   # spec: poll every 5 minutes
REQUEST_TIMEOUT       = 15
RETRY_FIRST_SECONDS   = 60    # one quick retry after a blip, then the poll cadence
MIN_FORCE_INTERVAL    = 30    # floor between manual refreshes (rate-limit guard)
DEFAULT_RETRY_AFTER   = 300   # 429 without a usable Retry-After header

# "Several failures in a row" (spec) — 3 = ~11 min on the retry ladder.
ALERT_AFTER_FAILURES   = 3
ALERT_COOLDOWN_SECONDS = 24 * 3600

# Reject a response whose active-member count falls below half of the last good
# one: a truncated or half-built response must not empty every roster (and,
# once the whitelist syncs from Atlas, lock everyone out). A real reorg that
# big is accepted with POST /api/atlas/refresh, which skips this check.
MIN_ACTIVE_RATIO = 0.5
MIN_ACTIVE_BASE  = 10

CHANGE_HISTORY_MAX = 200

VALID_ROLES = frozenset({"floor_manager", "team_lead", "assist", "preparer", "trainee"})

_HERE = os.path.dirname(os.path.abspath(__file__))


# ── Errors ────────────────────────────────────────────────────────
class AtlasError(RuntimeError):
    """Any failed fetch. Messages never contain the key."""


class AtlasAuthError(AtlasError):
    """401, or no key configured. Polling stops until a manual refresh."""


class AtlasRateLimited(AtlasError):
    def __init__(self, msg: str, retry_after: int):
        super().__init__(msg)
        self.retry_after = retry_after


class AtlasBadResponse(AtlasError):
    """200 but not the documented shape."""


class AtlasImplausible(AtlasError):
    """Well-formed, but can't be right (e.g. half the roster vanished)."""


# ── Config helpers (read at call time so pm2 --update-env applies) ─
def _truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def is_enabled() -> bool:
    """Whether the dashboard applies the feed. Off = shadow mode."""
    return _truthy("ATLAS_INTEGRATION_ENABLED")


def enabled_teams() -> set[str] | None:
    """Dashboard team ids to take from Atlas during a staged rollout.

    ATLAS_TEAMS="team_b,team_c" limits the cutover to those teams; unset or
    "all" means every mapped team. Only meaningful when is_enabled().
    """
    raw = os.getenv("ATLAS_TEAMS", "").strip().lower()
    if not raw or raw == "all":
        return None
    return {t.strip() for t in raw.split(",") if t.strip()}


def _base_url() -> str:
    return (os.getenv("ATLAS_BASE_URL", "").strip() or ATLAS_DEFAULT_BASE).rstrip("/")


def _key() -> str:
    return os.getenv("ATLAS_API_KEY", "").strip()


def _snapshot_path() -> str:
    # backend/logs/ is gitignored — the feed holds staff names and emails and
    # this repo is public.
    return os.getenv("ATLAS_SNAPSHOT_FILE") or os.path.join(_HERE, "logs", "atlas_snapshot.json")


def _change_log_path() -> str:
    return os.getenv("ATLAS_CHANGE_LOG") or os.path.join(_HERE, "logs", "atlas_changes.log")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(v: datetime | None) -> str | None:
    return v.isoformat(timespec="seconds") if v else None


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ── State ─────────────────────────────────────────────────────────
_lock = threading.RLock()

_cache: dict = {
    "feed": None,          # last good response body (dict)
    "fetched_at": None,    # datetime (UTC) of that fetch
    "from_disk": False,    # loaded from the snapshot, not fetched by this process
}

_health: dict = {
    "loaded": False,
    "last_attempt": None,
    "last_success": None,
    "last_error": None,
    "last_http_status": None,
    "consecutive_failures": 0,
    "next_retry": None,
    "degraded_since": None,
    "auth_blocked": False,
    "current_source": None,
    "alerted": set(),
    "last_alert_at": None,
    "last_change_at": None,
}

_changes: deque = deque(maxlen=CHANGE_HISTORY_MAX)


# ── Fetch + validate ──────────────────────────────────────────────
def _retry_after_seconds(resp: requests.Response) -> int:
    raw = (resp.headers.get("Retry-After") or "").strip()
    try:
        return max(1, int(float(raw)))
    except ValueError:
        return DEFAULT_RETRY_AFTER


def _fetch_raw() -> dict:
    key = _key()
    if not key:
        raise AtlasAuthError("ATLAS_API_KEY is not set")
    url = f"{_base_url()}/teams"
    try:
        resp = requests.get(
            url,
            headers={"X-Integration-Key": key, "Accept": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as e:
        # Exception text carries the URL at most, never request headers.
        raise AtlasError(f"network error: {type(e).__name__}: {e}") from None

    _health["last_http_status"] = resp.status_code
    if resp.status_code == 200:
        try:
            doc = resp.json()
        except ValueError:
            raise AtlasBadResponse("HTTP 200 but the body is not JSON") from None
        return validate_feed(doc)
    if resp.status_code == 401:
        raise AtlasAuthError("HTTP 401 — integration key missing, wrong or revoked")
    if resp.status_code == 429:
        secs = _retry_after_seconds(resp)
        raise AtlasRateLimited(f"HTTP 429 — rate limited, Retry-After {secs}s", secs)
    # 405 / 422 are our bug, 5xx is Atlas restarting. Act on the code only;
    # `detail` wording may change (spec), so include just a short excerpt.
    detail = ""
    try:
        detail = str((resp.json() or {}).get("detail", ""))[:120]
    except ValueError:
        pass
    raise AtlasError(f"HTTP {resp.status_code}" + (f" — {detail}" if detail else ""))


def validate_feed(doc) -> dict:
    """Check the documented shape. Raises AtlasBadResponse, else returns doc."""
    if not isinstance(doc, dict) or not isinstance(doc.get("teams"), list):
        raise AtlasBadResponse("response has no 'teams' array")
    seen_teams: set[str] = set()
    for i, t in enumerate(doc["teams"]):
        if not isinstance(t, dict):
            raise AtlasBadResponse(f"teams[{i}] is not an object")
        tid = t.get("id")
        if not isinstance(tid, str) or not tid:
            raise AtlasBadResponse(f"teams[{i}] has no id")
        if tid in seen_teams:
            raise AtlasBadResponse(f"duplicate team id {tid}")
        seen_teams.add(tid)
        if not isinstance(t.get("members"), list) or not isinstance(t.get("clients"), list):
            raise AtlasBadResponse(f"team {tid} lacks members/clients arrays")
        for m in t["members"]:
            if not isinstance(m, dict) or not m.get("id") or "is_active" not in m:
                raise AtlasBadResponse(f"team {tid} has a malformed member")
        for c in t["clients"]:
            if not isinstance(c, dict) or not c.get("assignment_id") or not c.get("client_id"):
                raise AtlasBadResponse(f"team {tid} has a malformed client")
    return doc


def active_member_count(feed: dict | None) -> int:
    return sum(1 for t in (feed or {}).get("teams", [])
               for m in t.get("members", []) if m.get("is_active"))


def _implausible(new: dict, old: dict | None) -> str | None:
    if not new.get("teams"):
        return "response contains zero teams"
    before, after = active_member_count(old), active_member_count(new)
    if before >= MIN_ACTIVE_BASE and after < before * MIN_ACTIVE_RATIO:
        return (f"active members fell {before} -> {after} (below "
                f"{int(MIN_ACTIVE_RATIO * 100)}%); keeping last good data. If this is a "
                f"real reorg, POST /api/atlas/refresh to accept it.")
    return None


# ── Snapshot (disk) ───────────────────────────────────────────────
def _load_snapshot() -> None:
    """Populate the cache from disk once per process. Called under _lock."""
    if _health["loaded"]:
        return
    _health["loaded"] = True
    path = _snapshot_path()
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        feed = validate_feed(st.get("feed"))
        fetched_at = _parse_iso(st.get("fetched_at"))
        if fetched_at:
            _cache.update({"feed": feed, "fetched_at": fetched_at, "from_disk": True})
        _changes.clear()
        _changes.extend(st.get("changes") or [])
        _health["last_change_at"] = st.get("last_change_at")
        age = int((_now() - fetched_at).total_seconds()) if fetched_at else None
        print(f"[ATLAS] loaded snapshot ({len(feed['teams'])} teams, age {age}s)")
    except FileNotFoundError:
        print("[ATLAS] no snapshot on disk yet")
    except Exception as e:
        print(f"[ATLAS] could not load snapshot {path}: {type(e).__name__}: {e} — ignoring it")


def _save_snapshot() -> None:
    path = _snapshot_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "version": 1,
                "fetched_at": _iso(_cache["fetched_at"]),
                "feed": _cache["feed"],
                "last_change_at": _health["last_change_at"],
                "changes": list(_changes),
            }, f)
        try:
            os.chmod(tmp, 0o600)   # names + emails; owner-only where the OS allows
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception as e:
        print(f"[ATLAS] could not save snapshot {path}: {type(e).__name__}: {e}")


# ── Change detection (by id, never by name) ───────────────────────
def _index(feed: dict) -> dict:
    teams, members, clients = {}, {}, {}
    for t in feed.get("teams", []):
        teams[t["id"]] = t.get("name") or ""
        for m in t.get("members", []):
            members[m["id"]] = {"team": t["id"], "name": m.get("name") or "",
                                "role": m.get("role"), "email": m.get("email"),
                                "active": bool(m.get("is_active"))}
        for c in t.get("clients", []):
            clients[c["assignment_id"]] = {
                "team": t["id"], "client_id": c["client_id"],
                "name": c.get("client_name") or "", "billing": c.get("billing"),
                "est": c.get("estimated_hours"), "tz": c.get("time_zone"),
                "meeting": c.get("meeting_schedule"),
            }
    return {"teams": teams, "members": members, "clients": clients}


def diff_feeds(old: dict, new: dict) -> list[dict]:
    """What changed between two feeds. Pure; used for the change log."""
    a, b = _index(old), _index(new)
    tn = {**a["teams"], **b["teams"]}
    out: list[dict] = []

    def add(kind: str, msg: str, **kw):
        out.append({"type": kind, "message": msg, **kw})

    for tid in b["teams"].keys() - a["teams"].keys():
        add("team_added", f"team {tn[tid]} added", team_id=tid)
    for tid in a["teams"].keys() - b["teams"].keys():
        add("team_removed", f"team {tn[tid]} removed (retired or deleted)", team_id=tid)
    for tid in a["teams"].keys() & b["teams"].keys():
        if a["teams"][tid] != b["teams"][tid]:
            add("team_renamed", f"team {a['teams'][tid]} renamed to {b['teams'][tid]}", team_id=tid)

    for mid in b["members"].keys() - a["members"].keys():
        m = b["members"][mid]
        add("member_added", f"{m['name']} added to {tn[m['team']]} as {m['role']}",
            team_id=m["team"], member_id=mid)
    for mid in a["members"].keys() - b["members"].keys():
        m = a["members"][mid]
        add("member_removed", f"{m['name']} removed from {tn[m['team']]}",
            team_id=m["team"], member_id=mid)
    for mid in a["members"].keys() & b["members"].keys():
        o, n = a["members"][mid], b["members"][mid]
        t = tn[n["team"]]
        if o["active"] and not n["active"]:
            add("member_left", f"{n['name']} left {t}", team_id=n["team"], member_id=mid)
        elif n["active"] and not o["active"]:
            add("member_returned", f"{n['name']} active again on {t}", team_id=n["team"], member_id=mid)
        if o["role"] != n["role"]:
            add("member_role", f"{n['name']} on {t}: {o['role']} -> {n['role']}",
                team_id=n["team"], member_id=mid)
        if (o["email"] or "").lower() != (n["email"] or "").lower():
            add("member_email", f"{n['name']} on {t}: sign-in email changed",
                team_id=n["team"], member_id=mid)
        if o["name"] != n["name"]:
            add("member_renamed", f"{o['name']} on {t} renamed to {n['name']}",
                team_id=n["team"], member_id=mid)

    removed = {k: a["clients"][k] for k in a["clients"].keys() - b["clients"].keys()}
    added = {k: b["clients"][k] for k in b["clients"].keys() - a["clients"].keys()}
    # Spec rule 3: same client_id under a new assignment_id on another team = moved.
    for rk, r in list(removed.items()):
        for ak, ad in list(added.items()):
            if ad["client_id"] == r["client_id"] and ad["team"] != r["team"]:
                add("client_moved", f"{ad['name']} moved from {tn[r['team']]} to {tn[ad['team']]}",
                    client_id=r["client_id"], from_team=r["team"], to_team=ad["team"],
                    from_assignment=rk, to_assignment=ak)
                del removed[rk], added[ak]
                break
    for ak, c in added.items():
        add("client_added", f"{c['name']} assigned to {tn[c['team']]}",
            client_id=c["client_id"], team_id=c["team"], assignment_id=ak)
    for rk, c in removed.items():
        add("client_removed", f"{c['name']} removed from {tn[c['team']]} (unassigned or archived)",
            client_id=c["client_id"], team_id=c["team"], assignment_id=rk)
    for k in a["clients"].keys() & b["clients"].keys():
        o, n = a["clients"][k], b["clients"][k]
        t = tn[n["team"]]
        for field, label in (("est", "estimated hours"), ("billing", "billing"),
                             ("tz", "time zone"), ("name", "name")):
            if o[field] != n[field]:
                add(f"client_{field}", f"{n['name']} on {t}: {label} {o[field]} -> {n[field]}",
                    client_id=n["client_id"], team_id=n["team"], assignment_id=k)
    return out


def _record_changes(old: dict | None, new: dict, now: datetime) -> list[dict]:
    if not old:
        return []   # first fetch only establishes a baseline
    changes = diff_feeds(old, new)
    if not changes:
        return []
    at = _iso(now)
    for c in changes:
        c["at"] = at
        _changes.append(c)
        print(f"[ATLAS_CHANGE] {c['message']}")
    _health["last_change_at"] = at
    path = _change_log_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for c in changes:
                f.write(f"{at} {c['type']}: {c['message']}\n")
    except Exception as e:
        print(f"[ATLAS] could not write change log: {e}")
    webhook = os.getenv("ATLAS_CHANGE_WEBHOOK_URL", "").strip()
    if webhook:
        lines = [f"• {c['message']}" for c in changes[:20]]
        if len(changes) > 20:
            lines.append(f"• …and {len(changes) - 20} more (GET /api/atlas/recent-changes)")
        threading.Thread(target=_post_slack, daemon=True, args=(
            webhook, ":busts_in_silhouette: MoneyPenny Dashboard: changes in Atlas\n"
                     + "\n".join(lines))).start()
    return changes


# ── Alerting ──────────────────────────────────────────────────────
def _alert_webhook() -> str:
    return (os.getenv("ATLAS_ALERT_WEBHOOK_URL", "").strip()
            or os.getenv("ROSTER_ALERT_WEBHOOK_URL", "").strip())


def _post_slack(webhook: str, text: str) -> tuple[bool, str]:
    try:
        r = requests.post(webhook, json={"text": text}, timeout=10)
        if r.ok:
            return True, f"HTTP {r.status_code}"
        print(f"[ATLAS] Slack POST rejected: HTTP {r.status_code}")
        return False, f"HTTP {r.status_code}"
    except Exception as e:
        print(f"[ATLAS] Slack POST failed: {type(e).__name__}")
        return False, type(e).__name__


def _mode_note() -> str:
    return "" if is_enabled() else " _(shadow mode — the dashboard is not using Atlas yet)_"


def _alert(kind: str, text: str, now: datetime, cooldown: float | None = None) -> None:
    """At most once per `kind` per outage (or per `cooldown`). Never blocks."""
    webhook = _alert_webhook()
    if not webhook:
        return
    last = _health["last_alert_at"]
    if kind in _health["alerted"] and not (
            cooldown and last and (now - last).total_seconds() >= cooldown):
        return
    _health["alerted"].add(kind)
    _health["last_alert_at"] = now
    print(f"[ATLAS] alert ({kind}) -> Slack")
    threading.Thread(target=_post_slack, args=(webhook, text + _mode_note()), daemon=True).start()


def _outage_alerts(source: str, err: Exception | None, now: datetime) -> None:
    fails = _health["consecutive_failures"]
    since = _health["degraded_since"] or now
    mins = int((now - since).total_seconds() // 60)
    last_error = _health["last_error"] or "unknown"
    if isinstance(err, AtlasAuthError):
        _alert("auth", ":rotating_light: MoneyPenny Dashboard: *Atlas rejected the "
               f"integration key* ({last_error}). Polling has stopped — an Atlas admin "
               "must issue a new key (Admin → Integrations) and it must be set as "
               "ATLAS_API_KEY on the dashboard server.", now)
    if isinstance(err, AtlasImplausible):
        _alert("implausible", f":warning: MoneyPenny Dashboard: rejected an Atlas "
               f"response — {err} Still serving the last good data.", now)
    if source == "fallback":
        _alert("fallback", ":rotating_light: MoneyPenny Dashboard: *Atlas fallback "
               "activated* — Atlas unreachable and no saved copy, serving the hardcoded "
               f"team config. Last error: {last_error}", now)
    if fails >= ALERT_AFTER_FAILURES and not isinstance(err, AtlasAuthError):
        what = ("hardcoded team config" if source == "fallback"
                else "last good Atlas data — team changes are not syncing")
        _alert("down", f":rotating_light: MoneyPenny Dashboard: Atlas sync *down* — "
               f"{fails} consecutive failures over {mins} min. Serving the {what}. "
               f"Last error: {last_error}", now, cooldown=ALERT_COOLDOWN_SECONDS)


def _record_success(now: datetime) -> None:
    webhook = _alert_webhook()
    since = _health["degraded_since"]
    if webhook and since and _health["alerted"]:
        mins = int((now - since).total_seconds() // 60)
        threading.Thread(target=_post_slack, daemon=True, args=(
            webhook, f":white_check_mark: MoneyPenny Dashboard: Atlas sync recovered "
                     f"after {mins} min." + _mode_note())).start()
    _health.update({
        "last_attempt": now, "last_success": now, "last_error": None,
        "consecutive_failures": 0, "next_retry": None, "degraded_since": None,
        "auth_blocked": False, "alerted": set(),
    })


def _record_failure(now: datetime, err: Exception) -> None:
    fails = _health["consecutive_failures"] + 1
    if isinstance(err, AtlasRateLimited):
        delay = err.retry_after
    elif fails == 1:
        delay = RETRY_FIRST_SECONDS
    else:
        delay = POLL_SECONDS
    _health.update({
        "last_attempt": now,
        "last_error": f"{type(err).__name__}: {err}",
        "consecutive_failures": fails,
        "next_retry": now + timedelta(seconds=delay),
    })
    if isinstance(err, AtlasAuthError):
        _health["auth_blocked"] = True
        _health["next_retry"] = None
    if _health["degraded_since"] is None:
        _health["degraded_since"] = now
    nxt = "stopped until a manual refresh" if _health["auth_blocked"] else f"next try in {delay}s"
    print(f"[ATLAS] fetch failed (#{fails}): {type(err).__name__}: {err} — {nxt}")


# ── Public API ────────────────────────────────────────────────────
def _envelope(source: str) -> dict:
    fetched_at = _cache["fetched_at"]
    feed = _cache["feed"] if source != "fallback" else None
    return {
        "feed": feed,
        "source": source,
        "from_disk": bool(_cache["from_disk"]) if feed else False,
        "fetched_at": _iso(fetched_at) if feed else None,
        "generated_at": (feed or {}).get("generated_at"),
        "age_seconds": int((_now() - fetched_at).total_seconds()) if feed and fetched_at else None,
    }


def get_feed(force_refresh: bool = False) -> dict:
    """Return {feed, source, from_disk, fetched_at, generated_at, age_seconds},
    fetching from Atlas when the cache is due. Always returns; never raises.
    `feed` is None only when source == "fallback"."""
    with _lock:
        _load_snapshot()
        now = _now()
        feed, fetched_at = _cache["feed"], _cache["fetched_at"]

        if not force_refresh and feed and fetched_at \
                and (now - fetched_at).total_seconds() < POLL_SECONDS:
            _health["current_source"] = "live"
            return _envelope("live")

        last = _health["last_attempt"]
        if force_refresh:
            may_attempt = not (last and (now - last).total_seconds() < MIN_FORCE_INTERVAL)
        else:
            nxt = _health["next_retry"]
            may_attempt = not _health["auth_blocked"] and (not nxt or now >= nxt)

        err: Exception | None = None
        if may_attempt:
            _health["last_attempt"] = now
            try:
                new = _fetch_raw()
                if not force_refresh:
                    problem = _implausible(new, feed)
                    if problem:
                        raise AtlasImplausible(problem)
                old = feed
                _cache.update({"feed": new, "fetched_at": now, "from_disk": False})
                _record_success(now)
                _record_changes(old, new, now)
                _save_snapshot()
                _health["current_source"] = "live"
                return _envelope("live")
            except Exception as e:
                if not isinstance(e, AtlasError):
                    e = AtlasError(f"unexpected {type(e).__name__}: {e}")
                _record_failure(now, e)
                err = e

        if feed:
            _health["current_source"] = "stale_cache"
            if err:
                _outage_alerts("stale_cache", err, now)
            return _envelope("stale_cache")

        _health["current_source"] = "fallback"
        if err:
            _outage_alerts("fallback", err, now)
        return _envelope("fallback")


def peek() -> dict:
    """The current envelope without ever fetching. For request handlers."""
    with _lock:
        _load_snapshot()
        feed, fetched_at = _cache["feed"], _cache["fetched_at"]
        if not feed:
            return _envelope("fallback")
        fresh = fetched_at and (_now() - fetched_at).total_seconds() < POLL_SECONDS
        return _envelope("live" if fresh else "stale_cache")


def get_status() -> dict:
    """Health for GET /api/atlas/status. Never includes the key."""
    with _lock:
        _load_snapshot()
        feed = _cache["feed"]
        return {
            "enabled": is_enabled(),
            "rollout_teams": sorted(enabled_teams()) if enabled_teams() else "all",
            "key_configured": bool(_key()),
            "base_url": _base_url(),
            "current_source": _health["current_source"] or peek()["source"],
            "has_data": feed is not None,
            "data_from_disk": bool(_cache["from_disk"]) if feed else False,
            "fetched_at": _iso(_cache["fetched_at"]),
            "generated_at": (feed or {}).get("generated_at"),
            "age_seconds": (int((_now() - _cache["fetched_at"]).total_seconds())
                            if _cache["fetched_at"] else None),
            "teams": len((feed or {}).get("teams", [])),
            "active_members": active_member_count(feed),
            "client_assignments": sum(len(t.get("clients", [])) for t in (feed or {}).get("teams", [])),
            "last_attempt": _iso(_health["last_attempt"]),
            "last_success": _iso(_health["last_success"]),
            "last_error": _health["last_error"],
            "last_http_status": _health["last_http_status"],
            "consecutive_failures": _health["consecutive_failures"],
            "next_retry": _iso(_health["next_retry"]),
            "degraded_since": _iso(_health["degraded_since"]),
            "polling_stopped": _health["auth_blocked"],
            "poll_seconds": POLL_SECONDS,
            "alert_webhook_configured": bool(_alert_webhook()),
            "last_change_at": _health["last_change_at"],
        }


def get_recent_changes(limit: int = CHANGE_HISTORY_MAX) -> dict:
    with _lock:
        _load_snapshot()
        items = list(reversed(_changes))[:max(0, limit)]
        return {"count": len(items), "last_change_at": _health["last_change_at"],
                "changes": items}


def send_test_alert() -> dict:
    webhook = _alert_webhook()
    if not webhook:
        return {"ok": False, "webhook_configured": False,
                "error": "Neither ATLAS_ALERT_WEBHOOK_URL nor ROSTER_ALERT_WEBHOOK_URL is set"}
    ok, detail = _post_slack(webhook, ":test_tube: MoneyPenny Dashboard: test Atlas "
                                      "outage alert. If you can read this, alerts work.")
    return {"ok": ok, "webhook_configured": True, "detail": detail}


def _reset_for_tests() -> None:
    with _lock:
        _cache.update({"feed": None, "fetched_at": None, "from_disk": False})
        _health.update({
            "loaded": False, "last_attempt": None, "last_success": None, "last_error": None,
            "last_http_status": None, "consecutive_failures": 0, "next_retry": None,
            "degraded_since": None, "auth_blocked": False, "current_source": None,
            "alerted": set(), "last_alert_at": None, "last_change_at": None,
        })
        _changes.clear()
