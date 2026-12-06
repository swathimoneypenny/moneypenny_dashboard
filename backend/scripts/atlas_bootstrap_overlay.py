"""Create (or extend) backend/atlas_overlay.json from the current hardcoded
dashboard config and an Atlas Teams feed.

    python backend/scripts/atlas_bootstrap_overlay.py \
        [--feed backend/logs/atlas_snapshot.json] [--out backend/atlas_overlay.json] \
        [--report atlas_overlay_report.md] [--rebuild]

What it carries over, and how it pairs old with new (never by team letter: the
Atlas reorg reassigned letters, e.g. Atlas "Team H" is Pavithira's team, which
the dashboard calls team_m):

  * Atlas team -> pre-Atlas team: by the Atlas team_lead's email, looked up in
    access_control.USER_ACCESS where that person is a team_lead. Gives the team
    its spreadsheet, weekly-checklist tab and dashboard-only rules. A team with
    no such lead (a new team) gets none and is flagged.
  * Atlas client -> curated FALLBACK_TEAM_CLIENTS entry: by name / alias
    (exact, then keyword-in-name, then name-in-keyword), preferring the entry on
    the team the Atlas team came from. Gives tsMatch aliases, fallback hours /
    time zone / billing, and the BOD/EOD and Delays tab ids.

Existing overlay entries are kept as they are (they may have been hand-edited);
only Atlas teams / assignments / clients not yet in the overlay are added.
--rebuild regenerates everything.

The config is read from main.py and access_control.py with `ast`, so nothing
is imported or executed. Reads no secrets and makes no network calls.
"""

from __future__ import annotations

import argparse
import ast
import difflib
import json
import os
import re
import sys
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = os.path.dirname(HERE)
sys.path.insert(0, BACKEND)

from atlas_mapping import norm, slug_for_name, strip_code  # noqa: E402

CONSTANTS_MAIN = (
    "TEAM_LETTER_MAP", "FALLBACK_TEAM_CLIENTS", "BOD_EOD_TAB_GIDS", "DELAYS_TAB_GIDS",
    "WEEKLY_CHECKLIST_GIDS", "TEAM_HIDDEN_CLIENTS", "TEAM_CLIENT_OVERRIDES",
    "SHARED_CLIENT_TEAM_BLOCKS", "TEAM_STATUS", "TEAM_MEETINGS",
)


def read_constants(path: str, names) -> dict:
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read(), path)
    found = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name, value = node.target.id, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
        else:
            continue
        if name in names and value is not None:
            found[name] = ast.literal_eval(value)
    missing = set(names) - set(found)
    if missing:
        raise SystemExit(f"could not read {sorted(missing)} from {path}")
    return found


def load_feed(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    return doc.get("feed") if "feed" in doc else doc


# main._normalize_name — what the BOD/EOD resolver uses.
def _nn(s: str) -> str:
    return (s or "").lower().replace(" ", "").replace("'", "")


def bod_eod_tab(gmap: dict, names: list[str]):
    """Mirror of main._resolve_bod_eod_gid, tried for each name in turn."""
    for target in [_nn(n) for n in names if _nn(n)]:
        for k, v in gmap.items():
            if _nn(k) == target:
                return k, v
    for target in [_nn(n) for n in names if _nn(n)]:
        for k, v in gmap.items():
            nk = _nn(k)
            if nk and (nk in target or target in nk):
                return k, v
    # Not in main's resolver: TL typos such as "Shane Bulter". Strict, and
    # reported as "fuzzy" so a reviewer checks each one.
    best, ratio = (None, None), 0.0
    for k, v in gmap.items():
        for n in names:
            r = difflib.SequenceMatcher(None, _nn(k), _nn(n)).ratio()
            if r > ratio:
                best, ratio = (k + " (fuzzy)", v), r
    return best if ratio >= 0.8 else (None, None)


def delays_tabs(gmap: dict, names: list[str]) -> list[tuple[str, str]]:
    """Mirror of main._delays_gids_for_client."""
    forms = [f for f in (norm(x) for x in names) if len(f) >= 3]
    if not gmap or not forms:
        return []
    hits = [(k, g) for k, g in gmap.items()
            if len(norm(k)) >= 3 and any(norm(k) == f or norm(k) in f or f in norm(k) for f in forms)]
    if hits:
        return hits
    best, ratio = None, 0.0
    for k, g in gmap.items():
        for f in forms:
            r = difflib.SequenceMatcher(None, norm(k), f).ratio()
            if r > ratio:
                best, ratio = (k, g), r
    return [best] if best and ratio >= 0.8 else []


def match_client(atlas_name: str, code: str | None, legacy_team: str | None, curated: dict):
    """Best curated entry for an Atlas client -> (old_team, entry, how) or None."""
    full, short = norm(atlas_name), norm(strip_code(atlas_name, code))
    code_n = norm(code or "")
    best, best_key = None, None
    for old_team, entries in curated.items():
        for e in entries:
            forms = [norm(e["name"])] + [norm(a) for a in e.get("tsMatch") or []]
            forms = [f for f in forms if f]
            if full in forms or short in forms or (code_n and code_n == norm(e["name"])):
                strength, how, length = 3, "exact", max(len(f) for f in forms)
            else:
                fwd = [f for f in forms if len(f) >= 3 and f in full]
                rev = [f for f in forms if len(short) >= 4 and short in f]
                if fwd:
                    strength, how, length = 2, f"keyword {max(fwd, key=len)!r} in name", len(max(fwd, key=len))
                elif rev:
                    strength, how, length = 1, f"name in keyword {max(rev, key=len)!r}", len(short)
                else:
                    continue
            same = old_team == legacy_team
            key = (same and strength >= 2, strength, same, length)
            if best_key is None or key > best_key:
                best, best_key = (old_team, e, how), key
    return best


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--feed", default=os.path.join(BACKEND, "logs", "atlas_snapshot.json"))
    ap.add_argument("--out", default=os.path.join(BACKEND, "atlas_overlay.json"))
    ap.add_argument("--report", default=None, help="write a markdown review report here")
    ap.add_argument("--rebuild", action="store_true", help="ignore the existing overlay")
    args = ap.parse_args()

    cfg = read_constants(os.path.join(BACKEND, "main.py"), CONSTANTS_MAIN)
    access = read_constants(os.path.join(BACKEND, "access_control.py"), ("USER_ACCESS",))["USER_ACCESS"]
    feed = load_feed(args.feed)
    curated = cfg["FALLBACK_TEAM_CLIENTS"]

    overlay = {}
    if os.path.exists(args.out) and not args.rebuild:
        with open(args.out, encoding="utf-8") as f:
            overlay = json.load(f)
    for k in ("teams", "assignments", "clients", "legacy_sheets"):
        overlay.setdefault(k, {})
    overlay["_readme"] = (
        "Dashboard-only data Atlas does not carry. See backend/atlas_mapping.py. "
        "Keys are Atlas ids (team UUID, assignment_id, client_id), never names. "
        "Created by scripts/atlas_bootstrap_overlay.py; safe to hand-edit.")

    # Spreadsheets the pre-Atlas teams used. Env var first, as main.py does.
    for old, t in cfg["TEAM_LETTER_MAP"].items():
        overlay["legacy_sheets"].setdefault(old, {
            "lead": t.get("leadName"),
            "sheet_id": t.get("sheetId"), "sheet_id_env": f"SHEET_{old.upper()}",
            "eod_gid": t.get("gid"), "gid_env": f"GID_{old.upper()}",
        })

    lead_team = {e.lower(): a["team"] for e, a in access.items() if a.get("role") == "team_lead"}
    report: list[str] = []
    added = {"teams": 0, "assignments": 0, "clients": 0}

    # Which teams hold each client in Atlas, for the tax-split rule below.
    holders: dict[str, set] = {}
    for t in feed["teams"]:
        for c in t["clients"]:
            holders.setdefault(c["client_id"], set()).add(t["id"])

    report.append("## Teams\n\n| Atlas team | Slug | Lead(s) | Was (pre-Atlas) | Shown |\n|---|---|---|---|---|")
    for t in feed["teams"]:
        leads = [m for m in t["members"] if m.get("role") == "team_lead" and m.get("is_active")]
        legacy_votes = [lead_team.get((m.get("email") or "").lower()) for m in leads]
        legacy_votes = [v for v in legacy_votes if v]
        legacy = legacy_votes[0] if legacy_votes else None
        if t["id"] not in overlay["teams"]:
            slug = slug_for_name(t["name"])
            is_letter_team = bool(re.fullmatch(r"\s*team\s+[a-z]\s*", t["name"], re.I))
            entry = {
                "atlas_name": t["name"], "slug": slug,
                "include": is_letter_team,
                "legacy_team": legacy,
                "weekly_checklist_gid": cfg["WEEKLY_CHECKLIST_GIDS"].get(legacy) if legacy else None,
            }
            if not is_letter_team:
                entry["review_reason"] = (f"'{t['name']}' is not a lettered team. Confirm it is an "
                                          f"operational team, then set include to true.")
            if legacy:
                held = [norm(c["client_name"]) for c in t["clients"]] + \
                       [norm(strip_code(c["client_name"], c.get("client_code"))) for c in t["clients"]]
                hidden, dropped = [], []
                for h in sorted(cfg["TEAM_HIDDEN_CLIENTS"].get(legacy, set())):
                    hn = norm(h)
                    (dropped if any(hn and (hn in x or x in hn) for x in held if x) else hidden).append(h)
                if hidden:
                    entry["hidden_clients"] = hidden
                if dropped:
                    report.append(f"<!-- {t['name']}: dropped hidden-client rule(s) {dropped} — Atlas assigns that client to this team -->")
                    entry["dropped_hidden_clients"] = dropped
                if cfg["TEAM_CLIENT_OVERRIDES"].get(legacy):
                    entry["client_overrides"] = sorted(cfg["TEAM_CLIENT_OVERRIDES"][legacy])
                blocks = sorted(s for s, teams in cfg["SHARED_CLIENT_TEAM_BLOCKS"].items() if legacy in teams)
                if blocks:
                    entry["shared_client_blocks"] = blocks
                if legacy in cfg["TEAM_STATUS"]:
                    entry["status"] = cfg["TEAM_STATUS"][legacy]
                if legacy in cfg["TEAM_MEETINGS"]:
                    entry["meeting"] = cfg["TEAM_MEETINGS"][legacy]
            overlay["teams"][t["id"]] = entry
            added["teams"] += 1
        e = overlay["teams"][t["id"]]
        report.append(f"| {t['name']} | {e['slug']} | {', '.join(m['name'] for m in leads) or '—'} | "
                      f"{e.get('legacy_team') or '— (new team)'} | {'yes' if e.get('include', True) else '**held for review**'} |")

    report.append("\n## Clients\n\n| Atlas team | Atlas client | Matched dashboard entry | How | Hours fallback | BOD/EOD tab | Delays tab |\n|---|---|---|---|---|---|---|")
    unmatched = []
    for t in feed["teams"]:
        tcfg = overlay["teams"][t["id"]]
        legacy = tcfg.get("legacy_team")
        for c in t["clients"]:
            aid, cid, name, code = c["assignment_id"], c["client_id"], c["client_name"], c.get("client_code")
            if aid in overlay["assignments"]:
                continue
            m = match_client(name, code, legacy, curated)
            a = {"atlas_name": name, "team_slug": tcfg["slug"], "client_id": cid}
            row = [t["name"], name]
            if not m:
                unmatched.append((t["name"], name))
                a["matched"] = None
                row += ["**none — new client**", "", "", "", ""]
            else:
                old, ent, how = m
                a["matched"] = {"legacy_team": old, "entry": ent["name"], "how": how}
                # A pairing inherits the old team's tabs and hours only if no Atlas
                # team still holds this client on that old team's side. Team T's
                # tax copy of LAH must not take Team L's bookkeeping tab.
                def owned_elsewhere(src):
                    return src != legacy and any(
                        overlay["teams"].get(h, {}).get("legacy_team") == src
                        for h in holders.get(cid, ()) if h != t["id"])
                other_team_split = owned_elsewhere(old)
                if ent.get("billing") in ("hourly", "tax") and old == legacy:
                    a["billing_override"] = ent["billing"]
                if not other_team_split and ent.get("estHrs") is not None:
                    a["fallback_est_hrs"] = ent["estHrs"]
                if ent.get("tz"):
                    a["fallback_tz"] = ent["tz"]
                if ent.get("note") and old == legacy:
                    a["note"] = ent["note"]
                names = [ent["name"], *(ent.get("tsMatch") or []), strip_code(name, code)]
                # Matched team's sheet first, then any other pre-Atlas team's
                # (Ollin Balance's tabs stayed in Team A's sheet after its move).
                k = v = src = None
                search = [old] + [x for x in cfg["BOD_EOD_TAB_GIDS"] if x != old]
                for cand in search:
                    if owned_elsewhere(cand):
                        continue
                    k, v = bod_eod_tab(cfg["BOD_EOD_TAB_GIDS"].get(cand) or {}, names)
                    if k:
                        src = cand
                        break
                if k:
                    tab = {"key": k, "legacy_team": src}
                    if isinstance(v, dict):
                        tab.update({"gid": v.get("gid"), "sheet_id": v.get("sheet_id")})
                    else:
                        tab["gid"] = v
                    a["bod_eod"] = tab
                d, dsrc = [], None
                for cand in [old] + [x for x in cfg["DELAYS_TAB_GIDS"] if x != old]:
                    if owned_elsewhere(cand):
                        continue
                    d = delays_tabs(cfg["DELAYS_TAB_GIDS"].get(cand) or {}, names)
                    if d:
                        dsrc = cand
                        break
                if d:
                    a["delays"] = [{"key": dk, "gid": dg, "legacy_team": dsrc} for dk, dg in d]
                cl = overlay["clients"].setdefault(cid, {"atlas_name": name, "ts_aliases": []})
                seen = {norm(x) for x in cl["ts_aliases"]}
                for kw in [ent["name"], *(ent.get("tsMatch") or [])]:
                    if norm(kw) and norm(kw) not in seen:
                        seen.add(norm(kw))
                        cl["ts_aliases"].append(kw)
                def frm(src):
                    return "" if src == legacy else f" (from {src})"
                bod_txt = (f"{a['bod_eod']['key']}{frm(a['bod_eod']['legacy_team'])}"
                           if a.get("bod_eod") else ("— (other team's)" if other_team_split else "—"))
                del_txt = (", ".join(x["key"] for x in a["delays"]) + frm(a["delays"][0]["legacy_team"])
                           if a.get("delays") else ("— (other team's)" if other_team_split else "—"))
                if a.get("bod_eod"):
                    a["bod_eod"]["key"] = a["bod_eod"]["key"].replace(" (fuzzy)", "")
                row += [f"{ent['name']} @ {old}", how,
                        str(a.get("fallback_est_hrs", "—")), bod_txt, del_txt]
            overlay["assignments"][aid] = a
            added["assignments"] += 1
            report.append("| " + " | ".join(row) + " |")

    added["clients"] = len(overlay["clients"])
    overlay["_generated"] = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "atlas_generated_at": feed.get("generated_at"),
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(overlay, f, indent=2, ensure_ascii=False, default=sorted)
        f.write("\n")

    head = [f"# Atlas overlay bootstrap — {overlay['_generated']['at']}",
            f"Atlas feed generated {feed.get('generated_at')}. Added {added['teams']} teams, "
            f"{added['assignments']} assignments; {added['clients']} clients with aliases.",
            f"Unmatched (new to the dashboard): {', '.join(f'{n} ({t})' for t, n in unmatched) or 'none'}.\n"]
    text = "\n".join(head + report) + "\n"
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"overlay -> {args.out}\nreport  -> {args.report}")
    else:
        print(text)


if __name__ == "__main__":
    main()
