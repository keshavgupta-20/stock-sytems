import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { useApp } from "../context";
import { datetime, num } from "../format";
import { Badge, ConfirmButton, StageBadge } from "./ui";

// View / edit data/<SYMBOL>/businesses_<FY>.json: validate exactly like the importer
// (schema + tree paths), save (old file kept as .json.bak) and re-import.
export default function BusinessEditor({ symbol, fy }) {
  const { toast, reload } = useApp();
  const [info, setInfo] = useState(null);
  const [text, setText] = useState("");
  const [check, setCheck] = useState(null);
  const [busy, setBusy] = useState(false);
  const [mode, setMode] = useState("table");

  const load = async () => {
    try {
      const d = await api(`/api/businesses/${symbol}/${fy}`);
      setInfo(d);
      setText(d.text ?? "");
      setCheck(null);
    } catch (e) {
      toast("error", e.message);
    }
  };
  useEffect(() => { load(); /* eslint-disable-next-line */ }, [symbol, fy]);

  const parsed = useMemo(() => {
    try { return { data: JSON.parse(text) }; } catch (e) { return { error: e.message }; }
  }, [text]);
  const dirty = info && text !== (info.text ?? "");

  const validate = async () => {
    setBusy(true);
    try {
      setCheck(await api(`/api/businesses/${symbol}/${fy}/validate`, { method: "POST", body: { text } }));
    } catch (e) { toast("error", e.message); } finally { setBusy(false); }
  };
  const save = async (runImport) => {
    setBusy(true);
    try {
      const r = await api(`/api/businesses/${symbol}/${fy}`, { method: "PUT", body: { text, run_import: runImport } });
      toast(r.ok ? "success" : "error", r.message);
      await load();
      reload();
    } catch (e) {
      toast("error", e.message);
      setCheck({ ok: false, errors: [e.message] });
    } finally { setBusy(false); }
  };
  const restore = async () => {
    try { setText((await api(`/api/businesses/${symbol}/${fy}/restore-backup`, { method: "POST" })).text); toast("success", "Backup loaded into the editor; save to use it."); }
    catch (e) { toast("error", e.message); }
  };
  const format = () => { if (parsed.data) setText(JSON.stringify(parsed.data, null, 2)); };

  // table editing helpers (edit the parsed JSON, write back to text)
  const setBiz = (i, key, value) => {
    const d = structuredClone(parsed.data);
    d.businesses[i][key] = value;
    setText(JSON.stringify(d, null, 2));
  };
  const setPath = (i, value) => {
    // unchanged leading levels keep their node_id; from the first change on, names only
    // (the importer reuses an existing node with that name, or creates a proposal)
    const names = value.split(/›|>/).map((s) => s.trim()).filter(Boolean);
    const old = parsed.data.businesses[i].path || [];
    let same = true;
    setBiz(i, "path", names.map((name, k) => {
      if (same && old[k] && old[k].name === name) return old[k];
      same = false;
      return { level: k + 1, name };
    }));
  };
  const removeBiz = (i) => {
    const d = structuredClone(parsed.data);
    d.businesses.splice(i, 1);
    setText(JSON.stringify(d, null, 2));
  };
  const addBiz = () => {
    const d = structuredClone(parsed.data);
    d.businesses.push({ business_name: "New business", evidence_page: 0, confidence: 1.0, path: [{ level: 1, name: "" }] });
    setText(JSON.stringify(d, null, 2));
  };

  if (!info) return <div className="muted pad">Loading businesses_{fy}.json…</div>;
  const biz = parsed.data?.businesses;

  return (
    <div className="editor">
      <div className="row between wrap">
        <div className="small">
          <code>data/{symbol}/businesses_{fy}.json</code>{" "}
          {info.exists ? <span className="muted">· modified {datetime(info.modified)}</span> : <Badge color="orange">no file yet</Badge>}
          {info.stage && <> · <StageBadge stage={info.stage} /></>}
          {info.hold && <> · <Badge color="red">hold: {info.hold.reason}</Badge></>}
          {dirty && <> · <Badge color="orange">unsaved changes</Badge></>}
        </div>
        <div className="row gap">
          <button className={mode === "table" ? "active" : ""} onClick={() => setMode("table")} disabled={!biz}>Table</button>
          <button className={mode === "json" ? "active" : ""} onClick={() => setMode("json")}>JSON</button>
        </div>
      </div>

      {!info.exists && !text && (
        <div className="alert info">
          No file yet. Start from a template (your own classification; source "owner").{" "}
          <button onClick={() => { setText(info.template); setMode("table"); }}>Use template</button>
        </div>
      )}

      {mode === "table" && biz ? (
        <>
          <div className="row gap wrap small">
            <label>Total revenue (Cr) <input type="number" value={parsed.data.total_revenue_cr ?? ""} onChange={(e) => {
              const d = structuredClone(parsed.data); d.total_revenue_cr = e.target.value === "" ? null : Number(e.target.value); setText(JSON.stringify(d, null, 2));
            }} /></label>
            <label>Prev. total (Cr) <input type="number" value={parsed.data.total_revenue_prev_cr ?? ""} onChange={(e) => {
              const d = structuredClone(parsed.data); d.total_revenue_prev_cr = e.target.value === "" ? null : Number(e.target.value); setText(JSON.stringify(d, null, 2));
            }} /></label>
            {parsed.data.needs_owner && <Badge color="red" title={parsed.data.needs_owner}>needs_owner: {parsed.data.needs_owner}</Badge>}
          </div>
          <table className="table compact editable">
            <thead><tr><th>Main</th><th>Business</th><th>Path (Sector › Sub-sector › …)</th><th>Revenue Cr</th><th>Prev Cr</th><th>Page</th><th>Conf.</th><th /></tr></thead>
            <tbody>
              {biz.map((b, i) => (
                <tr key={i}>
                  <td><input type="radio" checked={!!b.is_main_business} onChange={() => {
                    const d = structuredClone(parsed.data); d.businesses.forEach((x, k) => { x.is_main_business = k === i; }); setText(JSON.stringify(d, null, 2));
                  }} /></td>
                  <td><input value={b.business_name ?? ""} onChange={(e) => setBiz(i, "business_name", e.target.value)} /></td>
                  <td><PathInput value={(b.path || []).map((p) => p.name ?? "").join(" › ")}
                    onCommit={(v) => setPath(i, v)} /></td>
                  <td><input type="number" className="num" value={b.revenue_cr ?? ""} onChange={(e) => setBiz(i, "revenue_cr", e.target.value === "" ? null : Number(e.target.value))} /></td>
                  <td><input type="number" className="num" value={b.revenue_prev_cr ?? ""} onChange={(e) => setBiz(i, "revenue_prev_cr", e.target.value === "" ? null : Number(e.target.value))} /></td>
                  <td><input type="number" className="num sm" value={b.evidence_page ?? ""} onChange={(e) => setBiz(i, "evidence_page", e.target.value === "" ? 0 : Number(e.target.value))} /></td>
                  <td><input type="number" step="0.05" className="num sm" value={b.confidence ?? ""} onChange={(e) => setBiz(i, "confidence", Number(e.target.value))} /></td>
                  <td><button className="link" onClick={() => removeBiz(i)} title="Remove this business">✕</button></td>
                </tr>
              ))}
            </tbody>
          </table>
          <div className="row gap small muted">
            <button onClick={addBiz}>+ Add business</button>
            Sum of revenue: {num(biz.reduce((s, b) => s + (typeof b.revenue_cr === "number" ? b.revenue_cr : 0), 0))} Cr.
            Other fields (as_printed, pages, units…) are kept; edit them in JSON view.
          </div>
        </>
      ) : (
        <textarea className="code" spellCheck={false} value={text} onChange={(e) => setText(e.target.value)}
          rows={Math.min(30, Math.max(12, text.split("\n").length + 1))} placeholder="{ … }" />
      )}
      {parsed.error && text && <div className="small neg">JSON: {parsed.error}</div>}

      {check && (
        <div className={`alert ${check.ok ? "ok" : "error"}`}>
          {check.ok ? "Valid: the importer accepts this file." : <>Not valid:<ul>{check.errors.map((e) => <li key={e}>{e}</li>)}</ul></>}
          {check.summary && (
            <div className="small">
              {check.summary.businesses} businesses · revenue sum {num(check.summary.revenue_sum)} of total {num(check.summary.total_revenue_cr)}
              {check.summary.coverage_pct != null && ` (${check.summary.coverage_pct}% coverage)`}
              {check.summary.needs_owner && ` · needs_owner: ${check.summary.needs_owner}`}
            </div>
          )}
        </div>
      )}

      <div className="row gap wrap">
        <button onClick={validate} disabled={busy || !text}>Validate</button>
        <button className="primary" onClick={() => save(true)} disabled={busy || !text || !!parsed.error}>Save &amp; import</button>
        <button onClick={() => save(false)} disabled={busy || !text || !!parsed.error}>Save only</button>
        <button onClick={format} disabled={!parsed.data}>Format</button>
        <button onClick={load} disabled={busy || !dirty}>Discard changes</button>
        {info.backup_exists && <ConfirmButton onConfirm={restore}>Load previous version (.bak)</ConfirmButton>}
      </div>
    </div>
  );
}

function PathInput({ value, onCommit }) {
  const [v, setV] = useState(value);
  useEffect(() => setV(value), [value]);
  return (
    <input value={v} onChange={(e) => setV(e.target.value)} onBlur={() => v !== value && onCommit(v)}
      title="Names separated by › (e.g. Capital Goods › Cranes). Existing nodes are matched by name." />
  );
}
