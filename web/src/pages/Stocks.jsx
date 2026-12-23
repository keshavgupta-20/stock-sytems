import { useEffect, useLayoutEffect, useMemo } from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { Badge, Card, ErrorBox, Growth, Loading, StageBadge } from "../components/ui";
import { useApp, useApi } from "../context";
import { num } from "../format";

const PAGE = 100;
const STATUS = {
  all: ["All", () => true],
  classified: ["Classified", (r) => r.businesses > 0],
  unclassified: ["Not classified yet", (r) => r.businesses === 0],
  hold: ["On hold", (r) => r.on_hold],
  waiting: ["Waiting", (r) => r.stage_new === "waiting" || r.stage_old === "waiting"],
  watch: ["Watchlist", (r) => r.watchlist],
  growing: ["Growing", (r) => r.growth_pct > 0],
  shrinking: ["Shrinking", (r) => r.growth_pct < 0],
};

const SORT_KEYS = new Set(["symbol", "name", "primary_path", "revenue_old", "revenue_new", "growth_pct", "businesses", "stage_new", "stage_old"]);
const DEFAULT_SORT = { key: "revenue_new", dir: -1 };
const scrollKey = (loc) => `scroll:${loc.pathname}${loc.search}`;

function Th({ k, sort, onSort, numeric, children }) {
  return (
    <th className={`sortable ${numeric ? "num" : ""}`} onClick={() => onSort(k, numeric)}>
      {children}{sort.key === k ? (sort.dir > 0 ? " ▲" : " ▼") : ""}
    </th>
  );
}

// All sectors a company has a business in (primary first); old API rows have only `sector`.
const sectorsOf = (r) => r.sectors || (r.sector ? [r.sector] : []);

// Every stock in one list, whatever its sector. Filters, sort and page live in the URL, so
// opening a stock and going back returns to the same page (B4).
export default function Stocks() {
  const { older, newer } = useApp();
  const navigate = useNavigate();
  const location = useLocation();
  const [params, setParams] = useSearchParams();
  const { data, error, loading } = useApi("/api/stocks");
  const q = params.get("q") || "";
  const sector = params.get("sector") || "";
  const status = STATUS[params.get("status")] ? params.get("status") : "all";
  const sort = SORT_KEYS.has(params.get("sort"))
    ? { key: params.get("sort"), dir: params.get("dir") === "asc" ? 1 : -1 } : DEFAULT_SORT;
  const askedPage = Math.max(1, parseInt(params.get("page"), 10) || 1);
  // a filter change: replace the history entry and go back to page 1
  const set = (k, v) => { const p = new URLSearchParams(params); v ? p.set(k, v) : p.delete(k); p.delete("page"); setParams(p, { replace: true }); };
  // a page change: a new history entry, so the browser Back button steps through pages
  const setPage = (n) => { const p = new URLSearchParams(params); n > 1 ? p.set("page", String(n)) : p.delete("page"); setParams(p); window.scrollTo(0, 0); };
  const onSort = (k, numeric) => {
    const dir = sort.key === k ? -sort.dir : numeric ? -1 : 1;
    const p = new URLSearchParams(params);
    if (k === DEFAULT_SORT.key && dir === DEFAULT_SORT.dir) { p.delete("sort"); p.delete("dir"); }
    else { p.set("sort", k); p.set("dir", dir > 0 ? "asc" : "desc"); }
    p.delete("page");
    setParams(p, { replace: true });
  };
  const open = (id) => {
    sessionStorage.setItem(scrollKey(location), String(window.scrollY));
    navigate(`/company/${id}`, { state: { back: location.pathname + location.search } });
  };

  const sectors = useMemo(() => {
    const m = new Map();
    // a company counts in every sector it has a business in, not only its primary one
    for (const r of data?.rows || []) for (const s of sectorsOf(r)) m.set(s, (m.get(s) || 0) + 1);
    return [...m.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  }, [data]);

  const rows = useMemo(() => {
    const s = q.trim().toLowerCase();
    const list = (data?.rows || []).filter((r) =>
      (!s || r.symbol.toLowerCase().includes(s) || r.name.toLowerCase().includes(s)
        || [r.primary_path, ...(r.paths || []).map((p) => p.path)].some((p) => (p || "").toLowerCase().includes(s)))
      && (!sector || (sector === "—" ? sectorsOf(r).length === 0 : sectorsOf(r).includes(sector)))
      && STATUS[status][1](r));
    const v = (r) => r[sort.key];
    return list.sort((a, b) => {
      const x = v(a), y = v(b);
      if (x == null && y == null) return a.symbol.localeCompare(b.symbol);
      if (x == null) return 1;
      if (y == null) return -1;
      return (typeof x === "string" ? x.localeCompare(y) : x - y) * sort.dir;
    });
  }, [data, q, sector, status, sort.key, sort.dir]);

  const counts = useMemo(() => {
    const out = {};
    for (const [k, [, fn]] of Object.entries(STATUS)) out[k] = (data?.rows || []).filter(fn).length;
    return out;
  }, [data]);

  const pages = Math.max(1, Math.ceil(rows.length / PAGE));
  const page = Math.min(askedPage, pages);
  // a page number past the end (fewer rows now): show the last page and fix the URL
  useEffect(() => {
    if (data && !loading && askedPage !== page) setPage(page);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, loading, askedPage, page]);
  // back from a stock: restore where the list was scrolled to, once the rows are drawn
  const ready = !!data;
  useLayoutEffect(() => {
    if (!ready) return;
    const key = scrollKey(location);
    const y = sessionStorage.getItem(key);
    if (y != null) { window.scrollTo(0, Number(y)); sessionStorage.removeItem(key); }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, location.key]);

  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  const shown = rows.slice((page - 1) * PAGE, page * PAGE);
  const th = { sort, onSort };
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
        <input className="grow" placeholder="Search symbol, company or sector…" value={q} onChange={(e) => set("q", e.target.value)} />
        <select value={sector} onChange={(e) => set("sector", e.target.value)}>
          <option value="">All sectors</option>
          {sectors.map(([s, n]) => <option key={s} value={s}>{s} ({n})</option>)}
          <option value="—">No sector yet</option>
        </select>
      </div>
      <div className="chips">
        {Object.entries(STATUS).map(([k, [label]]) => (
          <button key={k} className={`chip ${status === k ? "active" : ""}`} onClick={() => set("status", k === "all" ? "" : k)}>
            {label} <span className="muted">{counts[k]}</span>
          </button>
        ))}
      </div>
      <Card>
        <table className="table compact hover">
          <thead><tr>
            <Th k="symbol" {...th}>Symbol</Th><Th k="name" {...th}>Company</Th><Th k="primary_path" {...th}>Sectors (primary first)</Th>
            <Th k="revenue_old" numeric {...th}>Rev {older}</Th><Th k="revenue_new" numeric {...th}>Rev {newer}</Th><Th k="growth_pct" numeric {...th}>Growth</Th>
            <Th k="businesses" numeric {...th}>Businesses</Th><Th k="stage_new" {...th}>{newer}</Th><Th k="stage_old" {...th}>{older}</Th>
          </tr></thead>
          <tbody>
            {shown.map((r) => (
              <tr key={r.company_id} onClick={() => open(r.company_id)} className={r.on_hold ? "row-fail" : ""}>
                <td><Link to={`/company/${r.company_id}`} state={{ back: location.pathname + location.search }}
                  onClick={(e) => { e.stopPropagation(); sessionStorage.setItem(scrollKey(location), String(window.scrollY)); }}><strong>{r.symbol}</strong></Link>
                  {r.watchlist && <span title="on watchlist"> ★</span>}{r.on_hold && <> <Badge color="red">hold</Badge></>}</td>
                <td className="small">{r.name}</td>
                <td className="small">{r.primary_node_id ? <Link to={`/tree?node=${r.primary_node_id}`} onClick={(e) => e.stopPropagation()}>{r.primary_path}</Link> : <span className="muted">—</span>}
                  {(r.paths || []).filter((p) => p.node_id !== r.primary_node_id).map((p) => (
                    <div key={p.node_id} className="muted"><Link to={`/tree?node=${p.node_id}`} onClick={(e) => e.stopPropagation()} title={`${p.share}% of revenue`}>+ {p.path}</Link></div>
                  ))}</td>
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
