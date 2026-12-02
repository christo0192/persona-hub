import { describe, expect, it } from "vitest";
import { FlyApi, alertBody, readFreshness, sendAlert } from "../src/clients";
import { run, type Env } from "../src/index";
import {
  CRONS,
  checkProblems,
  clockMinutes,
  freshnessProblems,
  inWorkingHours,
  istMinutes,
  numberVar,
  pickMachine,
  taskFor,
  type Freshness,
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

  it("maps each cron expression to its task and matches wrangler.toml's times", () => {
    expect(CRONS["25 2 * * *"]).toBe("start-day");
    expect(CRONS["35 2-15 * * *"]).toBe("check");
    expect(CRONS["25 17 * * *"]).toBe("start-housekeeping");
    // 02:25 UTC is 07:55 IST; 02:35-15:35 UTC are 08:05-21:05 IST; 17:25 UTC is 22:55 IST
    expect(istMinutes(new Date(Date.UTC(2026, 11, 2, 2, 25)))).toBe(7 * 60 + 55);
    expect(istMinutes(new Date(Date.UTC(2026, 11, 2, 2, 35)))).toBe(8 * 60 + 5);
    expect(istMinutes(new Date(Date.UTC(2026, 11, 2, 15, 35)))).toBe(21 * 60 + 5);
    expect(istMinutes(new Date(Date.UTC(2026, 11, 2, 17, 25)))).toBe(22 * 60 + 55);
    expect(taskFor("unknown", ist("07:55"), "08:00", "22:00")).toBe("start-day");
    expect(taskFor("unknown", ist("12:05"), "08:00", "22:00")).toBe("check");
    expect(taskFor("unknown", ist("22:55"), "08:00", "22:00")).toBe("start-housekeeping");
  });

  it("reads number settings with a fallback", () => {
    expect(numberVar("0", 120)).toBe(0);
    expect(numberVar("", 120)).toBe(120);
    expect(numberVar("x", 30)).toBe(30);
    expect(numberVar(undefined, 45)).toBe(45);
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

describe("data-age rules (the proposed monitor function)", () => {
  const now = ist("12:05");
  const minutesAgo = (n: number) => new Date(now.getTime() - n * 60000).toISOString();
  const fresh: Freshness = {
    server_time: now.toISOString(),
    facts_last_ok_at: minutesAgo(30),
    last_failed_run: null,
    queue_oldest_waiting_at: minutesAgo(5),
    model_paused: false,
    model_health_ok_at: minutesAgo(10),
  };
  const th = { factsMaxAgeMin: 120, queueMaxWaitMin: 30, modelHealthMaxAgeMin: 45 };

  it("finds nothing wrong with fresh data", () => {
    expect(freshnessProblems(fresh, now, th)).toEqual([]);
  });

  it("alerts on each threshold of the design", () => {
    const stale = freshnessProblems(
      {
        ...fresh,
        facts_last_ok_at: minutesAgo(150),
        last_failed_run: { lane: "facts", finished_at: minutesAgo(20) },
        queue_oldest_waiting_at: minutesAgo(45),
        model_health_ok_at: minutesAgo(60),
      },
      now,
      th,
    );
    expect(stale).toEqual([
      "no successful facts sync for 150 minutes",
      "a facts run failed 20 minutes ago",
      "a call has waited 45 minutes for analysis while the model is not paused",
      "the model health check last passed 60 minutes ago",
    ]);
  });

  it("stays quiet about the queue and model health while the model is paused, and about facts when off", () => {
    const paused = { ...fresh, model_paused: true, queue_oldest_waiting_at: minutesAgo(300), model_health_ok_at: null };
    expect(freshnessProblems(paused, now, th)).toEqual([]);
    expect(freshnessProblems({ ...fresh, facts_last_ok_at: null }, now, { ...th, factsMaxAgeMin: 0 })).toEqual([]);
    expect(freshnessProblems({ ...fresh, facts_last_ok_at: null }, now, th)).toEqual(["no facts sync has ever succeeded"]);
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

  it("calls the monitor function with the anon key and the token in its own header", async () => {
    const f = fakeFetch({ "POST https://abcdefghij0123456789.supabase.co/rest/v1/rpc/monitor_status": json({ server_time: "x" }) });
    await readFreshness(f.fn, "https://abcdefghij0123456789.supabase.co/", "anon", "monitor-token");
    expect(f.calls[0]!.headers["X-Hub-Monitor-Token"]).toBe("monitor-token");
    expect(f.calls[0]!.headers["Content-Profile"]).toBe("api");
    await expect(readFreshness(f.fn, "http://x.test", "a", "t")).rejects.toThrow(/https/);
  });
});

describe("a whole run", () => {
  it("starts a stopped machine at 07:55 without an alert", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    const r = await run(ENV, "25 2 * * *", ist("07:55"), f.fn);
    expect(r).toEqual({ task: "start-day", problems: [], started: true });
    expect(f.calls.map((c) => c.method + " " + c.url)).toEqual([
      MACHINES,
      "POST https://api.machines.dev/v1/apps/persona-hub-worker/machines/a1b2c3d4e5f607/start",
    ]);
  });

  it("is quiet when the worker runs and its check passes", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started", checks: [{ name: "healthz", status: "passing" }] }]) });
    const r = await run(ENV, "35 2-15 * * *", ist("12:05"), f.fn);
    expect(r.problems).toEqual([]);
    expect(f.calls.some((c) => c.url.startsWith("https://chat.example.test"))).toBe(false);
  });

  it("starts a machine that should be up, and alerts without leaking the token", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}), [HOOK]: json({}) });
    const r = await run(ENV, "35 2-15 * * *", ist("12:05"), f.fn);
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
    const r = await run(ENV, "35 2-15 * * *", ist("12:05"), f.fn);
    expect(r.problems).toEqual(['health check "healthz" is critical']);
  });

  it("alerts when the Fly API refuses, with the status only", async () => {
    const f = fakeFetch({ [MACHINES]: json({ error: `bad token ${TOKEN}` }, 401), [HOOK]: json({}) });
    const r = await run(ENV, "35 2-15 * * *", ist("12:05"), f.fn);
    expect(r.problems).toEqual(["cannot manage the worker: the Fly API answered 401 when listing machines"]);
    expect(f.calls.find((c) => c.url.startsWith("https://chat"))!.body).not.toContain("secret-token-value");
  });

  it("checks the data age only when the monitor function is configured", async () => {
    const machines = json([{ id: "a1b2c3d4e5f607", state: "started", checks: [] }]);
    const now = ist("12:05");
    const f = fakeFetch({
      [MACHINES]: machines,
      "POST https://abcdefghij0123456789.supabase.co/rest/v1/rpc/monitor_status": json({
        server_time: now.toISOString(),
        facts_last_ok_at: new Date(now.getTime() - 200 * 60000).toISOString(),
        last_failed_run: null,
        queue_oldest_waiting_at: null,
        model_paused: false,
        model_health_ok_at: now.toISOString(),
      }),
      [HOOK]: json({}),
    });
    const env = { ...ENV, SUPABASE_URL: "https://abcdefghij0123456789.supabase.co", SUPABASE_ANON_KEY: "anon", MONITOR_TOKEN: "m" };
    expect((await run(env, "35 2-15 * * *", now, f.fn)).problems).toEqual(["no successful facts sync for 200 minutes"]);
    const g = fakeFetch({ [MACHINES]: machines });
    expect((await run(ENV, "35 2-15 * * *", now, g.fn)).problems).toEqual([]);
    expect(g.calls.some((c) => c.url.includes("supabase"))).toBe(false);
  });

  it("starts the housekeeping at 22:55, and alerts if the worker is still running then", async () => {
    const f = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "stopped" }]), [START]: json({}) });
    expect((await run(ENV, "25 17 * * *", ist("22:55"), f.fn)).started).toBe(true);
    const g = fakeFetch({ [MACHINES]: json([{ id: "a1b2c3d4e5f607", state: "started" }]), [HOOK]: json({}) });
    expect((await run(ENV, "25 17 * * *", ist("22:55"), g.fn)).problems[0]).toMatch(/still running/);
  });

  it("refuses to run without a webhook", async () => {
    await expect(run({ ...ENV, ALERT_WEBHOOK_URL: "" }, "35 2-15 * * *", ist("12:05"), fakeFetch({}).fn)).rejects.toThrow(
      /ALERT_WEBHOOK_URL/,
    );
  });
});
