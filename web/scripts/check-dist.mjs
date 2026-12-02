// Fails when a built app contains any trace of the dev sign-in (src/auth/dev/).
//   node scripts/check-dist.mjs dist
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

/** Strings that exist only in the dev sign-in and the dev stack. */
export const DEV_MARKERS = [
  "/dev-auth",
  "persona-hub:dev-session",
  "Dev sign-in",
  "Seeded account",
  "devstack",
  "createDevAuth",
  "listDevUsers",
];

function walk(dir) {
  return readdirSync(dir).flatMap((name) => {
    const p = path.join(dir, name);
    return statSync(p).isDirectory() ? walk(p) : [p];
  });
}

/** [{file, marker}] for every marker found in the text files under dir. */
export function findDevTraces(dir) {
  const found = [];
  for (const file of walk(dir)) {
    if (!/\.(js|mjs|css|html|json|map|txt)$/.test(file)) continue;
    const text = readFileSync(file, "utf-8");
    for (const marker of DEV_MARKERS) if (text.includes(marker)) found.push({ file: path.relative(dir, file), marker });
  }
  return found;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const dir = path.resolve(process.argv[2] ?? "dist");
  const traces = findDevTraces(dir);
  if (traces.length) {
    for (const t of traces) console.error(`dev sign-in trace in ${t.file}: ${t.marker}`);
    process.exit(1);
  }
  console.log(`no dev sign-in traces in ${dir}`);
}
