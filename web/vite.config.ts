import { existsSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { renderHeaders, supabaseOrigin } from "./scripts/headers.mjs";
import { readUiScale, uiScaleMedia } from "./scripts/ui-scale.mjs";

/**
 * The desktop UI scale (--ui-scale in src/styles/tokens.css) zooms the root, so the media
 * queries, written in layout px, are moved to the real viewport width where browser zoom would
 * fire them (scripts/ui-scale.mjs). The scale is read from tokens.css: it is set in one place.
 */
const uiScale = readUiScale(readFileSync(fileURLToPath(new URL("./src/styles/tokens.css", import.meta.url)), "utf-8"));

/**
 * The dev sign-in lives in src/auth/dev/. A production build must never contain it: the only
 * imports of that folder sit behind a `import.meta.env.MODE !== "production"` check that the
 * bundler removes, and this plugin fails the build if any of its modules is loaded anyway.
 */
function refuseDevAuthInProduction(mode: string): Plugin {
  return {
    name: "persona-hub:refuse-dev-auth",
    apply: "build",
    load(id) {
      if (mode === "production" && /[\\/]src[\\/]auth[\\/]dev[\\/]/.test(id)) {
        this.error(`The dev sign-in must not be part of a production build (${id}).`);
      }
      return null;
    },
  };
}

/**
 * Cloudflare Pages reads security headers from dist/_headers (copied from public/). Its
 * Content-Security-Policy allows API calls to the Supabase project only; this fills in that
 * origin from VITE_SUPABASE_URL at build time (connect-src stays 'self' when it is unset).
 */
function cloudflareHeaders(): Plugin {
  let outDir = "dist";
  let url = "";
  return {
    name: "persona-hub:cloudflare-headers",
    apply: "build",
    configResolved(config) {
      outDir = path.resolve(config.root, config.build.outDir);
      url = String(config.env.VITE_SUPABASE_URL ?? "");
    },
    writeBundle() {
      const file = path.join(outDir, "_headers");
      if (!existsSync(file)) return;
      writeFileSync(file, renderHeaders(readFileSync(file, "utf-8"), supabaseOrigin(url)));
    },
  };
}

export default defineConfig(({ mode }) => ({
  plugins: [react(), refuseDevAuthInProduction(mode), cloudflareHeaders()],
  css: { postcss: { plugins: [uiScaleMedia(uiScale)] } },
  server: { host: "127.0.0.1", port: 5173, strictPort: false },
  preview: { host: "127.0.0.1", port: 4173 },
  build: {
    target: "es2022",
    sourcemap: false,
    assetsInlineLimit: 0,
  },
}));
