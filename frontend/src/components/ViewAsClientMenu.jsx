import { useEffect, useMemo, useRef, useState } from "react";
import { C, authFetch } from "../config";

/** Admin-only "View as Client ▼" picker: lists clients by name + code. */
export default function ViewAsClientMenu({ onSelect }) {
  const [open, setOpen] = useState(false);
  const [clients, setClients] = useState(null);
  const [q, setQ] = useState("");
  const ref = useRef(null);

  useEffect(() => {
    if (!open || clients) return;
    authFetch("/api/admin/view-as")
      .then((r) => (r.ok ? r.json() : { clients: [] }))
      .then((d) => setClients(d.clients || []))
      .catch(() => setClients([]));
  }, [open, clients]);

  useEffect(() => {
    if (!open) return;
    const close = (e) => { if (ref.current && !ref.current.contains(e.target)) setOpen(false); };
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [open]);

  const list = useMemo(() => {
    const s = q.trim().toLowerCase();
    return (clients || []).filter((c) => !s || c.name.toLowerCase().includes(s) || c.code.toLowerCase().includes(s));
  }, [clients, q]);

  return (
    <div ref={ref} style={{ position: "relative" }}>
      <button
        onClick={() => setOpen((o) => !o)}
        style={{
          background: "transparent", border: `1px solid ${C.border}`, color: C.sec, borderRadius: 8,
          padding: "8px 14px", cursor: "pointer", fontSize: 12, fontWeight: 600,
        }}
      >
        👁 View as Client ▾
      </button>
      {open && (
        <div style={{
          position: "absolute", right: 0, top: "110%", zIndex: 50, width: 320, maxHeight: 420,
          overflow: "auto", background: C.elevated, border: `1px solid ${C.borderStrong}`, borderRadius: 10,
          padding: 8, boxShadow: "0 12px 30px rgba(0,0,0,0.5)",
        }}>
          <input
            autoFocus placeholder="Search name or code…" value={q} onChange={(e) => setQ(e.target.value)}
            style={{
              width: "100%", boxSizing: "border-box", padding: "8px 10px", borderRadius: 6,
              border: `1px solid ${C.border}`, background: C.surface, color: C.pri, fontSize: 13, marginBottom: 6,
            }}
          />
          {clients === null && <div style={{ color: C.muted, fontSize: 12, padding: 8 }}>Loading…</div>}
          {clients && list.length === 0 && <div style={{ color: C.muted, fontSize: 12, padding: 8 }}>No clients.</div>}
          {list.map((c) => (
            <button
              key={c.code}
              onClick={() => { setOpen(false); onSelect(c.code); }}
              style={{
                display: "flex", width: "100%", gap: 10, alignItems: "center", textAlign: "left",
                background: "transparent", border: "none", color: C.pri, padding: "8px 10px",
                borderRadius: 6, cursor: "pointer", fontSize: 13,
              }}
              onMouseEnter={(e) => { e.currentTarget.style.background = C.overlay; }}
              onMouseLeave={(e) => { e.currentTarget.style.background = "transparent"; }}
            >
              <span style={{ fontWeight: 700, color: C.accent, minWidth: 42 }}>{c.code}</span>
              <span style={{ flex: 1 }}>{c.name.replace(/^[A-Z0-9]{2,6}\s*-\s*/, "")}</span>
              <span style={{ color: C.muted, fontSize: 11 }}>{c.teamLabel}</span>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
