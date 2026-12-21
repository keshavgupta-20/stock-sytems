import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../api";
import { Card, ConfirmButton, Empty, ErrorBox, Growth, Loading } from "../components/ui";
import OcrStatus from "../components/OcrStatus";
import { useApp, useApi } from "../context";
import { datetime, num } from "../format";

export default function Dashboard() {
  const { run, meta, older, newer } = useApp();
  const navigate = useNavigate();
  const { data: d, error, loading } = useApi("/api/dashboard");
  const [queue, setQueue] = useState(null);
  const [preview, setPreview] = useState(null);

  if (loading && !d) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  if (d.metrics.companies === 0) return <Empty hint="python cli.py init-db">No companies yet.</Empty>;
  const m = d.metrics;
  const startJob = async (path, label) => {
    const j = await run(() => api(path, { method: "POST", body: {} }), label);
    if (j?.id) navigate(`/jobs?job=${j.id}`);
  };

  return (
    <div className="stack">
      <div className="row between">
        <h2>Dashboard</h2>
        <div className="row gap">
          {[newer, older].map((y) => <a key={y} className="button" href={`/api/report.xlsx?fy=${y}`}>⬇ Sector report {y} (Excel)</a>)}
        </div>
      </div>
      <div className="metrics">
        <div className="metric"><div className="label">Companies</div><div className="value">{m.companies.toLocaleString()}</div></div>
        <div className="metric"><div className="label">Classified</div><div className="value">{m.classified.toLocaleString()}</div></div>
        <Link to="/approvals" className="metric link-card"><div className="label">Pending approvals</div><div className="value">{m.pending_proposals}</div></Link>
        <Link to="/holds" className="metric link-card"><div className="label">On hold</div><div className={`value ${meta?.open_holds ? "neg" : ""}`}>{meta?.open_holds ?? 0}</div></Link>
        <div className="metric"><div className="label">Alerts</div><div className="value">{m.alerts}</div></div>
      </div>
      <div className="grid2 wide-left">
        <Card title="Sector growth" actions={<Link to="/tree" className="small">Open sector tree →</Link>}>
          <table className="table compact hover">
            <thead><tr><th>Sector</th><th className="num">Companies</th><th className="num">Rev {older} (₹ Cr)</th><th className="num">Rev {newer} (₹ Cr)</th><th className="num">Growth</th></tr></thead>
            <tbody>{[...d.sectors].sort((a, b) => (b.revenue_new ?? 0) - (a.revenue_new ?? 0)).map((s) => (
              <tr key={s.node_id} onClick={() => navigate(`/tree?node=${s.node_id}`)} className={s.system ? "muted" : ""}>
                <td><Link to={`/tree?node=${s.node_id}`}>{s.name}</Link></td><td className="num">{s.companies}</td>
                <td className="num muted">{num(s.revenue_old)}</td><td className="num">{num(s.revenue_new)}</td><td className="num"><Growth v={s.growth_pct} /></td>
              </tr>
            ))}</tbody>
          </table>
        </Card>
        <Card title="Latest imports">
          {d.latest_imports.length === 0 ? <div className="muted pad">No imports yet.</div> : (
            <table className="table compact"><tbody>
              {d.latest_imports.map((r) => (
                <tr key={`${r.symbol}${r.fy}`}><td><Link to={`/company/${r.company_id}`}>{r.symbol}</Link></td><td>{r.fy}</td><td className="small muted">{datetime(r.updated_at)}</td></tr>
              ))}
            </tbody></table>
          )}
        </Card>
      </div>
      <OcrStatus compact />
      <Card title="Pipeline" actions={<Link to="/pipeline" className="small">Open pipeline →</Link>}>
        <table className="table compact">
          <thead><tr><th>Stage</th>{[newer, older].map((y) => <th key={y} className="num">{y}</th>)}</tr></thead>
          <tbody>{d.stage_counts.filter((s) => d.years.some((y) => s[y])).map((s) => (
            <tr key={s.stage}><td>{s.stage}</td>{[newer, older].map((y) => <td key={y} className="num">{s[y] || "—"}</td>)}</tr>
          ))}</tbody>
        </table>
      </Card>
      <Card title="Alerts">
        {d.alerts.length === 0 ? <div className="muted pad">No alerts.</div> : d.alerts.map((a, i) => (
          <div key={i} className="row between alert-row">
            <span><strong>{a.symbol}</strong> {a.fy} · {a.message.split("; ALERT:")[0].replace(/^ALERT: /, "")}</span>
            <Link to={`/company/${a.company_id}`}>Open</Link>
          </div>
        ))}
      </Card>
      <Card title="Actions">
        <div className="row gap wrap">
          <Link className="button primary" to="/jobs">Fetch reports…</Link>
          <button onClick={() => startJob("/api/jobs/extract", "Extracting…")}>Extract new reports ({d.to_extract})</button>
          <button onClick={async () => { const r = await run(() => api("/api/queue", { method: "POST", body: { limit: 10 } })); if (r) setQueue(r); }}>Build AI queue (10)</button>
          <button onClick={() => startJob("/api/jobs/import", "Importing…")}>Import all ({d.to_import})</button>
          <button onClick={async () => { const r = await run(() => api("/api/cleanup", { method: "POST", body: { dry_run: true } })); if (r) setPreview(r); }}>Cleanup preview</button>
        </div>
        {queue && (
          <div className="alert ok">
            queue.txt has {queue.queue_lines} lines. Now tell Claude in VS Code: <code>{queue.instruction}</code>, then click Import all.
            <button className="link" onClick={() => setQueue(null)}>hide</button>
          </div>
        )}
        {preview && (
          <div className="alert info">
            Cleanup: {preview.files} report files, {preview.mb} MB can be deleted.
            {preview.skipped.length > 0 && <details><summary>{preview.skipped.length} kept</summary><ul>{preview.skipped.map((s) => <li key={s}>{s}</li>)}</ul></details>}
            <div className="row gap">
              <ConfirmButton disabled={!preview.files} onConfirm={async () => { await run(() => api("/api/cleanup", { method: "POST", body: { dry_run: false } })); setPreview(null); }}>Delete {preview.files} files</ConfirmButton>
              <button onClick={() => setPreview(null)}>Cancel</button>
            </div>
          </div>
        )}
      </Card>
    </div>
  );
}
