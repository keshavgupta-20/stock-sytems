import { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { useApp } from "../context";
import { datetime } from "../format";
import { Badge } from "./ui";
import UploadReport from "./UploadReport";

const ITEM_STATE = {
  downloading: ["blue", "downloading…"], working: ["blue", "working…"], downloaded: ["green", "downloaded"],
  done_item: ["green", "done"], not_filed: ["gray", "not on NSE"], failed: ["red", "FAILED → on hold"],
  on_hold: ["red", "on hold"], error: ["red", "error"], needs_confirmation: ["orange", "needs confirmation"], fixed: ["green", "fixed ✓"],
  ocr_waiting: ["orange", "waiting for OCR workers"],   // remote OCR: not a failure, finishes by itself
};
const FAILED = new Set(["failed", "on_hold", "error"]);

const lastSeq = (events) => (events?.length ? events[events.length - 1].seq : 0);

// Live view of one background job via Server-Sent Events. Failures appear the moment
// they happen; a fetch that keeps failing asks Retry / Hold / Stop right here.
export default function JobLive({ jobId, onFinished, compact = false }) {
  const { toast, reload, version } = useApp();
  const [job, setJob] = useState(null);
  const [events, setEvents] = useState([]);
  const [connected, setConnected] = useState(false);
  const [uploading, setUploading] = useState(null);   // "SYM FY" with an open upload box
  const logRef = useRef(null);
  const finishedRef = useRef(false);

  useEffect(() => {
    let es;
    let cancelled = false;
    finishedRef.current = false;
    setEvents([]);
    api(`/api/jobs/${jobId}`).then((j) => {
      if (cancelled) return;
      setJob(j);
      setEvents(j.events || []);
      es = new EventSource(`/api/jobs/${jobId}/events?after=${lastSeq(j.events)}`);
      es.onopen = () => setConnected(true);
      es.addEventListener("job", (m) => {
        const ev = JSON.parse(m.data);
        setEvents((cur) => (cur.length && cur[cur.length - 1].seq >= ev.seq ? cur : [...cur, ev]));
        if (ev.type === "failed" || (ev.type === "error" && ev.symbol)) {
          toast("error", `${ev.symbol} ${ev.fy || ""}: ${ev.detail || "failed"}`);
        }
        if (ev.type === "finished" && !finishedRef.current) {
          finishedRef.current = true;
          setJob((j) => ({ ...j, status: ev.status, summary: ev.summary }));
          reload();
          onFinished?.(ev);
        }
      });
      es.addEventListener("end", () => { es.close(); setConnected(false); });
      // EventSource reconnects by itself; once the job has ended (or the server forgot it)
      // that would go on for ever, so check once and close
      es.onerror = () => {
        setConnected(false);
        api(`/api/jobs/${jobId}`).then((cur) => {
          if (cur.status !== "running") { es.close(); setJob((x) => ({ ...x, ...cur })); }
        }).catch(() => es.close());
      };
    }).catch((e) => toast("error", e.message));
    return () => { cancelled = true; es?.close(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId]);

  // a finished job no longer streams: re-read it after any action (upload, resume, skip...)
  const refetch = () => api(`/api/jobs/${jobId}`).then((j) => {
    setJob((cur) => ({ ...cur, ...j }));
    setEvents((cur) => (lastSeq(j.events) > lastSeq(cur) ? j.events : cur));
  }).catch(() => {});
  useEffect(() => { if (job && job.status !== "running") refetch(); /* eslint-disable-next-line */ }, [version]);

  // derived state from the event list
  const view = useMemo(() => {
    const items = new Map();
    let progress = job?.progress || {};
    let question = null;
    let status = job?.status || "running";
    let summary = job?.summary;
    for (const ev of events) {
      if (ev.symbol && ev.fy) items.set(`${ev.symbol} ${ev.fy}`, ev);
      if (ev.type === "downloading" || ev.type === "working") progress = { ...progress, symbol: ev.symbol };
      if (ev.type === "ask") question = ev;
      if (ev.type === "answered") question = null;
      if (ev.type === "finished") { status = ev.status; summary = ev.summary; question = null; }
    }
    const list = [...items.values()];
    return { list, failed: list.filter((e) => FAILED.has(e.type)), fixed: list.filter((e) => e.type === "fixed"), question, status, summary, progress,
             logs: events.filter((e) => e.type === "log" || (e.type === "error" && !e.symbol)) };
  }, [events, job]);

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [view.logs.length]);

  // progress counter: poll the job (cheap) while it runs, events carry the rest
  useEffect(() => {
    if (view.status !== "running") return;
    const t = setInterval(() => api(`/api/jobs/${jobId}`).then((j) => setJob((cur) => ({ ...cur, progress: j.progress }))).catch(() => {}), 2000);
    return () => clearInterval(t);
  }, [jobId, view.status]);

  if (!job) return <div className="muted pad">Connecting to job #{jobId}…</div>;
  const p = job.progress || {};
  const running = view.status === "running";
  const answer = (choice) => api(`/api/jobs/${jobId}/answer`, { method: "POST", body: { choice } })
    .catch((e) => toast("error", e.message));
  const stop = () => api(`/api/jobs/${jobId}/stop`, { method: "POST" }).then(() => toast("success", "Stop requested"))
    .catch((e) => toast("error", e.message));

  return (
    <div className="job">
      <div className="row between">
        <div>
          <strong>#{job.id} {job.title}</strong>{" "}
          <Badge color={{ running: "blue", done: "green", failed: "red", stopped: "orange" }[view.status]}>
            {view.status}
          </Badge>
          {running && <span className={`dot ${connected ? "live" : ""}`} title={connected ? "live" : "reconnecting"} />}
          <div className="small muted">started {datetime(job.started_at)}</div>
        </div>
        {running && <button onClick={stop} disabled={job.stop_requested}>Stop after current</button>}
      </div>

      {p.n > 0 && (
        <div className="progress" title={`${p.i}/${p.n}`}>
          <div className="progress-bar" style={{ width: `${(p.i / p.n) * 100}%` }} />
          <span>{p.i}/{p.n} {running && p.symbol ? `· ${p.symbol}` : ""}</span>
        </div>
      )}

      {view.question && (
        <div className="alert warn ask">
          <div><strong>{view.question.what}</strong> keeps failing: {view.question.problem}</div>
          <div className="row gap">
            <button className="primary" onClick={() => answer("retry")}>Retry now (fresh NSE session)</button>
            <button onClick={() => answer("hold")}>Put on hold &amp; continue</button>
            <button className="danger" onClick={() => answer("stop")}>Stop the run</button>
          </div>
          <div className="small muted">No answer in 15 min = put on hold.</div>
        </div>
      )}

      {view.failed.length > 0 && (
        <div className="alert error">
          <strong>{view.failed.length} failed so far</strong> — the run continues{job.kind === "fetch" ? "; each failed download is on hold (fix it below or on the Approval queue › Holds tab)" : ""}:
          <ul className="fail-list">
            {view.failed.map((f) => (
              <li key={`${f.symbol} ${f.fy}`}>
                <strong>{f.symbol} {f.fy}</strong> {f.step ? `(${f.step}) ` : ""}— {f.detail || f.stage}
                {" · "}<Link to={`/company/by-symbol/${f.symbol}`}>open stock</Link>
                {f.type === "failed" && <>{" · "}<button className="link" onClick={() => setUploading(uploading === `${f.symbol} ${f.fy}` ? null : `${f.symbol} ${f.fy}`)}>
                  {uploading === `${f.symbol} ${f.fy}` ? "close" : "⬆ Upload PDF"}</button></>}
                {uploading === `${f.symbol} ${f.fy}` && (
                  <div className="card inline-upload"><UploadReport symbol={f.symbol} fy={f.fy} onDone={(r) => { if (r.ok) setUploading(null); refetch(); }} /></div>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {view.fixed.length > 0 && (
        <div className="alert ok">
          <strong>{view.fixed.length} fixed since the run</strong>{view.failed.length === 0 && " — nothing left to do"}:
          <ul className="fail-list">
            {view.fixed.map((f) => <li key={`${f.symbol} ${f.fy}`}><strong>{f.symbol} {f.fy}</strong> — {f.how}</li>)}
          </ul>
        </div>
      )}

      {view.summary && !running && (
        <div className={`alert ${view.status === "failed" ? "error" : view.failed.length ? "warn" : "ok"}`}>
          {view.summary}
          {/* live: only what is still on hold now (moved to Waiting, uploaded... drop out) */}
          {view.failed.length > 0 && <>; on hold: {view.failed.map((f) => `${f.symbol} ${f.fy}`).join(", ")}</>}
          {view.fixed.length > 0 && <span className="muted"> · {view.fixed.length} fixed since</span>}
        </div>
      )}

      {!compact && view.list.length > 0 && (
        <table className="table compact">
          <thead><tr><th>Stock</th><th>FY</th><th>State</th><th>Detail</th><th>Time</th></tr></thead>
          <tbody>
            {[...view.list].reverse().map((e) => {
              const [color, label] = ITEM_STATE[e.type] || ["gray", e.type];
              return (
                <tr key={`${e.symbol} ${e.fy}`} className={FAILED.has(e.type) ? "row-fail" : ""}>
                  <td><Link to={`/company/by-symbol/${e.symbol}`}>{e.symbol}</Link></td>
                  <td>{e.fy}</td>
                  <td><Badge color={color}>{label}</Badge></td>
                  <td className="small">{e.how || e.detail || (e.mb ? `${e.mb} MB${e.source ? ` from ${e.source}` : ""}` : "") || e.stage || ""}</td>
                  <td className="small muted">{e.ts?.slice(11)}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}

      {!compact && (
        <details open={running}>
          <summary className="small muted">Log ({view.logs.length} lines)</summary>
          <pre className="log" ref={logRef}>{view.logs.map((l) => `${l.ts.slice(11)}  ${l.text}`).join("\n")}</pre>
        </details>
      )}
    </div>
  );
}
