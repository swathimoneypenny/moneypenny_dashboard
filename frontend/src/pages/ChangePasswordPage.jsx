import { useState } from "react";
import { C, API_BASE, getToken, setToken, clearToken } from "../config";

const MIN_LEN = 12;

/**
 * Shown to a client account until it replaces the first (admin-issued)
 * password. The server refuses every data request until then.
 */
export default function ChangePasswordPage({ user, onDone }) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(e) {
    e.preventDefault();
    if (next.length < MIN_LEN) return setError(`Use at least ${MIN_LEN} characters.`);
    if (next !== confirm) return setError("The new passwords don't match.");
    setError("");
    setBusy(true);
    try {
      const res = await fetch(`${API_BASE}/api/auth/change-password`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${getToken()}` },
        body: JSON.stringify({ current_password: current, new_password: next }),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok || !d?.token) {
        if (res.status === 401) { clearToken(); window.location.href = "/"; return; }
        setError(d?.message || "Could not change the password.");
        return;
      }
      setToken(d.token);
      onDone(d.user);
    } catch {
      setError("Could not reach the server.");
    } finally {
      setBusy(false);
    }
  }

  const input = {
    width: "100%", padding: "12px 14px", borderRadius: 8, border: `1px solid ${C.border}`,
    background: C.surface, color: C.pri, fontSize: 14, outline: "none", boxSizing: "border-box",
    marginTop: 6, marginBottom: 12,
  };
  return (
    <div style={{ minHeight: "100vh", background: C.bg, display: "flex", alignItems: "center", justifyContent: "center", padding: 24 }}>
      <form onSubmit={submit} style={{ width: "100%", maxWidth: 400, background: C.card, border: `1px solid ${C.border}`, borderRadius: 14, padding: 28 }}>
        <div style={{ fontSize: 19, fontWeight: 700, color: C.pri, marginBottom: 4 }}>Choose your password</div>
        <div style={{ fontSize: 13, color: C.sec, marginBottom: 20 }}>
          {user?.firm_name ? `${user.firm_name}: ` : ""}replace the temporary password you were given.
          At least {MIN_LEN} characters.
        </div>
        <label style={{ fontSize: 12, color: C.muted }}>Temporary password</label>
        <input style={input} type="password" autoComplete="current-password" autoFocus value={current} onChange={(e) => setCurrent(e.target.value)} />
        <label style={{ fontSize: 12, color: C.muted }}>New password</label>
        <input style={input} type="password" autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} />
        <label style={{ fontSize: 12, color: C.muted }}>Confirm new password</label>
        <input style={input} type="password" autoComplete="new-password" value={confirm} onChange={(e) => setConfirm(e.target.value)} />
        <button type="submit" disabled={busy} style={{
          width: "100%", padding: "12px 14px", borderRadius: 8, border: "none", background: "#FF8403",
          color: "#fff", fontSize: 14, fontWeight: 700, cursor: busy ? "default" : "pointer", opacity: busy ? 0.7 : 1,
        }}>{busy ? "Saving…" : "Save and continue"}</button>
        {error && (
          <div style={{ marginTop: 14, fontSize: 12, color: C.red, background: C.statusRed, border: `1px solid ${C.red}`, borderRadius: 8, padding: "10px 12px" }}>
            {error}
          </div>
        )}
      </form>
    </div>
  );
}
