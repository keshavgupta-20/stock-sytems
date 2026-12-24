// Express gateway for the Stock Sectors web UI.
//
//   node server/index.js            -> http://localhost:3000
//
// - serves the built React app (web/dist) with a single-page-app fallback
// - proxies /api/* to the FastAPI backend (uploads and the live job event stream
//   pass through unbuffered)
// - starts the FastAPI backend (python -m uvicorn api.main:app) unless API_URL is set
//
// Environment: PORT (3000), HOST (127.0.0.1: this computer only), API_PORT (8000), API_URL (use a backend you started
// yourself), PYTHON (python executable), STOCKSECTORS_DB (database file, passed on).
import express from "express";
import { createProxyMiddleware } from "http-proxy-middleware";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const PORT = Number(process.env.PORT || 3000);
// This computer only. The app has no login, so it must not answer on the network.
const HOST = process.env.HOST || "127.0.0.1";
const LOOPBACK = new Set(["127.0.0.1", "localhost", "::1"]);
if (!LOOPBACK.has(HOST)) {
  console.error(`HOST=${HOST} would open the app (and every write action) to the network, ` +
                "and the app has no login yet. Use HOST=127.0.0.1.");
  process.exit(1);
}
const API_PORT = Number(process.env.API_PORT || 8000);
const API_URL = process.env.API_URL || `http://127.0.0.1:${API_PORT}`;
const DIST = path.join(ROOT, "web", "dist");

let api = null;
if (!process.env.API_URL) {
  const python = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");
  api = spawn(python, ["-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
                       "--port", String(API_PORT)], { cwd: ROOT, stdio: "inherit", env: process.env });
  api.on("exit", (code) => {
    console.error(`FastAPI backend exited (code ${code}).`);
    process.exit(code ?? 1);
  });
  const stop = () => { if (api && !api.killed) api.kill(); process.exit(0); };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
  process.on("exit", () => { if (api && !api.killed) api.kill(); });
}

const app = express();
app.disable("x-powered-by");

app.use(createProxyMiddleware({
  target: API_URL,
  pathFilter: "/api",
  changeOrigin: true,
  proxyTimeout: 0,          // long uploads, extraction and event streams
  timeout: 0,
  on: {
    proxyRes: (proxyRes) => {
      // the backend hop closes after each answer; the browser's connection must stay open,
      // or every request pays for a new one
      delete proxyRes.headers.connection;
      if (String(proxyRes.headers["content-type"] || "").startsWith("text/event-stream")) {
        proxyRes.headers["cache-control"] = "no-cache";
        proxyRes.headers["x-accel-buffering"] = "no";
      }
    },
    error: (err, _req, res) => {
      if (res.headersSent || typeof res.status !== "function") return;
      res.status(502).json({ detail: `Backend not reachable at ${API_URL} (${err.code || err.message}). ` +
                                     "It may still be starting; retry in a few seconds." });
    },
  },
}));

if (existsSync(DIST)) {
  app.use(express.static(DIST, { index: false, maxAge: "1h" }));
  app.get(/^(?!\/api\/).*/, (_req, res) => res.sendFile(path.join(DIST, "index.html")));
} else {
  app.get("/", (_req, res) => res.type("text").send(
    "The React app is not built yet. Run:  cd web && npm install && npm run build\n" +
    "(or use the dev server: cd web && npm run dev, then open http://localhost:5173)"));
}

const server = app.listen(PORT, HOST, () => {
  const addr = server.address();
  console.log(`Stock Sectors UI:  http://localhost:${PORT}  (listening on ${addr.address}:${addr.port} only)`);
  console.log(`API backend:       ${API_URL}${api ? " (started by this server)" : ""}`);
});
server.on("error", (err) => {
  console.error(err.code === "EADDRINUSE"
    ? `Port ${PORT} is already in use (is the UI already running?). Use another: python cli.py ui --port 3001`
    : `Server error: ${err.message}`);
  if (api && !api.killed) api.kill();
  process.exit(1);
});
// Windows tries ::1 first for "localhost" and waits ~0.2 s before falling back to 127.0.0.1:
// answer on both loopback addresses (still this computer only).
if (HOST === "127.0.0.1") {
  const server6 = app.listen(PORT, "::1");
  server6.on("error", (err) => {
    console.warn(`Not listening on [::1]:${PORT} (${err.code || err.message}); ` +
                 `http://127.0.0.1:${PORT} still works.`);
  });
}
