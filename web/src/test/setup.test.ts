import { getConfig } from "@testing-library/react";
import { describe, expect, it } from "vitest";

describe("test setup", () => {
  it("gives findBy and waitFor a wait that holds on a busy machine", () => {
    expect(getConfig().asyncUtilTimeout).toBe(5000);
  });
});
