"""Role-based access control for the MoneyPenny dashboard.

Every email maps to exactly one of:
  role='admin'       → all teams, plus the team switcher and admin endpoints
  role='team_lead'   → their team only
  role='team_member' → their team only
  role='client'      → one client's portal (/api/portal/*) only. Not listed
                       here: client accounts live on the server, see
                       client_accounts.py, because this repo is public.

Team leads and team members currently have identical permissions within their
team (user requirement, 2026-08).

WHY THE ROUTE POLICY BELOW IS DEFAULT-DENY
------------------------------------------
Scoping only `/api/team/{team_id}/...` is not enough. This app has 68 API
routes and just 17 sit under that prefix. The rest would have left a team
member able to read every other team's data:

  * /api/client/{name}/*            — a client's full preparer list, all teams
  * /api/debug/*                    — 17 routes incl. raw timesheet rows,
                                      per-user hours, employee raw dumps
  * /api/checklist/cross-team*      — cross-team by definition
  * /api/audit/*, /api/roster/diff  — every team's roster and attribution
  * /api/eod/{team_id}/*            — team-scoped but a DIFFERENT prefix, so a
    /api/sheets/health/{team_id}      path regex anchored on /api/team/ misses it
  * /api/clear-cache, /api/warmup,  — mutating/admin operations
    /api/roster/refresh

So non-admins get an explicit allowlist and everything else is admin-only.
Adding a new endpoint therefore defaults to admin-only rather than silently
exposing it — the failure mode is a 403 to fix, not a data leak to discover.
"""

from __future__ import annotations

import re

import client_accounts

# ── Email → role + team ───────────────────────────────────────────
# Matching is case-insensitive; input is normalized to lowercase.
# Verified 2026-08-17: all 73 addresses below exist as EMAILADDRESS values in
# Timesheets.com, so none of these users is locked out by a typo.
USER_ACCESS: dict[str, dict] = {
    # === ADMINS (all teams) ===
    "pbreslin@moneypennyllc.com":            {"role": "admin", "team": None, "name": "Penny Breslin"},
    "damien_greathead@moneypennyllc.com":    {"role": "admin", "team": None, "name": "Damien Greathead"},
    "raj_v@moneypennyllc.com":               {"role": "admin", "team": None, "name": "Raj P V"},
    "swathi_suresh@moneypennyllc.com":       {"role": "admin", "team": None, "name": "Swathi Suresh"},
    "sharmila@moneypennyllc.com":            {"role": "admin", "team": None, "name": "Sharmila"},
    "nirmala@moneypennyllc.com":             {"role": "admin", "team": None, "name": "Nirmala"},
    "vidyalakshmi@moneypennyllc.com":        {"role": "admin", "team": None, "name": "Vidyalakshmi"},
    "rajarajeswari_s@moneypennyllc.com":     {"role": "admin", "team": None, "name": "Rajarajeswari S"},
    "swetha_k@moneypennyllc.com":            {"role": "admin", "team": None, "name": "Swetha K"},
    "megan_s@moneypennyllc.com":             {"role": "admin", "team": None, "name": "Megan Smesny"},

    # === TEAM A ===
    # kokila_r@ removed 2026-12-06 — relieved from MPLLC (confirmed; not on any Atlas team).
    # umamaheshwari_e@ moved to Team G 2026-09-29 (reports to Hema in Timesheets).

    # === TEAM B ===
    # buelaangel_t@ removed 2026-12-06 — relieved from MPLLC (confirmed; not on any Atlas team).
    "pavithra_srinivasan@moneypennyllc.com": {"role": "team_member", "team": "team_b", "name": "Pavithra Srinivasan"},
    "varshini_natarajan@moneypennyllc.com":  {"role": "team_member", "team": "team_b", "name": "Varshini Natarajan"},
    "ivanjalin_i@moneypennyllc.com":         {"role": "team_member", "team": "team_b", "name": "Ivanjalin I"},

    # === TEAM C ===
    "grace_g@moneypennyllc.com":             {"role": "team_lead",   "team": "team_c", "name": "Grace G"},
    "mahalakshmi_thiruthanidiraviam@moneypennyllc.com": {"role": "team_member", "team": "team_c", "name": "Mahalakshmi Thiruthanidiraviam"},
    "keerthana_loganathan@moneypennyllc.com":{"role": "team_member", "team": "team_c", "name": "Keerthana Loganathan"},
    # jeevtha_santhira@ removed 2026-12-06 — relieved from MPLLC (confirmed; not on any Atlas team).

    # === TEAM D ===
    "chandralekha_vijay@moneypennyllc.com":  {"role": "team_lead",   "team": "team_d", "name": "Chandralekha Vijay"},
    # sharmila_gunasekaran@ removed 2026-09-29 — no longer on Team D.
    "swetha_sagada@moneypennyllc.com":       {"role": "team_member", "team": "team_d", "name": "Swetha Sagada"},
    "sandhiya_jothi@moneypennyllc.com":      {"role": "team_member", "team": "team_d", "name": "Sandhiya Jothi"},
    "sirisha_mallireddy@moneypennyllc.com":  {"role": "team_member", "team": "team_d", "name": "Sirisha Mallireddy"},
    "krithiga_dhandapani@moneypennyllc.com": {"role": "team_member", "team": "team_d", "name": "Krithiga Dhandapani"},
    "yamini_s@moneypennyllc.com":            {"role": "team_member", "team": "team_d", "name": "Yamini S"},
    # dharani_s@ removed 2026-09-29 — left Team D.
    "abirami_radha@moneypennyllc.com":       {"role": "team_member", "team": "team_d", "name": "Abirami Radha"},

    # === TEAM E ===
    "shaalini_selvam@moneypennyllc.com":     {"role": "team_lead",   "team": "team_e", "name": "Shaalini Selvam"},
    "preethi_vkumar@moneypennyllc.com":      {"role": "team_member", "team": "team_e", "name": "Preethi V Kumar"},

    # === TEAM F ===
    "inbamozhi_n@moneypennyllc.com":         {"role": "team_lead",   "team": "team_f", "name": "Inbamozhi N"},
    "sarika_mani@moneypennyllc.com":         {"role": "team_member", "team": "team_f", "name": "Sarika Mani"},
    # Moved from Team I 2026-09-29 — works SoCo, a Team F client per the PDF.
    "jeevitha_elumalai@moneypennyllc.com":   {"role": "team_member", "team": "team_f", "name": "Jeevitha Elumalai"},
    # REVOKED 2026-08-17 — Irfhana Fathima left MPLLC. Removing the entry is
    # the revocation: verify_session_token re-checks the whitelist on every
    # request, so any 30-day token she still holds stops working immediately.
    # "irfhana_fathima@moneypennyllc.com":     {"role": "team_member", "team": "team_f", "name": "Irfhana Fathima"},

    # === TEAM G ===
    # Moved from Team A 2026-09-29 — Timesheets has her under Hema since
    # 2026-09-28, and she does most of Ollin Balance (now a Team G client).
    "umamaheshwari_e@moneypennyllc.com":     {"role": "team_member", "team": "team_g", "name": "Uma Maheshwari E"},
    "hema_n@moneypennyllc.co":               {"role": "team_lead",   "team": "team_g", "name": "Hema N"},  # moved to .co 2026-12-15
    "indra_v@moneypennyllc.com":             {"role": "team_member", "team": "team_g", "name": "Indra V"},
    "amalabharathi_b@moneypennyllc.com":     {"role": "team_member", "team": "team_g", "name": "Amala Bharathi B"},
    "nidishablessy_biju@moneypennyllc.com":  {"role": "team_member", "team": "team_g", "name": "Nidishablessy Biju"},
    "pechiammal_selvam@moneypennyllc.com":   {"role": "team_member", "team": "team_g", "name": "Pechiammal Selvam"},

    # === TEAM H ===
    # deepali_vj@ removed 2026-12-06 — relieved from MPLLC (confirmed; not on any Atlas team).
    "madumitha_loganadin@moneypennyllc.com": {"role": "team_member", "team": "team_h", "name": "Madumitha Loganadin"},
    "yashika_bhaskar@moneypennyllc.com":     {"role": "team_member", "team": "team_h", "name": "Yashika Bhaskar"},

    # === TEAM I ===
    # radhika_s@ removed 2026-09-28 — left MPLLC. Krishna Narayanan is the new Team I TL.
    # 2026-12-15: email moved to .co. Team stays team_i ON PURPOSE: in this
    # static (pre-Atlas) list team_a is Kokila's team. Krishna's Atlas "Team A"
    # is slug team_a in the Atlas tables, which reads team_i's legacy sheets
    # (atlas_overlay.json), and the Atlas sync assigns him there itself.
    "krishna_narayanan@moneypennyllc.co":    {"role": "team_lead",   "team": "team_i", "name": "Krishna Narayanan"},
    "jayashree_boopathy@moneypennyllc.com":  {"role": "team_member", "team": "team_i", "name": "Jayashree Boopathy"},
    # Jeevitha Elumalai → Team F and Shivani Mohan → Team N, 2026-09-29 (PDF).

    # === TEAM J ===
    "logeshwari_b@moneypennyllc.com":        {"role": "team_lead",   "team": "team_j", "name": "Logeshwari B"},
    "monikka_balaji@moneypennyllc.com":      {"role": "team_member", "team": "team_j", "name": "Monikka Balaji"},
    "dhanalakshmi_rukmangathan@moneypennyllc.com": {"role": "team_member", "team": "team_j", "name": "Dhanalakshmi Rukmangathan"},
    "nisha_m@moneypennyllc.com":             {"role": "team_member", "team": "team_j", "name": "Nisha M"},
    "sindhu_selvaraj@moneypennyllc.com":     {"role": "team_member", "team": "team_j", "name": "Sindhu Selvaraj"},

    # === TEAM K ===
    "karthika_rajasekaran@moneypennyllc.com":{"role": "team_lead",   "team": "team_k", "name": "Karthika Rajasekaran"},
    "janipriya_saravanan@moneypennyllc.com": {"role": "team_member", "team": "team_k", "name": "Janipriya Saravanan"},
    "rohitha_pacharu@moneypennyllc.com":     {"role": "team_member", "team": "team_k", "name": "Rohitha Pacharu"},
    "keerthana_sathiyaseelan@moneypennyllc.com": {"role": "team_member", "team": "team_k", "name": "Keerthana Sathiyaseelan"},
    "abinaya_sureshbabu@moneypennyllc.com":  {"role": "team_member", "team": "team_k", "name": "Abinaya Sureshbabu"},
    # kalpithaa_janarthanan@ removed 2026-12-06 — relieved from MPLLC (confirmed; not on any Atlas team).

    # === TEAM L ===
    "nasreen_f@moneypennyllc.com":           {"role": "team_lead",   "team": "team_l", "name": "Nasreen F"},
    "swathi_yogeswaran@moneypennyllc.com":   {"role": "team_member", "team": "team_l", "name": "Swathi Yogeswaran"},
    "razia_hussain@moneypennyllc.com":       {"role": "team_member", "team": "team_l", "name": "Razia Hussain"},

    # === TEAM M ===
    "pavithira_vm@moneypennyllc.com":        {"role": "team_lead",   "team": "team_m", "name": "Pavithira VM"},
    # bhuvaneswari_balaji@ removed 2026-12-06 — relieved from MPLLC (confirmed; not on any Atlas team).
    "reshma_lakshmanaboopathi@moneypennyllc.com": {"role": "team_member", "team": "team_m", "name": "Reshma Lakshmanaboopathi"},

    # === TEAM N ===
    "vinodhini@moneypennyllc.com":           {"role": "team_lead",   "team": "team_n", "name": "Vinodhini"},
    "snega_murali@moneypennyllc.com":        {"role": "team_member", "team": "team_n", "name": "Snega Murali"},
    # Moved from Team I 2026-09-29 — works Core 4, a Team N client per the PDF.
    "shivani_mohan@moneypennyllc.com":       {"role": "team_member", "team": "team_n", "name": "Shivani Mohan"},

    # === TEAM T ===
    "pragathi_s@moneypennyllc.com":          {"role": "team_lead",   "team": "team_t", "name": "Pragathi S"},
    "dharani_parthiban@moneypennyllc.com":   {"role": "team_member", "team": "team_t", "name": "Dharani Parthiban"},
    "fathima_saleem@moneypennyllc.com":      {"role": "team_member", "team": "team_t", "name": "Fathima Saleem"},
    "akshaya_manojkumar@moneypennyllc.com":  {"role": "team_member", "team": "team_t", "name": "Akshaya Manojkumar"},
    "shiyamala_saravanan@moneypennyllc.com": {"role": "team_member", "team": "team_t", "name": "Shiyamala Saravanan"},
    "prithvi_balu@moneypennyllc.com":        {"role": "team_member", "team": "team_t", "name": "Prithvi Balu"},
    "swetha_subramaniyan@moneypennyllc.com": {"role": "team_member", "team": "team_t", "name": "Swetha Subramaniyan"},
    "reshma_hameeth@moneypennyllc.com":      {"role": "team_member", "team": "team_t", "name": "Reshma Hameeth"},
}


# ── Atlas-synced layer ────────────────────────────────────────────
# With ATLAS_ACCESS_SYNC_ENABLED, main.py replaces the team members of the
# whitelist with the people on Atlas rosters (see main._atlas_sync_access).
# USER_ACCESS above stays the FALLBACK: it is what applies when sync is off or
# Atlas has never been reached. Admins always come from USER_ACCESS (Atlas has
# no admin list), plus Atlas floor managers (user decision 2026-12-06).
#
# Every entry carries "teams" (a person can be on more than one Atlas team) and
# "team" (the first of them, kept for older callers and the UI).
_synced: dict | None = None
_synced_meta: dict = {}


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def _with_teams(entry: dict) -> dict:
    if "teams" not in entry:
        entry = {**entry, "teams": [entry["team"]] if entry.get("team") else []}
    return entry


def apply_synced(entries: dict, meta: dict | None = None) -> None:
    """Install the Atlas-derived whitelist (team members + floor managers).
    Static admins are always merged in on lookup, never taken from here."""
    global _synced, _synced_meta
    _synced = {normalize_email(e): _with_teams(v) for e, v in entries.items()}
    _synced_meta = dict(meta or {})


def clear_synced() -> None:
    global _synced, _synced_meta
    _synced, _synced_meta = None, {}


def synced_active() -> bool:
    return _synced is not None


def synced_meta() -> dict:
    return dict(_synced_meta)


def effective_access() -> dict:
    """The whitelist in force right now: static admins + (synced or static) rest."""
    if _synced is None:
        return {e: _with_teams(v) for e, v in USER_ACCESS.items()}
    out = {e: _with_teams(v) for e, v in USER_ACCESS.items() if v.get("role") == "admin"}
    for e, v in _synced.items():
        out.setdefault(e, v)
    return out


def _client_access(email: str) -> dict | None:
    """A client-portal account (client_accounts.py), shaped like a whitelist
    entry. role='client', no team: the middleware confines it to /api/portal/."""
    acc = client_accounts.get(email)
    if not acc or acc.get("role") != "client":
        return None
    return {"role": "client", "team": None, "teams": [], "name": acc.get("name") or email,
            "client_code": acc.get("client_code"), "firm_name": acc.get("firm_name"),
            "password_changed": bool(acc.get("password_changed")),
            "disabled": bool(acc.get("disabled")), "pwv": int(acc.get("pwv") or 0),
            "mfa_required": bool(acc.get("mfa_required"))}


# ── Staff domain migration (.com → .co, started 2026-12) ──────────
# Staff mailboxes are moving from @moneypennyllc.com to @moneypennyllc.co one
# person at a time, and USER_ACCESS, Atlas and Timesheets will not all switch
# on the same day. Both domains belong to MoneyPenny, so the same local part
# on either domain is the same person: a lookup tries the address as typed,
# then the same name on the other domain. The OTP still goes to the address
# the person typed. Client-portal accounts are external addresses and are
# never aliased. Remove this once every source has moved to .co.
STAFF_DOMAIN_ALIASES = {
    "moneypennyllc.com": "moneypennyllc.co",
    "moneypennyllc.co": "moneypennyllc.com",
}


def staff_email_variants(email: str) -> list[str]:
    """[email as typed, same local part on the alias domain] (normalized)."""
    email = normalize_email(email)
    local, sep, domain = email.rpartition("@")
    alt = STAFF_DOMAIN_ALIASES.get(domain) if sep else None
    return [email, f"{local}@{alt}"] if alt and local else [email]


def _staff_lookup(table: dict | None, email: str) -> dict | None:
    if not table:
        return None
    for candidate in staff_email_variants(email):
        entry = table.get(candidate)
        if entry is not None:
            return entry
    return None


def get_user_access(email: str) -> dict | None:
    email = normalize_email(email)
    static = _staff_lookup(USER_ACCESS, email)
    if static and static.get("role") == "admin":
        return _with_teams(static)
    client = _client_access(email)
    if client:
        return client
    if _synced is not None:
        return _staff_lookup(_synced, email)
    return _with_teams(static) if static else None


def user_teams(access: dict | None) -> list[str]:
    if not access:
        return []
    return list(access.get("teams") or ([access["team"]] if access.get("team") else []))


def is_authorized(email: str) -> bool:
    return get_user_access(email) is not None


def is_admin(email: str) -> bool:
    access = get_user_access(email)
    return bool(access and access["role"] == "admin")


def is_client(email: str) -> bool:
    access = get_user_access(email)
    return bool(access and access["role"] == "client")


def get_client_code(email: str) -> str | None:
    access = get_user_access(email)
    return access.get("client_code") if access and access["role"] == "client" else None


def can_access_client(email: str, client_code: str) -> bool:
    """Client accounts: only their own code. Admins: any. Staff: not through
    the portal (they use the team/client dashboards)."""
    access = get_user_access(email)
    if not access:
        return False
    if access["role"] == "admin":
        return True
    return (access["role"] == "client" and not access.get("disabled")
            and (client_code or "").strip().upper() == (access.get("client_code") or "").upper())


def get_user_team(email: str) -> str | None:
    access = get_user_access(email)
    return access["team"] if access else None


def can_access_team(email: str, requested_team_id: str) -> bool:
    access = get_user_access(email)
    if not access:
        return False
    if access["role"] == "admin":
        return True
    return requested_team_id in user_teams(access)


# ── Route policy ──────────────────────────────────────────────────
# No auth at all.
PUBLIC_PREFIXES = (
    "/api/auth/",
    "/api/health",
)

# Any authenticated user, no team scoping — these carry no per-team data.
ANY_USER_EXACT = frozenset({
    "/api/auth/me",
})

# Any authenticated user; the handler itself narrows the payload by role.
ANY_USER_PREFIXES = (
    "/api/teams",          # filtered to the caller's own team for non-admins
    "/api/chat",           # chatbot; team context is scoped by the caller
    "/api/meeting-status",
    # Client pickers. Both filter their OWN payload by role — a non-admin gets
    # only their team's clients plus SHARED_CLIENTS. Note "/api/clients/..."
    # does not collide with CLIENT_SCOPED_PATTERN, which needs "/api/client/".
    "/api/clients/accessible",
    "/api/active-clients",
)

# Paths carrying a team id, keyed by the regex that extracts it. Every prefix
# that embeds a team_id must appear here — /api/eod/ and /api/sheets/health/
# are easy to miss because they are not under /api/team/.
TEAM_SCOPED_PATTERNS = (
    re.compile(r"^/api/team/(?P<team>team_[a-z]+)(?:/|$)"),
    re.compile(r"^/api/eod/(?P<team>team_[a-z]+)(?:/|$)"),
    re.compile(r"^/api/sheets/health/(?P<team>team_[a-z]+)(?:/|$)"),
)

# Client dashboards are cross-team by nature: a client's page lists every
# preparer who touched it, from any team. Non-admins may open only clients
# their own team is responsible for — enforced with a callback into main.py,
# which owns TEAM_CLIENTS.
CLIENT_SCOPED_PATTERN = re.compile(r"^/api/client/(?P<client>[^/]+)(?:/|$)")

# Everything else — debug dumps, cross-team audits, cache/warmup mutations,
# roster diffs, whale boards — is admin-only by default.


def classify_path(path: str) -> tuple[str, str | None]:
    """(kind, detail) where kind is one of:
         "public" | "any_user" | "team" | "client" | "admin_only"
    """
    if any(path.startswith(p) for p in PUBLIC_PREFIXES):
        return "public", None
    if path in ANY_USER_EXACT or any(path.startswith(p) for p in ANY_USER_PREFIXES):
        return "any_user", None
    for pat in TEAM_SCOPED_PATTERNS:
        m = pat.match(path)
        if m:
            return "team", m.group("team")
    m = CLIENT_SCOPED_PATTERN.match(path)
    if m:
        return "client", m.group("client")
    return "admin_only", None


def summarize() -> dict:
    """Startup banner data."""
    by_team: dict[str, int] = {}
    admins = []
    access = effective_access()
    for email, a in access.items():
        if a["role"] == "admin":
            admins.append(email)
        else:
            for t in user_teams(a) or ["(none)"]:
                by_team[t] = by_team.get(t, 0) + 1
    return {
        "total_users": len(access),
        "admins": len(admins),
        "teams": len(by_team),
        "per_team": dict(sorted(by_team.items())),
        "source": "atlas" if _synced is not None else "static",
    }
