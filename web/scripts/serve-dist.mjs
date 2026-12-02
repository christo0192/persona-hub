// Serves a build the way Cloudflare Pages will: the response headers of dist/_headers (the
// strict Content-Security-Policy included), the 200 rewrites of dist/_redirects and the
// index.html fallback. Used by the CSP end-to-end run (playwright.csp.config.ts):
//
//   node scripts/serve-dist.mjs --build --port 5175
//
// --build first builds the app into a temporary folder in mode "csp": a production bundle
// (minified, React production build, the same _headers step) that still contains the dev
// sign-in, so the existing end-to-end tests can sign in. The Supabase URL is the dev stack's
// (web/.env.development.local), so the CSP's connect-src names the dev stack's origin.
// Every response's CSP gets `report-uri /__csp-report`: the browser posts each violation there,
// and GET /__csp-report lists them (the run fails when the list is not empty).
import { createServer } from "node:http";
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { headersFor, parseHeaders, parseRedirects, redirectFor } from "./headers.mjs";

const WEB = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".json": "application/json",
  ".woff2": "font/woff2",
  ".woff": "font/woff",
  ".png": "image/png",
  ".ico": "image/x-icon",
  ".txt": "text/plain; charset=utf-8",
};

function arg(name, fallback) {
  const i = process.argv.indexOf(name);
  return i >= 0 ? process.argv[i + 1] : fallback;
}

function devStackEnv() {
  const file = path.join(WEB, ".env.development.local");
  if (!existsSync(file)) throw new Error("web/.env.development.local is missing: start the dev stack first.");
  const text = readFileSync(file, "utf-8");
  const get = (k) => new RegExp(`^${k}=(.*)$`, "m").exec(text)?.[1]?.trim() ?? "";
  return { VITE_SUPABASE_URL: get("VITE_SUPABASE_URL"), VITE_SUPABASE_ANON_KEY: get("VITE_SUPABASE_ANON_KEY") };
}

async function buildForCsp() {
  const outDir = mkdtempSync(path.join(tmpdir(), "persona-hub-csp-"));
  Object.assign(process.env, devStackEnv(), { VITE_DEV_SIGNIN: "1" });
  const { build } = await import("vite");
  await build({
    root: WEB,
    configFile: path.join(WEB, "vite.config.ts"),
    mode: "csp",
    logLevel: "warn",
    build: { outDir, emptyOutDir: true },
  });
  return outDir;
}

export function createDistServer(dir) {
  const read = (name) => (existsSync(path.join(dir, name)) ? readFileSync(path.join(dir, name), "utf-8") : "");
  const headerRules = parseHeaders(read("_headers"));
  const redirectRules = parseRedirects(read("_redirects"));
  const reports = [];

  return createServer((req, res) => {
    const url = new URL(req.url ?? "/", "http://localhost");
    if (url.pathname === "/__csp-report") {
      if (req.method === "POST") {
        let body = "";
        req.on("data", (c) => (body += c));
        req.on("end", () => {
          try {
            reports.push(JSON.parse(body));
          } catch {
            reports.push({ unparsed: body.slice(0, 500) });
          }
          res.writeHead(204).end();
        });
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(reports));
      return;
    }
    if (req.method !== "GET" && req.method !== "HEAD") {
      res.writeHead(405).end();
      return;
    }
    let file = path.resolve(dir, "." + decodeURIComponent(url.pathname));
    if (!file.startsWith(path.resolve(dir))) {
      res.writeHead(400).end();
      return;
    }
    if (existsSync(file) && statSync(file).isDirectory()) file = path.join(file, "index.html");
    if (!existsSync(file) || path.basename(file).startsWith("_")) {
      const rule = redirectFor(redirectRules, url.pathname);
      file = path.join(dir, rule && rule.status === 200 ? rule.to : "index.html");
    }
    const headers = Object.fromEntries(headersFor(headerRules, url.pathname));
    if (headers["content-security-policy"]) headers["content-security-policy"] += "; report-uri /__csp-report";
    headers["content-type"] = TYPES[path.extname(file)] ?? "application/octet-stream";
    res.writeHead(200, headers);
    res.end(req.method === "HEAD" ? undefined : readFileSync(file));
  });
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const port = Number(arg("--port", "5175"));
  const built = process.argv.includes("--build");
  const dir = built ? await buildForCsp() : path.resolve(arg("--dir", path.join(WEB, "dist")));
  const server = createDistServer(dir);
  server.listen(port, "127.0.0.1", () => console.log(`serving ${dir} with its _headers on http://127.0.0.1:${port}`));
  const stop = () => {
    server.close();
    if (built) rmSync(dir, { recursive: true, force: true });
    process.exit(0);
  };
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
}
