import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev: `npm run dev` on :5173; /api goes to the Express server (:3000), which proxies
// to FastAPI. Production: `npm run build`, then Express serves web/dist.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": { target: "http://127.0.0.1:3000", changeOrigin: true } },
  },
  test: { environment: "jsdom", include: ["src/**/*.test.{js,jsx}"] },
});
