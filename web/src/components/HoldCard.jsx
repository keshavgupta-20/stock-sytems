import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api } from "../api";
import { useApp } from "../context";
import { datetime } from "../format";
import { Badge, ConfirmButton } from "./ui";
import UploadReport from "./UploadReport";
import WaitingForm, { useMoveToWaiting } from "./WaitingForm";

const COLORS = { waiting_owner: "orange", blocked: "red", retrying: "blue", resolved: "green", skipped: "gray", moved: "purple" };

// One failed company-year with the actions that fix it.
// selected / onSelect: a checkbox for bulk actions (Holds & uploads page)
export default function HoldCard({ h, showCompany = true, selected, onSelect }) {
  const { run } = useApp();
  const moveToWaiting = useMoveToWaiting();
  const navigate = useNavigate();
  const [note, setNote] = useState(h.owner_note || "");
  // the stock page: by id when the hold row carries it, otherwise by symbol (stock page holds)
  const stock = (q = "") => (h.company_id ? `/company/${h.company_id}` : `/company/by-symbol/${h.symbol}`) + q;
  // a failed download / damaged PDF: the upload box is open at once
  const [panel, setPanel] = useState(["download", "validate", "extract"].includes(h.step)
    && ["waiting_owner", "blocked"].includes(h.status) ? "upload" : null);   // upload | sectors | waiting
  const [json, setJson] = useState("");
  const open = ["waiting_owner", "blocked", "retrying"].includes(h.status);
  const retrying = h.status === "retrying";
  const body = (extra = {}) => ({ symbol: h.symbol, fy: h.fy, note: note || null, ...extra });

  const retryDownload = async () => {
    const job = await run(() => api("/api/jobs/retry-download", { method: "POST", body: { symbol: h.symbol, fy: h.fy } }),
      `Retrying the download of ${h.symbol} ${h.fy}: watch it live on the Downloads page`);
    if (job?.id) navigate(`/jobs?job=${job.id}`);
  };
  const setSectors = () => {
    let data;
    try { data = JSON.parse(json); } catch (e) { return run(() => Promise.reject(new Error(`The JSON does not parse: ${e.message}`))); }
    return run(() => api("/api/holds/set-sectors", { method: "POST", body: { symbol: h.symbol, fy: h.fy, data } }));
  };

  return (
    <div className={`card hold ${h.status}`}>
      <div className="row between">
        <div>
          {onSelect && open && <input type="checkbox" checked={!!selected} onChange={(e) => onSelect(e.target.checked)} aria-label={`select ${h.symbol} ${h.fy}`} />}{" "}
          {showCompany && <Link to={stock()}><strong>{h.symbol}</strong></Link>}{" "}
          <strong>{h.fy}</strong> · step <strong>{h.step}</strong> · attempt {h.attempt} · <code>{h.reason}</code>
        </div>
        <Badge color={COLORS[h.status]}>{h.status}</Badge>
      </div>
      {h.detail && <div className="hold-detail">{h.detail}</div>}
      <div className="small muted">Action needed: {h.action_needed}</div>
      <div className="small muted">Since {datetime(h.created_at)}{h.resolved_at ? ` · closed ${datetime(h.resolved_at)}` : ""}</div>
      {open && (
        <>
          <div className="row gap wrap">
            <input className="grow" placeholder="Your note" value={note} onChange={(e) => setNote(e.target.value)} />
            <button onClick={() => run(() => api(`/api/holds/${h.id}/note`, { method: "POST", body: { note } }))}>Save note</button>
          </div>
          <div className="row gap wrap">
            {h.step === "download" && <button className="primary" disabled={retrying} onClick={retryDownload}>Retry download (live)</button>}
            {h.step !== "classify" && <button className={panel === "upload" ? "active" : ""} onClick={() => setPanel(panel === "upload" ? null : "upload")}>Upload annual report PDF</button>}
            {h.step === "classify" && <Link className="button" to={stock(`?tab=json&fy=${h.fy}&go=1`)}>Edit businesses JSON</Link>}
            {h.step === "classify" && <button onClick={() => setPanel(panel === "sectors" ? null : "sectors")}>Enter sectors myself</button>}
            <button disabled={retrying} title="Run again from the failed step with the files now on disk"
              onClick={() => run(() => api("/api/holds/resume", { method: "POST", body: body() }))}>Resume</button>
            <ConfirmButton disabled={retrying} title="Continue past the failed check"
              onConfirm={() => run(() => api("/api/holds/resume", { method: "POST", body: body({ force: true }) }))}>Force</ConfirmButton>
            <ConfirmButton title="Leave this company-year out"
              onConfirm={() => run(() => api("/api/holds/skip", { method: "POST", body: body() }))}>Skip</ConfirmButton>
            <button className={panel === "waiting" ? "active" : ""} title="Set it aside until the report is out (nothing runs for it meanwhile)"
              onClick={() => setPanel(panel === "waiting" ? null : "waiting")}>Move to Waiting</button>
          </div>
          {panel === "waiting" && (
            <WaitingForm onCancel={() => setPanel(null)}
              onSubmit={async (form) => { if (await moveToWaiting([h.id], form, `${h.symbol} ${h.fy}`)) setPanel(null); }} />
          )}
          {panel === "upload" && <UploadReport symbol={h.symbol} fy={h.fy} />}
          {panel === "sectors" && (
            <div className="stack">
              <div className="small muted">Same format as businesses_{h.fy}.json; only business_name and path (level, name) are needed. New sectors are created without approval.</div>
              <textarea className="code" rows={7} value={json} onChange={(e) => setJson(e.target.value)}
                placeholder={'{"businesses": [{"business_name": "Cranes", "path": [{"level": 1, "name": "Capital Goods"}, {"level": 2, "name": "Cranes"}]}]}'} />
              <div className="row gap">
                <label className="button">Load file…<input type="file" accept=".json" hidden onChange={async (e) => setJson(await e.target.files[0].text())} /></label>
                <button className="primary" disabled={!json.trim()} onClick={setSectors}>Import my sectors</button>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
