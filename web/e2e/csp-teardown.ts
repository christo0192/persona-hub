/**
 * After the CSP run: fail when the browser reported any Content-Security-Policy violation to
 * the test server (scripts/serve-dist.mjs collects them at /__csp-report) during any test.
 * Reports from pages opened with `csp-selftest=1` (csp.spec.ts proving the check can fail)
 * are expected and left out. The marker is matched in both spellings: a signed-out page is sent
 * to the sign-in route with its address in `next`, so a report made after that redirect carries
 * the marker URL-encoded (`csp-selftest%3D1`).
 */
export const SELFTEST_MARK = /csp-selftest(=|%3D)1/;

const PORT = Number(process.env.HUB_E2E_CSP_PORT ?? 5175);

export default async function cspTeardown(): Promise<void> {
  const r = await fetch(`http://127.0.0.1:${PORT}/__csp-report`);
  const all = (await r.json()) as unknown[];
  const reports = all.filter((x) => !SELFTEST_MARK.test(JSON.stringify(x)));
  if (all.length === reports.length) {
    throw new Error("the deliberate violation of csp.spec.ts was not reported: reporting does not work");
  }
  if (reports.length) {
    const lines = reports.slice(0, 10).map((x) => JSON.stringify(x).slice(0, 400));
    throw new Error(`${reports.length} Content-Security-Policy violation(s) reported:\n${lines.join("\n")}`);
  }
  console.log(`no Content-Security-Policy violations reported (${all.length} expected one(s) from the self-test)`);
}
