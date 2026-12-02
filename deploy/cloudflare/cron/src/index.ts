/**
 * Persona Hub cron Worker (design 4.7, 7.12, 9): keeps the Fly worker running in working hours
 * and tells a person when something is wrong.
 *
 *   07:55 IST  start-day           start the machine (the worker waits for 08:00)
 *   08:05 to 21:05 IST, hourly at :05
 *              check               the machine should be running: start it and alert if it is
 *                                  not; alert on a failing /healthz check, and on the warnings
 *                                  the worker's /healthz body carries (no good facts sync in
 *                                  the window, a call waiting too long while the model is not
 *                                  paused, a failing model health record), all read from the
 *                                  Fly Machines API, so the worker needs no public address and
 *                                  the database no function for anonymous callers
 *   22:55 IST  start-housekeeping  start the machine; it runs the nightly housekeeping and stops
 *
 * It holds only a Fly token for the one app and the webhook URL; never a database credential.
 * It has no fetch handler and no public URL.
 */
import { FlyApi, sendAlert, type AlertFormat, type FetchFn } from "./clients";
import { STOPPED_STATES, checkProblems, inWorkingHours, pickMachine, taskFor, type Task } from "./monitor";

export interface Env {
  FLY_APP: string;
  FLY_MACHINE_ID?: string;
  WORK_START?: string;
  WORK_STOP?: string;
  ALERT_FORMAT?: string;
  // secrets
  FLY_API_TOKEN?: string;
  ALERT_WEBHOOK_URL?: string;
}

export interface RunResult {
  task: Task;
  problems: string[];
  started: boolean;
}

/** One cron run. Returns what it found; sends one alert when there is any problem. */
export async function run(env: Env, cron: string, now: Date, fetchFn: FetchFn = fetch): Promise<RunResult> {
  const start = env.WORK_START || "08:00";
  const stop = env.WORK_STOP || "22:00";
  const task = taskFor(cron, now, start, stop);
  const problems: string[] = [];
  let started = false;

  if (!env.ALERT_WEBHOOK_URL) throw new Error("ALERT_WEBHOOK_URL is not set: nobody would hear of a problem");
  const format: AlertFormat = env.ALERT_FORMAT === "json" ? "json" : "chat";

  try {
    const fly = new FlyApi(env.FLY_APP, env.FLY_API_TOKEN ?? "", fetchFn);
    const { machine, problem } = pickMachine(await fly.machines(), env.FLY_MACHINE_ID || undefined);
    if (problem || !machine) {
      problems.push(problem ?? "no machine");
    } else if (task === "start-day" || task === "start-housekeeping") {
      if (STOPPED_STATES.has(machine.state)) {
        await fly.start(machine.id);
        started = true;
      } else if (task === "start-housekeeping" && machine.state === "started") {
        problems.push("the worker is still running at 22:55; the nightly housekeeping did not start");
      }
    } else if (inWorkingHours(now, start, stop)) {
      if (STOPPED_STATES.has(machine.state)) {
        await fly.start(machine.id);
        started = true;
        problems.push(`the worker was ${machine.state} during working hours; it has been started`);
      } else if (machine.state === "started") {
        problems.push(...checkProblems(machine));
      } else {
        problems.push(`the worker's machine is ${machine.state}`);
      }
    }
  } catch (e) {
    problems.push(`cannot manage the worker: ${e instanceof Error ? e.message : "unknown error"}`);
  }

  if (problems.length) await sendAlert(fetchFn, env.ALERT_WEBHOOK_URL, format, task, problems, now);
  console.log(JSON.stringify({ task, started, problems: problems.length }));
  return { task, problems, started };
}

export default {
  async scheduled(controller: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil(run(env, controller.cron, new Date(controller.scheduledTime)));
  },
} satisfies ExportedHandler<Env>;
