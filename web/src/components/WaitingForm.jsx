import { useState } from "react";
import { api } from "../api";
import { useApp } from "../context";

export const QUICK_REASONS = ["Year ends in December, report not out yet", "Company files late"];

// Reason (required), expected-by date and note for moving holds to the Waiting tab.
export default function WaitingForm({ onSubmit, onCancel, submitLabel = "Move" }) {
  const [reason, setReason] = useState("");
  const [expected, setExpected] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const ok = reason.trim().length >= 3;
  const submit = async () => {
    setBusy(true);
    try { await onSubmit({ reason: reason.trim(), expected_by: expected || null, note: note.trim() }); } finally { setBusy(false); }
  };
  return (
    <div className="waiting-form stack">
      <div className="row gap wrap small">
        {QUICK_REASONS.map((r) => (
          <button key={r} type="button" className={`chip ${reason === r ? "active" : ""}`} onClick={() => setReason(r)}>{r}</button>
        ))}
      </div>
      <label>Reason <span className="small muted">(required)</span>
        <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Why it waits, e.g. year ends in December" /></label>
      <div className="row gap wrap">
        <label>Expected by <input type="date" value={expected} onChange={(e) => setExpected(e.target.value)} /></label>
        <label className="grow">Note <input value={note} onChange={(e) => setNote(e.target.value)} /></label>
      </div>
      {!ok && reason && <div className="small neg">Give a reason of at least 3 characters.</div>}
      <div className="row gap">
        <button className="primary" disabled={!ok || busy} onClick={submit}>{submitLabel}</button>
        <button onClick={onCancel} disabled={busy}>Cancel</button>
      </div>
    </div>
  );
}

// Move holds to Waiting, with a 10 s Undo in the toast. Returns true when moved.
export function useMoveToWaiting() {
  const { toast, reload } = useApp();
  return async (holdIds, form, label) => {
    try {
      const r = await api(holdIds.length === 1 ? `/api/holds/${holdIds[0]}/move-to-waiting` : "/api/holds/move-to-waiting",
        { method: "POST", body: holdIds.length === 1 ? form : { ...form, ids: holdIds } });
      reload();
      toast("success", `${label || r.message.replace(" moved to Waiting", "")} moved to Waiting`, {
        ms: 10000,
        action: { label: "Undo", onClick: async () => {
          try {
            await api("/api/waiting/move-to-hold", { method: "POST", body: { ids: r.ids, note: "undo" } });
            toast("success", "Moved back to Holds & uploads");
          } catch (e) { toast("error", e.message); }
          reload();
        } },
      });
      return true;
    } catch (e) {
      toast("error", e.message);
      return false;
    }
  };
}
