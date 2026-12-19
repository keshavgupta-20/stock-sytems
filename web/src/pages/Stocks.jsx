import { useMemo, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Badge, Card, ErrorBox, Growth, Loading, StageBadge } from "../components/ui";
import { useApp, useData } from "../context";
import { num } from "../format";

const PAGE = 100;
const STATUS = {
  all: ["All", () => true],
  classified: ["Classified", (r) => r.businesses > 0],
  unclassified: ["Not classified yet", (r) => r.businesses === 0],
  hold: ["On hold", (r) => r.on_hold],
  watch: ["Watchlist", (r) => r.watchlist],
  growing: ["Growing", (r) => r.growth_pct > 0],
  shrinking: ["Shrinking", (r) => r.growth_pct < 0],
};

// Every stock in one list, whatever its sector.
export default function Stocks() {
  const { older, newer } = useApp();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const { data, error, loading } = useData(() => api("/api/stocks"), []);
  const q = params.get("q") || "";
  const sector = params.get("sector") || "";
  const status = params.get("status") || "all";
  const [sort, setSort] = useState({ key: "revenue_new", dir: -1 });
  const [page, setPage] = useState(1);
  const set = (k, v) => { const p = new URLSearchParams(params); v ? p.set(k, v) : p.delete(k); setParams(p, { replace: true }); setPage(1); };

  const sectors = useMemo(() => {
    const m = new Map();
    for (const r of data?.rows || []) if (r.sector) m.set(r.sector, (m.get(r.sector) || 0) + 1);
    return [...m.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  }, [data]);

  const rows = useMemo(() => {
    const s = q.trim().toLowerCase();
    const list = (data?.rows || []).filter((r) =>
      (!s || r.symbol.toLowerCase().includes(s) || r.name.toLowerCase().includes(s) || (r.primary_path || "").toLowerCase().includes(s))
      && (!sector || (sector === "—" ? !r.sector : r.sector === sector))
      && STATUS[status][1](r));
    const v = (r) => r[sort.key];
    return list.sort((a, b) => {
      const x = v(a), y = v(b);
      if (x == null && y == null) return a.symbol.localeCompare(b.symbol);
      if (x == null) return 1;
      if (y == null) return -1;
      return (typeof x === "string" ? x.localeCompare(y) : x - y) * sort.dir;
    });
  }, [data, q, sector, status, sort]);

  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  const pages = Math.max(1, Math.ceil(rows.length / PAGE));
  const shown = rows.slice((page - 1) * PAGE, page * PAGE);
  const Th = ({ k, children, numeric }) => (
    <th className={`sortable ${numeric ? "num" : ""}`} onClick={() => setSort((s) => ({ key: k, dir: s.key === k ? -s.dir : numeric ? -1 : 1 }))}>
      {children}{sort.key === k ? (sort.dir > 0 ? " ▲" : " ▼") : ""}
    </th>
  );
  const csv = () => {
    const head = `symbol,name,sector,primary_path,revenue_${older}_cr,revenue_${newer}_cr,growth_pct,businesses,stage_${newer},stage_${older},on_hold`;
    const esc = (v) => (v == null ? "" : /[",]/.test(String(v)) ? `"${String(v).replaceAll('"', '""')}"` : v);
    const lines = rows.map((r) => [r.symbol, r.name, r.sector, r.primary_path, r.revenue_old, r.revenue_new, r.growth_pct, r.businesses, r.stage_new, r.stage_old, r.on_hold].map(esc).join(","));
    const url = URL.createObjectURL(new Blob([[head, ...lines].join("\n")], { type: "text/csv" }));
    Object.assign(document.createElement("a"), { href: url, download: "all_stocks.csv" }).click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="stack">
      <div className="row between">
        <h2>All stocks <span className="muted thin">({rows.length.toLocaleString()} of {data.rows.length.toLocaleString()})</span></h2>
        <button onClick={csv}>⬇ CSV</button>
      </div>
      <div className="row gap wrap">
        <input className="grow" placeholder="Search symbol, company or sector…" value={q} onChange={(e) => set("q", e.target.value)} autoFocus />
        <select value={sector} onChange={(e) => set("sector", e.target.value)}>
          <option value="">All sectors</option>
          {sectors.map(([s, n]) => <option key={s} value={s}>{s} ({n})</option>)}
          <option value="—">No sector yet</option>
        </select>
      </div>
      <div className="chips">
        {Object.entries(STATUS).map(([k, [label, fn]]) => (
          <button key={k} className={`chip ${status === k ? "active" : ""}`} onClick={() => set("status", k === "all" ? "" : k)}>
            {label} <span className="muted">{(data.rows || []).filter(fn).length}</span>
          </button>
        ))}
      </div>
      <Card>
        <table className="table compact hover">
          <thead><tr>
            <Th k="symbol">Symbol</Th><Th k="name">Company</Th><Th k="primary_path">Primary sector</Th>
            <Th k="revenue_old" numeric>Rev {older}</Th><Th k="revenue_new" numeric>Rev {newer}</Th><Th k="growth_pct" numeric>Growth</Th>
            <Th k="businesses" numeric>Businesses</Th><Th k="stage_new">{newer}</Th><Th k="stage_old">{older}</Th>
          </tr></thead>
          <tbody>
            {shown.map((r) => (
              <tr key={r.company_id} onClick={() => navigate(`/company/${r.company_id}`)} className={r.on_hold ? "row-fail" : ""}>
                <td><Link to={`/company/${r.company_id}`} onClick={(e) => e.stopPropagation()}><strong>{r.symbol}</strong></Link>
                  {r.watchlist && <span title="on watchlist"> ★</span>}{r.on_hold && <> <Badge color="red">hold</Badge></>}</td>
                <td className="small">{r.name}</td>
                <td className="small">{r.primary_node_id ? <Link to={`/tree?node=${r.primary_node_id}`} onClick={(e) => e.stopPropagation()}>{r.primary_path}</Link> : <span className="muted">—</span>}</td>
                <td className="num muted">{num(r.revenue_old)}</td>
                <td className="num">{num(r.revenue_new)}</td>
                <td className="num"><Growth v={r.growth_pct} /></td>
                <td className="num">{r.businesses || "—"}</td>
                <td>{r.stage_new ? <StageBadge stage={r.stage_new} /> : <span className="muted small">—</span>}</td>
                <td>{r.stage_old ? <StageBadge stage={r.stage_old} /> : <span className="muted small">—</span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {rows.length === 0 && <div className="muted pad">No stock matches.</div>}
        {pages > 1 && (
          <div className="row gap pad">
            <button disabled={page <= 1} onClick={() => setPage(page - 1)}>‹ Prev</button>
            <span className="small">Page {page} of {pages}</span>
            <button disabled={page >= pages} onClick={() => setPage(page + 1)}>Next ›</button>
          </div>
        )}
      </Card>
      <div className="small muted">Revenue = total revenue from operations, ₹ Cr. Growth compares both years from the same report where possible.</div>
    </div>
  );
}
