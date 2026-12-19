// Small fetch wrapper: JSON in/out, the server's "detail" as the error message.
export async function api(path, { method = "GET", body, form, signal } = {}) {
  // the API refuses writes without this header (CSRF guard, see api/main.py)
  const opts = { method, headers: { "X-Requested-With": "stocksectors" }, signal };
  if (form) opts.body = form;
  else if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  const type = res.headers.get("content-type") || "";
  const data = type.includes("application/json") ? await res.json() : await res.text();
  if (!res.ok) {
    let msg = typeof data === "string" ? data : data?.detail;
    if (Array.isArray(msg)) msg = msg.map((d) => `${(d.loc || []).join(".")}: ${d.msg}`).join("; ");
    throw new Error(msg || `${res.status} ${res.statusText}`);
  }
  return data;
}

export const fileUrl = (symbol, name, page) =>
  `/api/files/${encodeURIComponent(symbol)}/${encodeURIComponent(name)}${page ? `#page=${page}` : ""}`;
