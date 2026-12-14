import { useState, useEffect, useMemo, useRef } from "react";
import { TEAMS as STATIC_TEAMS, C, API_BASE, authFetch, clearToken } from "../config";
import ViewAsClientMenu from "../components/ViewAsClientMenu";
import { LiveIndicator, useAutoRefresh } from "../components/LiveIndicator";

const API = API_BASE;
const HOVER_PREFETCH_DELAY_MS = 220;
const _prefetched = new Set();

function prefetch(url) {
  if (_prefetched.has(url)) return;
  _prefetched.add(url);
  // Fire-and-forget; browser will cache the response per Cache-Control headers
  // and the server's _team_cache / _client cache will be warm.
  authFetch(url).catch(() => {
    _prefetched.delete(url);
  });
}

const GRADIENTS = [
  "linear-gradient(135deg,#4a9eff,#a78bfa)",
  "linear-gradient(135deg,#00d4a1,#4a9eff)",
  "linear-gradient(135deg,#f59e0b,#ef4444)",
  "linear-gradient(135deg,#a78bfa,#ef4444)",
  "linear-gradient(135deg,#22c55e,#00d4a1)",
  "linear-gradient(135deg,#4a9eff,#22c55e)",
  "linear-gradient(135deg,#f59e0b,#a78bfa)",
  "linear-gradient(135deg,#ef4444,#f59e0b)",
];

function initials(name) {
  return name
    .split(" ")
    .map((w) => w[0])
    .join("")
    .toUpperCase()
    .slice(0, 2);
}

function gradientFor(str) {
  let h = 0;
  for (let i = 0; i < str.length; i++) h = (h * 31 + str.charCodeAt(i)) >>> 0;
  return GRADIENTS[h % GRADIENTS.length];
}

const today = new Date().toLocaleDateString("en-US", {
  weekday: "long",
  year: "numeric",
  month: "long",
  day: "numeric",
});

function Header({ onOpenWhale, onViewAsClient }) {
  function signOut() {
    clearToken();
    if (typeof window !== "undefined") window.location.reload();
  }
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        padding: "20px 32px",
        background: C.surface,
        borderBottom: `1px solid ${C.border}`,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 14 }}>
        <span style={{ fontSize: 28 }}>💰</span>
        <div>
          <div style={{ fontSize: 20, fontWeight: 700, color: C.pri, letterSpacing: -0.3 }}>
            MoneyPenny Dashboard
          </div>
          <div style={{ fontSize: 12, color: C.sec }}>Live Performance Intelligence</div>
        </div>
      </div>
      <div style={{ display: "flex", alignItems: "center", gap: 16 }}>
        {/* Admin-only: App passes onViewAsClient only for admin sessions. */}
        {onViewAsClient && <ViewAsClientMenu onSelect={onViewAsClient} />}
        {onOpenWhale && (
          <button
            onClick={onOpenWhale}
            title="Whale SOPs (programmatic browse + audit)"
            style={{
              background: "transparent",
              border: `1px solid ${C.border}`,
              color: C.sec,
              borderRadius: 8,
              padding: "8px 14px",
              cursor: "pointer",
              fontSize: 12,
              fontWeight: 600,
              fontFamily: "'DM Sans', sans-serif",
              transition: "all 0.15s",
            }}
            onMouseEnter={(e) => { e.currentTarget.style.borderColor = "#4A8FE7"; e.currentTarget.style.color = "#4A8FE7"; }}
            onMouseLeave={(e) => { e.currentTarget.style.borderColor = C.border; e.currentTarget.style.color = C.sec; }}
          >
            📚 Whale SOPs
          </button>
        )}
        <div style={{ textAlign: "right" }}>
          <div style={{ fontSize: 13, fontWeight: 600, color: C.teal }}>MoneyPenny LLC</div>
          <div style={{ fontSize: 11, color: C.muted }}>{today}</div>
        </div>
        <button
          onClick={signOut}
          title="Sign out"
          style={{
            background: "transparent",
            border: `1px solid ${C.border}`,
            color: C.sec,
            borderRadius: 8,
            padding: "8px 12px",
            cursor: "pointer",
            fontSize: 12,
            fontFamily: "'DM Sans', sans-serif",
            transition: "all 0.15s",
          }}
          onMouseEnter={(e) => { e.currentTarget.style.borderColor = C.red; e.currentTarget.style.color = C.red; }}
          onMouseLeave={(e) => { e.currentTarget.style.borderColor = C.border; e.currentTarget.style.color = C.sec; }}
        >
          Sign out
        </button>
      </div>
    </div>
  );
}

function SkeletonCard() {
  return (
    <div
      style={{
        background: C.card,
        border: `1px solid ${C.border}`,
        borderRadius: 12,
        padding: 20,
        display: "flex",
        flexDirection: "column",
        gap: 12,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
        <div className="skeleton" style={{ width: 44, height: 44, borderRadius: 10, flexShrink: 0 }} />
        <div style={{ flex: 1, display: "flex", flexDirection: "column", gap: 8 }}>
          <div className="skeleton" style={{ height: 14, width: "70%" }} />
          <div className="skeleton" style={{ height: 11, width: "45%" }} />
        </div>
      </div>
      <div className="skeleton" style={{ height: 22, width: "40%", borderRadius: 20 }} />
    </div>
  );
}

function TeamCard({ team, onClick }) {
  const [hovered, setHovered] = useState(false);
  const hoverTimer = useRef(null);
  const grad = gradientFor(team.id);
  const letter = (team.label ?? "").replace(/^Team\s+/i, "") || team.id?.slice(-1).toUpperCase();
  const leadShort = team.leadName ?? team.lead ?? "";
  const leadFull  = team.leadFullName ?? team.lead ?? leadShort;
  const leadCount = team.leadCount ?? 1;
  const execCount = team.execCount ?? Math.max(0, (team.memberCount ?? 0) - leadCount);

  function handleEnter() {
    setHovered(true);
    if (hoverTimer.current) clearTimeout(hoverTimer.current);
    hoverTimer.current = setTimeout(() => {
      prefetch(`/api/team/${team.id}/monthly`);
    }, HOVER_PREFETCH_DELAY_MS);
  }
  function handleLeave() {
    setHovered(false);
    if (hoverTimer.current) {
      clearTimeout(hoverTimer.current);
      hoverTimer.current = null;
    }
  }

  return (
    <div
      onClick={onClick}
      onMouseEnter={handleEnter}
      onMouseLeave={handleLeave}
      style={{
        position: "relative",
        background: `linear-gradient(180deg, ${C.card} 0%, ${C.surface} 100%)`,
        border: `1px solid ${hovered ? C.blue : C.border}`,
        borderRadius: 14,
        padding: "22px 22px 20px",
        cursor: "pointer",
        transition: "transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease",
        transform: hovered ? "translateY(-4px)" : "none",
        boxShadow: hovered
          ? `0 0 0 1px ${C.blue}40, 0 12px 32px rgba(0,0,0,0.4), 0 0 24px ${C.blue}20`
          : "0 1px 2px rgba(0,0,0,0.3)",
        display: "flex",
        flexDirection: "column",
        gap: 14,
        minHeight: 168,
        overflow: "hidden",
      }}
    >
      {/* Accent ribbon */}
      <div
        style={{
          position: "absolute",
          top: 0,
          left: 0,
          width: 4,
          height: "100%",
          background: grad,
          opacity: hovered ? 1 : 0.7,
          transition: "opacity 0.18s",
        }}
      />

      {/* Top row: letter avatar + title */}
      <div style={{ display: "flex", alignItems: "flex-start", gap: 14 }}>
        <div
          style={{
            width: 56,
            height: 56,
            borderRadius: 12,
            background: grad,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontSize: 22,
            fontWeight: 700,
            color: "#fff",
            flexShrink: 0,
            letterSpacing: 0.5,
            boxShadow: "inset 0 -8px 16px rgba(0,0,0,0.18)",
          }}
        >
          {letter}
        </div>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div
            style={{
              fontSize: 22,
              fontWeight: 700,
              color: C.pri,
              letterSpacing: -0.4,
              lineHeight: 1.15,
            }}
          >
            {team.label ?? team.name}
          </div>
          <div
            style={{
              fontSize: 13,
              color: C.sec,
              marginTop: 4,
              fontWeight: 500,
            }}
          >
            {team.teamStatus ? "Team on hold" : leadShort ? `${leadShort}'s Team` : team.name}
          </div>
        </div>
        <span
          style={{
            color: hovered ? C.blue : C.muted,
            fontSize: 18,
            opacity: hovered ? 1 : 0.4,
            transition: "all 0.18s",
            marginTop: 4,
          }}
        >
          →
        </span>
      </div>

      {/* Team status (e.g. on hold): badge + message instead of lead / counts */}
      {team.teamStatus && (
        <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: "auto" }}>
          <span
            style={{
              alignSelf: "flex-start",
              fontSize: 11,
              fontWeight: 700,
              letterSpacing: 0.8,
              textTransform: "uppercase",
              color: C.sec,
              border: `1px solid ${C.muted}`,
              background: C.overlay,
              borderRadius: 999,
              padding: "3px 10px",
            }}
          >
            {team.statusLabel || "HOLD"}
          </span>
          <div style={{ fontSize: 13, color: C.sec }}>Team on hold</div>
        </div>
      )}

      {/* Lead + member counts */}
      {!team.teamStatus && (
      <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: "auto" }}>
        <div style={{ fontSize: 12, color: C.muted, textTransform: "uppercase", letterSpacing: 0.8 }}>
          Lead
        </div>
        <div style={{ fontSize: 13, color: C.pri, fontWeight: 500 }}>{leadFull}</div>
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 6,
            fontSize: 11,
            color: C.muted,
            marginTop: 4,
          }}
        >
          <span style={{ color: C.teal, fontWeight: 600 }}>
            {leadCount} {leadCount === 1 ? "Team Lead" : "Team Leads"}
          </span>
          <span style={{ color: C.muted }}>•</span>
          <span style={{ color: C.blue, fontWeight: 600 }}>
            {execCount} {execCount === 1 ? "Executive" : "Executives"}
          </span>
        </div>
      </div>
      )}

      {team.missingLead && (
        <div
          style={{
            fontSize: 10,
            color: C.orange,
            background: `${C.orange}14`,
            border: `1px solid ${C.orange}40`,
            borderRadius: 4,
            padding: "3px 6px",
            alignSelf: "flex-start",
          }}
        >
          ⚠ Lead not found in timesheets
        </div>
      )}
    </div>
  );
}

function ClientCard({ client, onClick, showTeamBadge }) {
  const [hovered, setHovered] = useState(false);
  const hoverTimer = useRef(null);
  const grad = gradientFor(client.name);

  function handleEnter() {
    setHovered(true);
    if (hoverTimer.current) clearTimeout(hoverTimer.current);
    hoverTimer.current = setTimeout(() => {
      prefetch(`/api/client/${encodeURIComponent(client.name)}/monthly`);
    }, HOVER_PREFETCH_DELAY_MS);
  }
  function handleLeave() {
    setHovered(false);
    if (hoverTimer.current) {
      clearTimeout(hoverTimer.current);
      hoverTimer.current = null;
    }
  }

  return (
    <div
      onClick={onClick}
      onMouseEnter={handleEnter}
      onMouseLeave={handleLeave}
      style={{
        background: C.card,
        border: `1px solid ${hovered ? C.blue : C.border}`,
        borderRadius: 12,
        padding: 20,
        cursor: "pointer",
        transition: "all 0.18s ease",
        transform: hovered ? "translateY(-3px)" : "none",
        boxShadow: hovered ? `0 0 0 1px ${C.blue}40, 0 8px 24px rgba(74,158,255,0.15)` : "none",
        display: "flex",
        flexDirection: "column",
        gap: 12,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
        <div
          style={{
            width: 44,
            height: 44,
            borderRadius: 10,
            background: grad,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            fontSize: 14,
            fontWeight: 700,
            color: "#fff",
            flexShrink: 0,
          }}
        >
          {initials(client.name)}
        </div>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div
            style={{
              fontSize: 14,
              fontWeight: 600,
              color: C.pri,
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            {client.name}
          </div>
          {/* Admins see every team's clients, so the owning team is the
              disambiguator; a team member's list is all their own team. */}
          {showTeamBadge && (client.teamLabel || client.shared) && (
            <div
              style={{
                marginTop: 3, fontSize: 10, fontWeight: 600, letterSpacing: 0.3,
                color: client.shared ? C.purple : C.muted,
              }}
            >
              {client.shared ? "SHARED" : client.teamLabel}
            </div>
          )}
        </div>
        <span style={{ color: C.muted, fontSize: 16, opacity: hovered ? 1 : 0.5, transition: "opacity 0.18s" }}>→</span>
      </div>
      {/* Total-hours pill removed 2026-06-19 — the /active-clients total was
          a misleading all-time figure shown before the user opens the client.
          Open the client to see period-scoped, billable-correct hours. */}
    </div>
  );
}

function SearchBar({ value, onChange, placeholder }) {
  return (
    <div style={{ position: "relative", maxWidth: 360 }}>
      <span
        style={{
          position: "absolute",
          left: 12,
          top: "50%",
          transform: "translateY(-50%)",
          color: C.muted,
          fontSize: 15,
          pointerEvents: "none",
        }}
      >
        🔍
      </span>
      <input
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        style={{
          width: "100%",
          background: C.surface,
          border: `1px solid ${C.border}`,
          borderRadius: 8,
          padding: "9px 14px 9px 36px",
          color: C.pri,
          fontSize: 14,
          outline: "none",
          fontFamily: "'DM Sans', sans-serif",
        }}
      />
    </div>
  );
}

function TeamTab({ onSelectTeam }) {
  const [search, setSearch] = useState("");
  const [teams, setTeams]   = useState(STATIC_TEAMS);
  const [loading, setLoading] = useState(true);
  const [lastRefreshed, setLastRefreshed] = useState(null);

  const fetchTeams = (silent = false) => {
    if (!silent) setLoading(true);
    return authFetch(`/api/teams`)
      .then((r) => r.json())
      .then((d) => {
        const list = (d?.teams ?? []).map((t) => ({
          id:            t.id,
          label:         t.label,
          name:          t.label,
          leadName:      t.leadName,
          leadFullName:  t.leadFullName,
          lead:          t.leadFullName ?? t.leadName,
          memberCount:   t.memberCount,
          leadCount:     t.leadCount,
          execCount:     t.execCount,
          hasSheet:      t.hasSheet,
          missingLead:   t.missingLead,
          teamStatus:    t.teamStatus || null,
          statusLabel:   t.statusLabel,
        }));
        if (list.length > 0) setTeams(list);
        setLastRefreshed(new Date());
        if (!silent) setLoading(false);
      })
      .catch((err) => {
        console.error("[Home] /api/teams failed", err);
        if (!silent) setLoading(false);
      });
  };

  useEffect(() => {
    fetchTeams();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Static badge (no period selector on Home → no auto-refresh)
  const tickNow = useAutoRefresh(null, false, lastRefreshed);

  const filtered = useMemo(() => {
    const q = search.toLowerCase().trim();
    if (!q) return teams;
    return teams.filter(
      (t) =>
        (t.label ?? "").toLowerCase().includes(q) ||
        (t.leadName ?? "").toLowerCase().includes(q) ||
        (t.leadFullName ?? "").toLowerCase().includes(q)
    );
  }, [search, teams]);

  return (
    <div>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 16,
          marginBottom: 20,
          flexWrap: "wrap",
        }}
      >
        <SearchBar value={search} onChange={setSearch} placeholder="Search teams or leads…" />
        {loading && (
          <div style={{ display: "flex", alignItems: "center", gap: 8, color: C.sec, fontSize: 12 }}>
            <div className="spinner" style={{ width: 14, height: 14, borderWidth: 2 }} />
            Discovering teams…
          </div>
        )}
        <div style={{ marginLeft: "auto" }}>
          <LiveIndicator
            lastRefreshed={lastRefreshed}
            now={tickNow}
            isLive={false}
            onRefresh={() => fetchTeams(false)}
          />
        </div>
      </div>
      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fill, minmax(280px, 1fr))",
          gap: 18,
        }}
      >
        {filtered.map((team) => (
          <TeamCard key={team.id} team={team} onClick={() => onSelectTeam(team)} />
        ))}
      </div>
    </div>
  );
}

function ClientTab({ onSelectClient }) {
  const [clients, setClients] = useState([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState("");
  const [lastRefreshed, setLastRefreshed] = useState(null);

  const [isAdmin, setIsAdmin] = useState(false);
  const [loadError, setLoadError] = useState("");

  // Two sources, deliberately:
  //   /api/clients/accessible — the CONFIGURED client list for this user, so
  //     permanently-quiet clients still appear (Team M has 9 with no hours in
  //     the last 30 days; /active-clients alone would omit them).
  //   /api/active-clients     — recent hours, merged in for the card figure.
  // Both are scoped server-side, so a non-admin only ever sees their own team's
  // clients plus the shared ones.
  const fetchClients = (silent = false) => {
    if (!silent) setLoading(true);
    setLoadError("");
    return Promise.all([
      authFetch(`/api/clients/accessible`).then((r) => (r.ok ? r.json() : Promise.reject(r.status))),
      authFetch(`/api/active-clients`).then((r) => (r.ok ? r.json() : null)).catch(() => null),
    ])
      .then(([accessible, active]) => {
        const hours = new Map();
        for (const c of active?.clients ?? []) {
          const key = (c.name ?? "").toLowerCase().replace(/[^a-z0-9]/g, "");
          if (key) hours.set(key, c.totalHours ?? 0);
        }
        const merged = (accessible?.clients ?? []).map((c) => {
          const key = (c.name ?? "").toLowerCase().replace(/[^a-z0-9]/g, "");
          return { ...c, totalHours: hours.get(key) ?? 0 };
        });
        merged.sort(
          (a, b) => (b.totalHours ?? 0) - (a.totalHours ?? 0) || a.name.localeCompare(b.name)
        );
        setIsAdmin(!!accessible?.isAdmin);
        setClients(merged);
        setLastRefreshed(new Date());
        setLoading(false);
      })
      .catch((status) => {
        // Previously this swallowed every error and left the tab spinning
        // forever, which is exactly how the empty client picker presented.
        setLoading(false);
        setLoadError(
          status === 403
            ? "You don't have access to the client list."
            : "Could not load clients. Try refreshing."
        );
      });
  };

  useEffect(() => {
    fetchClients();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const tickNow = useAutoRefresh(null, false, lastRefreshed);

  const filtered = useMemo(() => {
    const q = search.toLowerCase();
    return clients.filter((c) => c.name.toLowerCase().includes(q));
  }, [clients, search]);

  return (
    <div>
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: 16,
          marginBottom: 20,
          flexWrap: "wrap",
        }}
      >
        <SearchBar value={search} onChange={setSearch} placeholder="Search clients…" />
        {loading && (
          <div style={{ display: "flex", alignItems: "center", gap: 8, color: C.sec, fontSize: 12 }}>
            <div className="spinner" style={{ width: 14, height: 14, borderWidth: 2 }} />
            Fetching live data…
          </div>
        )}
        <div style={{ marginLeft: "auto" }}>
          <LiveIndicator
            lastRefreshed={lastRefreshed}
            now={tickNow}
            isLive={false}
            onRefresh={() => fetchClients(false)}
          />
        </div>
      </div>

      {!loading && loadError && (
        <div
          style={{
            fontSize: 13, color: C.red, background: C.statusRed,
            border: `1px solid ${C.red}`, borderRadius: 8,
            padding: "12px 14px", marginBottom: 16,
          }}
        >
          {loadError}
        </div>
      )}
      {!loading && !loadError && filtered.length === 0 && (
        <div style={{ fontSize: 13, color: C.muted, padding: "12px 2px" }}>
          No clients configured for your team yet.
        </div>
      )}

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fill, minmax(220px, 1fr))",
          gap: 16,
        }}
      >
        {loading
          ? Array.from({ length: 12 }).map((_, i) => <SkeletonCard key={i} />)
          : filtered.map((client) => (
              <ClientCard
                key={client.name}
                client={client}
                showTeamBadge={isAdmin}
                onClick={() => onSelectClient(client)}
              />
            ))}
      </div>
    </div>
  );
}

export default function Home({ onSelectTeam, onSelectClient, onOpenWhale, onViewAsClient }) {
  const [tab, setTab] = useState("team");

  return (
    <div style={{ minHeight: "100vh", background: C.bg, display: "flex", flexDirection: "column" }}>
      <Header onOpenWhale={onOpenWhale} onViewAsClient={onViewAsClient} />

      <div style={{ padding: "28px 32px", flex: 1 }}>
        {/* Tab toggle */}
        <div
          style={{
            display: "flex",
            gap: 4,
            background: C.surface,
            borderRadius: 10,
            padding: 4,
            width: "fit-content",
            marginBottom: 28,
            border: `1px solid ${C.border}`,
          }}
        >
          {["team", "client"].map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              style={{
                padding: "8px 22px",
                borderRadius: 7,
                border: "none",
                cursor: "pointer",
                fontSize: 14,
                fontWeight: 600,
                fontFamily: "'DM Sans', sans-serif",
                transition: "all 0.15s ease",
                background: tab === t ? C.blue : "transparent",
                color: tab === t ? "#fff" : C.sec,
              }}
            >
              {t === "team" ? "Team View" : "Client View"}
            </button>
          ))}
        </div>

        {tab === "team" ? (
          <TeamTab onSelectTeam={onSelectTeam} />
        ) : (
          <ClientTab onSelectClient={onSelectClient} />
        )}
      </div>
    </div>
  );
}
