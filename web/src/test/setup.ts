import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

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
