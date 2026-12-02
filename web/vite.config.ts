import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";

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

export default defineConfig(({ mode }) => ({
  plugins: [react(), refuseDevAuthInProduction(mode)],
  server: { host: "127.0.0.1", port: 5173, strictPort: false },
  preview: { host: "127.0.0.1", port: 4173 },
  build: {
    target: "es2022",
    sourcemap: false,
    assetsInlineLimit: 0,
  },
}));
