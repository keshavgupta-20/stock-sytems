import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { AppProvider, _cache, useData } from "../context";
import { META, mockApi } from "./helpers";

afterEach(() => { cleanup(); _cache.clear(); });

const wrapper = ({ children }) => <AppProvider>{children}</AppProvider>;
const deferred = () => { let resolve, reject; const p = new Promise((a, b) => { resolve = a; reject = b; }); return { p, resolve, reject }; };

describe("useData (B6)", () => {
  it("useData ignores a slow earlier response", async () => {
    mockApi({ "/api/meta": META });
    const slow = deferred(), fast = deferred();
    const answers = { a: slow, b: fast };
    const { result, rerender } = renderHook(({ q }) => useData((signal) => {
      const d = answers[q];
      signal.addEventListener("abort", () => d.reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
      return d.p;
    }, [q]), { wrapper, initialProps: { q: "a" } });
    rerender({ q: "b" });
    await act(async () => { fast.resolve("new"); });
    await waitFor(() => expect(result.current.data).toBe("new"));
    await act(async () => { slow.resolve("old"); });
    expect(result.current.data).toBe("new");
  });

  it("useData keeps data on refresh error", async () => {
    mockApi({ "/api/meta": META });
    let fail = false;
    const { result } = renderHook(() => useData(async () => {
      if (fail) throw new Error("server down");
      return [1, 2, 3];
    }, []), { wrapper });
    await waitFor(() => expect(result.current.data).toEqual([1, 2, 3]));
    fail = true;
    await act(async () => { await result.current.reload(); });
    expect(result.current.data).toEqual([1, 2, 3]);
    expect(result.current.error).toBeNull();
    expect(result.current.staleError).toBe("server down");
  });

  it("shows cached data at once for a key seen before", async () => {
    mockApi({ "/api/meta": META });
    _cache.set("/api/x", { data: "cached", time: Date.now() });
    const never = new Promise(() => {});
    const { result } = renderHook(() => useData(() => never, [], { key: "/api/x" }), { wrapper });
    expect(result.current.data).toBe("cached");
  });
});
