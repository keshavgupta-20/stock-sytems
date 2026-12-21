import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api } from "../api";
import { idParam } from "../format";
import JobLive from "../components/JobLive";
import OcrStatus from "../components/OcrStatus";
import { Badge, Card } from "../components/ui";
import { useApp, useApi } from "../context";
import { datetime } from "../format";

// Downloads & jobs: start a fetch and watch every stock live. A failure shows here the
// moment it happens. NSE fails -> Screener is tried; both fail -> on hold, and the run goes on.
export default function Jobs() {
  const { run } = useApp();
  const [params, setParams] = useSearchParams();
  const current = idParam(params.get("job"));
  const { data: list, reload } = useApi("/api/jobs");
  const [form, setForm] = useState({ symbols: "", series: "", limit: "", recheck: false });

  useEffect(() => { const t = setInterval(reload, 3000); return () => clearInterval(t); }, [reload]);
  useEffect(() => { if (!current && list?.length) setParams({ job: String(list[0].id) }, { replace: true }); }, [list, current, setParams]);

  const start = async (path, body) => {
    const j = await run(() => api(path, { method: "POST", body }), "Started");
    if (j?.id) { setParams({ job: String(j.id) }); reload(); }
  };
  const fetchBody = () => ({
    symbols: form.symbols.split(/[\s,]+/).filter(Boolean).map((s) => s.toUpperCase()),
    series: form.series ? [form.series] : [],
    limit: form.limit ? Number(form.limit) : null, recheck: form.recheck,
  });

  return (
    <div className="split wide-left">
      <div className="stack">
        <h2>Downloads &amp; jobs</h2>
        <Card title="Fetch annual reports (NSE, then Screener)">
          <div className="stack">
            <label>Symbols <span className="small muted">(empty = all companies)</span>
              <textarea rows={2} placeholder="INDOFARM, BHEL …" value={form.symbols} onChange={(e) => setForm({ ...form, symbols: e.target.value })} /></label>
            <div className="row gap wrap">
              <label>Series <select value={form.series} onChange={(e) => setForm({ ...form, series: e.target.value })}>
                <option value="">All series</option>
                <option value="EQ">EQ — normal equity</option>
                <option value="BE">BE — trade-to-trade (surveillance)</option>
                <option value="BZ">BZ — non-compliant companies</option></select></label>
              <label>Limit <input type="number" min="1" placeholder="none" value={form.limit} onChange={(e) => setForm({ ...form, limit: e.target.value })} style={{ width: 90 }} /></label>
            </div>
            <div className="small muted">Limit = how many <strong>new</strong> companies to fetch. Companies already downloaded,
              uploaded or in the database are skipped and not counted, so Limit 10 always gets the next 10.</div>
            <label className="check"><input type="checkbox" checked={form.recheck} onChange={(e) => setForm({ ...form, recheck: e.target.checked })} /> Download again even if already downloaded</label>
            <div className="small muted">NSE first; if NSE fails (not filed, blocked, bad file) the report link on screener.in is tried. If both fail the stock
              goes on hold with an Upload button and the run continues. The run never stops to ask you.</div>
            <button className="primary" onClick={() => start("/api/jobs/fetch", fetchBody())}>Start fetch</button>
          </div>
        </Card>
        <Card title="Other steps">
          <div className="row gap wrap">
            <button onClick={() => start("/api/jobs/extract", {})}>Extract new reports</button>
            <button onClick={() => start("/api/jobs/import", {})}>Import all new JSON</button>
          </div>
        </Card>
        <OcrStatus />
        <Card title="Recent jobs">
          {!list?.length ? <div className="muted pad">No jobs yet.</div> : (
            <div className="job-list">
              {list.map((j) => (
                <button key={j.id} className={`job-item ${current === j.id ? "sel" : ""}`} onClick={() => setParams({ job: String(j.id) })}>
                  <div className="row between">
                    <span>#{j.id} {j.title}</span>
                    <Badge color={{ running: "blue", done: "green", failed: "red", stopped: "orange", interrupted: "orange" }[j.status]}
                      title={j.status === "interrupted" ? "The API stopped while this ran; work waiting for OCR resumes by itself" : undefined}>{j.status}</Badge>
                  </div>
                  <div className="small muted">
                    {datetime(j.started_at)}
                    {j.progress?.n ? ` · ${j.progress.i}/${j.progress.n}` : ""}
                    {j.failed_items.length > 0 && <span className="neg"> · {j.failed_items.length} failed</span>}
                    {j.fixed_items?.length > 0 && <span className="pos"> · {j.fixed_items.length} fixed</span>}
                    {j.question && <span className="neg"> · waiting for you</span>}
                  </div>
                </button>
              ))}
            </div>
          )}
        </Card>
      </div>
      <div className="detail-pane">
        {current ? <Card><JobLive key={current} jobId={current} onFinished={reload} /></Card>
          : <div className="empty">Start a job on the left; its progress and every failure appear here live.</div>}
      </div>
    </div>
  );
}
