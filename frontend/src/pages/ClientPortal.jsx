import { useMemo } from "react";
import { C, clearToken } from "../config";
import ClientDashboard from "./ClientDashboard";

/**
 * Client-facing dashboard: the TL "Client View" (ClientDashboard) in portal
 * mode, scoped to one client. Data comes from /api/portal/*, which returns
 * allowlisted fields only (no staff names, per-person hours, internal notes or
 * other clients). For a client account the server takes the client from the
 * session; an admin's "View as Client" passes ?as=CODE and every call is
 * audit-logged server-side.
 */
export default function ClientPortal({ viewAsCode = null, onExit = null }) {
  // Stable object: ClientDashboard's fetch callbacks depend on it.
  const portal = useMemo(
    () => viewAsCode
      ? { asCode: viewAsCode, onExit, exitLabel: "← Return to admin view" }
      : { asCode: null, onExit: signOut, exitLabel: "Sign out" },
    [viewAsCode, onExit],
  );

  return (
    <div style={{ minHeight: "100vh", background: C.bg }}>
      {viewAsCode && (
        <div style={{
          background: C.statusYellow, borderBottom: `1px solid ${C.yellow}`, color: C.pri,
          padding: "10px 32px", display: "flex", alignItems: "center", justifyContent: "space-between",
          fontSize: 13, gap: 12, flexWrap: "wrap",
        }}>
          <span>
            <b>Admin preview:</b> viewing as {viewAsCode}. This is exactly what the client sees.
            Your session is still the admin session, and this view is logged.
          </span>
          <button onClick={onExit} style={{
            background: "transparent", border: `1px solid ${C.yellow}`, color: C.pri, borderRadius: 8,
            padding: "7px 12px", cursor: "pointer", fontSize: 12, fontWeight: 600,
          }}>← Return to admin view</button>
        </div>
      )}
      {/* key: switching clients in View as Client starts from a clean slate. */}
      <ClientDashboard key={viewAsCode || "self"} clientName={viewAsCode || ""} portal={portal} />
    </div>
  );
}

function signOut() {
  clearToken();
  window.location.href = "/";
}
