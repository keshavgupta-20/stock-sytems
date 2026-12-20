import { vi } from "vitest";

// jsdom has no scrolling
window.scrollTo = () => {};

// fetch stub: answers by path prefix with JSON; counts calls per path
export function mockApi(routes) {
  const calls = [];
  const fn = vi.fn(async (url, opts = {}) => {
    const path = String(url);
    calls.push(path);
    const key = Object.keys(routes).sort((a, b) => b.length - a.length).find((k) => path.startsWith(k));
    if (!key) return new Response(JSON.stringify({ detail: `no mock for ${path}` }), { status: 404, headers: { "content-type": "application/json" } });
    const body = typeof routes[key] === "function" ? await routes[key](path, opts) : routes[key];
    return new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } });
  });
  fn.calls = calls;
  globalThis.fetch = fn;
  return fn;
}

export const META = { years: ["FY25", "FY26"], companies: 250, running_jobs: [], db_path: "x.db", queue_lines: 0 };

export function stockRows(n) {
  return Array.from({ length: n }, (_, i) => ({
    company_id: i + 1, symbol: `S${String(i + 1).padStart(3, "0")}`, name: `Company ${i + 1}`,
    sector: "Automobiles", primary_path: "Automobiles", primary_node_id: 1,
    revenue_old: 1000 - i, revenue_new: 1000 - i, growth_pct: 0, businesses: 1,
    watchlist: false, on_hold: false, stage_new: "imported", stage_old: "imported",
  }));
}
