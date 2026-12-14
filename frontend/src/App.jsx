import { useCallback, useEffect, useState } from "react";
import Home from "./pages/Home";
import TeamDashboard from "./pages/TeamDashboard";
import ClientDashboard from "./pages/ClientDashboard";
import EmployeeProfile from "./pages/EmployeeProfile";
import ClientDepartureAnalysisPage from "./pages/ClientDepartureAnalysisPage";
import WhaleSOPsPage from "./pages/WhaleSOPsPage";
import LoginPage from "./pages/LoginPage";
import ClientPortal from "./pages/ClientPortal";
import ChangePasswordPage from "./pages/ChangePasswordPage";
import Chatbot from "./components/Chatbot";
import RosterBanner from "./components/RosterBanner";
import { API_BASE, getToken, clearToken } from "./config";
import { readViewFromUrl, syncUrlToView } from "./urlState";

export default function App() {
  // Seeded from ?view=&team=&client=&period= so a shared link opens that
  // screen directly. Unknown or missing params fall back to the home page.
  const [view, setView] = useState(() => readViewFromUrl());
  const [richContext, setRichContext] = useState("");

  // null = checking, true = authed, false = needs login
  //
  // In dev we start at "checking" even with no token, so /api/auth/verify runs
  // and a local backend with auth disabled (AUTH_DISABLED in main.py) can let
  // us straight in. Without this the app deadlocks against such a backend: no
  // token means the login screen renders, and /api/auth/login answers 503
  // auth_disabled, so no token can ever be obtained.
  //
  // import.meta.env.DEV is replaced with the literal `false` by `vite build`,
  // so in production this is dead code and the password gate below is
  // untouched — a misconfigured prod server still shows the login screen.
  const [currentUser, setCurrentUser] = useState(null);
  const [authed, setAuthed] = useState(
    getToken() || import.meta.env.DEV ? null : false
  );

  useEffect(() => {
    if (authed !== null) return;
    const token = getToken();
    // In dev, ask the server even with no token — an auth-disabled local
    // backend answers {valid:true} and we skip the pointless login screen.
    // In production a missing token still goes straight to LoginPage.
    if (!token && !import.meta.env.DEV) {
      setAuthed(false);
      return;
    }
    // Strictly: only treat the user as authed if the server returns valid: true.
    // We deliberately do NOT honor d.authDisabled — that would let a misconfigured
    // server bypass the password gate entirely.
    fetch(`${API_BASE}/api/auth/me`, {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        // /api/auth/me returns the identity AND what this role may reach, so a
        // single call replaces the old boolean verify. Non-admins get exactly
        // one team here and the guard below pins them to it.
        if (d && !d.error) {
          setCurrentUser(d);
          setAuthed(true);
        } else {
          clearToken();
          setAuthed(false);
        }
      })
      .catch(() => {
        clearToken();
        setAuthed(false);
      });
  }, [authed]);

  // Keep the address bar in step with the current screen. replaceState, not
  // pushState: a click should update the shareable URL, not stack up history
  // entries the Back button has to walk through.
  useEffect(() => {
    syncUrlToView(view);
  }, [view]);

  // Remember the period a dashboard is showing so it survives a copy-paste of
  // the URL. Only stores it — the page still owns its own period state.
  // Stable identity so the dashboards' effect doesn't re-fire every render.
  const handlePeriodChange = useCallback((period) => {
    setView((current) =>
      current.period === period ? current : { ...current, period }
    );
  }, []);

  // ── Team lock ────────────────────────────────────────────────────
  // Non-admins may only ever see their own team. Enforced server-side too
  // (require_auth + access_control.classify_path); this is the UI half so they
  // land in the right place and never see a dead end.
  const lockedTeam = currentUser && currentUser.role !== "admin" ? currentUser.team : null;

  useEffect(() => {
    if (!lockedTeam) return;
    // A shared link or a stale URL pointing at another team, or the team grid
    // on home, both resolve to their own team dashboard.
    if (view.page === "home") {
      setView({ page: "team", teamId: lockedTeam, teamName: lockedTeam.replace("team_", "Team ").toUpperCase() });
    } else if (view.page === "team" && view.teamId !== lockedTeam) {
      setView({ page: "team", teamId: lockedTeam, teamName: lockedTeam.replace("team_", "Team ").toUpperCase() });
    }
  }, [lockedTeam, view.page, view.teamId]);

  if (authed === null) {
    // Brief loading state while verifying the token
    return null;
  }
  if (authed === false) {
    // Re-check with /api/auth/me so currentUser (role, team, client) is known.
    return <LoginPage onLogin={() => setAuthed(null)} />;
  }

  // ── Client accounts ──────────────────────────────────────────────
  // A client sees only the portal: no team pages, no chatbot, no roster
  // banner. The server enforces the same (require_auth confines client
  // sessions to /api/portal/*); this keeps the UI from offering dead ends.
  if (currentUser?.role === "client") {
    if (currentUser.must_change_password) {
      return (
        <ChangePasswordPage
          user={currentUser}
          onDone={(u) => setCurrentUser({ ...currentUser, ...u, must_change_password: false })}
        />
      );
    }
    if (view.page !== "client_portal") {
      setView({ page: "client_portal" });
      return null;
    }
    return <ClientPortal />;
  }

  const isAdmin = currentUser?.role === "admin";
  if (view.page === "client_portal" || (view.page === "view_as" && !isAdmin)) {
    setView({ page: "home" });
    return null;
  }
  // Admin "View as Client": the client's exact view, admin session unchanged.
  if (view.page === "view_as") {
    return (
      <ClientPortal
        viewAsCode={view.clientCode}
        onExit={() => { setRichContext(""); setView({ page: "home" }); }}
      />
    );
  }

  const basicContext = (() => {
    if (view.page === "client")              return `Viewing client: ${view.clientName}`;
    if (view.page === "employee")            return `Viewing employee: ${view.employeeName} (${view.teamName})`;
    if (view.page === "team")                return `Viewing team: ${view.teamName}`;
    if (view.page === "departure_analysis")  return `Viewing departure analysis: ${view.clientSlug}`;
    if (view.page === "whale_sops")          return "Viewing Whale SOPs library";
    return "Viewing MoneyPenny Dashboard home screen";
  })();

  const context = richContext || basicContext;

  // Tells the chat endpoint which entity is on screen so it can pull and
  // format real per-row timesheet entries (with date + billable flag) into
  // the prompt. Without this hint the chatbot only sees aggregated context.
  const viewHint = (() => {
    if (view.page === "employee") {
      return { teamId: view.teamId, employeeName: view.employeeName, period: "monthly" };
    }
    if (view.page === "team") {
      return { teamId: view.teamId, period: "monthly" };
    }
    if (view.page === "client") {
      return { clientName: view.clientName, period: "monthly" };
    }
    return null;
  })();

  // Helper passed to TeamDashboard to drill into an individual employee
  const handleSelectEmployee = ({ teamId, employeeName, teamName }) => {
    setRichContext("");
    setView({ page: "employee", teamId, employeeName, teamName, fromTeamId: teamId });
  };

  if (lockedTeam && view.page === "team" && view.teamId !== lockedTeam) {
    return null; // redirecting via the effect above
  }

  // Each branch yields just the page; the shared chrome (roster banner +
  // chatbot) is mounted once in the single return below, so the banner's poll
  // doesn't restart on every navigation.
  const page = (() => {
  if (view.page === "employee") {
    return (
      <>
        <EmployeeProfile
          teamId={view.teamId}
          teamName={view.teamName}
          employeeName={view.employeeName}
          onSwitchEmployee={(name) => {
            setRichContext("");
            setView({ page: "employee", teamId: view.teamId, employeeName: name, teamName: view.teamName, fromTeamId: view.fromTeamId });
          }}
          onBack={() => {
            setRichContext("");
            // Return to the team dashboard we came from (if known), else home.
            if (view.fromTeamId) {
              setView({ page: "team", teamId: view.fromTeamId, teamName: view.teamName });
            } else {
              setView({ page: "home" });
            }
          }}
          onContextUpdate={setRichContext}
        />
      </>
    );
  }

  if (view.page === "team") {
    return (
      <>
        <TeamDashboard
          teamId={view.teamId}
          teamName={view.teamName}
          initialPeriod={view.period}
          onPeriodChange={handlePeriodChange}
          onBack={() => { setRichContext(""); setView({ page: "home" }); }}
          onContextUpdate={setRichContext}
          onSelectEmployee={handleSelectEmployee}
        />
      </>
    );
  }

  if (view.page === "client") {
    return (
      <>
        <ClientDashboard
          clientName={view.clientName}
          initialPeriod={view.period}
          onPeriodChange={handlePeriodChange}
          onBack={() => { setRichContext(""); setView({ page: "home" }); }}
          onContextUpdate={setRichContext}
          onOpenDepartureAnalysis={(slug) => setView({ page: "departure_analysis", clientSlug: slug, fromClientName: view.clientName })}
        />
      </>
    );
  }

  if (view.page === "departure_analysis") {
    return (
      <>
        <ClientDepartureAnalysisPage
          clientSlug={view.clientSlug}
          onBack={() => {
            setRichContext("");
            if (view.fromClientName) {
              setView({ page: "client", clientName: view.fromClientName });
            } else {
              setView({ page: "home" });
            }
          }}
        />
      </>
    );
  }

  if (view.page === "whale_sops") {
    return (
      <>
        <WhaleSOPsPage onBack={() => setView({ page: "home" })} />
      </>
    );
  }

  return (
    <>
      <Home
        onSelectTeam={(team) => {
          setRichContext("");
          setView({ page: "team", teamId: team.id, teamName: team.name });
        }}
        onSelectClient={(client) => {
          setRichContext("");
          setView({ page: "client", clientName: client.name });
        }}
        onOpenWhale={() => setView({ page: "whale_sops" })}
        onViewAsClient={isAdmin ? (code) => setView({ page: "view_as", clientCode: code }) : undefined}
      />
    </>
  );
  })();

  return (
    <>
      <RosterBanner />
      {page}
      <Chatbot context={context} viewHint={viewHint} />
    </>
  );
}
