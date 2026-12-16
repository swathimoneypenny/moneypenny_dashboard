import { useEffect, useMemo, useState } from "react";
import { C, authFetch } from "../config";

// TL-confirmed status palette (2026-06-05):
//   open        → red    #EF4444
//   in_progress → yellow #F59E0B
//   completed   → green  #10B981
//   unknown     → grey   #9CA3AF  (2026-12-16: Status text the backend can't
//                 read, e.g. a reply or a date typed into it. Not open — the
//                 TL needs to clean up the Status cell.)
const STATUS_PALETTE = {
  open:        { color: "#EF4444", label: "🔴 Open",        bg: "rgba(239, 68, 68, 0.10)", border: "rgba(239, 68, 68, 0.45)" },
  in_progress: { color: "#F59E0B", label: "🟡 In Progress", bg: "rgba(245, 158, 11, 0.10)", border: "rgba(245, 158, 11, 0.45)" },
  completed:   { color: "#10B981", label: "✅ Closed",      bg: "rgba(16, 185, 129, 0.10)", border: "rgba(16, 185, 129, 0.45)" },
  unknown:     { color: "#9CA3AF", label: "⚪ Needs review", bg: "rgba(156, 163, 175, 0.10)", border: "rgba(156, 163, 175, 0.45)" },
};

function statusMeta(status) {
  return STATUS_PALETTE[status] || STATUS_PALETTE.open;
}

// Effective status from backend signals. The backend's normalized d.status is
// authoritative for "completed", but TLs often leave the Status cell BLANK while
// a thread is mid-flight — so a blank-status row that already has a client/MP
// reply should read as In Progress (yellow), not Open (red). close_date always
// wins → completed (green). Drives both the card colour and the status filter.
function resolveDelayStatus(d) {
  const s = (d.status || "").toLowerCase();
  if (s === "completed" || (d.close_date && String(d.close_date).trim())) return "completed";
  // Unreadable Status text: not open, even if a reply exists — the backend
  // doesn't count it as open, so the modal mustn't either.
  if (s === "unknown") return "unknown";
  if (s === "in_progress" || d.client_reply || d.mp_reply) return "in_progress";
  return "open";
}

function ageColor(age, status) {
  if (status === "completed") return "#10B981";
  if (status === "unknown") return "#9CA3AF";
  if (age >= 8) return "#EF4444";
  if (age >= 3) return "#F2895A";
  return "#F0B947";
}

function formatHeaderDate(dateStr) {
  if (!dateStr) return "—";
  const s = String(dateStr);
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s);
  if (!m) return s;
  const dt = new Date(`${m[1]}-${m[2]}-${m[3]}T00:00:00`);
  if (Number.isNaN(dt.getTime())) return s;
  return dt.toLocaleDateString("en-US", { month: "long", day: "numeric", year: "numeric" });
}

const SHOW_MORE_THRESHOLD = 200;

function ExpandableText({ text, color }) {
  const [expanded, setExpanded] = useState(false);
  const safe = (text || "").trim();
  if (!safe) return null;
  const isLong = safe.length > SHOW_MORE_THRESHOLD;
  const shown = !isLong || expanded ? safe : `${safe.slice(0, SHOW_MORE_THRESHOLD)}…`;
  return (
    <>
      <div style={{ fontSize: 13, lineHeight: 1.5, color: color || C.pri, whiteSpace: "pre-wrap" }}>
        {shown}
      </div>
      {isLong && (
        <button
          onClick={() => setExpanded((v) => !v)}
          style={{
            marginTop: 6,
            background: "transparent",
            border: "none",
            color: C.teal,
            padding: 0,
            fontSize: 11,
            fontWeight: 600,
            cursor: "pointer",
            fontFamily: "'DM Sans', sans-serif",
          }}
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      )}
    </>
  );
}

function DelayCard({ d }) {
  const meta = statusMeta(resolveDelayStatus(d));
  const age = d.days_aging ?? 0;
  const ac  = ageColor(age, d.status);
  return (
    <div
      style={{
        background: meta.bg,
        border: `1px solid ${meta.border}`,
        borderLeft: `3px solid ${meta.color}`,
        borderRadius: 8,
        padding: 14,
        marginBottom: 10,
      }}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 10,
          flexWrap: "wrap",
          marginBottom: 8,
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          {d.serial_no != null && (
            <span
              style={{
                fontSize: 11,
                fontFamily: "'DM Mono', monospace",
                color: C.muted,
                background: C.surface,
                padding: "2px 7px",
                borderRadius: 4,
                fontWeight: 600,
              }}
            >
              #{d.serial_no}
            </span>
          )}
          {d.reason && (
            <span
              style={{
                fontSize: 10,
                fontWeight: 700,
                color: C.sec,
                background: `${C.blue}22`,
                padding: "3px 8px",
                borderRadius: 12,
                letterSpacing: 0.5,
                textTransform: "uppercase",
              }}
            >
              {d.reason}
            </span>
          )}
          <span
            style={{
              fontSize: 11,
              padding: "3px 10px",
              borderRadius: 12,
              background: `${meta.color}22`,
              color: meta.color,
              fontWeight: 700,
              letterSpacing: 0.3,
            }}
          >
            {meta.label}
          </span>
        </div>
        <span style={{ fontSize: 12, fontWeight: 600, color: ac, fontFamily: "'DM Mono', monospace" }}>
          {age} day{age === 1 ? "" : "s"}{d.status === "completed" ? " to close" : " old"}
        </span>
      </div>

      {d.file_name && (
        <div style={{ fontSize: 12, color: C.sec, marginBottom: 6, fontWeight: 700 }}>
          📄 {d.file_name}
        </div>
      )}

      <div style={{ fontSize: 11, color: C.muted, marginBottom: 10, fontFamily: "'DM Mono', monospace" }}>
        Posted: {d.date_posted || "—"}
        {d.close_date && <> · Closed: {d.close_date}</>}
      </div>

      <div style={{ marginBottom: 10 }}>
        <div style={{ fontSize: 11, color: C.sec, marginBottom: 4, fontWeight: 700 }}>
          ❓ Question:
        </div>
        {d.question ? (
          <ExpandableText text={d.question} />
        ) : (
          <div style={{ fontSize: 12, color: C.muted, fontStyle: "italic" }}>
            No question text recorded
          </div>
        )}
      </div>

      {d.client_reply && (
        <div
          style={{
            marginBottom: 10,
            padding: "10px 12px",
            background: "rgba(74,143,231,0.08)",
            border: `1px solid rgba(74,143,231,0.25)`,
            borderLeft: `3px solid ${C.blue}`,
            borderRadius: 6,
          }}
        >
          <div style={{ fontSize: 11, color: C.blue, marginBottom: 4, fontWeight: 700 }}>
            💬 Client Reply:
          </div>
          <ExpandableText text={d.client_reply} />
        </div>
      )}

      {d.mp_reply && (
        <div
          style={{
            padding: "10px 12px",
            background: "rgba(16, 185, 129, 0.08)",
            border: `1px solid rgba(16, 185, 129, 0.30)`,
            borderLeft: `3px solid #10B981`,
            borderRadius: 6,
          }}
        >
          <div style={{ fontSize: 11, color: "#10B981", marginBottom: 4, fontWeight: 700 }}>
            ✅ MP Response:
          </div>
          <ExpandableText text={d.mp_reply} />
        </div>
      )}
    </div>
  );
}

function ClientSection({ section, date }) {
  const delays = Array.isArray(section.delays) ? section.delays : [];
  const headerColor = delays.length > 0 ? C.pri : C.muted;
  return (
    <div style={{ marginBottom: 22 }}>
      <div
        style={{
          fontSize: 13,
          fontWeight: 700,
          color: headerColor,
          letterSpacing: 0.2,
          marginBottom: 10,
          paddingBottom: 8,
          borderBottom: `1px solid ${C.border}`,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 10,
          flexWrap: "wrap",
        }}
      >
        <span>🏢 {section.client_name}</span>
        <span style={{ fontSize: 11, color: C.muted, fontWeight: 500, fontFamily: "'DM Mono', monospace" }}>
          {section.tab_gid ? `gid ${section.tab_gid} · ` : ""}{delays.length} item{delays.length === 1 ? "" : "s"}
        </span>
      </div>
      {delays.length === 0 ? (
        <div style={{ fontSize: 12, color: C.muted, fontStyle: "italic", padding: "8px 4px" }}>
          ✓ No delays for {section.client_name}{date ? " on this date" : ""}.
        </div>
      ) : (
        delays.map((d, i) => (
          <DelayCard key={`${section.tab_gid}-${d.serial_no || i}`} d={d} />
        ))
      )}
    </div>
  );
}

// urlFor(isoDate) overrides the endpoint (client portal: /api/portal/delays).
export default function DelayDetailModal({ day, teamId, clientName, urlFor, onClose }) {
  useEffect(() => {
    if (!day) return;
    function onKey(e) {
      if (e.key === "Escape") onClose && onClose();
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [day, onClose]);

  useEffect(() => {
    if (!day) return;
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.body.style.overflow = prev; };
  }, [day]);

  const [fetchState, setFetchState] = useState({ loading: false, data: null, error: null });
  const [selectedClient, setSelectedClient] = useState("all");
  const [statusFilter, setStatusFilter] = useState("all");
  const [fileFilter, setFileFilter] = useState("all");
  const dayDate = day?.fullDate || day?.date || "";

  // Reset filters whenever a new day / source is opened.
  useEffect(() => { setSelectedClient("all"); setStatusFilter("all"); setFileFilter("all"); }, [day, teamId, clientName]);

  useEffect(() => {
    // Need a day + a source key (team or client) + a date to fetch.
    const haveSource = !!urlFor || !!teamId || !!clientName;
    if (!day || !haveSource || !dayDate) {
      setFetchState({ loading: false, data: null, error: null });
      return;
    }
    const ctrl = new AbortController();
    setFetchState({ loading: true, data: null, error: null });
    const isoDate = String(dayDate).slice(0, 10);
    // Team view → team endpoint (returns sections grouped by every client).
    // Client view → client endpoint (server resolves to the owning team and
    // filters to just that client). Both endpoints return the same shape.
    const url = urlFor ? urlFor(isoDate) : teamId
      ? `/api/team/${teamId}/delays?date=${encodeURIComponent(isoDate)}`
      : `/api/client/${encodeURIComponent(clientName)}/delays?date=${encodeURIComponent(isoDate)}`;
    authFetch(url, { signal: ctrl.signal })
      .then((r) => r.json())
      .then((j) => {
        if (ctrl.signal.aborted) return;
        setFetchState({ loading: false, data: j, error: j?.error || null });
      })
      .catch((err) => {
        if (err?.name === "AbortError") return;
        setFetchState({ loading: false, data: null, error: err?.message || String(err) });
      });
    return () => ctrl.abort();
  }, [day, teamId, clientName, urlFor, dayDate]);

  // Reset the file filter when the client changes (a file from one client
  // won't exist under another → would otherwise hide everything).
  useEffect(() => { setFileFilter("all"); }, [selectedClient]);

  // Client sections that actually have delays (drives the client dropdown).
  const baseSections = useMemo(
    () => (fetchState.data?.clients || []).filter((s) => (s.delays || []).length > 0),
    [fetchState.data],
  );
  // Client dropdown: any client with date-scoped OR open-all-dates delays, so
  // it stays usable on a day with no newly-posted questions.
  const clientOptions = useMemo(
    () => (fetchState.data?.clients || [])
      .map((s) => ({ name: s.client_name, count: (s.delays || []).length + (s.open_all_dates || []).length }))
      .filter((c) => c.count > 0),
    [fetchState.data],
  );
  // Unique file/task names across this day's delays + the open-all-dates set,
  // scoped to the selected client — drives the Files dropdown.
  const fileOptions = useMemo(() => {
    const set = new Set();
    for (const s of (fetchState.data?.clients || [])) {
      if (selectedClient !== "all" && s.client_name !== selectedClient) continue;
      for (const d of [...(s.delays || []), ...(s.open_all_dates || [])]) {
        const f = (d.file_name || "").trim();
        if (f) set.add(f);
      }
    }
    return Array.from(set).sort();
  }, [fetchState.data, selectedClient]);
  const matchesFile = (d) => fileFilter === "all" || (d.file_name || "").trim() === fileFilter;
  // Status-tab counts, scoped to the selected client + file, using the RESOLVED
  // status (so the tabs/header agree with the card colours).
  const statusCounts = useMemo(() => {
    const c = { all: 0, open: 0, in_progress: 0, completed: 0, unknown: 0 };
    for (const s of baseSections) {
      if (selectedClient !== "all" && s.client_name !== selectedClient) continue;
      for (const d of s.delays || []) {
        if (fileFilter !== "all" && (d.file_name || "").trim() !== fileFilter) continue;
        c.all += 1;
        c[resolveDelayStatus(d)] += 1;
      }
    }
    return c;
  }, [baseSections, selectedClient, fileFilter]);
  // Final sections after client + status filters; empty sections dropped so the
  // consolidated empty state shows when a filter matches nothing.
  const sections = useMemo(() => (
    baseSections
      .filter((s) => selectedClient === "all" || s.client_name === selectedClient)
      .map((s) => ({
        ...s,
        delays: (s.delays || []).filter(
          (d) => (statusFilter === "all" || resolveDelayStatus(d) === statusFilter) && matchesFile(d),
        ),
      }))
      .filter((s) => s.delays.length > 0)
  ), [baseSections, selectedClient, statusFilter, fileFilter]);

  // Additive "open questions — all dates" sections: open/in_progress delays
  // from every date (not just the clicked day), so unanswered questions surface
  // even when nothing was posted on this specific date. Respects the client +
  // status filters; the status filter naturally empties it when "Completed" is
  // selected (these rows are open/in_progress by construction).
  const openSections = useMemo(() => (
    (fetchState.data?.clients || [])
      .filter((s) => selectedClient === "all" || s.client_name === selectedClient)
      .map((s) => ({
        ...s,
        delays: (s.open_all_dates || []).filter(
          (d) => (statusFilter === "all" || resolveDelayStatus(d) === statusFilter) && matchesFile(d),
        ),
      }))
      .filter((s) => s.delays.length > 0)
  ), [fetchState.data, selectedClient, statusFilter, fileFilter]);
  const openTotal = useMemo(
    () => openSections.reduce((n, s) => n + s.delays.length, 0),
    [openSections],
  );

  const totals = statusCounts;
  const tabErrors = fetchState.data?.tab_errors || [];

  if (!day) return null;

  return (
    <div
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      style={{
        position: "fixed",
        top: 0, left: 0, right: 0, bottom: 0,
        background: "rgba(0,0,0,0.72)",
        backdropFilter: "blur(4px)",
        zIndex: 1000,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 16,
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          background: C.card,
          border: `1px solid ${C.border}`,
          borderRadius: 12,
          padding: 24,
          maxWidth: 760,
          maxHeight: "85vh",
          overflow: "auto",
          width: "92%",
          boxShadow: "0 20px 60px rgba(0,0,0,0.6)",
          fontFamily: "'DM Sans', sans-serif",
        }}
      >
        {/* Header */}
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "flex-start",
            gap: 16,
            marginBottom: 18,
            paddingBottom: 14,
            borderBottom: `1px solid ${C.border}`,
          }}
        >
          <div>
            <div style={{ fontSize: 20, fontWeight: 700, color: C.pri, letterSpacing: -0.3, marginBottom: 4 }}>
              📋 Open Questions &amp; Delays
            </div>
            <div style={{ fontSize: 13, color: C.sec, marginBottom: 4 }}>
              {totals.open} open · {totals.in_progress} in progress · {totals.completed} completed
              {totals.unknown > 0 && <> · {totals.unknown} needs review</>}
              {totals.all > 0 && <> · {totals.all} total</>}
            </div>
            <div style={{ fontSize: 12, color: C.muted, fontFamily: "'DM Mono', monospace" }}>
              {formatHeaderDate(dayDate)} · {selectedClient !== "all" ? selectedClient : urlFor ? clientName : "All Clients"}
            </div>
          </div>
          <button
            onClick={onClose}
            style={{
              background: "transparent",
              border: `1px solid ${C.border}`,
              color: C.sec,
              padding: "6px 12px",
              borderRadius: 6,
              cursor: "pointer",
              fontSize: 12,
              fontFamily: "'DM Sans', sans-serif",
              transition: "all 0.15s",
            }}
            onMouseEnter={(e) => { e.currentTarget.style.borderColor = "#EF4444"; e.currentTarget.style.color = "#EF4444"; }}
            onMouseLeave={(e) => { e.currentTarget.style.borderColor = C.border; e.currentTarget.style.color = C.sec; }}
          >
            ✕ Close
          </button>
        </div>

        {/* Loading */}
        {fetchState.loading && (
          <div style={{ padding: 40, textAlign: "center", color: C.muted, fontSize: 12 }}>
            <span
              style={{
                display: "inline-block",
                width: 16,
                height: 16,
                border: `2px solid ${C.border}`,
                borderTopColor: C.teal,
                borderRadius: "50%",
                animation: "spin 0.8s linear infinite",
                marginRight: 10,
                verticalAlign: "middle",
              }}
            />
            Loading delays from Google Sheet…
          </div>
        )}

        {/* Hard error from backend */}
        {!fetchState.loading && fetchState.error && (
          <div
            style={{
              padding: "12px 14px",
              background: "rgba(239,68,68,0.08)",
              border: `1px solid rgba(239,68,68,0.30)`,
              borderLeft: `3px solid #EF4444`,
              borderRadius: 6,
              color: C.sec,
              fontSize: 12,
              lineHeight: 1.5,
              marginBottom: 16,
            }}
          >
            <strong style={{ color: "#EF4444" }}>Couldn't load delays:</strong>{" "}
            {fetchState.data?.error_detail || fetchState.error}
            {fetchState.data?.error === "no_delays_tabs_configured" && (
              <div style={{ marginTop: 6, color: C.muted, fontSize: 11 }}>
                Add this team to <code style={{ background: C.surface, padding: "1px 5px", borderRadius: 3, fontSize: 10 }}>DELAYS_TAB_GIDS</code> in <code style={{ background: C.surface, padding: "1px 5px", borderRadius: 3, fontSize: 10 }}>backend/main.py</code>.
              </div>
            )}
          </div>
        )}

        {/* Per-tab errors — partial failure (some clients loaded, others didn't) */}
        {!fetchState.loading && !fetchState.error && tabErrors.length > 0 && (
          <div
            style={{
              padding: "10px 14px",
              background: "rgba(240,185,71,0.06)",
              border: `1px solid rgba(240,185,71,0.25)`,
              borderLeft: `3px solid #F0B947`,
              borderRadius: 6,
              color: C.sec,
              fontSize: 11,
              lineHeight: 1.5,
              marginBottom: 14,
            }}
          >
            <strong style={{ color: "#F0B947" }}>Some Delays tabs failed to load:</strong>
            <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
              {tabErrors.map((te, i) => (
                <li key={i}>
                  {te.client_name} (gid {te.tab_gid}) — {te.error}
                </li>
              ))}
            </ul>
          </div>
        )}

        {/* Filter bar — client dropdown + files dropdown + status tabs */}
        {!fetchState.loading && !fetchState.error && (baseSections.length > 0 || openSections.length > 0) && (
          <div style={{ display: "flex", gap: 12, marginBottom: 16, flexWrap: "wrap", alignItems: "center" }}>
            {/* Client dropdown only meaningful in team view (multiple clients). */}
            {clientOptions.length > 1 && (
              <select
                value={selectedClient}
                onChange={(e) => setSelectedClient(e.target.value)}
                style={{
                  background: C.card, color: C.pri, border: `1px solid ${C.border}`,
                  borderRadius: 8, padding: "7px 12px", fontSize: 12, fontWeight: 600,
                  cursor: "pointer", outline: "none", fontFamily: "'DM Sans', sans-serif", maxWidth: 260,
                }}
              >
                <option value="all">All Clients ({clientOptions.reduce((s, c) => s + c.count, 0)})</option>
                {clientOptions.map((c) => (
                  <option key={c.name} value={c.name}>{c.name} ({c.count})</option>
                ))}
              </select>
            )}
            {/* Files / task-name dropdown. */}
            {fileOptions.length > 0 && (
              <select
                value={fileFilter}
                onChange={(e) => setFileFilter(e.target.value)}
                title="Filter by file / task name"
                style={{
                  background: C.card, color: C.pri, border: `1px solid ${C.border}`,
                  borderRadius: 8, padding: "7px 12px", fontSize: 12, fontWeight: 600,
                  cursor: "pointer", outline: "none", fontFamily: "'DM Sans', sans-serif", maxWidth: 280,
                }}
              >
                <option value="all">📄 All Files ({fileOptions.length})</option>
                {fileOptions.map((f) => (
                  <option key={f} value={f}>{f}</option>
                ))}
              </select>
            )}
            <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
              {[
                ["all", "All", null, statusCounts.all],
                ["open", "🔴 Open", "#EF4444", statusCounts.open],
                ["in_progress", "🟡 In Progress", "#F59E0B", statusCounts.in_progress],
                ["completed", "🟢 Completed", "#10B981", statusCounts.completed],
                // Only shown when there is something to review, so teams with
                // clean Status columns see the same four tabs as before.
                // (kept while selected, so the active filter never vanishes).
                ...(statusCounts.unknown > 0 || statusFilter === "unknown"
                  ? [["unknown", "⚪ Needs review", "#9CA3AF", statusCounts.unknown]]
                  : []),
              ].map(([key, label, color, count]) => {
                const active = statusFilter === key;
                return (
                  <button
                    key={key}
                    onClick={() => setStatusFilter(key)}
                    style={{
                      background: active ? (color ? `${color}22` : "rgba(255,255,255,0.10)") : "transparent",
                      color: active ? (color || C.pri) : C.sec,
                      border: `1px solid ${active ? (color || C.border) : C.border}`,
                      borderRadius: 8, padding: "6px 12px", fontSize: 12,
                      fontWeight: active ? 700 : 600, cursor: "pointer",
                      fontFamily: "'DM Sans', sans-serif", whiteSpace: "nowrap",
                    }}
                  >
                    {label} ({count})
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {/* Client sections */}
        {!fetchState.loading && !fetchState.error && sections.map((section) => (
          <ClientSection
            key={section.tab_gid}
            section={section}
            date={fetchState.data?.date_filter}
          />
        ))}

        {/* Open questions across ALL dates — additive section so unanswered
            delays surface even when nothing was posted on the clicked day. */}
        {!fetchState.loading && !fetchState.error && openSections.length > 0 && (
          <div style={{ marginTop: sections.length > 0 ? 20 : 8 }}>
            <div
              style={{
                display: "flex", alignItems: "center", gap: 8,
                padding: "8px 0", marginBottom: 8,
                borderTop: sections.length > 0 ? `1px solid ${C.border}` : "none",
                paddingTop: sections.length > 0 ? 14 : 0,
              }}
            >
              <span style={{ fontSize: 13, fontWeight: 800, color: C.pri, letterSpacing: 0.4 }}>
                🔓 Open Questions — All Dates
              </span>
              <span style={{ fontSize: 11, fontWeight: 800, color: "#F0B947" }}>
                {openTotal}
              </span>
              <span style={{ fontSize: 11, color: C.muted, fontWeight: 600 }}>
                · open & in-progress, regardless of post date
              </span>
            </div>
            {openSections.map((section) => (
              <ClientSection
                key={`open-${section.tab_gid}`}
                section={section}
                date={null}
              />
            ))}
          </div>
        )}

        {/* Empty state — distinguish "filtered out" from "no data at all".
            Suppressed when the open-questions section has content. */}
        {!fetchState.loading && !fetchState.error && sections.length === 0 && openSections.length === 0 && (
          <div
            style={{
              padding: "12px 14px",
              background: "rgba(240,185,71,0.06)",
              border: `1px solid rgba(240,185,71,0.25)`,
              borderLeft: `3px solid #F0B947`,
              borderRadius: 6,
              color: C.sec,
              fontSize: 12,
              lineHeight: 1.5,
            }}
          >
            {baseSections.length > 0 ? (
              <>
                <strong style={{ color: "#F0B947" }}>No delays match the current filter.</strong>
                <div style={{ marginTop: 6, color: C.muted, fontSize: 11 }}>
                  Try “All” status{selectedClient !== "all" ? " or All Clients" : ""}.
                </div>
              </>
            ) : (
              <>
                <strong style={{ color: "#F0B947" }}>No questions or delays tracked for this date.</strong>
                {!urlFor && (
                <div style={{ marginTop: 6, color: C.muted, fontSize: 11 }}>
                  All configured Delays tabs returned zero rows for {formatHeaderDate(dayDate)}.
                  If you expected entries, verify the Date column in the team's Delays tab.
                </div>
                )}
              </>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
