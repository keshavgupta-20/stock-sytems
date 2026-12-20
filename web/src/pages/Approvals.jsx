import { useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, fileUrl } from "../api";
import HoldCard from "../components/HoldCard";
import WaitingForm, { useMoveToWaiting } from "../components/WaitingForm";
import { Badge, Card, ConfirmButton, ErrorBox, Loading, NodePicker, Tabs } from "../components/ui";
import { useApp, useApi } from "../context";

export default function Approvals() {
  const [params, setParams] = useSearchParams();
  const tab = params.get("tab") === "holds" ? "holds" : "proposals";
  const { meta } = useApp();
  return (
    <div className="stack">
      <h2>Approval queue</h2>
      <Tabs value={tab} onChange={(t) => setParams({ tab: t })} tabs={[
        { id: "proposals", label: `Proposals (${meta?.pending_proposals ?? "…"})` },
        { id: "holds", label: `Holds (${meta?.open_holds ?? "…"})` },
      ]} />
      {tab === "proposals" ? <Proposals company={params.get("company")} /> : <Holds />}
    </div>
  );
}

function Proposals({ company: initialCompany }) {
  const { run } = useApp();
  const [company, setCompany] = useState(initialCompany || "");
  const [level, setLevel] = useState("");
  const [sel, setSel] = useState(new Set());
  const [branch, setBranch] = useState(false);
  const q = new URLSearchParams();
  if (company) q.set("company_id", company);
  if (level) q.set("level", level);
  const { data, error, loading } = useApi(`/api/proposals?${q}`);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  if (data.total === 0) return <div className="alert ok">✔ No pending proposals</div>;

  const props = data.proposals;
  const ready = props.filter((p) => p.ready);
  const groups = {};
  for (const p of props) (groups[p.level > 1 ? p.parent_path : "New sector"] ||= []).push(p);
  const toggle = (id) => setSel((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });

  return (
    <div className="stack">
      <div className="row gap wrap">
        <select value={company} onChange={(e) => setCompany(e.target.value)}>
          <option value="">All companies</option>
          {data.companies.map((c) => <option key={c.id} value={c.id}>{c.symbol}</option>)}
        </select>
        <select value={level} onChange={(e) => setLevel(e.target.value)}>
          <option value="">All levels</option>{[1, 2, 3, 4, 5].map((l) => <option key={l} value={l}>Level {l}</option>)}
        </select>
        <button onClick={() => setSel(new Set(ready.map((p) => p.id)))}>Select all ready ({ready.length})</button>
        <label className="check"><input type="checkbox" checked={branch} onChange={(e) => setBranch(e.target.checked)} /> include all sub-levels</label>
        <button className="primary" disabled={!sel.size} onClick={async () => {
          if (await run(() => api("/api/proposals/bulk-approve", { method: "POST", body: { ids: [...sel], branch } }))) setSel(new Set());
        }}>Approve selected ({sel.size})</button>
      </div>
      {props.length === 0 && <div className="muted pad">No pending proposals match the filter.</div>}
      {Object.entries(groups).sort().map(([g, list]) => (
        <div key={g} className="stack">
          <h3>{g}</h3>
          {list.sort((a, b) => b.waiting_links - a.waiting_links).map((p) => (
            <ProposalCard key={p.id} p={p} checked={sel.has(p.id)} onCheck={() => toggle(p.id)} />
          ))}
        </div>
      ))}
    </div>
  );
}

function ProposalCard({ p, checked, onCheck }) {
  const { run } = useApp();
  const [name, setName] = useState(p.name);
  const [target, setTarget] = useState(null);
  const post = (path, body) => run(() => api(`/api/proposals/${p.id}/${path}`, { method: "POST", body }));
  return (
    <div className="card">
      <div className="row between">
        <label className="check">
          {p.ready && <input type="checkbox" checked={checked} onChange={onCheck} />}
          <strong>NEW LEVEL {p.level}: {p.name}</strong>
        </label>
        {p.ready ? <Badge color="green">ready ✔</Badge> : <Badge color="orange">waiting for parent #{p.parent_proposal_id}</Badge>}
      </div>
      <div className="small">Under: {p.parent_path}</div>
      <div>"{p.description || ""}"{p.symbol ? <span className="muted"> · from <Link to={`/company/by-symbol/${p.symbol}`}>{p.symbol}</Link> {p.fy}</span>
        : <span className="muted"> · from several companies</span>}
        {p.page != null && <> · {p.report_path ? <a href={fileUrl(p.symbol, p.report_path.split("/").pop(), p.page)} target="_blank" rel="noreferrer">page {p.page}</a>
          : p.nse_url ? <a href={`${p.nse_url}#page=${p.page}`} target="_blank" rel="noreferrer">page {p.page} (NSE)</a> : `page ${p.page}`}</>}
      </div>
      {p.reason && <div className="small muted">Reason: {p.reason}</div>}
      {p.closest?.length > 0 && <div className="small muted">Closest: {p.closest.map((c) => `${c.path.split(" > ").pop()} (${c.score})`).join(" · ")}</div>}
      <div className="small muted">{p.waiting_links} businesses waiting{p.companies?.length ? ` · used by ${p.companies.join(", ")}` : ""}</div>
      <div className="row gap wrap pad-y">
        <button className="primary" disabled={!p.ready} onClick={() => post("approve")}>Approve</button>
        {p.below > 0 && <button disabled={!p.ready} onClick={() => run(() => api(`/api/proposals/${p.id}/approve?branch=true`, { method: "POST" }))}>Approve + {p.below} below</button>}
        <input value={name} onChange={(e) => setName(e.target.value)} disabled={!p.ready} />
        <button disabled={!p.ready || !name.trim() || name === p.name} onClick={() => post("rename", { name })}>Approve as new name</button>
        <NodePicker value={target} onChange={setTarget} level={p.level} placeholder="Merge into…" />
        <ConfirmButton disabled={!p.ready || !target} onConfirm={() => post("merge", { target_id: target })}>Merge</ConfirmButton>
        <ConfirmButton disabled={!p.ready} title="Child proposals are rejected too" onConfirm={() => post("reject")}>Reject</ConfirmButton>
      </div>
    </div>
  );
}

export function HoldsPage() {
  return (
    <div className="stack">
      <h2>Holds &amp; uploads</h2>
      <div className="small muted">Stocks the pipeline could not finish. For a failed or damaged download, upload the
        annual report PDF right here: it is checked page by page, renamed to <code>data/SYMBOL/annual_report_FYxx.pdf</code> and
        the stock continues (pages extracted, hold closed).</div>
      <Holds />
    </div>
  );
}

function Holds() {
  const { data, error, loading } = useApi("/api/holds");
  const [sel, setSel] = useState(new Set());
  const [bulkForm, setBulkForm] = useState(false);
  const moveToWaiting = useMoveToWaiting();
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  if (!data.length) return <div className="alert ok">✔ Nothing on hold</div>;
  const titles = { blocked: "Blocked (failed again after replacement)", waiting_owner: "Waiting for you", retrying: "Retrying" };
  const live = new Set(data.map((h) => h.id));
  const chosen = [...sel].filter((id) => live.has(id));
  const pick = (id, on) => setSel((s) => { const n = new Set(s); on ? n.add(id) : n.delete(id); return n; });
  return (
    <div className="stack">
      <div className="small muted">Each failed company-year waits here with the reason and the action needed. Other companies keep running.
        A report that is simply not out yet (e.g. the year ends in December) can be set aside with <strong>Move to Waiting</strong>.</div>
      {chosen.length > 0 && (
        <div className="bulk-bar stack">
          <div className="row gap">
            <strong>{chosen.length} selected</strong>
            <button onClick={() => setBulkForm(!bulkForm)}>Move to Waiting</button>
            <button className="link" onClick={() => { setSel(new Set()); setBulkForm(false); }}>clear</button>
          </div>
          {bulkForm && (
            <WaitingForm submitLabel={`Move ${chosen.length}`} onCancel={() => setBulkForm(false)}
              onSubmit={async (form) => {
                const names = data.filter((h) => chosen.includes(h.id)).map((h) => `${h.symbol} ${h.fy}`).join(", ");
                if (await moveToWaiting(chosen, form, names)) { setSel(new Set()); setBulkForm(false); }
              }} />
          )}
        </div>
      )}
      {["blocked", "waiting_owner", "retrying"].map((s) => {
        const list = data.filter((h) => h.status === s);
        return list.length ? <Card key={s} title={`${titles[s]} (${list.length})`}>
          {list.map((h) => <HoldCard key={h.id} h={h} selected={sel.has(h.id)} onSelect={(on) => pick(h.id, on)} />)}</Card> : null;
      })}
    </div>
  );
}
