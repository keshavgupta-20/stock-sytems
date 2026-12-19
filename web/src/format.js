export const DASH = "—";
export const missing = (v) => v === null || v === undefined || (typeof v === "number" && Number.isNaN(v));
const n1 = new Intl.NumberFormat("en-IN", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
export const money = (v) => (missing(v) ? DASH : `₹${n1.format(v)} Cr`);
export const num = (v) => (missing(v) ? DASH : n1.format(v));
export const pct = (v) => (missing(v) ? DASH : `${Number(v).toFixed(1)}%`);
export const growth = (v) => (missing(v) ? DASH : `${v > 0 ? "+" : ""}${Number(v).toFixed(1)}%`);
export const growthClass = (v) => (missing(v) || v === 0 ? "muted" : v > 0 ? "pos" : "neg");
export const path = (p) => (!p ? DASH : String(p).replaceAll(" > ", " › "));
export function date(v) {
  if (!v) return DASH;
  const d = new Date(String(v).replace(" ", "T"));
  return Number.isNaN(d.getTime()) ? String(v) : d.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric" });
}
export function datetime(v) {
  if (!v) return DASH;
  const d = new Date(String(v).replace(" ", "T"));
  return Number.isNaN(d.getTime()) ? String(v)
    : d.toLocaleString("en-GB", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit" });
}
export const bytes = (b) => (b > 1e6 ? `${(b / 1e6).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1e3))} KB`);

// A positive whole-number id from the URL ("?node=12"), or null for anything else.
export function idParam(v) {
  const n = Number(v);
  return v && Number.isInteger(n) && n > 0 ? n : null;
}
