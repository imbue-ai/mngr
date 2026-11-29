import { describe, expect, it } from "vitest";
import { platformOverJson, withoutComputer } from "../testing";
import {
  askComputer,
  computerFor,
  MissingComputerError,
  requireComputer,
} from "./adapter";
import type { RequestResult } from "./result";

/** A backend that answers every request, and counts them. */
function countingBackend(): {
  json: () => Promise<RequestResult>;
  count: () => number;
} {
  let count = 0;
  return {
    json: () => {
      count += 1;
      return Promise.resolve({ ok: true, status: 200, body: {} });
    },
    count: () => count,
  };
}

describe("the computer client behind a capability", () => {
  it("is the platform's client where the platform has the capability", () => {
    const desktop = platformOverJson(countingBackend().json);

    expect(computerFor(desktop, "hasComputer")).toBe(desktop.computer);
    expect(computerFor(desktop, "hasBackupBrowsing")).toBe(desktop.computer);
  });

  it("is null where the platform lacks the capability, whatever else it has", () => {
    const backend = countingBackend();
    const bare = withoutComputer(platformOverJson(backend.json));

    expect(computerFor(bare, "hasComputer")).toBeNull();
    expect(
      computerFor(platformOverJson(backend.json), "hasAppUpdates"),
    ).toBeNull();
    expect(() => requireComputer(bare)).toThrow(MissingComputerError);
  });

  it("asks the client where there is one", async () => {
    const backend = countingBackend();

    const result = await askComputer(
      platformOverJson(backend.json),
      "hasComputer",
      (computer) => computer.onboarding.complete(),
    );

    expect(result.ok).toBe(true);
    expect(backend.count()).toBe(1);
  });

  it("sends nothing where there is none, and answers as a request nobody answered", async () => {
    const backend = countingBackend();

    const result = await askComputer(
      withoutComputer(platformOverJson(backend.json)),
      "hasComputer",
      (computer) => computer.onboarding.complete(),
    );

    expect(result).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
    expect(backend.count()).toBe(0);
  });
});
