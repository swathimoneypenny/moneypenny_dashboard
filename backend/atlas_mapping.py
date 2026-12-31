"""Atlas Teams feed + dashboard overlay -> dashboard team configuration.

Atlas is the source of truth for team STRUCTURE: which teams exist, what they
are called, who is on them in what role, which clients each one holds, and the
client facts Atlas carries (billing, hours, time zone, meetings). The dashboard
follows it exactly, reorgs included.

Atlas does not carry the dashboard-only data, which lives in the overlay
(backend/atlas_overlay.json, created by scripts/atlas_bootstrap_overlay.py and
then maintained by hand):

  teams        Atlas team UUID -> dashboard slug ("team_d"), whether to show it,
               which spreadsheet its BOD/EOD and Delays tabs live in, its weekly
               checklist tab, and dashboard-only rules (hidden mis-tagged clients,
               shared-client blocks, status banner, team meeting banner).
  assignments  Atlas assignment_id (one team + one client) -> that pairing's
               BOD/EOD tab and Delays tab(s), plus fallback hours / time zone /
               billing for fields Atlas leaves empty.
  clients      Atlas client_id -> extra Timesheets customer spellings (tsMatch).
  legacy_sheets  the spreadsheets the teams used before Atlas, keyed by their old
               team letter. Sheet ids are referenced by env var name where the
               dashboard already keeps them in .env, so this file (committed to a
               public repo) exposes no more than main.py already does.

Teams are matched by UUID, members by Atlas member id / email, clients by
client_id / assignment_id: never by name (Atlas names can be corrected).

Pure module: no I/O except reading the overlay file and env vars, no imports
from main.py. build() returns the same keys _apply_dynamic_roster() consumes,
plus the team-level tables a full cutover needs and a list of issues.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict

_HERE = os.path.dirname(os.path.abspath(__file__))

# Same rule as main._normalize_for_match, duplicated so this module stays free of
# a main.py import. Keep the two in step.
_FUZZY_STRIP = re.compile(r"[\s\-\.\(\)/,'_&]+")

ADMIN_ROLES = frozenset({"floor_manager"})   # user decision 2026-12-06: dashboard admin
LEAD_ROLES = frozenset({"team_lead"})
TRAINEE_ROLES = frozenset({"trainee"})
PENDING_EMAIL_STATUSES = frozenset({"pending_hr_email"})


def _eod_date(s: str):
    from datetime import datetime
    s = (s or "").strip().replace("-", "/")
    for f in ("%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def eod_monthly_estimate(rows: list[list[str]], today) -> dict | None:
    """Monthly estimated hours from a client's BOD/EOD tab.

    Column B ("Committed Hours" / "Till Date Committed Hours") is a running
    total that restarts each month, so a month's closing value is that month's
    commitment; on the sheets checked on 2026-12-07 it equals the configured
    monthly hours (AIS 560, Financly 320, JB Advisory 320...). Takes the latest
    complete month among the last three, skipping a month under half the
    largest (a client that moved or paused mid-month). None when column B is
    not hours (Team T's tax tabs count returns there) or has no complete month.
    """
    if not rows or len(rows[0]) < 2 or "hour" not in (rows[0][1] or "").lower():
        return None
    by_month: dict[tuple, float] = {}
    for row in rows[1:]:
        if len(row) < 2:
            continue
        d = _eod_date(row[0])
        try:
            v = float((row[1] or "").replace(",", "").strip())
        except ValueError:
            continue
        if not d or d >= today.replace(day=1) or v <= 0:
            continue    # current month is incomplete
        by_month[(d.year, d.month)] = max(by_month.get((d.year, d.month), 0.0), v)
    first = (today.year * 12 + today.month - 1) - 3       # last three complete months
    recent = sorted((k, v) for k, v in by_month.items() if k[0] * 12 + k[1] - 1 >= first)
    if not recent:
        return None
    top = max(v for _, v in recent)
    (y, m), v = next((k, v) for k, v in reversed(recent) if v >= top / 2)
    return {"hours": round(v, 1), "month": f"{y}-{m:02d}"}


def is_pending_hr_email(m: dict, email: str | None) -> bool:
    """No email yet, and either a trainee or explicitly waiting on HR
    (user rule 2026-12-07). The feed has no status field today; `status` or
    `email_status` is read if Atlas adds one."""
    if email:
        return False
    status = (m.get("status") or m.get("email_status") or "").strip().lower()
    return m.get("role") in TRAINEE_ROLES or status in PENDING_EMAIL_STATUSES

SEVERITIES = ("error", "warn", "info")


def norm(s: str) -> str:
    return _FUZZY_STRIP.sub("", (s or "").lower())


def overlay_path() -> str:
    return os.getenv("ATLAS_OVERLAY_FILE") or os.path.join(_HERE, "atlas_overlay.json")


def load_overlay(path: str | None = None) -> dict:
    path = path or overlay_path()
    try:
        with open(path, encoding="utf-8") as f:
            ov = json.load(f)
    except FileNotFoundError:
        ov = {}
    for k in ("teams", "assignments", "clients", "legacy_sheets"):
        ov.setdefault(k, {})
    return ov


def slug_for_name(name: str) -> str:
    """Dashboard id for an Atlas team name: "Team D" -> team_d, "CleanUp" ->
    team_cleanup. Used only when a team is first seen; after that the overlay
    pins the slug to the team's UUID, so a later rename keeps URLs stable."""
    m = re.fullmatch(r"\s*team\s+([a-z])\s*", name or "", re.IGNORECASE)
    if m:
        return f"team_{m.group(1).lower()}"
    letters = re.sub(r"[^a-z]", "", (name or "").lower().replace("team", "", 1))
    return f"team_{letters or 'unnamed'}"


def strip_code(name: str, code: str | None) -> str:
    """'DAC-DAA CPA' -> 'DAA CPA' when code is 'DAC'."""
    if code and (name or "").upper().startswith(code.upper() + "-"):
        return name[len(code) + 1:].strip()
    return name or ""


def resolve_legacy_sheet(overlay: dict, legacy_team: str | None) -> tuple[str | None, str | None]:
    """(sheet_id, eod_gid) for a pre-Atlas team letter, env vars first."""
    ls = (overlay.get("legacy_sheets") or {}).get(legacy_team or "") or {}
    sid = (os.getenv(ls.get("sheet_id_env") or "") or "").strip() or ls.get("sheet_id")
    gid = (os.getenv(ls.get("gid_env") or "") or "").strip() or ls.get("eod_gid")
    return sid or None, gid or None


# ── Timesheets user matching ──────────────────────────────────────
def _tokens(s: str) -> list[str]:
    return re.findall(r"[a-z]+", (s or "").lower())


def _name_matches(atlas_name: str, fullname: str) -> bool:
    """Every token of the Atlas roster name is a prefix of a FULLNAME token:
    "Swetha S" matches "Swetha Sagada"; "Chandra" matches "Chandralekha Vijay
    Anand". Atlas names are short, so this is used only as a last resort and
    only when it identifies exactly one user."""
    at, ft = _tokens(atlas_name), _tokens(fullname)
    return bool(at) and all(any(f.startswith(a) for f in ft) for a in at)


def _is_active_ts(u: dict) -> bool:
    return str(u.get("USERSTATUS", "1")).strip() == "1"


class _TsIndex:
    def __init__(self, users: list[dict] | None):
        self.available = users is not None
        self.users = [u for u in (users or []) if _is_active_ts(u)]
        self.by_email = {}
        for u in users or []:
            e = (u.get("EMAILADDRESS") or "").strip().lower()
            if e and (e not in self.by_email or _is_active_ts(u)):
                self.by_email[e] = u

    def match(self, member: dict) -> tuple[dict | None, str]:
        email = (member.get("email") or "").strip().lower()
        if email and email in self.by_email:
            return self.by_email[email], "email"
        hits = [u for u in self.users if _name_matches(member.get("name") or "", u.get("FULLNAME") or "")]
        if len(hits) == 1:
            return hits[0], "name"
        return None, ("ambiguous_name" if hits else "none")


# ── Build ─────────────────────────────────────────────────────────
def build(feed: dict, overlay: dict, ts_users: list[dict] | None = None) -> dict:
    """Return the dashboard configuration Atlas + overlay describe.

    ts_users: the Timesheets.com /users list (FULLNAME / EMAILADDRESS / USERID /
    USERSTATUS). Hours are attributed by FULLNAME keyword, so each Atlas member
    must be linked to a Timesheets user; None means Timesheets is unavailable,
    and the Atlas name is used as the keyword (flagged)."""
    issues: list[dict] = []

    def issue(sev: str, kind: str, msg: str, team: str | None = None, **kw):
        issues.append({"severity": sev, "kind": kind, "team": team, "message": msg, **kw})

    ts = _TsIndex(ts_users)
    if not ts.available:
        issue("warn", "timesheets_unavailable",
              "Timesheets user list not available: members are matched to hours by their "
              "Atlas name, which is usually a short first name and will under-count.")

    out: dict = {
        "TEAM_ORDER": [], "TEAM_LETTER_MAP": {},
        "TEAM_ROSTERS": {}, "TEAM_ROSTERS_HISTORICAL": {}, "TEAM_MEMBERS": {},
        "TEAM_EXPECTED_COUNTS": {}, "TEAM_ADMIN_MAP": {}, "TEAM_CLIENTS": {},
        "BOD_EOD_TAB_GIDS": {}, "DELAYS_TAB_GIDS": {}, "WEEKLY_CHECKLIST_GIDS": {},
        "TEAM_HIDDEN_CLIENTS": {}, "TEAM_CLIENT_OVERRIDES": {},
        "SHARED_CLIENT_TEAM_BLOCKS": {}, "TEAM_STATUS": {}, "TEAM_MEETINGS": {},
        "MEMBER_DETAILS": {},
        "ACCESS": {"members": {}, "floor_managers": {}, "no_email": []},
        "atlas_generated_at": feed.get("generated_at"),
    }
    ov_teams = overlay.get("teams") or {}
    ov_assign = overlay.get("assignments") or {}
    ov_clients = overlay.get("clients") or {}

    slug_owner: dict[str, str] = {}
    keyword_teams: dict[str, set] = defaultdict(set)
    client_teams: dict[str, list] = defaultdict(list)
    seen_assignments: set[str] = set()

    for team in feed.get("teams") or []:
        tid, tname = team["id"], team.get("name") or ""
        tcfg = ov_teams.get(tid)
        if not tcfg:
            issue("error", "unmapped_team",
                  f"Atlas team {tname!r} is not in the overlay; not shown. Run the bootstrap "
                  f"script or add it (suggested slug {slug_for_name(tname)}).",
                  atlas_team_id=tid, atlas_team_name=tname)
            continue
        slug = tcfg.get("slug") or slug_for_name(tname)
        if not tcfg.get("include", True):
            seen_assignments.update(c["assignment_id"] for c in team.get("clients") or [])
            issue("warn", "team_excluded",
                  f"Atlas team {tname!r} is held back from the dashboard: "
                  f"{tcfg.get('review_reason') or 'include is false in the overlay'}",
                  team=slug, atlas_team_id=tid)
            continue
        if slug in slug_owner:
            issue("error", "duplicate_slug",
                  f"{tname!r} and another Atlas team both map to {slug}; skipped.", team=slug)
            continue
        slug_owner[slug] = tid
        out["TEAM_ORDER"].append(slug)

        # Members ---------------------------------------------------
        roster, historical, display, details = [], [], [], []
        excluded = {str(x).strip().lower() for x in tcfg.get("exclude_members") or []}
        leads: list[tuple[dict, dict | None]] = []
        for m in team.get("members") or []:
            role = m.get("role")
            email = (m.get("email") or "").strip().lower() or None
            if role in ADMIN_ROLES:
                if m.get("is_active") and email:
                    out["ACCESS"]["floor_managers"][email] = m.get("name") or email
                continue   # admins are not team headcount
            if (email in excluded) or (m.get("id") in excluded):
                # Overlay exclude_members: hidden from this team's dashboard view
                # (roster, headcount, hours, sign-in for this team). Atlas keeps them.
                issue("info", "member_excluded_by_overlay",
                      f"{m.get('name')} ({email or m.get('id')}) is on {tname} in Atlas but "
                      f"hidden from the dashboard by the overlay's exclude_members.",
                      team=slug, member_id=m.get("id"))
                continue
            user, how = ts.match(m) if ts.available else (None, "none")
            fullname = (user or {}).get("FULLNAME") or ""
            keyword = (fullname or m.get("name") or "").strip().lower()
            if not m.get("is_active"):
                if keyword:
                    historical.append(keyword)
                continue
            # New trainees: HR creates their email 1-2 weeks after joining. They
            # count in the team and their hours count (matched on their Atlas
            # name) but they cannot sign in; a warning, never a blocker.
            pending_email = is_pending_hr_email(m, email)
            if pending_email:
                issue("warn", "trainee_email_pending",
                      f"{m.get('name')} ({role or 'member'}) has no email yet (HR pending): counted "
                      f"in the team, cannot sign in until the TL adds the email in Atlas."
                      + ("" if user or not ts.available else
                         f" No Timesheets user found yet; hours logged as {keyword!r} still count."),
                      team=slug, member_id=m["id"])
            elif ts.available and not user:
                issue("warn", "member_not_in_timesheets",
                      f"{m.get('name')} ({email or 'no email'}) could not be linked to a "
                      f"Timesheets user ({how}); their hours will not be counted. "
                      f"Matching on {keyword!r}.", team=slug, member_id=m["id"])
            elif how == "name":
                issue("info", "member_matched_by_name",
                      f"{m.get('name')} linked to Timesheets user {fullname!r} by name "
                      f"(no matching email).", team=slug, member_id=m["id"])
            if not email:
                out["ACCESS"]["no_email"].append({"team": slug, "name": m.get("name"),
                                                  "pending_hr_email": pending_email})
            if not email and not pending_email:
                issue("warn", "member_no_email",
                      f"{m.get('name')} has no Atlas email, so cannot sign in to the dashboard.",
                      team=slug, member_id=m["id"])
            leave = m.get("leave_status")
            if leave and leave != "active":
                issue("info", "member_on_leave", f"{m.get('name')} is {leave}.",
                      team=slug, member_id=m["id"])
            is_lead = role in LEAD_ROLES
            if is_lead:
                leads.append((m, user))
            roster.append(keyword)
            keyword_teams[keyword].add(slug)
            display.append((m.get("name") or keyword) + (" (TL)" if is_lead else ""))
            details.append({
                "atlas_member_id": m["id"], "name": m.get("name"), "role": role,
                "email": email, "is_tl": is_lead, "leave_status": leave,
                "trainee_email_pending": pending_email,
                "timesheet_id": str((user or {}).get("USERID") or "") or None,
                "timesheet_name": fullname or None, "linked_by": how if user else None,
            })
            if email:
                acc = out["ACCESS"]["members"].setdefault(
                    email, {"name": m.get("name"), "teams": [], "roles": {}})
                acc["teams"].append(slug)
                acc["roles"][slug] = "team_lead" if is_lead else "team_member"

        out["TEAM_ROSTERS"][slug] = roster
        out["TEAM_ROSTERS_HISTORICAL"][slug] = historical
        out["TEAM_MEMBERS"][slug] = display
        out["TEAM_EXPECTED_COUNTS"][slug] = len(roster)
        out["MEMBER_DETAILS"][slug] = details
        if not roster:
            issue("warn", "team_empty", f"{tname} has no active members.", team=slug)
        if not leads:
            issue("warn", "team_no_lead", f"{tname} has no team_lead in Atlas.", team=slug)
        elif leads[0][1] and leads[0][1].get("USERID"):
            out["TEAM_ADMIN_MAP"][slug] = str(leads[0][1]["USERID"])

        # Team-level dashboard config -------------------------------
        legacy = tcfg.get("legacy_team")
        sheet_id, eod_gid = resolve_legacy_sheet(overlay, legacy)
        if tcfg.get("eod_gid"):
            # Team-level override: wins over the legacy sheet's GID_<TEAM> env var
            # and eod_gid, for teams whose legacy letter's EOD tab is not theirs.
            eod_gid = str(tcfg["eod_gid"]).strip()
        if not sheet_id:
            issue("warn", "team_no_sheet",
                  f"{tname} has no BOD/EOD spreadsheet configured; its EOD and Delays views "
                  f"will be empty until one is added to the overlay.", team=slug)
        # leadName is a LOOKUP KEY, not just a label: the Timesheets roster sync,
        # discover_teams and the weekly-review tab search match it against the
        # Timesheets FIRSTNAME. So it is the linked lead's Timesheets first name
        # ("Chandralekha"), never Atlas's short roster name ("Chandra"), which
        # goes in atlasLeadName for display. Empty when the lead isn't linked.
        lead_user = leads[0][1] if leads else None
        out["TEAM_LETTER_MAP"][slug] = {
            "label": tname,
            "leadName": ((lead_user or {}).get("FIRSTNAME") or "").strip(),
            "atlasLeadName": (leads[0][0].get("name") if leads else "") or "",
            "sheetId": sheet_id, "gid": eod_gid,
            "atlasTeamId": tid, "legacyTeam": legacy,
        }
        out["WEEKLY_CHECKLIST_GIDS"][slug] = tcfg.get("weekly_checklist_gid")
        if tcfg.get("hidden_clients"):
            out["TEAM_HIDDEN_CLIENTS"][slug] = set(tcfg["hidden_clients"])
        if tcfg.get("client_overrides"):
            out["TEAM_CLIENT_OVERRIDES"][slug] = set(tcfg["client_overrides"])
        for shared in tcfg.get("shared_client_blocks") or []:
            out["SHARED_CLIENT_TEAM_BLOCKS"].setdefault(shared, set()).add(slug)
        if tcfg.get("status"):
            out["TEAM_STATUS"][slug] = dict(tcfg["status"])
        if tcfg.get("meeting"):
            out["TEAM_MEETINGS"][slug] = dict(tcfg["meeting"])

        # Clients ---------------------------------------------------
        clients, bod, delays = [], {}, {}
        for c in team.get("clients") or []:
            aid, cid = c["assignment_id"], c["client_id"]
            seen_assignments.add(aid)
            name = c.get("client_name") or ""
            code = c.get("client_code")
            a = ov_assign.get(aid)
            cl = ov_clients.get(cid) or {}
            client_teams[cid].append((slug, name, c.get("service")))
            if a is None:
                issue("warn", "new_assignment",
                      f"{name} on {tname} is not in the overlay yet: no BOD/EOD or Delays "
                      f"tab and no fallback hours. Re-run the bootstrap or add it.",
                      team=slug, assignment_id=aid, client_id=cid)
                a = {}

            aliases, seen_n = [], set()
            for kw in [name, *(cl.get("ts_aliases") or [])]:
                n = norm(kw)
                if n and n not in seen_n:
                    seen_n.add(n)
                    aliases.append(kw)

            service = c.get("service")
            billing = ("tax" if service == "tax" else
                       a.get("billing_override") or (c.get("billing") or "fixed"))

            est = c.get("estimated_hours")
            if est is None:
                fb = a.get("fallback_est_hrs")
                if billing in ("hourly", "tax"):
                    est = 0
                elif fb is not None:
                    est = fb
                    issue("warn", "hours_missing_in_atlas",
                          f"{name} on {tname}: estimated hours empty in Atlas, using the "
                          f"dashboard's {fb}h. TL to fill in Atlas.",
                          team=slug, assignment_id=aid, fallback=fb)
                else:
                    est = 0
                    issue("warn", "hours_missing",
                          f"{name} on {tname}: fixed-price but no estimated hours in Atlas "
                          f"or the dashboard; committed shows 0h. TL to fill in Atlas.",
                          team=slug, assignment_id=aid)

            tz = c.get("time_zone")
            if not tz:
                tz = a.get("fallback_tz") or ""
                if tz:
                    issue("info", "tz_missing_in_atlas",
                          f"{name} on {tname}: time zone empty in Atlas, using the "
                          f"dashboard's {tz}. TL to fill in Atlas.",
                          team=slug, assignment_id=aid, fallback=tz)

            entry = {
                "name": name, "tsMatch": aliases, "estHrs": est, "tz": tz,
                "meeting": c.get("meeting_schedule") or "",
                "nextMeetingAt": c.get("next_meeting_at"),
                "atlas": {"client_id": cid, "assignment_id": aid, "code": code,
                          "billing": c.get("billing"), "service": service},
            }
            if billing in ("hourly", "tax"):
                entry["billing"] = billing
            if a.get("note"):
                entry["note"] = a["note"]
            clients.append(entry)

            tab = a.get("bod_eod")
            if tab and tab.get("gid"):
                if tab.get("sheet_id"):          # client tracked in its own spreadsheet
                    bod[name] = {"sheet_id": tab["sheet_id"], "gid": tab["gid"]}
                elif tab.get("legacy_team") == legacy:
                    bod[name] = tab["gid"]
                else:
                    other_sheet, _ = resolve_legacy_sheet(overlay, tab.get("legacy_team"))
                    if other_sheet:
                        bod[name] = {"sheet_id": other_sheet, "gid": tab["gid"]}
                        issue("info", "bod_eod_cross_sheet",
                              f"{name} on {tname}: BOD/EOD still read from its old tab in "
                              f"{tab.get('legacy_team')}'s spreadsheet. Move the tab when convenient.",
                              team=slug, assignment_id=aid)
            elif a:
                issue("warn", "no_bod_eod_tab", f"{name} on {tname}: no BOD/EOD tab known.",
                      team=slug, assignment_id=aid)

            for d in a.get("delays") or []:
                if d.get("sheet_id"):            # client tracked in its own spreadsheet
                    delays[d["key"]] = {"sheet_id": d["sheet_id"], "gid": d["gid"]}
                elif d.get("legacy_team") == legacy:
                    delays[d["key"]] = d["gid"]
                else:
                    issue("warn", "delays_tab_other_sheet",
                          f"{name} on {tname}: its Delays tab is in {d.get('legacy_team')}'s "
                          f"spreadsheet, which the Delays view cannot read. The TL needs a "
                          f"Delays tab in this team's sheet.", team=slug, assignment_id=aid)

        out["TEAM_CLIENTS"][slug] = clients
        out["BOD_EOD_TAB_GIDS"][slug] = bod
        out["DELAYS_TAB_GIDS"][slug] = delays

    # Cross-team observations -----------------------------------------
    for kw, teams in keyword_teams.items():
        if len(teams) > 1:
            issue("warn", "member_on_multiple_teams",
                  f"{kw!r} is on {sorted(teams)}; their hours are credited by client "
                  f"(see edge cases) — check the totals in the replay.", teams=sorted(teams))
    for cid, where in client_teams.items():
        if len(where) > 1:
            svc = {s: v for s, _, v in where}
            issue("info", "client_on_multiple_teams",
                  f"{where[0][1]} is held by {[s for s, _, _ in where]}"
                  + (f" (service {svc})" if any(svc.values()) else
                     " — Atlas has no service field yet to say which is bookkeeping and which tax"),
                  client_id=cid, teams=[s for s, _, _ in where])
    for aid in sorted(set(ov_assign) - seen_assignments):
        a = ov_assign[aid]
        issue("info", "overlay_assignment_gone",
              f"Overlay entry for {a.get('atlas_name')!r} ({a.get('team_slug')}) no longer "
              f"exists in Atlas (moved, unassigned or archived); safe to delete.",
              assignment_id=aid)
    for tid, t in ov_teams.items():
        if tid not in {x["id"] for x in feed.get("teams") or []}:
            issue("info", "overlay_team_gone",
                  f"Overlay team {t.get('slug')} ({t.get('atlas_name')!r}) is no longer in Atlas.",
                  atlas_team_id=tid)

    order = {s: i for i, s in enumerate(SEVERITIES)}
    issues.sort(key=lambda i: (order.get(i["severity"], 9), i.get("team") or "", i["kind"]))
    out["issues"] = issues
    out["summary"] = {
        "teams": len(out["TEAM_ORDER"]),
        "members": sum(len(v) for v in out["TEAM_ROSTERS"].values()),
        "clients": sum(len(v) for v in out["TEAM_CLIENTS"].values()),
        "issues": {s: sum(1 for i in issues if i["severity"] == s) for s in SEVERITIES},
    }
    return out
