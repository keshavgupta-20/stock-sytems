import { useEffect, useState } from "react";
import { api } from "../api";
import { growth, growthClass, num } from "../format";

export const STAGE_COLORS = {
  imported: "green", extracted: "blue", queued_ai: "blue", ai_done: "blue", needs_ocr: "red",
  import_failed: "red", not_filed: "gray", downloaded: "orange", pending: "gray", on_hold: "red",
  skipped: "gray", waiting: "purple",
  // remote OCR still reading the report: a machine state, not a hold
  ocr_pending: "orange", ocr_processing: "blue",
};

export const Badge = ({ color = "gray", children, title }) => (
  <span className={`badge ${color}`} title={title}>{children}</span>
);
export const StageBadge = ({ stage }) => <Badge color={STAGE_COLORS[stage] || "gray"}>{stage}</Badge>;
export const Growth = ({ v }) => <span className={growthClass(v)}>{growth(v)}</span>;

export function Card({ title, actions, children, className = "" }) {
  return (
    <section className={`card ${className}`}>
      {(title || actions) && (
        <header className="card-head">
          {title && <h3>{title}</h3>}
          {actions && <div className="row gap">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export const Loading = () => <div className="muted pad">Loading…</div>;
export const ErrorBox = ({ error }) => (error ? <div className="alert error">{error}</div> : null);
export const Empty = ({ children, hint }) => (
  <div className="empty">
    {children}
    {hint && <code className="hint">{hint}</code>}
  </div>
);

// First click arms, second click within 4 s runs.
export function ConfirmButton({ onConfirm, children, className = "", disabled, title }) {
  const [armed, setArmed] = useState(false);
  useEffect(() => {
    if (!armed) return;
    const t = setTimeout(() => setArmed(false), 4000);
    return () => clearTimeout(t);
  }, [armed]);
  return (
    <button className={`${className} ${armed ? "danger" : ""}`} disabled={disabled} title={title}
      onClick={() => (armed ? (setArmed(false), onConfirm()) : setArmed(true))}>
      {armed ? "Click again to confirm" : children}
    </button>
  );
}

// Single-series horizontal bars. rows: [{label, value, muted?, title?}]
export function HBars({ rows, unit = "", max }) {
  const top = max ?? Math.max(1, ...rows.map((r) => r.value || 0));
  return (
    <div className="hbars" role="table">
      {rows.map((r) => (
        <div className="hbar-row" role="row" key={r.label} title={r.title || `${r.label}: ${num(r.value)}${unit}`}>
          <div className="hbar-label" role="cell">{r.label}</div>
          <div className="hbar-track" role="cell">
            <div className={`hbar ${r.muted ? "muted-bar" : ""}`}
              style={{ width: `${Math.max(0.5, ((r.value || 0) / top) * 100)}%` }} />
          </div>
          <div className="hbar-value" role="cell">{num(r.value)}{unit}</div>
        </div>
      ))}
    </div>
  );
}

// Single-series vertical bars (e.g. revenue by year), value label on top.
export function VBars({ rows, unit = "" }) {
  const top = Math.max(1, ...rows.map((r) => r.value || 0));
  return (
    <div className="vbars">
      {rows.map((r) => (
        <div className="vbar-col" key={r.label} title={`${r.label}: ${num(r.value)}${unit}`}>
          <div className="vbar-value">{num(r.value)}</div>
          <div className="vbar-track">
            <div className="vbar" style={{ height: `${Math.max(1, ((r.value || 0) / top) * 100)}%` }} />
          </div>
          <div className="vbar-label">{r.label}{r.sub && <div className="small"><Growth v={r.sub} /></div>}</div>
        </div>
      ))}
    </div>
  );
}

// Searchable picker over approved tree nodes (full paths).
export function NodePicker({ value, onChange, level, exclude = [], placeholder = "Choose a node…" }) {
  const [opts, setOpts] = useState([]);
  useEffect(() => {
    api(`/api/nodes/options${level ? `?level=${level}` : ""}`).then(setOpts).catch(() => setOpts([]));
  }, [level]);
  return (
    <select value={value ?? ""} onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)}>
      <option value="">{placeholder}</option>
      {opts.filter((o) => !exclude.includes(o.id)).map((o) => (
        <option key={o.id} value={o.id}>{o.path}</option>
      ))}
    </select>
  );
}

export function Tabs({ tabs, value, onChange }) {
  return (
    <div className="tabs">
      {tabs.map((t) => (
        <button key={t.id} className={`tab ${value === t.id ? "active" : ""}`} onClick={() => onChange(t.id)}>
          {t.label}
        </button>
      ))}
    </div>
  );
}
