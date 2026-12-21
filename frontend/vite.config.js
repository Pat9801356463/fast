import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The browser only talks to this server. /api/* is forwarded to the FastAPI backend, so there is no CORS to set up.
const target = process.env.API_URL || "http://localhost:8000";
const proxy = { "/api": { target, changeOrigin: true, rewrite: (p) => p.replace(/^\/api/, "") } };

export default defineConfig({
  plugins: [react()],
  server: { host: true, port: 5173, allowedHosts: true, proxy }, // allowedHosts: Codespaces forwarded URLs
  preview: { host: true, port: 5173, allowedHosts: true, proxy },
});
