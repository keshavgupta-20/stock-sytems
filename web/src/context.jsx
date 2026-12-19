import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api } from "./api";

const Ctx = createContext(null);
export const useApp = () => useContext(Ctx);

export function AppProvider({ children }) {
  const [meta, setMeta] = useState(null);
  const [toasts, setToasts] = useState([]);
  const [version, setVersion] = useState(0);   // bump -> pages reload their data
  const tid = useRef(0);

  const refreshMeta = useCallback(async () => {
    try {
      const m = await api("/api/meta");
      setMeta(m);
    } catch (e) {
      setMeta((m) => m || { error: e.message });
    }
  }, []);

  useEffect(() => {
    refreshMeta();
    const t = setInterval(refreshMeta, 4000);
    return () => clearInterval(t);
  }, [refreshMeta]);

  const toast = useCallback((kind, text) => {
    const id = ++tid.current;
    setToasts((t) => [...t, { id, kind, text }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), kind === "error" ? 12000 : 5000);
  }, []);
  const dismiss = (id) => setToasts((t) => t.filter((x) => x.id !== id));

  // both report years, shown side by side everywhere (no year switch)
  const sorted = [...(meta?.years || [])].sort();
  const older = sorted[0], newer = sorted[sorted.length - 1];
  const reload = useCallback(() => { setVersion((v) => v + 1); refreshMeta(); }, [refreshMeta]);

  // Run an action, show its message, reload data. Returns the result or null on error.
  const run = useCallback(async (fn, okText) => {
    try {
      const r = await fn();
      const text = okText ?? r?.message ?? "Done";
      toast(r && r.ok === false ? "error" : "success", text);
      reload();
      return r ?? true;
    } catch (e) {
      toast("error", e.message);
      return null;
    }
  }, [toast, reload]);

  return (
    <Ctx.Provider value={{ meta, older, newer, toast, reload, version, run, refreshMeta }}>
      {children}
      <div className="toasts">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind}`} onClick={() => dismiss(t.id)}>
            <span>{t.kind === "error" ? "✕" : "✓"}</span> {t.text}
          </div>
        ))}
      </div>
    </Ctx.Provider>
  );
}

// Load data for a page; reloads when deps or the global version change.
export function useData(fn, deps) {
  const { version } = useApp();
  const [state, setState] = useState({ data: null, error: null, loading: true });
  const load = useCallback(async () => {
    setState((s) => ({ ...s, loading: true }));
    try {
      setState({ data: await fn(), error: null, loading: false });
    } catch (e) {
      setState({ data: null, error: e.message, loading: false });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, version]);
  useEffect(() => { load(); }, [load]);
  return { ...state, reload: load };
}
