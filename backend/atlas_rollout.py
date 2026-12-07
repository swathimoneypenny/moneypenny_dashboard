"""Staged Atlas rollout: which teams may switch alone, and the login whitelist
during the partial phase. Pure functions; main.py owns state and mutation.

Why a team may not switch alone
-------------------------------
The Atlas reorg moved people and clients between teams. Switching one team
while its trading partners stay on today's config would put a person on no
roster (their hours vanish from every view) or a client on two teams' lists.
A requested team is switched only if, given the other teams switching with
it:
  * its dashboard id is the same as before (Atlas "Team H" is today's team_m,
    so it cannot replace today's team_h on its own);
  * every member it gains is new or comes from a team also switching;
  * every member it loses has left, or goes to a team also switching;
  * every client it gains is new or comes from a team also switching;
  * every client it loses was dropped by Atlas or goes to a team also switching;
  * no mapping errors, and every member is linked to a Timesheets user.
The check is repeated until stable, because dropping one team can make
another unsafe.

Whitelist during the partial phase
----------------------------------
Who may sign in comes from Atlas (plus static admins and Atlas floor
managers). Which team view they get: the Atlas team if it has switched, else
the dashboard team it corresponds to today (Atlas Team H -> team_m), else, for
a brand-new Atlas team with no dashboard equivalent yet, their current
whitelist team. Someone with none of those (new people on the new Team B) is
held as "pending" until their team's view exists.
"""

from __future__ import annotations


def safe_partial_set(built: dict, overlay: dict, current_rosters: dict,
                     current_clients: dict, requested: set) -> tuple[list[str], dict]:
    """(teams that may switch, {team: [reasons]} for those that may not)."""
    tlm = built["TEAM_LETTER_MAP"]
    atlas_rosters = built["TEAM_ROSTERS"]
    details = built["MEMBER_DETAILS"]
    errors = {i.get("team") for i in built["issues"] if i["severity"] == "error"}

    kw_current = {}
    for t, r in current_rosters.items():
        for k in r or []:
            kw_current.setdefault(k, t)
    kw_atlas: dict[str, set] = {}
    for s, r in atlas_rosters.items():
        for k in r:
            kw_atlas.setdefault(k, set()).add(s)

    origin = {}       # (atlas slug, atlas client name) -> legacy team or None
    claimed: dict[tuple, set] = {}   # (legacy team, dashboard entry) -> {atlas slugs}
    for s in built["TEAM_ORDER"]:
        for c in built["TEAM_CLIENTS"][s]:
            m = (overlay.get("assignments", {}).get(c["atlas"]["assignment_id"]) or {}).get("matched")
            origin[(s, c["name"])] = m["legacy_team"] if m else None
            if m:
                claimed.setdefault((m["legacy_team"], m["entry"]), set()).add(s)

    refused: dict[str, list[str]] = {}
    for s in sorted(requested):
        if s not in tlm:
            refused[s] = ["not an Atlas team (or held back in the overlay)"]

    cand = {s for s in requested if s in tlm}
    while True:
        reasons: dict[str, list[str]] = {}
        for s in sorted(cand):
            r = []
            if tlm[s].get("legacyTeam") != s:
                was = tlm[s].get("legacyTeam")
                r.append((f"Atlas {tlm[s]['label']} is today's {was}, not today's {s}"
                          if was else f"Atlas {tlm[s]['label']} is a new team with no dashboard view yet")
                         + ": switches only with the full cutover")
            if s in errors:
                r.append("mapping errors")
            unlinked = [d["name"] for d in details.get(s, [])
                        if not d["timesheet_id"] and not d.get("trainee_email_pending")]
            if unlinked:
                r.append(f"not linked to Timesheets: {', '.join(unlinked)}")
            a_kw, c_kw = set(atlas_rosters.get(s) or []), set(current_rosters.get(s) or [])
            for k in sorted(a_kw - c_kw):
                src = kw_current.get(k)
                if src and src not in cand:
                    r.append(f"{k} joins from {src}, which is not switching")
            for k in sorted(c_kw - a_kw):
                dest = (kw_atlas.get(k) or set()) - {s}
                if dest and not dest <= cand:
                    r.append(f"{k} moves to {', '.join(sorted(dest))}, which is not switching")
            for c in built["TEAM_CLIENTS"][s]:
                src = origin.get((s, c["name"]))
                if src and src != s and src not in cand and src in current_clients:
                    r.append(f"client {c['name']} comes from {src}, which is not switching")
            for e in current_clients.get(s) or []:
                dest = claimed.get((s, e["name"]), set())
                if dest and s not in dest and not dest <= cand:
                    r.append(f"client {e['name']} moves to {', '.join(sorted(dest))}, which is not switching")
            if r:
                reasons[s] = r
        if not reasons:
            break
        for s, r in reasons.items():
            refused[s] = r
            cand.discard(s)
    return [s for s in built["TEAM_ORDER"] if s in cand], refused


def cutover_gate(built: dict, overlay: dict, report: dict | None, *, atlas_source: str | None,
                 atlas_age_seconds: int | None, access_sync_on: bool,
                 tolerance: float = 0.05, min_hours: float = 2.0) -> dict:
    """May the all-at-once cutover happen now? {ok, blockers, warnings, teams}.

    Blockers (user requirements, 2026-12-07): every member has an Atlas email
    and a Timesheets link, except trainees waiting on HR for an email (warnings).
    Missing hours and time zones are warnings (hours come from the EOD sheet,
    time zones from the dashboard); no client the dashboard had removed is still assigned in Atlas
    unless confirmed; hours reconcile per team within +/- tolerance in a
    replay, and no more than tolerance of all client hours become
    unattributed. Plus the preconditions the cutover needs to be safe: fresh
    Atlas data, Timesheets users, and the whitelist syncing from Atlas.
    """
    blockers, warnings = [], []
    by_kind: dict[str, list] = {}
    for i in built["issues"]:
        by_kind.setdefault(i["kind"], []).append(i)

    if atlas_source not in ("live", "stale_cache"):
        blockers.append("no Atlas data")
    elif atlas_age_seconds is not None and atlas_age_seconds > 1800:
        blockers.append(f"Atlas data is {atlas_age_seconds // 60} min old; wait for a fresh poll")
    if not access_sync_on:
        blockers.append("ATLAS_ACCESS_SYNC_ENABLED is off: after the cutover the static whitelist "
                        "would send people to pre-reorg team ids")
    if by_kind.get("timesheets_unavailable"):
        blockers.append("Timesheets user list unavailable")
    for i in built["issues"]:
        if i["severity"] == "error":
            blockers.append(i["message"])
    for kind, label in (("member_no_email", "no Atlas email"),
                        ("member_not_in_timesheets", "not linked to a Timesheets user")):
        for i in by_kind.get(kind, []):
            blockers.append(f"[{i.get('team')}] {label}: {i['message']}")
    # Estimated hours (user rule 2026-12-07): TLs keep them in the EOD sheet,
    # not Atlas. Read from EOD when Atlas is empty; never a blocker.
    for i in by_kind.get("hours_from_eod", []):
        warnings.append(f"[{i.get('team')}] {i['message']}")
    for i in by_kind.get("hours_missing", []):
        warnings.append(f"[{i.get('team')}] no estimated hours in Atlas or EOD: {i['message']}")
    # Time zone (user rule 2026-12-07): Atlas empty -> the dashboard's value
    # (atlas_mapping does that, flagged tz_missing_in_atlas); both empty -> a
    # warning, never a blocker.
    for s in built["TEAM_ORDER"]:
        for c in built["TEAM_CLIENTS"][s]:
            if not c.get("tz"):
                warnings.append(f"[{s}] {c['name']}: no time zone in Atlas or the dashboard; "
                                f"meeting times show without a zone until the TL adds it in Atlas")
    for i in by_kind.get("tz_missing_in_atlas", []):
        warnings.append(f"[{i.get('team')}] {i['message']}")
    names_by_team = {s: {c["name"] for c in built["TEAM_CLIENTS"][s]} for s in built["TEAM_ORDER"]}
    for t in (overlay.get("teams") or {}).values():
        s = t.get("slug")
        if s not in names_by_team or t.get("dropped_hidden_clients_confirmed"):
            continue
        for h in t.get("dropped_hidden_clients") or []:
            still = [n for n in names_by_team[s] if h.lower() in n.lower()]
            if still:
                blockers.append(f"[{s}] Atlas assigns {', '.join(still)}, which the dashboard had removed "
                                f"from this team. Remove it in Atlas, or set "
                                f"dropped_hidden_clients_confirmed in the overlay.")
    for i in by_kind.get("trainee_email_pending", []):
        warnings.append(f"[{i.get('team')}] TL to follow up with HR: {i['message']}")
    for kind in ("team_no_sheet", "delays_tab_other_sheet", "team_excluded", "no_bod_eod_tab",
                 "member_on_multiple_teams"):
        for i in by_kind.get(kind, []):
            warnings.append(f"[{i.get('team')}] {i['message']}")

    teams = []
    if report is None:
        blockers.append("hours replay not run")
    else:
        rec = reconcile_hours(report, tolerance=tolerance, min_hours=min_hours)
        teams = rec["teams"]
        blockers += rec["problems"]
        warnings += rec["warnings"]
    return {"ok": not blockers, "blockers": blockers, "warnings": warnings, "teams": teams}


def reconcile_hours(report: dict, *, tolerance: float = 0.05, min_hours: float = 2.0) -> dict:
    """Per Atlas team: client hours under the old config (same customers)
    vs the new one, from an atlas_diff report. A team passes within
    +/- tolerance, or when the difference is at most min_hours (a 1-hour
    change on a 4-hour team is not a reorg problem). Also fails when more
    than tolerance of all client hours would be credited to no team.
    {ok, teams, problems, warnings}."""
    teams, problems, warnings = [], [], []
    for t in report["teams"]:
        before = t["replay"]["client_hours_today_same_customers"]
        after = t["replay"]["client_hours_atlas"]
        delta = after - before
        pct = delta / max(before, after, 1.0)
        ok = abs(pct) <= tolerance or abs(delta) <= min_hours
        teams.append({"team": t["slug"], "atlas_name": t["atlas_name"], "hours_before": before,
                      "hours_after": after, "delta_pct": round(pct * 100, 1), "ok": ok})
        if not ok:
            problems.append(f"[{t['slug']}] hours do not reconcile: {before}h before vs {after}h "
                            f"after ({pct * 100:+.1f}%, limit ±{tolerance * 100:.0f}%)")
    total = report["hours"]["totals_today"].get("client", 0.0)
    lost = report["hours"]["lost_hours_total"]
    if total and lost / total > tolerance:
        top = ", ".join(f"{x['customer']} ({x['hours_today'] - x['hours_atlas']:.0f}h)"
                        for x in report["hours"]["customers_losing_hours"][:5])
        problems.append(f"{lost}h of {total:.0f}h client hours would be credited to no "
                        f"team ({lost / total * 100:.1f}%): {top}")
    elif lost > min_hours:
        warnings.append(f"{lost}h of client hours would be credited to no team "
                        f"(see customers_losing_hours in /api/atlas/diff)")
    return {"ok": not problems, "teams": teams, "problems": problems, "warnings": warnings}


def effective_access(built: dict, static_access: dict, applied: set) -> tuple[dict, list[dict]]:
    """(whitelist entries for team members and floor managers, pending people).
    Static admins are not included; access_control merges them on lookup."""
    tlm = built["TEAM_LETTER_MAP"]
    acc = built["ACCESS"]
    entries: dict[str, dict] = {}
    pending: list[dict] = []
    for email, fm_name in acc["floor_managers"].items():
        entries[email] = {"role": "admin", "team": None, "teams": [], "name": fm_name,
                          "source": "atlas floor_manager"}
    for email, a in acc["members"].items():
        if email in entries:
            continue
        static = static_access.get(email) or {}
        teams: list[str] = []
        for s in a["teams"]:
            if s in applied:
                t = s
            else:
                legacy = tlm[s].get("legacyTeam")
                t = legacy if legacy and legacy not in applied else static.get("team")
            if t and t not in teams:
                teams.append(t)
        role = "team_lead" if "team_lead" in a["roles"].values() else "team_member"
        if not teams:
            pending.append({"email": email, "name": a["name"], "atlas_teams": a["teams"],
                            "why": "their Atlas team has no dashboard view yet"})
            continue
        entries[email] = {"role": role, "team": teams[0], "teams": teams, "name": a["name"],
                          "source": "atlas"}
    return entries, pending


def guard_removals(prev_emails: set, new_entries: dict, prev_entries: dict,
                   missing_since: dict, feed_mark: str, accept_once: bool,
                   min_abs: int = 5, max_ratio: float = 0.2) -> dict:
    """Decide which whitelist removals to apply now.

    * A person must be missing from two different Atlas fetches in a row before
      losing access (one bad response can't lock anyone out).
    * More than max(min_abs, max_ratio * current) confirmed removals at once is
      refused unless accept_once (POST /api/atlas/access/accept).
    Mutates missing_since. Returns {entries, removed, deferred, refused}.
    """
    removed, deferred = [], []
    entries = dict(new_entries)
    gone = prev_emails - set(new_entries)
    for e in list(missing_since):
        if e not in gone:
            del missing_since[e]
    for e in sorted(gone):
        first = missing_since.setdefault(e, feed_mark)
        if first == feed_mark:
            deferred.append(e)
            entries[e] = prev_entries[e]
        else:
            removed.append(e)
    limit = max(min_abs, int(max_ratio * len(prev_emails)))
    if len(removed) > limit and not accept_once:
        for e in removed:
            entries[e] = prev_entries[e]
        return {"entries": entries, "removed": [], "deferred": deferred,
                "refused": {"would_remove": removed, "limit": limit}}
    for e in removed:
        missing_since.pop(e, None)
    return {"entries": entries, "removed": removed, "deferred": deferred, "refused": None}
