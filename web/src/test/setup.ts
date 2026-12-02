import "@testing-library/jest-dom/vitest";
import { cleanup, configure } from "@testing-library/react";
import { afterEach } from "vitest";

// How long findBy* and waitFor wait for the screen to settle. The library's default of one
// second is too short when the machine is busy (several suites at once): pages that load
// through React Query then fail with "Unable to find ..." although nothing is wrong. Five
// seconds holds under load and stays well inside the per-test timeout (vitest.config.ts).
// The unit tests use no fixed sleeps; every wait goes through these helpers.
configure({ asyncUtilTimeout: 5000 });

// React Router's data router builds a fetch Request with jsdom's AbortSignal, which Node's
// Request refuses. Tests never send these requests, so drop the signal.
const NodeRequest = globalThis.Request;
if (typeof window !== "undefined") globalThis.Request = class extends NodeRequest {
  constructor(input: RequestInfo | URL, init?: RequestInit) {
    const rest = { ...(init ?? {}) };
    delete rest.signal;
    super(input, rest);
  }
} as typeof Request;

afterEach(() => {
  cleanup();
  if (typeof window !== "undefined") window.localStorage.clear();
});
