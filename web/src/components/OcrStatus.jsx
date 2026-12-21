import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { useApp } from "../context";
import { Badge, Card, ConfirmButton } from "./ui";

const POLL_MS = 5000;

const age = (s) => (s == null ? "—" : s < 120 ? `${s} s` : s < 7200 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`);

// Remote OCR (config.yaml ocr.backend: azure): tasks, pages, workers and the reports
// waiting for them. Waiting for OCR is not a failure and not a hold: it finishes by itself.
// Renders nothing with the local backend.
export default function OcrStatus({ compact = false }) {
  const { run } = useApp();
  const [s, setS] = useState(null);
  const [error, setError] = useState(null);

  const load = useCallback(() => api("/api/ocr/status").then((d) => { setS(d); setError(null); })
    .catch((e) => setError(e.message)), []);
  useEffect(() => {
    load();
    const t = setInterval(() => { if (document.visibilityState !== "hidden") load(); }, POLL_MS);
    return () => clearInterval(t);
  }, [load]);

  if (!s || s.backend !== "azure") return null;
  if (!s.available) {
    return <Card title="Remote OCR"><div className="alert error">Remote OCR is selected but not configured: {s.reason}</div></Card>;
  }
  const t = s.tasks;
  const queued = t.pending + t.published;
  const busy = t.processing + t.retrying;
  const pct = s.pages_planned ? Math.round((100 * s.pages_completed) / s.pages_planned) : 0;
  const healthy = s.workers.filter((w) => w.healthy).length;
  // role database: the queues are run by the OCR leader VM, which reports every 10 s
  const split = s.role === "database";
  const leaderOk = !split || (s.leader && s.leader.healthy);

  return (
    <Card title="Remote OCR (Ubuntu workers)" actions={compact ? <Link to="/jobs" className="small">Details →</Link> : null}>
      {error && <div className="alert error">{error}</div>}
      <div className="metrics">
        <div className="metric"><div className="label">Queued</div><div className="value">{queued}</div></div>
        <div className="metric"><div className="label">Being read</div><div className="value">{busy}</div></div>
        <div className="metric"><div className="label">Done</div><div className="value">{t.completed}</div></div>
        <div className="metric"><div className="label">Retrying</div><div className="value">{t.retrying}</div></div>
        <div className="metric"><div className="label">Failed</div><div className={`value ${t.dead_letter ? "neg" : ""}`}>{t.dead_letter}</div></div>
        {split && <div className="metric"><div className="label">Leader</div><div className={`value ${leaderOk ? "" : "neg"}`}>{leaderOk ? "ok" : s.leader?.leader_id ? "stale" : "none"}</div></div>}
        <div className="metric"><div className="label">Workers ok</div><div className={`value ${healthy < s.workers.length || !s.workers.length ? "neg" : ""}`}>{healthy}/{s.workers.length}</div></div>
      </div>
      <div className="small muted pad">
        Pages {s.pages_completed.toLocaleString()} of {s.pages_planned.toLocaleString()} read ({pct}%)
        · avg {s.avg_seconds_per_page ?? "—"} s/page · oldest queued {age(s.oldest_pending_seconds)}
        · {s.reports_waiting.length} report(s) waiting for OCR
        {s.emulated && " · emulator (no Azure)"}
        {split && (s.leader?.leader_id
          ? ` · leader ${s.leader.leader_id} seen ${age(s.leader.age_seconds)} ago (build ${s.leader.build})`
          : " · no report from the OCR leader VM yet")}
      </div>
      {s.last_error && <div className="alert info small">Last problem: {s.last_error}</div>}
      {!compact && (
        <div className="stack">
          <table className="table compact">
            <thead><tr><th>Worker</th><th>Status</th><th className="num">In flight</th><th className="num">Done</th><th>Last seen</th><th>Build</th></tr></thead>
            <tbody>{s.workers.length === 0 ? <tr><td colSpan={6} className="muted">No worker heartbeat yet.</td></tr> : s.workers.map((w) => (
              <tr key={w.worker_id}><td>{w.worker_id}</td>
                <td><Badge color={w.healthy ? "green" : "red"}>{w.healthy ? "ok" : w.status === "stopped" ? "stopped" : "stale"}</Badge></td>
                <td className="num">{w.in_flight ?? "—"}</td><td className="num">{w.tasks_done ?? "—"}</td>
                <td>{age(w.age_seconds)} ago</td><td className="small muted">{w.build}</td></tr>
            ))}</tbody>
          </table>
          {s.current.length > 0 && <div className="small">Being read now: {s.current.map((c) => `${c.symbol} ${c.fiscal_year} (${c.worker_id})`).join(", ")}</div>}
          {s.reports_waiting.length > 0 && (
            <details><summary>{s.reports_waiting.length} report(s) waiting for OCR</summary>
              <ul className="small">{s.reports_waiting.map((r) => <li key={`${r.symbol}${r.fiscal_year}`}>{r.symbol} {r.fiscal_year} · {r.stage} · {r.message}</li>)}</ul>
            </details>
          )}
          {s.failed.length > 0 && (
            <details><summary className="neg">{t.dead_letter} failed OCR task(s)</summary>
              <ul className="small">{s.failed.map((f) => <li key={f.task_id}>{f.symbol} {f.fiscal_year} · {f.mode} · {f.last_error}</li>)}</ul>
            </details>
          )}
          <div className="row gap wrap">
            <button disabled={!s.reports_waiting.length} onClick={() => run(() => api("/api/jobs/ocr-drain", { method: "POST", body: {} }), "Finishing reports waiting for OCR…")}>Finish waiting reports</button>
            <ConfirmButton disabled={!t.dead_letter} onConfirm={() => run(() => api("/api/ocr/retry-failed", { method: "POST", body: {} }), "Failed OCR tasks sent again").then(load)}>Retry failed OCR tasks</ConfirmButton>
          </div>
        </div>
      )}
    </Card>
  );
}
