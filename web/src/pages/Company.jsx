import { useEffect, useState } from "react";
import { Link, Navigate, useLocation, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { api, fileUrl } from "../api";
import BusinessEditor from "../components/BusinessEditor";
import HoldCard from "../components/HoldCard";
import UploadReport from "../components/UploadReport";
import { Badge, Card, ConfirmButton, Empty, ErrorBox, Growth, Loading, NodePicker, StageBadge, Tabs, VBars } from "../components/ui";
import { useApp, useApi } from "../context";
import { bytes, date, datetime, num, pct } from "../format";

export function CompanyBySymbol() {
  const { symbol } = useParams();
  const { search } = useLocation();  // keep ?tab=...&fy=...
  const { data, error } = useApi("/api/companies");
  if (error) return <ErrorBox error={error} />;
  if (!data) return <Loading />;
  const c = data.find((x) => x.symbol === symbol.toUpperCase());
  return c ? <Navigate to={`/company/${c.id}${search}`} replace /> : <Empty>{symbol}: not in the companies table.</Empty>;
}

const TAB_IDS = ["businesses", "json", "report", "history", "notes"];

// Stock page: everything known about one company, both years side by side.
export default function Company() {
  const { id } = useParams();
  const [params, setParams] = useSearchParams();
  const { run, older, newer } = useApp();
  const tab = TAB_IDS.includes(params.get("tab")) ? params.get("tab") : "businesses";
  const from = params.get("from");
  // where the stock was opened from (e.g. /stocks?page=2&sort=...), else the tree, else /stocks
  const location = useLocation();
  const back = typeof location.state?.back === "string" && location.state.back.startsWith("/") && !location.state.back.startsWith("//") ? location.state.back : null;
  const { data: d, error, loading } = useApi(`/api/company/${id}`);
  // keep location.state (the back link) when only the query changes
  const setParam = (k, v) => { const p = new URLSearchParams(params); p.set(k, v); setParams(p, { replace: true, state: location.state }); };
  // a link with &go=1 (e.g. "Edit businesses JSON" on a hold) scrolls down to the tabs
  const go = params.get("go");
  useEffect(() => {
    if (!go || !d) return;
    const el = document.getElementById("company-tabs");
    if (el) setTimeout(() => el.scrollIntoView({ behavior: "smooth", block: "start" }), 50);
    const p = new URLSearchParams(params); p.delete("go"); setParams(p, { replace: true, state: location.state });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [go, d]);

  if (loading && !d) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  const { company: c, header: h } = d;
  const openHolds = d.holds.filter((x) => ["waiting_owner", "blocked", "retrying"].includes(x.status));
  const rows = mergeBusinesses(d, older, newer);
  const exposure = mergeExposure(d, older, newer);

  return (
    <div className="stack">
      <div className="crumbs">
        {back ? <Link to={back}>← Back{back.startsWith("/stocks") ? " to all stocks" : ""}</Link>
          : from ? <Link to={`/tree?node=${from}`}>← Back to sector</Link> : <Link to="/stocks">← All stocks</Link>}
      </div>
      <div className="row between wrap">
        <div>
          <h1>{c.symbol} <span className="muted thin">· {c.name}</span></h1>
          <div className="small muted">
            ISIN {c.isin} · Series {c.series || "—"} · Listed {date(c.listing_date)} · Primary: {h.primary_path || "—"}
            {(h.other_paths || []).length > 0 && <> · Also in: {h.other_paths.join("; ")}</>}
          </div>
        </div>
        <button className={h.watchlist ? "active" : ""}
          onClick={() => run(() => api(`/api/company/${id}/watchlist`, { method: "POST", body: { on: !h.watchlist } }),
            h.watchlist ? `${c.symbol} removed from watchlist` : `${c.symbol} added to watchlist`)}>
          {h.watchlist ? "★ On watchlist" : "☆ Watchlist"}
        </button>
      </div>

      <YearStatus d={d} />
      {openHolds.length > 0 && (
        <div className="stack">
          {openHolds.map((x) => <HoldCard key={x.id} h={x} showCompany={false} />)}
        </div>
      )}

      <div className="grid2">
        <Card title="Revenue (₹ Cr)">
          {d.revenue.some((r) => r.revenue_cr != null) ? (
            <>
              <VBars rows={[...d.revenue].sort((a, b) => a.fy.localeCompare(b.fy)).map((r) => ({ label: r.fy, value: r.revenue_cr, sub: r.growth_pct }))} />
              <div className="small muted">
                {d.revenue.filter((r) => r.source === "screener" || (r.source_report_fy && r.page != null)).map((r) => (r.source === "screener" ? `${r.fy}: Screener (${r.basis}; no P&L in the ${r.source_report_fy} report)` : `${r.fy}: ${r.source_report_fy} report p. ${r.page}`)).join(" · ")}
                {d.revenue.some((r) => r.mixed_source) && " · growth uses figures from two reports"}
              </div>
            </>
          ) : <div className="muted pad">No revenue imported yet.</div>}
        </Card>
        <Card title="Sector exposure (% of revenue)">
          {exposure.length ? (
            <table className="table compact">
              <thead><tr><th>Sector</th><th className="num">{older}</th><th className="num">{newer}</th><th style={{ width: "40%" }} /></tr></thead>
              <tbody>{exposure.map((e) => (
                <tr key={e.sector} title={`${e.sector}: ${pct(e.old)} → ${pct(e.new)}`}>
                  <td>{e.sector}</td><td className="num muted">{pct(e.old)}</td><td className="num">{pct(e.new)}</td>
                  <td><div className="hbar-track"><div className={`hbar ${e.sector === "Unclassified" ? "muted-bar" : ""}`} style={{ width: `${Math.max(0.5, e.new ?? e.old ?? 0)}%` }} /></div></td>
                </tr>
              ))}</tbody>
            </table>
          ) : <div className="muted pad">No revenue shares yet.</div>}
        </Card>
      </div>

      <div id="company-tabs" />
      <Tabs value={tab} onChange={(t) => setParam("tab", t)} tabs={[
        { id: "businesses", label: `Businesses (${rows.length})` },
        { id: "json", label: "Businesses JSON (edit)" },
        { id: "report", label: "Annual reports & files" },
        { id: "history", label: "Pipeline & holds" },
        { id: "notes", label: `Notes (${d.notes.length})` },
      ]} />

      {tab === "businesses" && <Businesses d={d} rows={rows} id={id} />}
      {tab === "json" && <PerYear d={d} open={params.get("fy")}>{(fy) => <BusinessEditor symbol={c.symbol} fy={fy} />}</PerYear>}
      {tab === "report" && <ReportFiles d={d} open={params.get("fy")} />}
      {tab === "history" && <History d={d} />}
      {tab === "notes" && <Notes d={d} id={id} />}

      <DeleteStock symbol={c.symbol} />
    </div>
  );
}

// Red section at the bottom: delete every trace of the stock (cannot be undone).
// Shows the dry run first; the button works only when the symbol is typed exactly.
function DeleteStock({ symbol }) {
  const navigate = useNavigate();
  const { toast, reload } = useApp();
  const [open, setOpen] = useState(false);
  const [preview, setPreview] = useState(null);
  const [err, setErr] = useState(null);
  const [typed, setTyped] = useState("");
  const [block, setBlock] = useState(false);
  const [prune, setPrune] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);

  useEffect(() => {
    if (!open || preview) return;
    api(`/api/stocks/${symbol}/delete-preview`).then(setPreview).catch((e) => setErr(e.message));
  }, [open, preview, symbol]);

  const remove = async () => {
    setBusy(true); setErr(null);
    try {
      const r = await api(`/api/stocks/${symbol}/delete`, { method: "POST",
        body: { confirm: typed, block, prune_empty_nodes: prune } });
      if (r.ok) {
        toast("success", r.message);
        reload();
        navigate("/");
      } else {
        setResult(r);   // the scan found leftovers: stay and list them
        reload();
      }
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <details className="card danger-zone" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary><strong>Delete this stock</strong> <span className="small muted">· removes every trace of {symbol}; cannot be undone</span></summary>
      <div className="stack" style={{ marginTop: 10 }}>
        {err && <div className="alert error">{err}</div>}
        {!preview && !err && <Loading />}
        {preview && <pre className="purge-plan">{preview.text}</pre>}
        {result && (
          <div className="alert error">
            <strong>{result.message}</strong>
            <ul>{result.left.map((x) => <li key={x}>{x}</li>)}</ul>
            {result.problems?.length > 0 && <ul>{result.problems.map((x) => <li key={x}>{x}</li>)}</ul>}
            <Link to="/">Go to the Dashboard</Link>
          </div>
        )}
        {preview && !result && (
          <>
            <label className="row"><input type="checkbox" checked={block} onChange={(e) => setBlock(e.target.checked)} />
              Block it from coming back <span className="small muted">(adds it to exclude_symbols in config.yaml)</span></label>
            <label className="row"><input type="checkbox" checked={prune} onChange={(e) => setPrune(e.target.checked)} />
              Retire sectors left empty</label>
            <div className="row wrap">
              <input value={typed} onChange={(e) => setTyped(e.target.value)} placeholder={`Type ${symbol} to delete`}
                aria-label={`Type ${symbol} to delete`} autoComplete="off" spellCheck={false} />
              <button className="danger" disabled={typed !== symbol || busy} onClick={remove}>
                {busy ? "Deleting…" : `Delete ${symbol}`}
              </button>
            </div>
          </>
        )}
      </div>
    </details>
  );
}

// One row per business over both years (matched by name). The older-year revenue comes
// from the older report, or from the newer report's comparative column.
function mergeBusinesses(d, older, newer) {
  const map = new Map();
  for (const [fy, key] of [[newer, "n"], [older, "o"]]) {
    for (const b of d.businesses[fy] || []) {
      const k = b.business.trim().toLowerCase();
      if (!map.has(k)) map.set(k, { business: b.business });
      map.get(k)[key] = b;
    }
  }
  return [...map.values()].map((r) => {
    const n = r.n, o = r.o;
    const revOld = o?.revenue_cr ?? n?.revenue_prev_cr ?? null;
    const revNew = n?.revenue_cr ?? null;
    const growth = n?.growth_pct ?? (revNew != null && revOld ? Math.round((revNew / revOld - 1) * 1000) / 10 : null);
    const shareOld = o?.share ?? null, shareNew = n?.share ?? null;
    return { ...r, main: n || o, revOld, revNew, growth, shareOld, shareNew,
             change: shareOld != null && shareNew != null ? Math.round((shareNew - shareOld) * 10) / 10 : null };
  }).sort((a, b) => (b.revNew ?? b.revOld ?? -1) - (a.revNew ?? a.revOld ?? -1));
}

function mergeExposure(d, older, newer) {
  const map = new Map();
  for (const e of d.exposure[older] || []) map.set(e.sector, { sector: e.sector, old: e.share, new: null });
  for (const e of d.exposure[newer] || []) map.set(e.sector, { ...(map.get(e.sector) || { sector: e.sector, old: null }), new: e.share });
  return [...map.values()].sort((a, b) => (b.new ?? b.old ?? 0) - (a.new ?? a.old ?? 0));
}

// The year-specific tools (one file per year) as one section per year, newest first.
function PerYear({ d, open, children }) {
  const years = Object.keys(d.years).sort().reverse();
  return (
    <div className="stack">
      {years.map((fy, i) => (
        <details key={fy} className="card" open={open ? open === fy : i === 0}>
          <summary><strong>{fy}</strong> <span className="small muted">— year ended 31 March 20{fy.slice(2)}</span></summary>
          <div className="pad">{children(fy)}</div>
        </details>
      ))}
    </div>
  );
}

function YearStatus({ d }) {
  const byFy = Object.fromEntries(d.pipeline.map((p) => [p.fy, p]));
  return (
    <div className="year-strip">
      {Object.entries(d.years).sort().reverse().map(([fy, y]) => {
        const p = byFy[fy];
        return (
          <div key={fy} className="year-box">
            <div className="row between"><strong>{fy}</strong>{p ? <StageBadge stage={p.stage} /> : <Badge>not fetched</Badge>}</div>
            <div className="small">
              <span className={y.report_files.length ? "pos" : "muted"}>{y.report_files.length ? "✓" : "✕"} report PDF</span>{" · "}
              <span className={y.pages_txt ? "pos" : "muted"}>{y.pages_txt ? "✓" : "✕"} pages</span>{" · "}
              <span className={y.businesses_json ? "pos" : "muted"}>{y.businesses_json ? "✓" : "✕"} businesses JSON</span>
            </div>
            {p?.message && <div className="small muted clamp" title={p.message}>{p.message}</div>}
            {p?.report_deleted_at && <div className="small muted">report deleted {date(p.report_deleted_at)}</div>}
            {(d.waiting || []).filter((w) => w.fy === fy).map((w) => (
              <div key={w.id} className="small muted">
                {fy}: waiting: {w.reason}{w.expected_by ? ` (expected by ${date(w.expected_by)})` : ""}
                {w.overdue && <span className="overdue"> · overdue</span>} · <Link to="/waiting">Waiting tab</Link>
              </div>
            ))}
          </div>
        );
      })}
    </div>
  );
}

function evidence(d, fy, page, row) {
  // a figure from outside the annual report (revenue_table "external"): link to its source
  if (row?.source === "external" && row.source_url) {
    return <a href={row.source_url} target="_blank" rel="noreferrer" title="Revenue figure from outside the annual report">external source</a>;
  }
  if (page == null || page === 0) return null;
  const local = d.years[fy]?.report_files?.[0];
  if (local) return <a href={fileUrl(d.company.symbol, local, page)} target="_blank" rel="noreferrer">p. {page}</a>;
  if (d.years[fy]?.nse_url) return <a href={`${d.years[fy].nse_url}#page=${page}`} target="_blank" rel="noreferrer">p. {page} (NSE)</a>;
  return <span>p. {page}</span>;
}

function Businesses({ d, rows, id }) {
  const { run, older, newer, meta } = useApp();
  const [moving, setMoving] = useState(null);
  const [target, setTarget] = useState(null);
  const limit = meta?.share_move_points ?? 15;
  if (!rows.length) return <Empty hint="python cli.py import --all">No businesses imported yet. Edit or create the businesses JSON in the next tab.</Empty>;
  const all = rows.flatMap((r) => [r.n, r.o]).filter(Boolean);
  return (
    <Card>
      <table className="table">
        <thead><tr>
          <th>Business</th><th>Sector path</th><th className="num">Rev {older}</th><th className="num">Rev {newer}</th>
          <th className="num">Growth</th><th className="num">Share {older}</th><th className="num">Share {newer}</th><th className="num">Δ pts</th>
          <th>Role</th><th>Evidence</th><th />
        </tr></thead>
        <tbody>
          {rows.map((r) => {
            const b = r.main;
            return (
              <tr key={r.business} className={r.change != null && Math.abs(r.change) > limit ? "row-warn" : ""}>
                <td><strong>{r.business}</strong><div className="small muted">{!r.n ? `only in ${older}` : !r.o && d.businesses[older]?.length ? `new in ${newer}` : ""}</div></td>
                <td className="small">{b.path || "—"}{b.waiting_proposal && <> <Badge color="orange" title="waiting for approval">⏳ {b.waiting_proposal}</Badge></>}</td>
                <td className="num muted">{num(r.revOld)}</td>
                <td className="num">{num(r.revNew)}</td>
                <td className="num"><Growth v={r.growth} /></td>
                <td className="num muted">{pct(r.shareOld)}</td>
                <td className="num">{pct(r.shareNew)}</td>
                <td className="num">{r.change == null ? "—" : `${r.change > 0 ? "+" : ""}${r.change.toFixed(1)}`}</td>
                <td><Badge color={b.role === "Primary" ? "blue" : "gray"}>{b.role || "—"}</Badge></td>
                <td className="small">
                  {r.n && evidence(d, newer, r.n.page, r.n) && <div>{newer}: {evidence(d, newer, r.n.page, r.n)}</div>}
                  {r.o && evidence(d, older, r.o.page, r.o) && <div className="muted">{older}: {evidence(d, older, r.o.page, r.o)}</div>}
                </td>
                <td><button className="link" onClick={() => { setMoving(moving === b.link_id ? null : b.link_id); setTarget(null); }}>Move</button></td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {moving && (
        <div className="row gap pad">
          Move <strong>{all.find((b) => b.link_id === moving)?.business}</strong> to
          <NodePicker value={target} onChange={setTarget} />
          <button className="primary" disabled={!target} onClick={async () => {
            if (await run(() => api(`/api/links/${moving}/move`, { method: "POST", body: { node_id: target } }))) setMoving(null);
          }}>Save</button>
          <button onClick={() => setMoving(null)}>Cancel</button>
        </div>
      )}
      <div className="pad small muted">Highlighted rows: share moved more than {limit} points. {older} revenue comes from the {older} report, or from the {newer} report's previous-year column.</div>
      {d.proposals_waiting > 0 && <div className="small"><Link to={`/approvals?company=${id}`}>Open the approval queue for this company →</Link></div>}
    </Card>
  );
}

function ReportFiles({ d, open }) {
  const sym = d.company.symbol;
  return (
    <div className="stack">
      <PerYear d={d} open={open}>{(fy) => <YearReport d={d} fy={fy} />}</PerYear>
      <Card title={`All files in data/${sym}/`}>
        {d.files.length === 0 ? <div className="muted pad">No files yet.</div> : (
          <table className="table compact">
            <thead><tr><th>File</th><th>Type</th><th className="num">Size</th><th>Modified</th></tr></thead>
            <tbody>
              {d.files.map((f) => (
                <tr key={f.name}>
                  <td><a href={fileUrl(sym, f.name)} target="_blank" rel="noreferrer">{f.name}</a></td>
                  <td className="small muted">{f.kind}</td><td className="num">{bytes(f.size)}</td><td className="small">{datetime(f.modified)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
      {d.financials.length > 0 && (
        <Card title="Company financials (from imports)">
          <table className="table compact">
            <thead><tr>{Object.keys(d.financials[0]).filter((k) => !["id", "company_id"].includes(k)).map((k) => <th key={k}>{k}</th>)}</tr></thead>
            <tbody>{d.financials.map((r, i) => (
              <tr key={i}>{Object.entries(r).filter(([k]) => !["id", "company_id"].includes(k)).map(([k, v]) => <td key={k} className="small">{typeof v === "number" ? num(v) : String(v ?? "—")}</td>)}</tr>
            ))}</tbody>
          </table>
        </Card>
      )}
    </div>
  );
}

function YearReport({ d, fy }) {
  const { run } = useApp();
  const navigate = useNavigate();
  const sym = d.company.symbol;
  const y = d.years[fy];
  const job = async (path, body, label) => {
    const j = await run(() => api(path, { method: "POST", body }), label);
    if (j?.id) navigate(`/jobs?job=${j.id}`);
  };
  const stage = d.pipeline.find((p) => p.fy === fy)?.stage;
  const item = { items: [{ company_id: d.company.id, fy }] };
  return (
    <div className="stack">
      <div className="row gap wrap">
        {y.report_files.map((f) => <a key={f} className="button" href={fileUrl(sym, f)} target="_blank" rel="noreferrer">Open {f}</a>)}
        {y.nse_url && <a className="button" href={y.nse_url} target="_blank" rel="noreferrer">NSE copy</a>}
        {y.pages_txt && <a className="button" href={fileUrl(sym, `pages_${fy}.txt`)} target="_blank" rel="noreferrer">Extracted pages</a>}
      </div>
      <div className="row gap wrap">
        <button onClick={() => job("/api/jobs/fetch", { symbols: [sym], recheck: true }, `Downloading ${sym} again (live)…`)}>Download again from NSE</button>
        <button disabled={!y.report_files.length} onClick={() => job("/api/jobs/extract", { symbols: [sym], fy, force: true }, `Re-extracting ${sym} ${fy}…`)}>Re-extract pages</button>
        <button disabled={!y.pages_txt} onClick={() => run(() => api("/api/pipeline/requeue", { method: "POST", body: item }))}>Re-queue for AI</button>
        <button disabled={!y.businesses_json} onClick={() => job("/api/jobs/import", { symbols: [sym], fy, replace_manual: true }, `Re-importing ${sym} ${fy}…`)}>Re-import JSON</button>
        {stage === "imported" && y.report_files.length > 0 && (
          <ConfirmButton onConfirm={() => run(() => api("/api/pipeline/delete-reports", { method: "POST", body: item }))}>Delete report now</ConfirmButton>
        )}
      </div>
      <h4>Upload the {fy} annual report (replaces a damaged / wrong / missing file)</h4>
      <UploadReport symbol={sym} fy={fy} />
    </div>
  );
}

function History({ d }) {
  return (
    <div className="stack">
      <Card title="Pipeline status">
        {d.pipeline.length === 0 ? <div className="muted pad">Not fetched yet.</div> : (
          <table className="table compact">
            <thead><tr><th>FY</th><th>Stage</th><th>Message</th><th>Report deleted</th></tr></thead>
            <tbody>{d.pipeline.map((p) => (
              <tr key={p.fy}><td>{p.fy}</td><td><StageBadge stage={p.stage} /></td><td className="small">{p.message || "—"}</td><td className="small">{date(p.report_deleted_at)}</td></tr>
            ))}</tbody>
          </table>
        )}
      </Card>
      <Card title={`Holds (${d.holds.length})`}>
        {d.holds.length === 0 ? <div className="muted pad">Never held.</div> : d.holds.map((h) => <HoldCard key={h.id} h={h} showCompany={false} />)}
      </Card>
    </div>
  );
}

function Notes({ d, id }) {
  const { run } = useApp();
  const [text, setText] = useState("");
  useEffect(() => setText(""), [id]);
  return (
    <Card title="Notes">
      <div className="stack">
        <textarea rows={3} placeholder="Write a note" value={text} onChange={(e) => setText(e.target.value)} />
        <div><button className="primary" disabled={!text.trim()} onClick={async () => {
          if (await run(() => api(`/api/company/${id}/notes`, { method: "POST", body: { body: text } }))) setText("");
        }}>Add note</button></div>
        {d.notes.map((n, i) => <div key={i} className="note"><strong>{date(n.created_at)}</strong> — {n.body}</div>)}
      </div>
    </Card>
  );
}
