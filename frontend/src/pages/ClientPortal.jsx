import { useEffect, useState } from "react";
import {
  ResponsiveContainer, LineChart, Line, XAxis, YAxis, Tooltip, CartesianGrid, Legend,
} from "recharts";
import { C, authFetch, clearToken } from "../config";

/**
 * Client-facing dashboard (Phase 1). One client only: for a client account the
 * server picks the client from the session (/api/portal/summary); for an admin
 * "View as Client" it is /api/admin/view-as/{code}, which returns the exact
 * same payload. No staff names, internal hours or other clients are ever sent.
 */
export default function ClientPortal({ viewAsCode = null, onExit = null }) {
  const [period, setPeriod] = useState("monthly");
  // The result is tagged with the request it answers, so "loading" is derived
  // (key mismatch) instead of being set inside the effect.
  const key = `${viewAsCode || ""}|${period}`;
  const [result, setResult] = useState({ key: null, data: null, error: "" });
  const loading = result.key !== key;
  const data = loading ? null : result.data;
  const error = loading ? "" : result.error;

  useEffect(() => {
    let alive = true;
    const url = viewAsCode
      ? `/api/admin/view-as/${encodeURIComponent(viewAsCode)}?period=${period}`
      : `/api/portal/summary?period=${period}`;
    authFetch(url)
      .then((r) => r.json().then((d) => ({ ok: r.ok, d })))
      .then(({ ok, d }) => {
        if (!alive) return;
        if (!ok || d?.error) setResult({ key, data: null, error: d?.message || "Could not load your dashboard." });
        else setResult({ key, data: d, error: "" });
      })
      .catch(() => alive && setResult({ key, data: null, error: "Could not reach the server." }));
    return () => { alive = false; };
  }, [key, viewAsCode, period]);

  function signOut() {
    clearToken();
    window.location.href = "/";
  }

  const firm = data?.firmName || viewAsCode || "";
  const code = data?.clientCode || viewAsCode || "";

  return (
    <div style={{ minHeight: "100vh", background: C.bg, color: C.pri, fontFamily: "'DM Sans', sans-serif" }}>
      {viewAsCode && (
        <div style={{
          background: C.statusYellow, borderBottom: `1px solid ${C.yellow}`, color: C.pri,
          padding: "10px 32px", display: "flex", alignItems: "center", justifyContent: "space-between",
          fontSize: 13,
        }}>
          <span>
            <b>Admin preview:</b> viewing as {code}{firm && firm !== code ? ` — ${firm}` : ""}.
            This is exactly what the client sees. Your session is still the admin session.
          </span>
          <button onClick={onExit} style={btn(C.yellow)}>← Return to admin view</button>
        </div>
      )}

      <div style={{
        display: "flex", alignItems: "center", justifyContent: "space-between",
        padding: "20px 32px", background: C.surface, borderBottom: `1px solid ${C.border}`,
      }}>
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <span style={{ fontSize: 26 }}>💰</span>
          <div>
            <div style={{ fontSize: 18, fontWeight: 700 }}>
              {firm || "Your dashboard"}
              {code && (
                <span style={{
                  marginLeft: 10, fontSize: 12, fontWeight: 700, padding: "3px 8px", borderRadius: 6,
                  background: C.accentLight, color: C.accent, letterSpacing: 1,
                }}>{code}</span>
              )}
            </div>
            <div style={{ fontSize: 12, color: C.muted }}>MoneyPenny client dashboard</div>
          </div>
        </div>
        <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
          <div style={{ display: "flex", background: C.card, borderRadius: 8, padding: 3, border: `1px solid ${C.border}` }}>
            {[["monthly", "This month"], ["weekly", "This week"]].map(([p, label]) => (
              <button key={p} onClick={() => setPeriod(p)} style={{
                padding: "6px 14px", borderRadius: 6, border: "none", cursor: "pointer", fontSize: 12,
                fontWeight: 600, background: period === p ? C.blue : "transparent",
                color: period === p ? "#fff" : C.sec,
              }}>{label}</button>
            ))}
          </div>
          {!viewAsCode && <button onClick={signOut} style={btn(C.border)}>Sign out</button>}
        </div>
      </div>

      <div style={{ padding: "28px 32px", maxWidth: 1200, margin: "0 auto" }}>
        <div style={{ fontSize: 26, fontWeight: 700, marginBottom: 4 }}>
          Welcome{firm ? `, ${firm}` : ""}
        </div>
        <div style={{ fontSize: 13, color: C.muted, marginBottom: 24 }}>
          {data?.periodLabel ? `${data.periodLabel} · ` : ""}as of {data?.asOf || "today"}
        </div>

        {loading && <div style={{ color: C.muted }}>Loading…</div>}
        {!loading && error && (
          <div style={{ color: C.red, background: C.statusRed, border: `1px solid ${C.red}`, borderRadius: 8, padding: 14 }}>
            {error}
          </div>
        )}
        {!loading && !error && data && <PortalBody data={data} />}
      </div>
    </div>
  );
}

function PortalBody({ data }) {
  const h = data.hours || {};
  const q = data.openQuestions || {};
  const dl = data.delays || {};
  const pct = h.committedForPeriod ? Math.round((h.actual / h.committedForPeriod) * 100) : null;
  return (
    <>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(230px, 1fr))", gap: 16, marginBottom: 24 }}>
        <Tile
          title="Tasks in queue"
          value={data.tasksInQueue?.available ? data.tasksInQueue.count : "—"}
          sub={data.tasksInQueue?.available ? "being worked on" : "Coming soon"}
          color={C.blue}
        />
        <Tile
          title="Open questions"
          value={q.available === false ? "—" : q.count ?? 0}
          sub={q.count ? `oldest waiting ${q.oldestDays} day${q.oldestDays === 1 ? "" : "s"}` : "nothing waiting on you"}
          color={q.oldestDays >= 8 ? C.red : q.count ? C.yellow : C.green}
        />
        <Tile
          title="Delays"
          value={dl.available === false ? "—" : dl.open ?? 0}
          sub={dl.open ? `oldest ${dl.oldestDays} day${dl.oldestDays === 1 ? "" : "s"}` : "no delays"}
          color={dl.open ? C.orange : C.green}
        />
        <Tile
          title={data.period === "weekly" ? "Hours this week" : "Monthly hours"}
          value={`${fmt(h.actual)} / ${fmt(h.committedForPeriod)}`}
          sub={pct === null ? "no commitment set" : `${pct}% of committed hours`}
          color={C.teal}
        />
      </div>

      <Card title="Progress vs commitment">
        {(data.progress || []).length === 0 ? (
          <div style={{ color: C.muted, fontSize: 13 }}>No hours recorded yet for this period.</div>
        ) : (
          <div style={{ width: "100%", height: 300 }}>
            <ResponsiveContainer>
              <LineChart data={data.progress} margin={{ top: 10, right: 20, left: 0, bottom: 0 }}>
                <CartesianGrid stroke={C.border} strokeDasharray="3 3" />
                <XAxis dataKey="date" tick={{ fill: C.muted, fontSize: 11 }} tickFormatter={(d) => d.slice(5)} />
                <YAxis tick={{ fill: C.muted, fontSize: 11 }} />
                <Tooltip contentStyle={{ background: C.elevated, border: `1px solid ${C.border}`, color: C.pri }} />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Line type="monotone" dataKey="committed" name="Committed (pro-rated)" stroke={C.muted} strokeDasharray="6 4" dot={false} />
                <Line type="monotone" dataKey="actual" name="Hours worked" stroke={C.teal} strokeWidth={2} dot={false} connectNulls={false} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
      </Card>

      <Card title={`Open questions${q.count ? ` (${q.count})` : ""}`}>
        {!q.items?.length ? (
          <div style={{ color: C.muted, fontSize: 13 }}>
            {q.available === false ? "Not available right now." : "No open questions. Thank you!"}
          </div>
        ) : (
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
            <thead>
              <tr style={{ color: C.muted, textAlign: "left" }}>
                <th style={th}>Question</th><th style={th}>Asked on</th><th style={th}>Waiting</th><th style={th}>Status</th>
              </tr>
            </thead>
            <tbody>
              {q.items.map((it, i) => (
                <tr key={i} style={{ borderTop: `1px solid ${C.border}` }}>
                  <td style={{ ...td, whiteSpace: "pre-wrap" }}>{it.question}</td>
                  <td style={td}>{it.postedOn || "—"}</td>
                  <td style={{ ...td, color: it.daysPending >= 8 ? C.red : it.daysPending >= 3 ? C.yellow : C.sec }}>
                    {typeof it.daysPending === "number" ? `${it.daysPending} day${it.daysPending === 1 ? "" : "s"}` : "—"}
                  </td>
                  <td style={td}>{it.status === "in_progress" ? "In progress" : "Open"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </>
  );
}

function Tile({ title, value, sub, color }) {
  return (
    <div style={{ background: C.card, border: `1px solid ${C.border}`, borderRadius: 12, padding: 18, borderTop: `3px solid ${color}` }}>
      <div style={{ fontSize: 12, color: C.muted, textTransform: "uppercase", letterSpacing: 0.6 }}>{title}</div>
      <div style={{ fontSize: 28, fontWeight: 700, margin: "8px 0 4px" }}>{value}</div>
      <div style={{ fontSize: 12, color: C.sec }}>{sub}</div>
    </div>
  );
}

function Card({ title, children }) {
  return (
    <div style={{ background: C.card, border: `1px solid ${C.border}`, borderRadius: 12, padding: 20, marginBottom: 20 }}>
      <div style={{ fontSize: 15, fontWeight: 700, marginBottom: 14 }}>{title}</div>
      {children}
    </div>
  );
}

const th = { padding: "8px 10px", fontWeight: 600 };
const td = { padding: "10px", verticalAlign: "top", color: C.sec };
const fmt = (n) => (typeof n === "number" ? (Math.round(n * 10) / 10).toString() : "—");
function btn(border) {
  return {
    background: "transparent", border: `1px solid ${border}`, color: C.pri, borderRadius: 8,
    padding: "7px 12px", cursor: "pointer", fontSize: 12, fontWeight: 600,
  };
}
