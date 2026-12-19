import { useState } from "react";
import { api } from "../api";
import { useApp } from "../context";

// Upload an annual report by hand: replaces a damaged / failed / missing download.
// Any file name is fine: it is saved as data/<SYMBOL>/annual_report_<FY>.pdf (renamed
// automatically; the year is read from the PDF unless given). Every page is read before
// the file is accepted; the old file is kept as .bak; pages are extracted at once and an
// open hold is resumed with the new file.
export default function UploadReport({ symbol, fy: fixedFy, onDone, companies }) {
  const { meta, toast, reload } = useApp();
  const [sym, setSym] = useState(symbol || "");
  const [fy, setFy] = useState(fixedFy || "auto");
  const [files, setFiles] = useState([]);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const [drag, setDrag] = useState(false);
  const [anyway, setAnyway] = useState(false);   // shown after "looks like another company"

  const pick = (list) => {
    const pdfs = [...list].filter((f) => f.name.toLowerCase().endsWith(".pdf"));
    if (pdfs.length < list.length) toast("error", "Only PDF files can be uploaded.");
    setFiles(pdfs);
    setResult(null);
    setAnyway(false);
  };

  const submit = async () => {
    const form = new FormData();
    form.append("symbol", sym);
    form.append("fy", fy);
    if (anyway) form.append("anyway", "true");
    files.forEach((f) => form.append("files", f, f.name));
    setBusy(true);
    setResult(null);
    try {
      const r = await api("/api/reports/upload", { method: "POST", form });
      setResult(r);
      toast(r.ok ? "success" : "error", r.message);
      if (r.ok) setFiles([]);
      reload();
      onDone?.(r);
    } catch (e) {
      setResult({ ok: false, message: e.message });
      toast("error", e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="upload">
      <div className="row gap wrap">
        {!symbol && (
          companies ? (
            <select value={sym} onChange={(e) => setSym(e.target.value)}>
              <option value="">Choose a company…</option>
              {companies.map((c) => <option key={c.symbol} value={c.symbol}>{c.symbol} — {c.name}</option>)}
            </select>
          ) : (
            <input placeholder="SYMBOL" value={sym} onChange={(e) => setSym(e.target.value.toUpperCase())} />
          )
        )}
        {!fixedFy && (
          <select value={fy} onChange={(e) => setFy(e.target.value)}>
            <option value="auto">Year: detect from the PDF</option>
            {(meta?.years || []).map((y) => <option key={y} value={y}>{y}</option>)}
          </select>
        )}
      </div>
      <label className={`drop ${drag ? "drag" : ""}`}
        onDragOver={(e) => { e.preventDefault(); setDrag(true); }}
        onDragLeave={() => setDrag(false)}
        onDrop={(e) => { e.preventDefault(); setDrag(false); pick(e.dataTransfer.files); }}>
        <input type="file" accept="application/pdf,.pdf" multiple hidden onChange={(e) => pick(e.target.files)} />
        {files.length ? (
          <span>{files.map((f) => `${f.name} (${(f.size / 1e6).toFixed(1)} MB)`).join(", ")}
            {files.length > 1 && <em> — treated as parts of one report, in this order</em>}</span>
        ) : (
          <span>Drop the annual report PDF here, or click to choose (several files = parts, in order)</span>
        )}
      </label>
      <div className="row gap">
        <button className="primary" disabled={busy || !sym || !files.length} onClick={submit}>
          {busy ? "Checking every page and extracting…" : `Upload ${sym || ""} ${fy === "auto" ? "" : fy}`}
        </button>
        {sym && <span className="small muted">Will be saved as <code>data/{sym}/annual_report_{fy === "auto" ? "<year from PDF>" : fy}{files.length > 1 ? "_part1…" : ""}.pdf</code> (any file name is fine)</span>}
      </div>
      {result && <div className={`alert ${result.ok ? "ok" : "error"}`}>{result.message}</div>}
      {result && !result.ok && /Upload anyway/.test(result.message) && (
        <label className="row gap small">
          <input type="checkbox" checked={anyway} onChange={(e) => setAnyway(e.target.checked)} />
          Upload anyway — I am sure this is {sym}'s report
        </label>
      )}
    </div>
  );
}
