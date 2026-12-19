import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../api";
import UploadReport from "../components/UploadReport";
import { Card, ConfirmButton, ErrorBox, Loading, StageBadge } from "../components/ui";
import { useApp, useData } from "../context";
import { date, datetime } from "../format";

const PAGE = 50;

export default function Pipeline() {
  const { meta, run } = useApp();
  const navigate = useNavigate();
  const [stages, setStages] = useState([]);
  const [search, setSearch] = useState("");
  const [q, setQ] = useState("");
  const [page, setPage] = useState(1);
  const [sel, setSel] = useState(new Set());
  useEffect(() => { const t = setTimeout(() => { setQ(search); setPage(1); }, 300); return () => clearTimeout(t); }, [search]);
  useEffect(() => setSel(new Set()), [stages, q, page]);
  const { data, error, loading } = useData(
    () => api(`/api/pipeline?stages=${stages.join(",")}&search=${encodeURIComponent(q)}&page=${page}&page_size=${PAGE}`),
    [stages.join(","), q, page]);
  const key = (r) => `${r.company_id}|${r.fy}`;

  const rows = data?.rows || [];
  const chosen = rows.filter((r) => sel.has(key(r)));
  const ids = chosen.map((r) => r.company_id);
  const items = chosen.map((r) => ({ company_id: r.company_id, fy: r.fy }));
  // one job per year that has selected rows
  const perYear = (fn) => [...new Set(chosen.map((r) => r.fy))].forEach((fy) => fn(fy, chosen.filter((r) => r.fy === fy).map((r) => r.symbol)));
  const pages = Math.max(1, Math.ceil((data?.total || 0) / PAGE));
  const job = async (path, body) => { const j = await run(() => api(path, { method: "POST", body }), "Started"); if (j?.id) navigate(`/jobs?job=${j.id}`); };

  return (
    <div className="stack">
      <h2>Pipeline</h2>
      <NeedsInput />
      <div className="row gap wrap">
        <div className="chips">
          {(meta?.stages || []).map((s) => (
            <button key={s} className={`chip ${stages.includes(s) ? "active" : ""}`}
              onClick={() => { setStages((cur) => (cur.includes(s) ? cur.filter((x) => x !== s) : [...cur, s])); setPage(1); }}>
              {s} {data?.counts?.[s] != null && <span className="muted">{data.counts[s]}</span>}
            </button>
          ))}
        </div>
        <input placeholder="Search symbol or name" value={search} onChange={(e) => setSearch(e.target.value)} />
      </div>
      <div className="row gap wrap">
        <span className="small muted">{sel.size} selected</span>
        <button disabled={!ids.length} onClick={() => perYear((fy, syms) => job("/api/jobs/extract", { symbols: syms, fy, force: true }))}>Retry extract</button>
        <button disabled={!ids.length} onClick={() => run(() => api("/api/pipeline/requeue", { method: "POST", body: { items } }))}>Re-queue for AI</button>
        <button disabled={!ids.length} onClick={() => perYear((fy, syms) => job("/api/jobs/import", { symbols: syms, fy }))}>Re-import</button>
        <button disabled={!ids.length} onClick={() => job("/api/jobs/fetch", { symbols: [...new Set(chosen.map((r) => r.symbol))], recheck: true })}>Download again</button>
        <ConfirmButton disabled={!ids.length || chosen.some((r) => r.stage !== "imported")} title="Only for imported rows"
          onConfirm={() => run(() => api("/api/pipeline/delete-reports", { method: "POST", body: { items } }))}>Delete report now</ConfirmButton>
      </div>
      {error && <ErrorBox error={error} />}
      {loading && !data ? <Loading /> : (
        <Card>
          <table className="table compact hover">
            <thead><tr>
              <th><input type="checkbox" checked={rows.length > 0 && sel.size === rows.length} onChange={(e) => setSel(e.target.checked ? new Set(rows.map(key)) : new Set())} /></th>
              <th>Symbol</th><th>Company</th><th>FY</th><th>Stage</th><th>Message</th><th>Report</th><th>Updated</th>
            </tr></thead>
            <tbody>
              {rows.map((r) => (
                <tr key={key(r)} className={r.stage === "on_hold" ? "row-fail" : ""}>
                  <td><input type="checkbox" checked={sel.has(key(r))} onChange={() => setSel((s) => { const n = new Set(s); n.has(key(r)) ? n.delete(key(r)) : n.add(key(r)); return n; })} /></td>
                  <td><Link to={`/company/${r.company_id}`}><strong>{r.symbol}</strong></Link></td>
                  <td className="small">{r.company}</td>
                  <td>{r.fy}</td>
                  <td><StageBadge stage={r.stage} /></td>
                  <td className="small clamp" title={r.message || ""}>{r.message || "—"}</td>
                  <td className="small">{r.report_deleted_at ? `deleted ${date(r.report_deleted_at)}` : r.report_path || "—"}</td>
                  <td className="small muted">{datetime(r.updated_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="row gap pad">
            <button disabled={page <= 1} onClick={() => setPage(page - 1)}>‹ Prev</button>
            <span className="small">Page {page} of {pages} · {data?.total ?? 0} rows</span>
            <button disabled={page >= pages} onClick={() => setPage(page + 1)}>Next ›</button>
          </div>
        </Card>
      )}
    </div>
  );
}

function NeedsInput() {
  const { data: rows } = useData(() => api("/api/needs-input"), []);
  const [upload, setUpload] = useState(null);
  const { data: companies } = useData(() => api("/api/companies"), []);
  const [open, setOpen] = useState(false);
  const n = rows?.length || 0;
  return (
    <details className={`card ${n ? "warn-card" : ""}`} open={open || n > 0} onToggle={(e) => setOpen(e.target.open)}>
      <summary><strong>{n ? `⚠ Needs your input (${n})` : "Add a report by hand"}</strong>
        <span className="small muted"> — damaged / failed downloads, reports not on NSE, scanned PDFs, holds</span></summary>
      <div className="stack pad">
        {n > 0 && (
          <table className="table compact">
            <thead><tr><th>Symbol</th><th>Company</th><th>FY</th><th>Problem</th><th /></tr></thead>
            <tbody>{rows.map((r) => (
              <tr key={`${r.symbol}${r.fy}`}>
                <td><Link to={`/company/${r.company_id}?fy=${r.fy}&tab=report`}>{r.symbol}</Link></td><td className="small">{r.name}</td><td>{r.fy}</td>
                <td className="neg small">{r.problem}</td>
                <td><button className="link" onClick={() => setUpload(upload === `${r.symbol} ${r.fy}` ? null : `${r.symbol} ${r.fy}`)}>{upload === `${r.symbol} ${r.fy}` ? "close" : "⬆ Upload PDF"}</button></td>
              </tr>
            ))}</tbody>
          </table>
        )}
        {upload && <div className="card inline-upload"><strong>{upload}</strong><UploadReport symbol={upload.split(" ")[0]} fy={upload.split(" ")[1]} onDone={(r) => r.ok && setUpload(null)} /></div>}
        <div className="small muted">Download the report yourself (company website › Investors › Annual Report, or NSE), then upload it. Every page is checked before it is accepted; the old file is kept as .bak.</div>
        <UploadReport companies={companies || []} />
      </div>
    </details>
  );
}
