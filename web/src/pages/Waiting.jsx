import { useMemo, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { api } from "../api";
import { Card, ConfirmButton, ErrorBox, Loading } from "../components/ui";
import { useApi, useApp } from "../context";
import { date } from "../format";

// Stocks the owner set aside until their report is out. Nothing runs for them.
export default function Waiting() {
  const { run } = useApp();
  const location = useLocation();
  const { data, error, loading } = useApi("/api/waiting");
  const [q, setQ] = useState("");
  const [overdueOnly, setOverdueOnly] = useState(false);
  const [sel, setSel] = useState(new Set());
  const [editing, setEditing] = useState(null);     // waiting id
  const [backing, setBacking] = useState(null);     // waiting id asking for a note

  const rows = useMemo(() => {
    const s = q.trim().toLowerCase();
    return (data || []).filter((r) => (!overdueOnly || r.overdue)
      && (!s || `${r.symbol} ${r.name || ""} ${r.reason}`.toLowerCase().includes(s)));
  }, [data, q, overdueOnly]);

  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} />;
  const live = new Set((data || []).map((r) => r.id));
  const chosen = [...sel].filter((id) => live.has(id));
  const pick = (id, on) => setSel((s) => { const n = new Set(s); on ? n.add(id) : n.delete(id); return n; });
  const back = { back: location.pathname + location.search };
  const toHolds = (ids, note) => run(() => api("/api/waiting/move-to-hold", { method: "POST", body: { ids, note } }))
    .then((r) => { if (r) setSel(new Set()); setBacking(null); });

  return (
    <div className="stack">
      <div className="row between">
        <h2>Waiting <span className="muted thin">({data.length})</span></h2>
        <ConfirmButton disabled={!chosen.length} onConfirm={() => toHolds(chosen, "")}>
          Move selected to Holds{chosen.length ? ` (${chosen.length})` : ""}</ConfirmButton>
      </div>
      <div className="small muted">Stocks you have set aside until their report is out. Nothing runs for them until you move them back.</div>
      <div className="row gap wrap">
        <input className="grow" placeholder="Search symbol, company or reason…" value={q} onChange={(e) => setQ(e.target.value)} />
        <label className="row gap small"><input type="checkbox" checked={overdueOnly} onChange={(e) => setOverdueOnly(e.target.checked)} /> Overdue only</label>
      </div>
      <Card>
        {rows.length === 0 ? <div className="muted pad">{data.length ? "No waiting stock matches." : "Nothing waiting."}</div> : (
          <table className="table compact">
            <thead><tr>
              <th><input type="checkbox" aria-label="select all" checked={rows.length > 0 && rows.every((r) => sel.has(r.id))}
                onChange={(e) => setSel(e.target.checked ? new Set(rows.map((r) => r.id)) : new Set())} /></th>
              <th>Symbol</th><th>Company</th><th>Year</th><th>Reason</th><th>Expected by</th><th className="num">Waiting</th><th>Came from hold</th><th>Actions</th>
            </tr></thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.id}>
                  <td><input type="checkbox" aria-label={`select ${r.symbol}`} checked={sel.has(r.id)} onChange={(e) => pick(r.id, e.target.checked)} /></td>
                  <td>{r.company_id ? <Link to={`/company/${r.company_id}`} state={back}><strong>{r.symbol}</strong></Link> : <strong>{r.symbol}</strong>}</td>
                  <td className="small">{r.name}</td>
                  <td>{r.fy}</td>
                  <td className="small">
                    {editing === r.id ? <EditRow r={r} onDone={() => setEditing(null)} /> : <>{r.reason}{r.owner_note && <div className="muted">{r.owner_note}</div>}</>}
                  </td>
                  <td className={r.overdue ? "overdue" : ""}>{r.expected_by ? date(r.expected_by) : "—"}{r.overdue && " · overdue"}</td>
                  <td className="num">{r.days_waiting} {r.days_waiting === 1 ? "day" : "days"}</td>
                  <td className="small"><code>{r.hold_reason || "—"}</code></td>
                  <td>
                    {backing === r.id ? (
                      <BackForm onCancel={() => setBacking(null)} onSubmit={(note) => toHolds([r.id], note)} />
                    ) : (
                      <div className="row gap">
                        <button onClick={() => setBacking(r.id)}>Move to Holds</button>
                        <button onClick={() => setEditing(editing === r.id ? null : r.id)}>Edit</button>
                        <RemoveButton r={r} />
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </div>
  );
}

function BackForm({ onSubmit, onCancel }) {
  const [note, setNote] = useState("");
  return (
    <div className="stack">
      <input placeholder="Note (optional), e.g. report is out" value={note} onChange={(e) => setNote(e.target.value)} />
      <div className="row gap"><button className="primary" onClick={() => onSubmit(note)}>Move</button><button onClick={onCancel}>Cancel</button></div>
    </div>
  );
}

function RemoveButton({ r }) {
  const { run } = useApp();
  const [asking, setAsking] = useState(false);
  if (!asking) return <button onClick={() => setAsking(true)}>Remove</button>;
  return (
    <div className="stack small">
      <span>Remove {r.symbol} {r.fy} from Waiting? It will not go back to Holds.</span>
      <div className="row gap">
        <button className="danger" onClick={() => run(() => api(`/api/waiting/${r.id}/remove`, { method: "POST", body: { note: "" } }))}>Remove</button>
        <button onClick={() => setAsking(false)}>Cancel</button>
      </div>
    </div>
  );
}

function EditRow({ r, onDone }) {
  const { run } = useApp();
  const [reason, setReason] = useState(r.reason);
  const [expected, setExpected] = useState(r.expected_by || "");
  const [note, setNote] = useState(r.owner_note || "");
  const save = async () => {
    const ok = await run(() => api(`/api/waiting/${r.id}`, { method: "PATCH", body: { reason, expected_by: expected || null, note } }));
    if (ok) onDone();
  };
  return (
    <div className="stack">
      <input value={reason} onChange={(e) => setReason(e.target.value)} aria-label="reason" />
      <input type="date" value={expected} onChange={(e) => setExpected(e.target.value)} aria-label="expected by" />
      <input placeholder="Note" value={note} onChange={(e) => setNote(e.target.value)} aria-label="note" />
      <div className="row gap"><button className="primary" disabled={reason.trim().length < 3} onClick={save}>Save</button><button onClick={onDone}>Cancel</button></div>
    </div>
  );
}
