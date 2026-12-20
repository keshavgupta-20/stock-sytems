import { useMemo, useState } from "react";
import { Link, NavLink, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { api } from "./api";
import ErrorBoundary from "./components/ErrorBoundary";
import { useApp, useApi } from "./context";
import { datetime } from "./format";
import Approvals, { HoldsPage } from "./pages/Approvals";
import Company, { CompanyBySymbol } from "./pages/Company";
import Dashboard from "./pages/Dashboard";
import Jobs from "./pages/Jobs";
import Pipeline from "./pages/Pipeline";
import SectorTree from "./pages/SectorTree";
import Stocks from "./pages/Stocks";
import Waiting from "./pages/Waiting";
import Watchlist from "./pages/Watchlist";

function Search() {
  // loaded once: actions do not reload it (S4)
  const { data } = useApi("/api/companies", { global: false });
  const [q, setQ] = useState("");
  const [focus, setFocus] = useState(false);
  const navigate = useNavigate();
  const hits = useMemo(() => {
    if (!q || !data) return [];
    const s = q.toLowerCase();
    const starts = data.filter((c) => c.symbol.toLowerCase().startsWith(s));
    const rest = data.filter((c) => !c.symbol.toLowerCase().startsWith(s) && (c.symbol + " " + c.name).toLowerCase().includes(s));
    return [...starts, ...rest].slice(0, 12);
  }, [q, data]);
  const go = (c) => { setQ(""); navigate(`/company/${c.id}`); };
  return (
    <div className="search">
      <input placeholder="Search stock…" value={q} onChange={(e) => setQ(e.target.value)}
        onFocus={() => setFocus(true)} onBlur={() => setTimeout(() => setFocus(false), 150)}
        onKeyDown={(e) => { if (e.key === "Enter" && hits[0]) go(hits[0]); }} />
      {focus && hits.length > 0 && (
        <div className="search-results">
          {hits.map((c) => (
            <button key={c.id} onMouseDown={() => go(c)}><strong>{c.symbol}</strong> <span className="muted small">{c.name}</span></button>
          ))}
        </div>
      )}
    </div>
  );
}

function Sidebar() {
  const { meta } = useApp();
  const running = meta?.running_jobs || [];
  const nav = [
    ["/", "Dashboard"], ["/tree", "Sector tree"], ["/stocks", "All stocks"],
    ["/holds", "Holds & uploads", meta?.open_holds ? `${meta.open_holds}` : null],
    ["/waiting", `Waiting (${meta?.waiting ?? "…"})`, meta?.waiting_overdue ? `${meta.waiting_overdue} overdue` : null],
    ["/approvals", `Approval queue (${meta?.pending_proposals ?? "…"})`],
    ["/pipeline", "Pipeline"], ["/jobs", "Downloads & jobs"], ["/watchlist", "Watchlist"],
  ];
  return (
    <aside className="sidebar">
      <Link to="/" className="brand">Stock Sectors</Link>
      <Search />
      <nav>
        {nav.map(([to, label, extra]) => (
          <NavLink key={to} to={to} end={to === "/"}>{label}{extra && <span className="pill red">{extra}</span>}</NavLink>
        ))}
      </nav>
      {running.length > 0 && (
        <div className="running">
          {running.map((j) => (
            <Link key={j.id} to={`/jobs?job=${j.id}`} className={`running-job ${j.question || j.failed_items.length ? "attn" : ""}`}>
              <span className="dot live" /> {j.title}
              <div className="small">
                {j.progress?.n ? `${j.progress.i}/${j.progress.n} ${j.progress.symbol || ""}` : "starting…"}
                {j.failed_items.length > 0 && ` · ${j.failed_items.length} failed`}
                {j.question && " · needs your answer!"}
              </div>
            </Link>
          ))}
        </div>
      )}
      <div className="foot small muted">
        {meta?.error ? <span className="neg">API not reachable: {meta.error}</span> : meta && (
          <>Database: {meta.db_path}<br />{meta.companies.toLocaleString()} companies<br />Last import: {datetime(meta.last_import)}<br />queue.txt: {meta.queue_lines} lines</>
        )}
      </div>
    </aside>
  );
}

export default function App() {
  const { meta, staleMessage } = useApp();
  const location = useLocation();
  return (
    <div className="layout">
      <Sidebar />
      <main className="main">
        {!meta ? <div className="muted pad">Connecting to the API…</div>
          : meta.error ? <div className="empty">API not reachable, retrying… <div className="small muted">{meta.error}</div></div> : (
          <ErrorBoundary resetKey={location.pathname}>
          {staleMessage && <div className="stale-banner small">Couldn't refresh: {staleMessage}. Showing the last data loaded.</div>}
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/tree" element={<SectorTree />} />
            <Route path="/stocks" element={<Stocks />} />
            <Route path="/company/by-symbol/:symbol" element={<CompanyBySymbol />} />
            <Route path="/company/:id" element={<Company />} />
            <Route path="/approvals" element={<Approvals />} />
            <Route path="/holds" element={<HoldsPage />} />
            <Route path="/pipeline" element={<Pipeline />} />
            <Route path="/jobs" element={<Jobs />} />
            <Route path="/watchlist" element={<Watchlist />} />
            <Route path="/waiting" element={<Waiting />} />
            <Route path="*" element={<div className="empty">Page not found. <Link to="/">Dashboard</Link></div>} />
          </Routes>
          </ErrorBoundary>
        )}
      </main>
    </div>
  );
}
