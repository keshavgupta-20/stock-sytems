import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api } from "./api";

const Ctx = createContext(null);
export const useApp = () => useContext(Ctx);

const POLL_IDLE_MS = 10000;     // sidebar counts when nothing runs
const POLL_BUSY_MS = 3000;      // while a job runs

export function AppProvider({ children }) {
  const [meta, setMeta] = useState(null);
  const [toasts, setToasts] = useState([]);
  // bump -> mounted pages reload their data; keys: only data whose key starts with one of them
  const [reloadSignal, setReloadSignal] = useState({ v: 0, keys: null });
  const [refreshErrors, setRefreshErrors] = useState({});   // hook id -> message
  const tid = useRef(0);
  const busy = useRef(false);

  const refreshMeta = useCallback(async () => {
    try {
      const m = await api("/api/meta");
      busy.current = (m.running_jobs || []).length > 0;
      setMeta(m);
    } catch (e) {
      // keep the last good counts; App shows one "API not reachable" notice
      setMeta((m) => ({ ...(m || {}), error: e.message }));
    }
  }, []);

  // poll /api/meta: every 3 s while a job runs, else every 10 s; never in a hidden tab
  useEffect(() => {
    let timer = null;
    const schedule = () => {
      clearTimeout(timer);
      if (document.visibilityState === "hidden") return;
      timer = setTimeout(async () => { await refreshMeta(); schedule(); },
        busy.current ? POLL_BUSY_MS : POLL_IDLE_MS);
    };
    const onVisible = () => {
      if (document.visibilityState === "visible") refreshMeta().then(schedule);
      else clearTimeout(timer);
    };
    refreshMeta().then(schedule);
    document.addEventListener("visibilitychange", onVisible);
    return () => { clearTimeout(timer); document.removeEventListener("visibilitychange", onVisible); };
  }, [refreshMeta]);

  // opts.action = { label, onClick }: a button in the toast (e.g. Undo); opts.ms = how long
  const toast = useCallback((kind, text, opts = {}) => {
    const id = ++tid.current;
    setToasts((t) => [...t, { id, kind, text, action: opts.action }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), opts.ms ?? (kind === "error" ? 12000 : 5000));
  }, []);
  const dismiss = (id) => setToasts((t) => t.filter((x) => x.id !== id));

  const noteRefresh = useCallback((hookId, message) => {
    setRefreshErrors((m) => {
      if ((m[hookId] ?? null) === (message ?? null)) return m;
      const next = { ...m };
      if (message) next[hookId] = message; else delete next[hookId];
      return next;
    });
  }, []);

  // both report years, shown side by side everywhere (no year switch)
  const sorted = [...(meta?.years || [])].sort();
  const older = sorted[0], newer = sorted[sorted.length - 1];
  // keys: e.g. ["/api/company/12"]; none = everything on the current page
  const reload = useCallback((keys) => {
    setReloadSignal((r) => ({ v: r.v + 1, keys: Array.isArray(keys) && keys.length ? keys : null }));
    refreshMeta();
  }, [refreshMeta]);

  // Run an action, show its message, reload data. Returns the result or null on error.
  const run = useCallback(async (fn, okText, keys) => {
    try {
      const r = await fn();
      const text = okText ?? r?.message ?? "Done";
      toast(r && r.ok === false ? "error" : "success", text);
      reload(keys);
      return r ?? true;
    } catch (e) {
      toast("error", e.message);
      return null;
    }
  }, [toast, reload]);

  const staleMessage = Object.values(refreshErrors)[0] || null;

  return (
    <Ctx.Provider value={{ meta, older, newer, toast, reload, version: reloadSignal.v, reloadSignal,
                           run, refreshMeta, noteRefresh, staleMessage }}>
      {children}
      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind}`} onClick={() => dismiss(t.id)}>
            <span>{t.kind === "error" ? "✕" : "✓"}</span> {t.text}
            {t.action && <button className="toast-action" onClick={(e) => { e.stopPropagation(); dismiss(t.id); t.action.onClick(); }}>{t.action.label}</button>}
          </div>
        ))}
      </div>
    </Ctx.Provider>
  );
}

// Last good response per key (stale-while-revalidate): a page shows it at once and
// refreshes it in the background.
const cache = new Map();
let hookIds = 0;

/**
 * Load data for a page. fn(signal) returns a promise; it is called again when deps change
 * and when an action reloads the page (see run/reload).
 *
 * - A newer request aborts the older one, so a slow old answer never overwrites a new one.
 * - A failed refresh keeps the data already shown; `error` is set only when there is no
 *   data at all (the app shows one "couldn't refresh" banner otherwise).
 * - opts.key (usually the URL): cache key, and the name reload(keys) matches against.
 * - opts.global = false: not reloaded by actions (e.g. the sidebar's company list).
 */
export function useData(fn, deps, { key, global = true } = {}) {
  const { reloadSignal, noteRefresh } = useApp();
  const [state, setState] = useState(() => ({ data: key ? cache.get(key)?.data ?? null : null, error: null, loading: true }));
  const ctrl = useRef(null);
  const id = useRef(0);
  if (!id.current) id.current = ++hookIds;

  const load = useCallback(async () => {
    ctrl.current?.abort();
    const c = new AbortController();
    ctrl.current = c;
    setState((s) => ({ data: key ? cache.get(key)?.data ?? (s.key === key ? s.data : null) : s.data,
                       key, error: s.error, loading: true }));
    try {
      const data = await fn(c.signal);
      if (c.signal.aborted) return;
      if (key) cache.set(key, { data, time: Date.now() });
      setState({ data, key, error: null, loading: false });
      noteRefresh(id.current, null);
    } catch (e) {
      if (c.signal.aborted || e?.name === "AbortError") return;
      setState((s) => ({ ...s, error: e.message, loading: false }));
      noteRefresh(id.current, e.message);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, key]);

  useEffect(() => {
    load();
    return () => ctrl.current?.abort();
  }, [load]);
  useEffect(() => () => noteRefresh(id.current, null), [noteRefresh]);

  // reload after an action
  const seen = useRef(reloadSignal.v);
  useEffect(() => {
    if (reloadSignal.v === seen.current) return;
    seen.current = reloadSignal.v;
    if (!global) return;
    if (reloadSignal.keys && !(key && reloadSignal.keys.some((k) => key.startsWith(k)))) return;
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reloadSignal.v]);

  const { data, error, loading } = state;
  return { data, loading, error: data == null ? error : null, staleError: data != null ? error : null, reload: load };
}

// useData for one GET url: cached by url, aborted when the url changes.
export function useApi(url, opts = {}) {
  return useData((signal) => api(url, { signal }), [url], { key: url, ...opts });
}

// for tests
export const _cache = cache;
