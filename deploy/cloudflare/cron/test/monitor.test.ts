import { describe, expect, it, vi } from "vitest";
import wranglerToml from "../wrangler.toml?raw";
import { FlyApi, alertBody, sendAlert } from "../src/clients";
import worker, { NO_TASK, run, type Env } from "../src/index";
import {
  CRON,
  SCHEDULE,
  checkProblems,
  clockMinutes,
  healthBody,
  healthWarnings,
  inWorkingHours,
  istMinutes,
  pickMachine,
  taskAt,
  utcClock,
  type Task,
} from "../src/monitor";

const TOKEN = "FlyV1 fm2_secret-token-value";
const WEBHOOK = "https://chat.example.test/hook?key=webhook-secret";

/** A UTC time for an IST clock reading on 2 Dec 2026. */
function ist(hhmm: string): Date {
  const [h, m] = hhmm.split(":").map(Number) as [number, number];
  return new Date(Date.UTC(2026, 11, 2, 0, 0) + ((h * 60 + m - 330 + 1440) % 1440) * 60000);
}

interface Call {
  url: string;
  method: string;
  headers: Record<string, string>;
  body: string;
}

function fakeFetch(answers: Record<string, () => Response>) {
  const calls: Call[] = [];
  const fn = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = init?.method ?? "GET";
    calls.push({ url, method, headers: (init?.headers ?? {}) as Record<string, string>, body: String(init?.body ?? "") });
    const key = Object.keys(answers).find((k) => `${method} ${url}`.startsWith(k));
    if (!key) return new Response("no route", { status: 404 });
    return answers[key]!();
  }) as typeof fetch;
  return { fn, calls };
}

const json = (body: unknown, status = 200) => () => new Response(JSON.stringify(body), { status });
const MACHINES = "GET https://api.machines.dev/v1/apps/persona-hub-worker/machines";
const START = "POST https://api.machines.dev/v1/apps/persona-hub-worker/machines/";
const HOOK = "POST https://chat.example.test/hook";

const ENV: Env = { FLY_APP: "persona-hub-worker", FLY_API_TOKEN: TOKEN, ALERT_WEBHOOK_URL: WEBHOOK };

describe("time rules", () => {
  it("knows India time and the working window", () => {
    expect(istMinutes(ist("07:55"))).toBe(7 * 60 + 55);
    expect(istMinutes(new Date(Date.UTC(2026, 0, 1, 18, 30)))).toBe(0); // 00:00 IST
    expect(inWorkingHours(ist("08:00"), "08:00", "22:00")).toBe(true);
    expect(inWorkingHours(ist("21:59"), "08:00", "22:00")).toBe(true);
    expect(inWorkingHours(ist("22:00"), "08:00", "22:00")).toBe(false);
    expect(inWorkingHours(ist("07:59"), "08:00", "22:00")).toBe(false);
    expect(() => clockMinutes("8 am")).toThrow();
  });

  it("puts the three tasks at the same India times as before", () => {
    // 02:25 UTC is 07:55 IST; 02:35-15:35 UTC are 08:05-21:05 IST; 17:25 UTC is 22:55 IST
    expect(istMinutes(utc(2, 25))).toBe(7 * 60 + 55);
    expect(istMinutes(utc(2, 35))).toBe(8 * 60 + 5);
    expect(istMinutes(utc(15, 35))).toBe(21 * 60 + 5);
    expect(istMinutes(utc(17, 25))).toBe(22 * 60 + 55);
    expect(taskAt(ist("07:55"))).toBe("start-day");
    expect(taskAt(ist("12:05"))).toBe("check");
    expect(taskAt(ist("22:55"))).toBe("start-housekeeping");
  });
});

/** A moment on 2 Dec 2026 (or on another day), in UTC. */
function utc(h: number, m: number, day: number = Date.UTC(2026, 11, 2)): Date {
  return new Date(day + (h * 60 + m) * 60000);
}

/** The 1,440 minutes of a UTC day. */
function dayMinutes(day: number = Date.UTC(2026, 11, 2)): Date[] {
  return Array.from({ length: 1440 }, (_, i) => new Date(day + i * 60000));
}

/** Does a five-field cron expression (numbers, lists and ranges in minute and hour; "*" elsewhere) fire at this moment? */
function fires(expr: string, at: Date): boolean {
  const [min, hour, ...rest] = expr.trim().split(/\s+/);
  if (!min || !hour || rest.length !== 3 || rest.some((f) => f !== "*")) throw new Error(`unsupported cron: ${expr}`);
  const has = (field: string, v: number) =>
    field === "*" ||
    field.split(",").some((part) => {
      const [a, b] = part.split("-").map(Number) as [number, number | undefined];
      return b === undefined ? v === a : v >= a && v <= b;
    });
  return has(min, at.getUTCMinutes()) && has(hour, at.getUTCHours());
}

/** The three expressions the Worker had before it shared one trigger, with their tasks. */
const OLD_CRONS: [string, Task][] = [
  ["25 2 * * *", "start-day"],
  ["35 2-15 * * *", "check"],
  ["25 17 * * *", "start-housekeeping"],
];

/** Every moment of a UTC day the one expression fires, and the task then (null: none). */
const FIRING: [string, Task | null][] = [
  ["02:25", "start-day"],
  ["02:35", "check"],
  ["03:25", null],
  ["03:35", "check"],
  ["04:25", null],
  ["04:35", "check"],
  ["05:25", null],
  ["05:35", "check"],
  ["06:25", null],
  ["06:35", "check"],
  ["07:25", null],
  ["07:35", "check"],
  ["08:25", null],
  ["08:35", "check"],
  ["09:25", null],
  ["09:35", "check"],
  ["10:25", null],
  ["10:35", "check"],
  ["11:25", null],
  ["11:35", "check"],
  ["12:25", null],
  ["12:35", "check"],
  ["13:25", null],
  ["13:35", "check"],
  ["14:25", null],
  ["14:35", "check"],
  ["15:25", null],
  ["15:35", "check"],
  ["16:25", null],
  ["16:35", null],
  ["17:25", "start-housekeeping"],
  ["17:35", null],
];

describe("one cron trigger", () => {
  it("is the only one wrangler.toml declares, and the one the code expects", () => {
    expect(wranglerToml.match(/^\s*crons\s*=/gm)).toHaveLength(1);
    const line = /^\s*crons\s*=\s*\[(.*)\]\s*$/m.exec(wranglerToml);
    expect(line).not.toBeNull();
    const declared = [...line![1]!.matchAll(/"([^"]*)"/g)].map((m) => m[1]);
    expect(declared).toEqual([CRON]);
    expect(CRON).toBe("25,35 2-17 * * *");
  });

  it("gives every moment of a day the expression fires its task, or none", () => {
    const fired = dayMinutes().filter((at) => fires(CRON, at));
    expect(fired.map((at) => [utcClock(at), taskAt(at)])).toEqual(FIRING);
    expect(FIRING.filter(([, t]) => t === null)).toHaveLength(16);
    // and no task falls at a moment the expression does not fire
    for (const at of dayMinutes()) if (!fires(CRON, at)) expect(taskAt(at)).toBeNull();
    expect(Object.keys(SCHEDULE).sort()).toEqual(FIRING.filter(([, t]) => t !== null).map(([hhmm]) => hhmm));
  });

  it("keeps each old expression's moments, and only those, for its task", () => {
    for (const at of dayMinutes()) {
      const old = OLD_CRONS.find(([expr]) => fires(expr, at));
      expect(taskAt(at)).toBe(old ? old[1] : null);
      if (old) expect(fires(CRON, at)).toBe(true);
    }
  });

  it("has no task at a moment outside the expression, or a minute off a task's moment", () => {
    for (const [h, m] of [[12, 0], [0, 25], [2, 24], [2, 26], [2, 36], [15, 34], [17, 26], [18, 35], [23, 59]] as const) {
      expect(taskAt(utc(h, m))).toBeNull();
    }
    expect(fires(CRON, utc(12, 0))).toBe(false);
  });

  it("matches the scheduled time to the minute, whatever its seconds", () => {
    const at = utc(2, 25).getTime();
    expect(taskAt(new Date(at))).toBe("start-day");
    expect(taskAt(new Date(at + 59_999))).toBe("start-day");
    expect(taskAt(new Date(at + 60_000))).toBeNull();
  });

  it("is the same on every day of the year: UTC has no daylight saving", () => {
    const base = dayMinutes().map(taskAt);
    // days around the European and American clock changes, midsummer and new year
    for (const day of [Date.UTC(2026, 2, 8), Date.UTC(2026, 2, 29), Date.UTC(2026, 5, 21), Date.UTC(2026, 9, 25), Date.UTC(2026, 10, 1), Date.UTC(2027, 0, 1)]) {
      expect(dayMinutes(day).map(taskAt)).toEqual(base);
    }
  });

});

describe("machine rules", () => {
  it("wants exactly one live machine", () => {
    expect(pickMachine([]).problem).toMatch(/no machine/);
    expect(pickMachine([{ id: "a1b2c3d4e5f607", state: "started" }, { id: "b", state: "stopped" }]).problem).toMatch(/2 machines/);
    expect(pickMachine([{ id: "a1b2c3d4e5f607", state: "started" }, { id: "b", state: "destroyed" }]).machine?.id).toBe("a1b2c3d4e5f607");
    expect(pickMachine([{ id: "x", state: "started" }], "y").problem).toMatch(/not found/);
  });

  it("reports failing checks by name and status only", () => {
    expect(
      checkProblems({
        id: "m",
        state: "started",
        checks: [
          { name: "healthz", status: "critical" },
          { name: "other", status: "passing" },
        ],
      }),
    ).toEqual(['health check "healthz" is critical']);
  });
});

/** What the worker's /healthz answers (worker/src/hub_worker/health.py), as Fly might record it. */
const BODY_OK = { status: "ok", warnings: [], info: [], facts_age_s: 900, waiting_jobs: 0, oldest_wait_s: null, model_paused_until: null, model_health: "ok", model_health_age_s: 300, monitor_age_s: 20 };
const BODY_WARN = {
  ...BODY_OK,
  status: "warn",
  warnings: ["facts_stale", "queue_waiting", "model_health_failing", "monitor_stale"],
  facts_age_s: 9000,
  waiting_jobs: 4,
  oldest_wait_s: 2700,
  model_health: "auth",
  monitor_age_s: 400,
};

describe("the worker's warnings in the check output", () => {
  it("finds the /healthz body in Fly's check output, plain or escaped, and nothing in other output", () => {
    expect(healthBody(JSON.stringify(BODY_OK))?.status).toBe("ok");
    expect(healthBody(`[✓] 200 OK: ${JSON.stringify(BODY_WARN)}`)?.status).toBe("warn");
    expect(healthBody(`Output: "${JSON.stringify(BODY_WARN).replace(/"/g, '\\"')}"`)?.status).toBe("warn");
    expect(healthBody("connect: connection refused")).toBeNull();
    expect(healthBody('{"status": "ok", "warn')).toBeNull(); // cut short
  });

  it("turns each warning into an alert line with its age, and stays quiet without warnings", () => {
    expect(healthWarnings(JSON.stringify(BODY_OK))).toEqual([]);
    expect(healthWarnings(JSON.stringify(BODY_WARN))).toEqual([
      "no successful facts sync for 150 minutes",
      "a call has waited 45 minutes for analysis while the model is not paused (4 waiting)",
      "the model health check is failing: auth",
      "the worker could not read its status for 6 minutes (the database?)",
    ]);
  });

  it("names the quote, lead-open and access-check warnings with what /healthz carries", () => {
    const body = {
      ...BODY_OK,
      status: "warn",
      warnings: ["quote_pass_low", "lead_open_burst", "access_check_failed"],
      quote_pass_rate: 0.925,
      quote_calls: 40,
      lead_open_users_over: 1,
      lead_open_max: 240,
      access_check: "failed",
      access_check_differences: 2,
    };
    expect(healthWarnings(JSON.stringify(body))).toEqual([
      "today's share of quotes that passed the verbatim check is under the alert threshold (92.5%); see the Ops page, daily figures",
      "1 user(s) opened more leads in the last hour than the alert limit (highest 240); see the access log on the Admin page",
      "the nightly access check found 2 user(s) whose lead access differs from the rules; see the Ops page, the housekeeping run",
    ]);
    const error = { ...body, warnings: ["access_check_failed"], access_check: "error", access_check_differences: 0 };
    expect(healthWarnings(JSON.stringify(error))).toEqual(["the nightly access check could not run; see the Ops page, the housekeeping run"]);
    // figures that are missing or odd are left out, never echoed
    const odd = { ...body, quote_pass_rate: "lots", lead_open_users_over: "a name", lead_open_max: -1, access_check_differences: 1.5 };
    const lines = healthWarnings(JSON.stringify(odd));
    expect(lines).toEqual([
      "today's share of quotes that passed the verbatim check is under the alert threshold; see the Ops page, daily figures",
      "some user(s) opened more leads in the last hour than the alert limit; see the access log on the Admin page",
      "the nightly access check found some user(s) whose lead access differs from the rules; see the Ops page, the housekeeping run",
    ]);
    expect(lines.join(" ")).not.toMatch(/other warning/);
  });

  it("names the two quality-audit warnings without figures, and still counts unknown names", () => {
    const body = { ...BODY_OK, status: "warn", warnings: ["quality_persona_low", "quality_objection_recall_low"] };
    const persona =
      "the weekly quality audit's high-effort re-reads matched the stored persona less often than the alert limit; see the sync_state row housekeeping / quality_audit";
    const recall =
      "the weekly quality audit's high-effort re-reads found fewer of the stored objections than the alert limit; see the sync_state row housekeeping / quality_audit";
    expect(healthWarnings(JSON.stringify(body))).toEqual([persona, recall]);
    expect(healthWarnings(JSON.stringify({ ...body, warnings: ["quality_objection_recall_low"] }))).toEqual([recall]);
    const mixed = { ...body, warnings: ["quality_persona_low", "something_new", "quality_objection_recall_low"] };
    expect(healthWarnings(JSON.stringify(mixed))).toEqual([persona, recall, "the worker reports 1 other warning(s); see the Ops page"]);
  });

  it("names the two database-size warnings with the size, the share and the limit /healthz carries", () => {
    const sized = { ...BODY_OK, status: "warn", db_size_mb: 362.04, db_size_limit_mb: 500, db_size_pct: 72.4 };
    const runbook = 'see docs/runbooks/alerts.md, "Database size"';
    expect(healthWarnings(JSON.stringify({ ...sized, warnings: ["db_size_high"] }))).toEqual([
      `the database is at 72.4% of its 500 MB limit (362 MB); plan the next step this week, ${runbook}`,
    ]);
    const critical = { ...sized, warnings: ["db_size_critical"], db_size_mb: 431.5, db_size_pct: 86.3 };
    expect(healthWarnings(JSON.stringify(critical))).toEqual([
      `URGENT: the database is at 86.3% of its 500 MB limit (431.5 MB); at the limit the hosted plan turns it read-only and the app stops; act today, ${runbook}`,
    ]);
    // figures that are missing or not numbers are left out, never echoed
    const bare = { ...BODY_OK, status: "warn", warnings: ["db_size_high"], db_size_mb: "lots", db_size_pct: null, db_size_limit_mb: "<b>" };
    expect(healthWarnings(JSON.stringify(bare))).toEqual([`the database is near its size limit; plan the next step this week, ${runbook}`]);
    const limitOnly = { ...bare, db_size_limit_mb: 500 };
    expect(healthWarnings(JSON.stringify(limitOnly))).toEqual([`the database is near its 500 MB limit; plan the next step this week, ${runbook}`]);
    expect(healthWarnings(JSON.stringify({ ...sized, status: "ok", warnings: [] }))).toEqual([]);
    // read through a passing check's output, as Fly gives it
    const machine = { id: "m", state: "started", checks: [{ name: "healthz", status: "passing", output: JSON.stringify(critical) }] };
    expect(checkProblems(machine)).toHaveLength(1);
    expect(checkProblems(machine)[0]).toMatch(/^URGENT: the database is at 86\.3%/);
  });

  it("adds the pause as information, never alone, and never echoes text it does not know", () => {
    const paused = { ...BODY_OK, info: ["model_paused"], model_paused_until: "2026-12-02T10:30:00+00:00" };
    expect(healthWarnings(JSON.stringify(paused))).toEqual([]);
    const both = { ...paused, status: "warn", warnings: ["model_health_failing", "a lead name"], model_health: "limited" };
    expect(healthWarnings(JSON.stringify(both))).toEqual([
      "the model health check is failing: limited",
      "the worker reports 1 other warning(s); see the Ops page",
      "(information) the model is paused until 2026-12-02T10:30:00+00:00",
    ]);
    const odd = { ...both, warnings: ["model_health_failing"], model_health: "Some Name", model_paused_until: "soon <b>" };
    const lines = healthWarnings(JSON.stringify(odd));
    expect(lines.join(" ")).not.toMatch(/Some Name|soon|<b>/);
  });

  it("reports a failing check and the warnings of its body together", () => {
    const machine = {
      id: "m",
      state: "started",
      checks: [{ name: "healthz", status: "critical", output: JSON.stringify({ ...BODY_WARN, status: "stale", stale_loops: ["poller"], warnings: ["facts_stale"] }) }],
    };
    expect(checkProblems(machine)).toEqual(['health check "healthz" is critical', "no successful facts sync for 150 minutes"]);
  });
});

describe("clients", () => {
  it("sends a FlyV1 token as it is and a plain token as a bearer token", async () => {
    const f = fakeFetch({ [MACHINES]: json([]) });
    await new FlyApi("persona-hub-worker", TOKEN, f.fn).machines();
    await new FlyApi("persona-hub-worker", "plain-token", f.fn).machines();
    expect(f.calls[0]!.headers.Authorization).toBe(TOKEN);
    expect(f.calls[1]!.headers.Authorization).toBe("Bearer plain-token");
    expect(() => new FlyApi("Bad App!", TOKEN, f.fn)).toThrow();
    expect(() => new FlyApi("persona-hub-worker", "", f.fn)).toThrow(/FLY_API_TOKEN/);
  });

  it("formats alerts for a chat webhook or as JSON", () => {
    const at = ist("12:05");
    expect(alertBody("chat", "check", ["a", "b"], at)).toEqual({ text: `Persona Hub worker (check, ${at.toISOString()}):\n- a\n- b` });
    expect(alertBody("json", "check", ["a"], at)).toMatchObject({ source: "persona-hub-cron", problems: ["a"] });
  });

  it("refuses a webhook that is not https", async () => {
    const f = fakeFetch({});
    await expect(sendAlert(f.fn, "http://chat.example.test/x", "chat", "check", ["x"], new Date())).rejects.toThrow(/https/);
    expect(f.calls).toHaveLength(0);
  });

  it("keeps a check's output for parsing, cut to a bounded length", async () => {
    const long = "x".repeat(10000);
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "passing", output: long }] }]) });
    const [m] = await new FlyApi("persona-hub-worker", TOKEN, f.fn).machines();
    expect(m!.checks![0]!.output!.length).toBe(4000);
  });
});

describe("a whole run", () => {
  it("starts a stopped machine at 07:55 without an alert", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    const r = await run(ENV, ist("07:55"), f.fn);
    expect(r).toEqual({ task: "start-day", problems: [], started: true });
    expect(f.calls.map((c) => c.method + " " + c.url)).toEqual([
      MACHINES,
      "POST https://api.machines.dev/v1/apps/persona-hub-worker/machines/a1b2c3d4e5f607/start",
    ]);
  });

  it("is quiet when the worker runs and its check passes", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "passing" }] }]) });
    const r = await run(ENV, ist("12:05"), f.fn);
    expect(r.problems).toEqual([]);
    expect(f.calls.some((c) => c.url.startsWith("https://chat.example.test"))).toBe(false);
  });

  it("starts a machine that should be up, and alerts without leaking the token", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) });
    const r = await run(ENV, ist("12:05"), f.fn);
    expect(r.started).toBe(true);
    expect(r.problems).toEqual(["the worker was stopped during working hours; it has been started"]);
    const hook = f.calls.find((c) => c.url.startsWith("https://chat.example.test"))!;
    expect(hook.body).toContain("it has been started");
    expect(hook.body).not.toContain("secret-token-value");
  });

  it("alerts on a failing health check", async () => {
    const f = fakeFetch({
      [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "critical", output: "stale_loops" }] }]),
      [HOOK]: json({}),
    });
    const r = await run(ENV, ist("12:05"), f.fn);
    expect(r.problems).toEqual(['health check "healthz" is critical']);
  });

  it("alerts when the Fly API refuses, with the status only", async () => {
    const f = fakeFetch({ [MACHINES]: json({ error: `bad token ${TOKEN}` }, 401), [HOOK]: json({}) });
    const r = await run(ENV, ist("12:05"), f.fn);
    expect(r.problems).toEqual(["cannot manage the worker: the Fly API answered 401 when listing machines"]);
    expect(f.calls.find((c) => c.url.startsWith("https://chat"))!.body).not.toContain("secret-token-value");
  });

  it("alerts on the worker's data warnings read through the passing check's output", async () => {
    const f = fakeFetch({
      [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "passing", output: JSON.stringify({ ...BODY_OK, status: "warn", warnings: ["facts_stale"], facts_age_s: 12000 }) }] }]),
      [HOOK]: json({}),
    });
    const r = await run(ENV, ist("12:05"), f.fn);
    expect(r.problems).toEqual(["no successful facts sync for 200 minutes"]);
    expect(f.calls.filter((c) => c.url.includes("supabase"))).toHaveLength(0); // no database call at all
    const hook = f.calls.find((c) => c.url.startsWith("https://chat.example.test"))!;
    expect(hook.body).not.toContain("facts_age_s");
  });

  it("is quiet when the check output carries no body (the documented limit)", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "passing", output: "Success" }] }]) });
    expect((await run(ENV, ist("12:05"), f.fn)).problems).toEqual([]);
  });

  it("starts the housekeeping at 22:55, and alerts if the worker is still running then", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    expect((await run(ENV, ist("22:55"), f.fn)).started).toBe(true);
    const g = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started" }]), [HOOK]: json({}) });
    expect((await run(ENV, ist("22:55"), g.fn)).problems[0]).toMatch(/still running/);
  });

  it("refuses to run without a webhook", async () => {
    await expect(run({ ...ENV, ALERT_WEBHOOK_URL: "" }, ist("12:05"), fakeFetch({}).fn)).rejects.toThrow(
      /ALERT_WEBHOOK_URL/,
    );
  });

  it("does nothing at a moment with no task: no Fly call, no alert", async () => {
    for (const at of [utc(3, 25), utc(16, 35), utc(17, 35), utc(12, 0)]) {
      const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) });
      expect(await run(ENV, at, f.fn)).toEqual({ task: "none", problems: [], started: false, note: NO_TASK });
      expect(f.calls).toHaveLength(0);
    }
    // a clean no-op, even where a task's run would refuse to start
    await expect(run({ ...ENV, ALERT_WEBHOOK_URL: "" }, utc(3, 25), fakeFetch({}).fn)).resolves.toMatchObject({ task: "none" });
  });

  it("keeps WORK_START and WORK_STOP deciding whether a check moment is in working hours", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) });
    const r = await run({ ...ENV, WORK_START: "09:00" }, ist("08:05"), f.fn);
    expect(r).toEqual({ task: "check", problems: [], started: false });
    expect(f.calls.map((c) => c.method + " " + c.url)).toEqual([MACHINES]);
  });

  it("is safe when the same moment is delivered twice: the second start finds the machine starting", async () => {
    let state = "stopped";
    const machines = () => new Response(JSON.stringify([{ id: "a1b2c3d4e5f607", state }]));
    const start = () => {
      state = "starting";
      return new Response("{}");
    };
    const f = fakeFetch({ [MACHINES]: machines, [START]: start, [HOOK]: json({}) });
    expect(await run(ENV, ist("07:55"), f.fn)).toEqual({ task: "start-day", problems: [], started: true });
    expect(await run(ENV, ist("07:55"), f.fn)).toEqual({ task: "start-day", problems: [], started: false });
    expect(f.calls.filter((c) => c.method === "POST")).toHaveLength(1);
  });

  it("takes the task from the event's scheduled time, never from its cron string", async () => {
    const results: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => results.push(p), passThroughOnException: () => {} } as unknown as ExecutionContext;
    const event = (at: Date, cron: string) => ({ scheduledTime: at.getTime(), cron, noRetry: () => {} }) as unknown as ScheduledController;
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    vi.stubGlobal("fetch", f.fn);
    try {
      // an old start-day string at a moment with no task, then an old check string at 07:55 IST
      await worker.scheduled(event(utc(12, 0), "25 2 * * *"), ENV, ctx);
      await worker.scheduled(event(new Date(utc(2, 25).getTime() + 42_000), "35 2-15 * * *"), ENV, ctx);
      expect(await Promise.all(results)).toEqual([
        { task: "none", problems: [], started: false, note: NO_TASK },
        { task: "start-day", problems: [], started: true },
      ]);
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
