"""Atlas cutover diff: what changes on the dashboard if the Atlas-built config
replaces the current one, team by team, plus a replay of real timesheet hours.

The replay runs the team view's attribution rule (main._team_response) twice
over the same rows, once with the CURRENT config and once with the ATLAS
config, and compares where every hour lands:

  * whose time is it   — the preparer's team, from roster keywords (longest
                         keyword wins; ties broken by the row's team label,
                         then team id), as assign_row_to_team does;
  * which client view  — internal / shared-client time: the preparer's own
                         team only; client time: the preparer's own team if it
                         holds the client, else the client's owning team
                         (find_team_for_client); hidden clients and blocked
                         shared clients excluded.

Atlas side, one deliberate difference: a person on two Atlas teams is credited
to whichever of their teams holds the row's client (else the first team in
Atlas order). Today the dashboard has nobody on two teams, so the rule has no
current-side equivalent; Day 4 adds it to assign_row_to_team.

Config-independent helpers (name normalising, keyword matching, internal /
inactive / shared-client tests) are injected from main.py so both sides use
exactly the dashboard's own functions. Config-dependent ones are re-implemented
here over an explicit config instead of main's globals, so nothing live is
mutated. Pure module: no I/O, no imports from main.py.
"""

from __future__ import annotations

from collections import defaultdict

_h: dict = {}   # injected helpers, see configure()


def configure(**helpers) -> None:
    """norm, reverse_match, kw_matches_name, is_internal_code,
    is_inactive_client, resolve_shared_client."""
    _h.update(helpers)


# ── Config ────────────────────────────────────────────────────────
class Cfg:
    """One side of the comparison. `clients` must keep team order: owner ties
    are broken by iteration order, as in find_team_for_client."""

    def __init__(self, name: str, *, rosters: dict, clients: dict, labels: dict,
                 hidden: dict | None = None, overrides: dict | None = None,
                 shared_blocks: dict | None = None, multi_team_by_client: bool = False):
        self.name = name
        self.rosters = {t: [k for k in (r or []) if k] for t, r in rosters.items()}
        self.clients = clients
        self.labels = labels
        self.hidden = hidden or {}
        self.overrides = overrides or {}
        self.shared_blocks = shared_blocks or {}
        self.multi = multi_team_by_client
        self._member_cache: dict = {}
        self._resolve_cache: dict = {}
        self._owner_cache: dict = {}

    def label(self, team: str | None) -> str | None:
        return (self.labels.get(team) or {}).get("label", team) if team else None

    # --- name -> team(s) ---
    def teams_for(self, fullname: str) -> list[tuple[str, int]]:
        if fullname not in self._member_cache:
            found = []
            for tid, roster in self.rosters.items():
                best = max((len(k) for k in roster if _h["kw_matches_name"](k, fullname)), default=0)
                if best:
                    found.append((tid, best))
            self._member_cache[fullname] = found
        return self._member_cache[fullname]

    def member_team(self, row: dict) -> str | None:
        name = (row.get("name") or "").strip()
        if not name:
            return None
        found = self.teams_for(name)
        if not found:
            return None
        if len(found) == 1:
            return found[0][0]
        if self.multi:
            top = max(n for _, n in found)
            same_person = [t for t, n in found if n == top]
            if len(same_person) > 1:
                cust = (row.get("customer") or "").strip()
                for t in self.order(same_person):
                    if self.resolve(t, cust):
                        return t
                return self.order(same_person)[0]
        row_label = (row.get("team") or "").strip().lower()
        if row_label and not self.multi:
            for tid, _ in found:
                if (self.label(tid) or "").strip().lower() == row_label:
                    return tid
        return sorted(found, key=lambda x: (-x[1], x[0]))[0][0]

    def order(self, teams) -> list[str]:
        pos = {t: i for i, t in enumerate(self.clients)}
        return sorted(teams, key=lambda t: pos.get(t, 10_000))

    # --- customer -> client ---
    def resolve(self, team: str, customer: str) -> str | None:
        key = (team, customer)
        if key not in self._resolve_cache:
            self._resolve_cache[key] = _best_client(self.clients.get(team) or [], customer)
        return self._resolve_cache[key]

    def owner(self, customer: str) -> str | None:
        if customer not in self._owner_cache:
            norm = _h["norm"]
            cn = norm(customer)
            fwd = rev = None
            for tid, clients in self.clients.items():
                for c in clients:
                    for kw in c.get("tsMatch") or []:
                        k = norm(kw)
                        if not k or not cn:
                            continue
                        if k in cn:
                            if fwd is None or len(k) > fwd[0]:
                                fwd = (len(k), tid)
                        elif _h["reverse_match"](cn, k):
                            if rev is None or len(k) > rev[0]:
                                rev = (len(k), tid)
            self._owner_cache[customer] = (fwd or rev or (0, None))[1]
        return self._owner_cache[customer]

    def _name_rule(self, table: dict, team: str, customer: str) -> bool:
        norm = _h["norm"]
        cn = norm(customer)
        if not cn:
            return False
        for name in table.get(team) or ():
            n = norm(name)
            if n and ((len(n) >= 4 and n in cn) or n == cn):
                return True
        return False

    def is_hidden(self, team, customer) -> bool:
        return self._name_rule(self.hidden, team, customer)

    def is_override(self, team, customer) -> bool:
        return self._name_rule(self.overrides, team, customer)

    def blocked(self, shared: str, team: str) -> bool:
        return team in (self.shared_blocks.get(shared) or ())


def _best_client(clients: list[dict], customer: str) -> str | None:
    """main._resolve_client_for_team over an explicit client list."""
    norm = _h["norm"]
    cn = norm(customer)
    fwd = rev = None
    for c in clients:
        for kw in c.get("tsMatch") or []:
            k = norm(kw)
            if not k:
                continue
            if cn and k in cn:
                if fwd is None or len(k) > fwd[0]:
                    fwd = (len(k), c["name"])
            elif _h["reverse_match"](cn, k):
                if rev is None or len(k) > rev[0]:
                    rev = (len(k), c["name"])
    return (fwd or rev or (0, None))[1]


# ── Replay ────────────────────────────────────────────────────────
def attribute(cfg: Cfg, row: dict) -> tuple[str, str | None, str | None, str | None]:
    """(kind, credited_team, client_bucket, member_team) for one row.
    kind: inactive | internal | shared | blocked | client | unattributed."""
    customer = (row.get("customer") or "").strip()
    if _h["is_inactive_client"](customer):
        return "inactive", None, None, None
    mt = cfg.member_team(row)
    if _h["is_internal_code"](customer):
        return ("internal", mt, "Internal / Other", mt) if mt else ("unattributed", None, None, None)
    shared = _h["resolve_shared_client"](customer)
    if shared:
        if not mt:
            return "unattributed", None, None, None
        if cfg.blocked(shared, mt):
            return "blocked", mt, shared, mt
        return "shared", mt, shared, mt
    credit = None
    if mt and not cfg.is_hidden(mt, customer) and (cfg.resolve(mt, customer) or cfg.is_override(mt, customer)):
        credit = mt
    else:
        own = cfg.owner(customer)
        if own and not cfg.is_hidden(own, customer):
            credit = own
    if not credit:
        return "unattributed", None, None, mt
    client = cfg.resolve(credit, customer) or (customer if cfg.is_override(credit, customer) else None)
    if not client:
        return "unattributed", None, None, mt
    return "client", credit, client, mt


def replay(cfg: Cfg, rows: list[dict]) -> dict:
    teams = defaultdict(lambda: {"client": defaultdict(float), "internal": 0.0, "shared": 0.0,
                                 "blocked": 0.0, "member_hours": 0.0})
    by_customer = defaultdict(lambda: defaultdict(float))   # customer -> "team|client" -> h
    people = defaultdict(lambda: {"hours": 0.0, "team": None})
    unattributed = defaultdict(float)
    totals = defaultdict(float)
    for row in rows:
        h = float(row.get("hours") or 0)
        if h <= 0:
            continue
        kind, team, client, mt = attribute(cfg, row)
        totals[kind] += h
        name = (row.get("name") or "").strip()
        customer = (row.get("customer") or "").strip()
        if name:
            p = people[name]
            p["hours"] += h
            p["team"] = p["team"] or mt
        if mt:
            teams[mt]["member_hours"] += h
        if kind == "client":
            teams[team]["client"][client] += h
            by_customer[customer][f"{team}|{client}"] += h
        elif kind in ("internal", "shared", "blocked"):
            teams[team][kind] += h
        elif kind == "unattributed" and not _h["is_internal_code"](customer) \
                and not _h["resolve_shared_client"](customer):
            unattributed[customer] += h
            by_customer[customer]["—|—"] += h
    return {"teams": teams, "by_customer": by_customer, "people": people,
            "unattributed": unattributed, "totals": dict(totals)}


# ── Report ────────────────────────────────────────────────────────
def _r(x: float) -> float:
    return round(x + 0.0, 1)


def build_report(*, rows: list[dict], current: Cfg, atlas: Cfg, atlas_cfg: dict, overlay: dict,
                 user_access: dict, days: int, team_filter: str | None = None,
                 timesheets_emails: set | None = None) -> dict:
    cur, new = replay(current, rows), replay(atlas, rows)
    norm = _h["norm"]

    tlm = atlas_cfg["TEAM_LETTER_MAP"]
    legacy_of = {s: (tlm[s].get("legacyTeam")) for s in atlas_cfg["TEAM_ORDER"]}
    slug_of_legacy = {v: k for k, v in legacy_of.items() if v}
    issues_by_team = defaultdict(list)
    for i in atlas_cfg["issues"]:
        issues_by_team[i.get("team")].append(i)

    # keyword -> Atlas teams / current team, for member moves
    kw_atlas = defaultdict(list)
    for s, r in atlas_cfg["TEAM_ROSTERS"].items():
        for k in r:
            kw_atlas[k].append(s)
    kw_current = {}
    for t, r in current.rosters.items():
        for k in r:
            kw_current.setdefault(k, t)

    # Atlas assignment -> where it came from
    assign_from = {}
    for s in atlas_cfg["TEAM_ORDER"]:
        for c in atlas_cfg["TEAM_CLIENTS"][s]:
            m = (overlay["assignments"].get(c["atlas"]["assignment_id"]) or {}).get("matched")
            assign_from[(s, c["name"])] = m
    claimed = defaultdict(list)   # (legacy team, entry) -> [(atlas slug, atlas name)]
    for (s, n), m in assign_from.items():
        if m:
            claimed[(m["legacy_team"], m["entry"])].append((s, n))

    def cur_entry(team, name):
        return next((c for c in current.clients.get(team) or [] if c["name"] == name), None)

    teams_out = []
    for s in atlas_cfg["TEAM_ORDER"]:
        if team_filter and s != team_filter:
            continue
        legacy = legacy_of[s]
        info = tlm[s]
        details = atlas_cfg["MEMBER_DETAILS"][s]

        # Members
        atlas_kw = set(atlas_cfg["TEAM_ROSTERS"][s])
        cur_kw = set(current.rosters.get(legacy) or []) if legacy else set()
        added = []
        for d in details:
            k = (d["timesheet_name"] or d["name"] or "").lower()
            if k not in cur_kw:
                was = kw_current.get(k)
                added.append({"name": d["name"], "timesheet_name": d["timesheet_name"],
                              "email": d["email"], "role": d["role"],
                              "was_on": current.label(was) + f" ({was})" if was else "not on any dashboard team"})
        removed = []
        for k in sorted(cur_kw - atlas_kw):
            now_on = kw_atlas.get(k)
            removed.append({"timesheet_name": k, "now_on": (
                ", ".join(f"{tlm[x]['label']} ({x})" for x in now_on) if now_on else "not on any Atlas team")})
        unlinked = [d["name"] for d in details if not d["timesheet_id"]]

        # Clients
        clients = []
        for c in atlas_cfg["TEAM_CLIENTS"][s]:
            m = assign_from.get((s, c["name"]))
            row = {"atlas_name": c["name"], "est_hrs": c["estHrs"], "tz": c["tz"],
                   "billing": c.get("billing", "fixed")}
            if c.get("estHrsSource") == "eod":
                row["est_hrs_source"] = ("est hours from EOD sheet, not Atlas — TL can add in Atlas later for consistency "
                                         f"({c.get('estHrsFrom')})")
            if not m:
                row["status"] = "new (not on the dashboard today)"
            elif m["legacy_team"] == legacy:
                e = cur_entry(legacy, m["entry"]) or {}
                row["status"] = "kept"
                row["dashboard_name"] = m["entry"]
                diffs = {}
                if e and e.get("estHrs") != c["estHrs"]:
                    diffs["est_hrs"] = [e.get("estHrs"), c["estHrs"]]
                if e and (e.get("tz") or "") != (c["tz"] or ""):
                    diffs["tz"] = [e.get("tz"), c["tz"]]
                if e and e.get("billing", "fixed") != c.get("billing", "fixed"):
                    diffs["billing"] = [e.get("billing", "fixed"), c.get("billing", "fixed")]
                if diffs:
                    row["changed"] = diffs
            else:
                row["status"] = f"moved in from {current.label(m['legacy_team'])} ({m['legacy_team']})"
                row["dashboard_name"] = m["entry"]
            hrs = new["teams"][s]["client"].get(c["name"], 0.0)
            row["replay_hours"] = _r(hrs)
            clients.append(row)
        leaving = []
        for e in (current.clients.get(legacy) or []) if legacy else []:
            dest = [x for x in claimed.get((legacy, e["name"]), []) if x[0] != s]
            here = [x for x in claimed.get((legacy, e["name"]), []) if x[0] == s]
            if here:
                continue
            leaving.append({"dashboard_name": e["name"], "goes_to": (
                ", ".join(f"{tlm[x]['label']} ({x}) as {n}" for x, n in dest) if dest else "not in Atlas")})

        # Replay
        a_t, c_t = new["teams"][s], (cur["teams"][legacy] if legacy else None)
        a_client = sum(a_t["client"].values())
        c_client = sum(c_t["client"].values()) if c_t else 0.0
        same_cust = 0.0   # current hours, anywhere, on the customers Atlas credits to this team
        for cust, where in new["by_customer"].items():
            if any(k.startswith(f"{s}|") for k in where):
                share = sum(v for k, v in where.items() if k.startswith(f"{s}|"))
                total_new = sum(where.values())
                total_cur = sum(v for k, v in cur["by_customer"].get(cust, {}).items() if not k.startswith("—"))
                same_cust += total_cur * (share / total_new) if total_new else 0.0
        replay_out = {
            "client_hours_atlas": _r(a_client),
            "client_hours_today_on_legacy_team": _r(c_client) if legacy else None,
            "client_hours_today_same_customers": _r(same_cust),
            "coverage_delta": _r(a_client - same_cust),
            "internal_hours_atlas": _r(a_t["internal"]),
            "internal_hours_today": _r(c_t["internal"]) if c_t else None,
            "member_hours_atlas": _r(a_t["member_hours"]),
            "member_hours_today": _r(c_t["member_hours"]) if c_t else None,
        }

        t_issues = issues_by_team.get(s, [])
        blockers = []
        if unlinked:
            blockers.append(f"{len(unlinked)} member(s) not linked to Timesheets: {', '.join(unlinked)}")
        if abs(replay_out["coverage_delta"]) > max(1.0, 0.01 * max(same_cust, a_client)):
            blockers.append(f"replay: {replay_out['coverage_delta']:+}h vs today on the same customers")
        if any(i["severity"] == "error" for i in t_issues):
            blockers.append("mapping errors")
        identical = (not added and not removed and not leaving
                     and all(c["status"] == "kept" and "changed" not in c for c in clients))
        teams_out.append({
            "slug": s, "atlas_name": info["label"], "atlas_team_id": info["atlasTeamId"],
            "lead": info.get("atlasLeadName") or info["leadName"],
            "today": ({"team": legacy, "label": current.label(legacy)} if legacy else None),
            "slug_today_means": (current.label(s) + f" ({s})") if s in current.rosters and s != legacy else None,
            "identical_to_today": identical,
            "ready_for_pilot": not blockers,
            "blockers": blockers,
            "members": {"atlas_count": len(atlas_kw), "today_count": len(cur_kw),
                        "added": added, "removed": removed, "not_linked_to_timesheets": unlinked},
            "clients": clients, "clients_leaving": leaving,
            "replay": replay_out,
            "issues": [{k: i[k] for k in ("severity", "kind", "message")} for i in t_issues],
        })

    # Retired dashboard teams (no Atlas successor)
    retired = []
    for t in current.rosters:
        if t in slug_of_legacy or (team_filter and team_filter != t):
            continue
        members = [{"timesheet_name": k, "now_on": ", ".join(
            f"{tlm[x]['label']} ({x})" for x in kw_atlas.get(k, [])) or "not on any Atlas team"}
            for k in current.rosters[t]]
        clients = [{"dashboard_name": e["name"], "goes_to": ", ".join(
            f"{tlm[x]['label']} ({x}) as {n}" for x, n in claimed.get((t, e["name"]), [])) or "not in Atlas"}
            for e in current.clients.get(t) or []]
        retired.append({"team": t, "label": current.label(t), "members": members, "clients": clients,
                        "client_hours_today": _r(sum(cur["teams"][t]["client"].values()))})

    # Customers whose hours change hands
    lost, gained, moved = [], [], []
    for cust in set(cur["by_customer"]) | set(new["by_customer"]):
        c_w, n_w = cur["by_customer"].get(cust, {}), new["by_customer"].get(cust, {})
        c_ok = sum(v for k, v in c_w.items() if not k.startswith("—"))
        n_ok = sum(v for k, v in n_w.items() if not k.startswith("—"))
        if c_ok > 0.05 and n_ok < c_ok - 0.05:
            lost.append({"customer": cust, "hours_today": _r(c_ok), "hours_atlas": _r(n_ok),
                         "today": {k: _r(v) for k, v in c_w.items()}})
        elif n_ok > c_ok + 0.05:
            gained.append({"customer": cust, "hours_today": _r(c_ok), "hours_atlas": _r(n_ok),
                           "atlas": {k: _r(v) for k, v in n_w.items()}})
        elif c_ok > 0.05:
            def legacy_keys(w):
                return {k.split("|")[0] for k in w if not k.startswith("—")}
            atlas_as_legacy = {legacy_of.get(k) for k in legacy_keys(n_w)}
            if atlas_as_legacy != legacy_keys(c_w):
                moved.append({"customer": cust, "hours": _r(c_ok),
                              "today": sorted(current.label(k) for k in legacy_keys(c_w)),
                              "atlas": sorted(atlas.label(k) for k in legacy_keys(n_w))})
    lost.sort(key=lambda x: -x["hours_today"])
    gained.sort(key=lambda x: -x["hours_atlas"])
    moved.sort(key=lambda x: -x["hours"])

    # People with hours who drop out of member stats (or appear)
    people_lost = sorted(
        ({"name": n, "hours": _r(p["hours"]), "today": current.label(p["team"])}
         for n, p in cur["people"].items()
         if p["team"] and not new["people"].get(n, {}).get("team")), key=lambda x: -x["hours"])
    people_new = sorted(
        ({"name": n, "hours": _r(p["hours"]), "atlas": atlas.label(p["team"])}
         for n, p in new["people"].items()
         if p["team"] and not cur["people"].get(n, {}).get("team")), key=lambda x: -x["hours"])

    access = _access_diff(user_access, atlas_cfg, slug_of_legacy, timesheets_emails)

    return {
        "days": days, "rows": len(rows),
        "teams": teams_out,
        "retired_dashboard_teams": retired,
        "hours": {
            "totals_today": {k: _r(v) for k, v in cur["totals"].items()},
            "totals_atlas": {k: _r(v) for k, v in new["totals"].items()},
            "lost_hours_total": _r(sum(x["hours_today"] - x["hours_atlas"] for x in lost)),
            "gained_hours_total": _r(sum(x["hours_atlas"] - x["hours_today"] for x in gained)),
            "customers_losing_hours": lost[:40],
            "customers_gaining_hours": gained[:40],
            "customers_changing_team": moved[:60],
            "people_dropping_out": people_lost[:40],
            "people_newly_counted": people_new[:40],
        },
        "access": access,
        "unmapped_atlas_teams": [{k: i[k] for k in ("severity", "kind", "message")}
                                 for i in issues_by_team.get(None, [])],
    }


def _access_diff(user_access: dict, atlas_cfg: dict, slug_of_legacy: dict,
                 timesheets_emails: set | None) -> dict:
    """Login whitelist today vs what Atlas would produce (Day 4 preview)."""
    acc = atlas_cfg["ACCESS"]
    admins_today = {e for e, a in user_access.items() if a.get("role") == "admin"}
    gains, loses, moves, role_changes, unchanged = [], [], [], [], 0
    for email, a in acc["members"].items():
        cur = user_access.get(email)
        new_teams = a["teams"]
        new_role = "team_lead" if "team_lead" in a["roles"].values() else "team_member"
        if email in admins_today:
            continue
        if not cur:
            gains.append({"email": email, "name": a["name"], "teams": new_teams, "role": new_role})
            continue
        expected = slug_of_legacy.get(cur.get("team"))
        if expected not in new_teams:
            moves.append({"email": email, "name": a["name"], "today": cur.get("team"), "atlas": new_teams})
        elif len(new_teams) > 1:
            moves.append({"email": email, "name": a["name"], "today": cur.get("team"),
                          "atlas": new_teams, "note": "on more than one Atlas team"})
        else:
            unchanged += 1
        if cur.get("role") != new_role:
            role_changes.append({"email": email, "name": a["name"], "today": cur.get("role"), "atlas": new_role})
    for email, cur in user_access.items():
        if cur.get("role") == "admin" or email in acc["members"]:
            continue
        loses.append({"email": email, "name": cur.get("name"), "today": cur.get("team")})
    fm_new_admins = sorted(e for e in acc["floor_managers"] if e not in admins_today)
    no_ts = sorted(e for e in acc["members"] if timesheets_emails is not None and e not in timesheets_emails)
    return {
        "admins_kept": len(admins_today),
        "floor_managers_becoming_admin": fm_new_admins,
        "would_gain_login": gains, "would_lose_login": loses,
        "team_changes": moves, "role_changes": role_changes,
        "unchanged": unchanged,
        "members_without_email": acc["no_email"],
        "emails_not_in_timesheets": no_ts,
    }
