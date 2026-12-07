import { describe, expect, it, vi } from "vitest";
import wranglerToml from "../wrangler.toml?raw";
import { FlyApi, alertBody, sendAlert } from "../src/clients";
import worker, {
  ALREADY,
  alertMode,
  ANSWER,
  NO_TASK,
  RUN_TOKEN_MIN,
  bearerToken,
  constantTimeEqual,
  handle,
  run,
  tokenMatches,
  type Env,
  type Memory,
} from "../src/index";
import {
  CRON,
  EARLY_MS,
  LATE_MS,
  SCHEDULE,
  checkProblems,
  clockMinutes,
  healthBody,
  healthWarnings,
  inWorkingHours,
  istMinutes,
  pickMachine,
  taskAt,
  taskDue,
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

describe("one schedule", () => {
  it("is declared by no Cloudflare cron trigger: wrangler.toml has `crons = []` and a workers.dev address", () => {
    expect(wranglerToml.match(/^\s*crons\s*=/gm)).toHaveLength(1);
    const line = /^\s*crons\s*=\s*\[(.*)\]\s*$/m.exec(wranglerToml);
    expect(line).not.toBeNull();
    expect(line![1]!.trim()).toBe("");
    expect(wranglerToml).toMatch(/^workers_dev = true$/m);
    expect(wranglerToml).toMatch(/^preview_urls = false$/m);
    // the line that would bring a cron trigger back is the code's expression, commented out
    expect(wranglerToml).toContain(`#   crons = ["${CRON}"]`);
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

  it("names the weekly limit floor's two warnings with the left share, the floor and the end", () => {
    const runbook = 'see docs/runbooks/model-cli-login.md, "The weekly limit floor"';
    const floor = {
      ...BODY_OK,
      status: "warn",
      warnings: ["model_floor_reached"],
      model_floor_pct: 33,
      model_left_pct: 31.5,
      model_limit_resets_at: "2026-12-10T04:00:00+00:00",
      model_stopped_until: "2026-12-10T04:01:00+00:00",
    };
    expect(healthWarnings(JSON.stringify(floor))).toEqual([
      `31.5% of the model's weekly limit is left, at or under the worker's floor of 33%: no model calls until 2026-12-10T04:01:00+00:00; the calls wait, nothing fails; ${runbook}`,
    ]);
    // figures that are missing or odd are left out, never echoed
    const odd = { ...floor, model_left_pct: "plenty", model_floor_pct: null, model_stopped_until: "soon <b>" };
    expect(healthWarnings(JSON.stringify(odd))).toEqual([
      `the model's weekly limit is low, at or under the worker's floor: no model calls until the weekly limit resets; the calls wait, nothing fails; ${runbook}`,
    ]);
    const unread = { ...BODY_OK, status: "warn", warnings: ["model_limit_unread"] };
    expect(healthWarnings(JSON.stringify(unread))).toEqual([
      `the worker has not been able to read the model's weekly limit for 30 minutes or more, so it makes no model calls; ${runbook}`,
    ]);
  });

  it("names the three BigQuery day warnings with the allowances /healthz carries, not as other warnings", () => {
    const runbook = 'see docs/runbooks/alerts.md, "BigQuery day account"';
    const day = {
      ...BODY_OK,
      status: "warn",
      bq_day: "2026-12-07",
      bq_facts_used_gb: 21.25,
      bq_facts_limit_gb: 25,
      bq_transcripts_used_gb: 5,
      bq_transcripts_limit_gb: 5,
    };
    expect(healthWarnings(JSON.stringify({ ...day, warnings: ["bq_day_spent", "bq_day_high", "bq_day_unsaved"] }))).toEqual([
      `a BigQuery day allowance of the worker is used up (facts 21.3 of 25 GB, transcripts 5 of 5 GB); reads of that kind stop until 00:00 IST; ${runbook}`,
      `the worker has used 80% or more of a BigQuery day allowance (facts 21.3 of 25 GB, transcripts 5 of 5 GB); ${runbook}`,
      `the worker cannot read or save its BigQuery day account, so no BigQuery read runs (the database?); ${runbook}`,
    ]);
    const bare = { ...BODY_OK, status: "warn", warnings: ["bq_day_high"], bq_facts_used_gb: "<b>", bq_transcripts_limit_gb: -1 };
    expect(healthWarnings(JSON.stringify(bare))).toEqual([`the worker has used 80% or more of a BigQuery day allowance; ${runbook}`]);
    expect(healthWarnings(JSON.stringify(bare)).join(" ")).not.toMatch(/other warning/);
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

describe("the call window (POST /run takes the task from the Worker's clock)", () => {
  const moments = Object.entries(SCHEDULE).map(([hhmm, task]) => {
    const [h, m] = hhmm.split(":").map(Number) as [number, number];
    return { at: utc(h, m), task };
  });
  const s = (at: Date, seconds: number) => new Date(at.getTime() + seconds * 1000);

  it("is 10 seconds early to 5 minutes late, both ends included, to the second", () => {
    expect(LATE_MS).toBe(300_000);
    expect(EARLY_MS).toBe(10_000);
    for (const { at, task } of moments) {
      for (const sec of [-10, -9, 0, 1, 2, 59, 60, 61, 299, 300]) {
        expect(taskDue(s(at, sec))).toEqual({ task, moment: at });
      }
      for (const sec of [-11, -10.001, 300.001, 301, 360]) expect(taskDue(s(at, sec))).toBeNull();
    }
  });

  it("gives every second of a day at most one task, and none between windows", () => {
    const minutes = moments.map(({ at }) => at.getTime()).sort((a, b) => a - b);
    const gaps = minutes.map((m, i) => (i === 0 ? m + 86_400_000 - minutes[minutes.length - 1]! : m - minutes[i - 1]!));
    expect(Math.min(...gaps)).toBe(10 * 60_000);
    expect(Math.min(...gaps)).toBeGreaterThan(LATE_MS + EARLY_MS);
    const day = Date.UTC(2026, 11, 2);
    let due = 0;
    for (let t = day; t < day + 86_400_000; t += 1000) {
      const inside = moments.filter(({ at }) => t >= at.getTime() - EARLY_MS && t <= at.getTime() + LATE_MS);
      expect(inside.length).toBeLessThanOrEqual(1);
      const got = taskDue(new Date(t));
      expect(got).toEqual(inside[0] ? { task: inside[0].task, moment: inside[0].at } : null);
      if (got) due += 1;
    }
    expect(due).toBe(moments.length * 311); // 10 s early + the minute's second + 300 s late
    for (const [h, m, sec] of [[2, 30, 1], [3, 25, 0], [12, 0, 0], [16, 35, 0], [17, 35, 0], [0, 0, 0], [23, 59, 59]] as const) {
      expect(taskDue(s(utc(h, m), sec))).toBeNull();
    }
  });
});

const RUN_TOKEN = "Rt0123456789abcdefghijklmnopqrstuvwxyz_-RUNTOKEN";
const HENV: Env = { ...ENV, RUN_TOKEN };
const RUN_URL = "https://monitor.example.workers.dev/run";

function request(opts: { url?: string; method?: string; auth?: string | null; body?: string; headers?: Record<string, string> } = {}) {
  const headers: Record<string, string> = { ...(opts.headers ?? {}) };
  const auth = opts.auth === undefined ? `Bearer ${RUN_TOKEN}` : opts.auth;
  if (auth !== null) headers.Authorization = auth;
  const method = opts.method ?? "POST";
  return new Request(opts.url ?? RUN_URL, { method, headers, body: method === "GET" || method === "HEAD" ? undefined : opts.body });
}

function context() {
  const waits: Promise<unknown>[] = [];
  const ctx = { waitUntil: (p: Promise<unknown>) => waits.push(p), passThroughOnException: () => {} } as unknown as ExecutionContext;
  return { ctx, waits };
}

const fresh = (): Memory => ({ lastMoment: null });
const at = (h: number, m: number, sec = 0) => new Date(utc(h, m).getTime() + sec * 1000);

async function call(req: Request, env: Env, now: Date, fetchFn: typeof fetch, mem: Memory = fresh()) {
  const { ctx, waits } = context();
  const res = await handle(req, env, ctx, now, fetchFn, mem);
  await Promise.all(waits);
  return { res, text: await res.text() };
}

describe("POST /run: who may call", () => {
  it("answers 404 for any other path, before looking at the token", async () => {
    for (const path of ["/", "/run/", "/runs", "/RUN", "/run/x", "/x/run", "/favicon.ico"]) {
      const f = fakeFetch({});
      const { res, text } = await call(request({ url: `https://monitor.example.workers.dev${path}` }), HENV, at(2, 25, 2), f.fn);
      expect([res.status, text]).toEqual([404, ANSWER.notFound]);
      expect(f.calls).toHaveLength(0);
    }
  });

  it("answers 405 for another method on /run", async () => {
    for (const method of ["GET", "PUT", "PATCH", "DELETE", "OPTIONS"]) {
      const f = fakeFetch({});
      const { res, text } = await call(request({ method }), HENV, at(2, 25, 2), f.fn);
      expect([res.status, text]).toEqual([405, ANSWER.notAllowed]);
      expect(res.headers.get("Allow")).toBe("POST");
      expect(f.calls).toHaveLength(0);
    }
  });

  it("answers 401 for a missing or wrong token, and runs nothing", async () => {
    const wrong = [
      null,
      "",
      "Bearer",
      "Bearer ",
      `Basic ${RUN_TOKEN}`,
      `Bearer ${RUN_TOKEN.slice(0, -1)}`,
      `Bearer ${RUN_TOKEN}x`,
      `Bearer ${RUN_TOKEN.slice(0, -1)}X`,
      `Bearer  ${RUN_TOKEN}`,
      `Bearer ${RUN_TOKEN} x`,
      `Bearer ${RUN_TOKEN},Bearer ${RUN_TOKEN}`,
      `Bearer ${"a".repeat(600)}`,
      RUN_TOKEN,
    ];
    for (const auth of wrong) {
      const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
      const { res, text } = await call(request({ auth }), HENV, at(2, 25, 2), f.fn);
      expect([res.status, text]).toEqual([401, ANSWER.unauthorized]);
      expect(f.calls).toHaveLength(0);
    }
    // the scheme is case-insensitive, the token is not
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    expect((await call(request({ auth: `bearer ${RUN_TOKEN}` }), HENV, at(2, 25, 2), f.fn)).res.status).toBe(200);
    expect((await call(request({ auth: `Bearer ${RUN_TOKEN.toUpperCase()}` }), HENV, at(2, 25, 2), f.fn)).res.status).toBe(401);
  });

  it("refuses every request while RUN_TOKEN is not set or too short, whatever the caller sends", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const short = "s".repeat(RUN_TOKEN_MIN - 1);
    for (const [env, auth] of [
      [{ ...ENV }, "Bearer "],
      [{ ...ENV }, null],
      [{ ...ENV, RUN_TOKEN: "" }, "Bearer "],
      [{ ...ENV, RUN_TOKEN: "   " }, "Bearer "],
      [{ ...ENV, RUN_TOKEN: short }, `Bearer ${short}`],
    ] as [Env, string | null][]) {
      const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
      const { res, text } = await call(request({ auth }), env, at(2, 25, 2), f.fn);
      expect([res.status, text]).toEqual([401, ANSWER.unauthorized]);
      expect(f.calls).toHaveLength(0);
    }
    expect(errors.mock.calls.flat().join(" ")).toMatch(/RUN_TOKEN is not set/);
    expect(errors.mock.calls.flat().join(" ")).not.toContain(short);
    // exactly the minimum length is accepted
    const ok = "k".repeat(RUN_TOKEN_MIN);
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    expect((await call(request({ auth: `Bearer ${ok}` }), { ...ENV, RUN_TOKEN: ok }, at(2, 25, 2), f.fn)).res.status).toBe(200);
  });

  it("takes the Worker's RUN_TOKEN without surrounding whitespace (a pasted newline)", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    const { res } = await call(request(), { ...ENV, RUN_TOKEN: `${RUN_TOKEN}\r\n` }, at(2, 25, 2), f.fn);
    expect(res.status).toBe(200);
  });
});

describe("the token compare", () => {
  /** A byte array that counts how often each index is read. */
  function counted(bytes: number[]) {
    const reads: number[] = [];
    const proxy = new Proxy(bytes, {
      get(target, key, receiver) {
        if (typeof key === "string" && /^\d+$/.test(key)) reads.push(Number(key));
        return Reflect.get(target, key, receiver);
      },
    });
    return { proxy, reads };
  }

  it("reads every byte up to the longer length, whether the first byte or the length differs", () => {
    const same = [1, 2, 3, 4, 5, 6, 7, 8];
    for (const other of [[9, 2, 3, 4, 5, 6, 7, 8], [1, 2, 3, 4, 5, 6, 7, 9], [1, 2], [], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]]) {
      const a = counted(same);
      const b = counted(other);
      expect(constantTimeEqual(a.proxy, b.proxy)).toBe(false);
      const n = Math.max(same.length, other.length);
      expect(new Set(a.reads).size).toBe(n);
      expect(new Set(b.reads).size).toBe(n);
    }
    expect(constantTimeEqual([1, 2, 3], [1, 2, 3])).toBe(true);
    expect(constantTimeEqual([], [])).toBe(true);
    expect(constantTimeEqual([0, 0], [0])).toBe(false); // a missing byte is not a zero byte
  });

  it("hashes both sides first, so the bytes compared are always two 32-byte digests", async () => {
    const digest = vi.spyOn(crypto.subtle, "digest");
    expect(await tokenMatches(RUN_TOKEN, RUN_TOKEN)).toBe(true);
    expect(await tokenMatches("", RUN_TOKEN)).toBe(false);
    expect(await tokenMatches(RUN_TOKEN + "x", RUN_TOKEN)).toBe(false);
    expect(digest).toHaveBeenCalledTimes(6);
    // a request without a token still costs the same compare
    digest.mockClear();
    await call(request({ auth: null }), HENV, at(2, 25, 2), fakeFetch({}).fn);
    expect(digest).toHaveBeenCalledTimes(2);
  });

  it("reads a bearer token only in the expected form", () => {
    expect(bearerToken(`Bearer ${RUN_TOKEN}`)).toBe(RUN_TOKEN);
    expect(bearerToken(`BEARER ${RUN_TOKEN}`)).toBe(RUN_TOKEN);
    for (const bad of [null, "", "Bearer", `Bearer ${RUN_TOKEN} x`, "Bearer a b", "Bearer ä", `Bearer ${"a".repeat(257)}`, `Token ${RUN_TOKEN}`]) {
      expect(bearerToken(bad)).toBe("");
    }
  });
});

describe("POST /run: what it runs", () => {
  it("runs the task due by the Worker's clock and answers {task, started, problems}", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    const { res, text } = await call(request(), HENV, at(2, 25, 2), f.fn);
    expect(res.status).toBe(200);
    expect(res.headers.get("Content-Type")).toMatch(/^application\/json/);
    expect(JSON.parse(text)).toEqual({ task: "start-day", started: true, problems: 0 });
  });

  it("counts the problems of a run that alerted", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) });
    const { text } = await call(request(), HENV, at(6, 35, 3), f.fn);
    expect(JSON.parse(text)).toEqual({ task: "check", started: true, problems: 1 });
  });

  it("does nothing outside every window and says so", async () => {
    for (const now of [at(12, 0), at(3, 25, 1), at(2, 30, 1), at(2, 24, 49), at(17, 35, 0), at(23, 0)]) {
      const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) });
      const { res, text } = await call(request(), HENV, now, f.fn);
      expect(res.status).toBe(200);
      expect(JSON.parse(text)).toEqual({ task: "none", note: NO_TASK });
      expect(f.calls).toHaveLength(0);
    }
  });

  it("makes the same Fly calls and sends the same alert as the cron path, for each task", async () => {
    const cases: [Date, string][] = [
      [utc(2, 25), "stopped"], // start-day: start, no alert
      [utc(2, 25), "started"], // start-day: nothing to do
      [utc(6, 35), "stopped"], // check: start and alert
      [utc(6, 35), "started"], // check: read the checks, alert on the failing one
      [utc(17, 25), "stopped"], // start-housekeeping: start
      [utc(17, 25), "started"], // start-housekeeping: alert, still running
    ];
    for (const [moment, state] of cases) {
      const answers = () => ({
        [MACHINES]: json([{ id: "a1b2c3d4e5f607", state, checks: [{ name: "healthz", status: "critical" }] }]),
        [START]: json({}),
        [HOOK]: json({}),
      });
      const cron = fakeFetch(answers());
      const results: Promise<unknown>[] = [];
      const ctx = { waitUntil: (p: Promise<unknown>) => results.push(p), passThroughOnException: () => {} } as unknown as ExecutionContext;
      vi.stubGlobal("fetch", cron.fn);
      try {
        await worker.scheduled({ scheduledTime: moment.getTime(), cron: CRON, noRetry: () => {} } as unknown as ScheduledController, HENV, ctx);
        await Promise.all(results);
      } finally {
        vi.unstubAllGlobals();
      }
      const http = fakeFetch(answers());
      const { res } = await call(request(), HENV, new Date(moment.getTime() + 1_500), http.fn);
      expect(res.status).toBe(200);
      expect(http.calls).toEqual(cron.calls);
      expect(http.calls.length).toBeGreaterThan(0);
    }
  });

  it("ignores the request body, the query and every other header", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "passing" }] }]) });
    const req = request({
      url: `${RUN_URL}?task=start-housekeeping&at=2026-12-02T17:25:00Z`,
      body: JSON.stringify({ task: "start-housekeeping", scheduledTime: utc(17, 25).getTime() }),
      headers: { "Content-Type": "application/json", Date: utc(17, 25).toUTCString(), "X-Task": "start-day" },
    });
    const { text } = await call(req, HENV, at(9, 35, 2), f.fn);
    expect(JSON.parse(text)).toEqual({ task: "check", started: false, problems: 0 });
  });

  it("skips an immediate repeat of the same moment in the same isolate, and is safe without that memory", async () => {
    let state = "stopped";
    const machines = () => new Response(JSON.stringify([{ id: "a1b2c3d4e5f607", state }]));
    const start = () => {
      state = "starting";
      return new Response("{}");
    };
    const f = fakeFetch({ [MACHINES]: machines, [START]: start, [HOOK]: json({}) });
    const mem = fresh();
    expect(JSON.parse((await call(request(), HENV, at(2, 25, 1), f.fn, mem)).text)).toEqual({ task: "start-day", started: true, problems: 0 });
    expect(JSON.parse((await call(request(), HENV, at(2, 26, 30), f.fn, mem)).text)).toEqual({ task: "start-day", note: ALREADY });
    expect(f.calls.filter((c) => c.method === "POST")).toHaveLength(1);
    // a recycled isolate (no memory) runs it again, as a duplicate cron event would: the machine is starting
    expect(JSON.parse((await call(request(), HENV, at(2, 27), f.fn, fresh())).text)).toEqual({ task: "start-day", started: false, problems: 0 });
    expect(f.calls.filter((c) => c.method === "POST")).toHaveLength(1);
    // the next moment is a new one
    state = "stopped";
    const { text } = await call(request(), HENV, at(2, 35, 2), f.fn, mem);
    expect(JSON.parse(text)).toMatchObject({ task: "check", started: true });
  });

  it("answers 500 with fixed words when the task throws, alerting as the cron path does, and lets a retry run", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const mem = fresh();
    // no webhook: the run refuses before any Fly call
    const none = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    const r1 = await call(request(), { ...HENV, ALERT_WEBHOOK_URL: "" }, at(6, 35, 2), none.fn, mem);
    expect([r1.res.status, r1.text]).toEqual([500, ANSWER.failed]);
    expect(none.calls).toHaveLength(0);
    // the webhook refuses the alert: the alert was tried, as it would be for a cron event
    const refused = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}, 500) });
    const r2 = await call(request(), HENV, at(6, 35, 20), refused.fn, mem);
    expect([r2.res.status, r2.text]).toEqual([500, ANSWER.failed]);
    expect(refused.calls.filter((c) => c.url.startsWith("https://chat.example.test"))).toHaveLength(1);
    expect(errors.mock.calls.flat().join(" ")).not.toContain("webhook-secret");
  });

  it("uses the clock at arrival in the deployed fetch handler", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    try {
      vi.setSystemTime(at(12, 0, 30));
      const { ctx } = context();
      const res = await worker.fetch(request(), HENV, ctx);
      expect(JSON.parse(await res.text())).toEqual({ task: "none", note: NO_TASK });
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("POST /run: what it gives away", () => {
  const MARK = "zz-marker-7f3a";

  it("never reflects the request in a response, never sends a secret, never sends CORS headers", async () => {
    const logs = vi.spyOn(console, "log").mockImplementation(() => {});
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const headers = { "X-Mark": MARK, Origin: `https://${MARK}.example.test`, Cookie: `m=${MARK}`, "User-Agent": MARK };
    const cases: [Request, Env, Date, Record<string, () => Response>][] = [
      [request({ url: `https://monitor.example.workers.dev/${MARK}?${MARK}=1`, headers }), HENV, at(2, 25, 1), {}],
      [request({ url: `${RUN_URL}?${MARK}=1`, method: "PUT", body: MARK, headers }), HENV, at(2, 25, 1), {}],
      [request({ auth: `Bearer ${MARK}`, body: MARK, headers }), HENV, at(2, 25, 1), {}],
      [request({ auth: `Bearer ${MARK}`, body: MARK, headers }), { ...ENV }, at(2, 25, 1), {}],
      [request({ url: `${RUN_URL}?${MARK}=1`, body: MARK, headers }), HENV, at(12, 0), {}],
      [request({ url: `${RUN_URL}?${MARK}=1`, body: MARK, headers }), HENV, at(6, 35, 1),
        { [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) }],
      [request({ url: `${RUN_URL}?${MARK}=1`, body: MARK, headers }), HENV, at(6, 35, 1),
        { [MACHINES]: json({ error: `bad token ${TOKEN}` }, 401), [HOOK]: json({}, 500) }],
    ];
    const statuses: number[] = [];
    for (const [req, env, now, answers] of cases) {
      const f = fakeFetch(answers);
      const { res, text } = await call(req, env, now, f.fn);
      statuses.push(res.status);
      const shown = text + " " + [...res.headers.entries()].map(([k, v]) => `${k}: ${v}`).join(" ");
      for (const secret of [MARK, RUN_TOKEN, "secret-token-value", "webhook-secret"]) expect(shown).not.toContain(secret);
      expect([...res.headers.keys()].filter((k) => k.toLowerCase().startsWith("access-control"))).toEqual([]);
      for (const c of f.calls) expect(c.body + JSON.stringify(c.headers)).not.toContain(MARK);
    }
    expect(statuses).toEqual([404, 405, 401, 401, 200, 200, 500]);
    const logged = [...logs.mock.calls, ...errors.mock.calls].flat().join(" ");
    for (const secret of [MARK, RUN_TOKEN, "secret-token-value", "webhook-secret"]) expect(logged).not.toContain(secret);
  });
});

describe("alert modes (ALERTS)", () => {
  const LOGGED = { ...HENV, ALERTS: "log", ALERT_WEBHOOK_URL: "" };
  const stopped = () => ({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) });
  const event = (at: Date) => ({ scheduledTime: at.getTime(), cron: CRON, noRetry: () => {} }) as unknown as ScheduledController;

  async function scheduled(env: Env, moment: Date, answers: Record<string, () => Response>) {
    const f = fakeFetch(answers);
    const results: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => results.push(p), passThroughOnException: () => {} } as unknown as ExecutionContext;
    vi.stubGlobal("fetch", f.fn);
    try {
      await worker.scheduled(event(moment), env, ctx);
      return { f, settled: await Promise.allSettled(results) };
    } finally {
      vi.unstubAllGlobals();
    }
  }

  it("reads the variable: unset or webhook, log; anything else is refused", () => {
    expect(alertMode(undefined)).toBe("webhook");
    expect(alertMode("")).toBe("webhook");
    expect(alertMode("webhook")).toBe("webhook");
    expect(alertMode("log")).toBe("log");
    for (const bad of ["Log", "email", "none", " log", "webhook,log"]) expect(() => alertMode(bad)).toThrow(/ALERTS must be/);
  });

  it("ships log-only for now in wrangler.toml, with the reason", () => {
    expect(wranglerToml).toMatch(/^ALERTS = "log"$/m);
    expect(wranglerToml).toMatch(/TEMPORARY, until the alert webhook exists/);
  });

  it("by default still refuses a task without a webhook, on both entry points", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    for (const env of [{ ...HENV, ALERT_WEBHOOK_URL: "" }, { ...HENV, ALERTS: "webhook", ALERT_WEBHOOK_URL: "" }]) {
      const s = await scheduled(env, utc(6, 35), stopped());
      expect(s.settled[0]).toMatchObject({ status: "rejected" });
      expect(s.f.calls).toHaveLength(0);
      const h = fakeFetch(stopped());
      const { res, text } = await call(request(), env, at(6, 35, 2), h.fn);
      expect([res.status, text]).toEqual([500, ANSWER.failed]);
      expect(h.calls).toHaveLength(0);
    }
    expect(errors).toHaveBeenCalled();
  });

  it("refuses an unknown ALERTS value on both entry points, before any Fly call", async () => {
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const env = { ...HENV, ALERTS: "email" };
    const s = await scheduled(env, utc(6, 35), stopped());
    expect(s.settled[0]).toMatchObject({ status: "rejected" });
    expect(String((s.settled[0] as PromiseRejectedResult).reason)).toMatch(/ALERTS must be/);
    expect(s.f.calls).toHaveLength(0);
    const h = fakeFetch(stopped());
    const { res, text } = await call(request(), env, at(6, 35, 2), h.fn);
    expect([res.status, text]).toEqual([500, ANSWER.failed]);
    expect(h.calls).toHaveLength(0);
    expect(errors).toHaveBeenCalled();
  });

  it("in log mode without a webhook runs the task as usual and logs the alert instead (scheduled)", async () => {
    const logs = vi.spyOn(console, "log").mockImplementation(() => {});
    const s = await scheduled(LOGGED, utc(6, 35), stopped());
    expect(s.settled[0]).toEqual({
      status: "fulfilled",
      value: { task: "check", problems: ["the worker was stopped during working hours; it has been started"], started: true, alerts: "log-only" },
    });
    expect(s.f.calls.map((c) => `${c.method} ${c.url}`)).toEqual([MACHINES, "POST https://api.machines.dev/v1/apps/persona-hub-worker/machines/a1b2c3d4e5f607/start"]);
    const lines = logs.mock.calls.map((c) => String(c[0]));
    const alert = lines.map((l) => JSON.parse(l) as Record<string, unknown>).find((o) => o.alert === "log-only");
    expect(alert?.body).toEqual(alertBody("chat", "check", ["the worker was stopped during working hours; it has been started"], utc(6, 35)));
    expect(lines.join(" ")).not.toMatch(/secret-token-value|webhook-secret|RUNTOKEN/);
  });

  it("in log mode without a webhook answers the HTTP call with alerts: log-only, and logs nothing when all is well", async () => {
    const logs = vi.spyOn(console, "log").mockImplementation(() => {});
    const h = fakeFetch(stopped());
    const { res, text } = await call(request(), LOGGED, at(6, 35, 2), h.fn);
    expect(res.status).toBe(200);
    expect(JSON.parse(text)).toEqual({ task: "check", started: true, problems: 1, alerts: "log-only" });
    expect(h.calls.filter((c) => c.url.startsWith("https://chat.example.test"))).toHaveLength(0);
    // the same Fly calls as webhook mode
    const w = fakeFetch(stopped());
    await call(request(), HENV, at(6, 35, 2), w.fn);
    expect(h.calls).toEqual(w.calls.filter((c) => !c.url.startsWith("https://chat.example.test")));
    logs.mockClear();
    const quiet = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "passing" }] }]) });
    const r = await call(request(), LOGGED, at(6, 35, 2), quiet.fn);
    expect(JSON.parse(r.text)).toEqual({ task: "check", started: false, problems: 0, alerts: "log-only" });
    expect(logs.mock.calls.map((c) => String(c[0])).some((l) => l.includes('"alert":"log-only"'))).toBe(false);
  });

  it("in log mode with a webhook set still posts (the webhook wins), on both entry points", async () => {
    const env = { ...HENV, ALERTS: "log" };
    const s = await scheduled(env, utc(6, 35), stopped());
    expect(s.settled[0]).toMatchObject({ status: "fulfilled", value: { task: "check", started: true } });
    expect((s.settled[0] as PromiseFulfilledResult<Record<string, unknown>>).value.alerts).toBeUndefined();
    expect(s.f.calls.filter((c) => c.url.startsWith("https://chat.example.test"))).toHaveLength(1);
    const h = fakeFetch(stopped());
    const { text } = await call(request(), env, at(6, 35, 2), h.fn);
    expect(JSON.parse(text)).toEqual({ task: "check", started: true, problems: 1 });
    expect(h.calls.filter((c) => c.url.startsWith("https://chat.example.test"))).toHaveLength(1);
  });

  it("does nothing at a moment with no task, whatever the mode", async () => {
    for (const env of [LOGGED, { ...HENV, ALERTS: "email" }]) {
      const s = await scheduled(env, utc(3, 25), stopped());
      expect(s.settled[0]).toEqual({ status: "fulfilled", value: { task: "none", problems: [], started: false, note: NO_TASK } });
      expect(s.f.calls).toHaveLength(0);
    }
  });
});
