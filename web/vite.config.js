import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Production pins to the prod origin; preview deploys use their own host so the bundle exists there.
// Must match MCP_APP_ORIGIN in mcp_magichour/project_result_app.py.
const appOrigin =
  process.env.VERCEL_ENV === "preview" && process.env.VERCEL_URL
    ? `https://${process.env.VERCEL_URL}`
    : "https://mcp.magichour.ai";

// Only PostHog's public project token belongs in the browser bundle.
const token = process.env.POSTHOG_PROJECT_TOKEN;
export default defineConfig({
  define: {
    "import.meta.env.VITE_POSTHOG_TOKEN": JSON.stringify(token?.startsWith("phc_") && token !== "phc_your_project_token_here" ? token : ""),
  },
  base: `${appOrigin}/app/project-result-assets/`,
  plugins: [react()],
  build: {
    emptyOutDir: true,
    outDir: "../mcp_magichour/static/project-result",
  },
});
