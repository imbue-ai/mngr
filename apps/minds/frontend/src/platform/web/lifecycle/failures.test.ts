import { describe, expect, it } from "vitest";
import { resizeRefusalOf } from "./failures";

describe("resizeRefusalOf", () => {
  const quotaRefusal = {
    status: 403,
    answeredBy: "upstream" as const,
    body: {
      detail: {
        code: "quota_exceeded",
        message: "This plan allows 80 units across running machines.",
        entitlement: "max_active_machine_units",
        limit: 80,
        current: 72,
      },
    },
  };

  it("words a quota refusal as the plan's limit, with the connector's sentence as its detail", () => {
    expect(resizeRefusalOf(quotaRefusal)).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error: "Your plan cannot hold this size right now.",
        reason: "PLAN_LIMIT",
        detail: "This plan allows 80 units across running machines.",
      },
    });
  });

  it("words a machine that is mid-start in the connector's own sentence", () => {
    const refusal = resizeRefusalOf({
      status: 409,
      answeredBy: "upstream",
      body: {
        detail:
          "Machine is starting; wait for the start to finish and retry the resize",
      },
    });

    expect(refusal).toMatchObject({
      status: 409,
      body: {
        error:
          "Machine is starting; wait for the start to finish and retry the resize",
        reason: "OPERATION_IN_PROGRESS",
      },
    });
  });

  it("words any other refusal as the size's", () => {
    const refusal = resizeRefusalOf({
      status: 400,
      answeredBy: "upstream",
      body: { detail: "Disk never shrinks: 28 is below the current 56" },
    });

    expect(refusal).toMatchObject({
      status: 502,
      body: {
        error: "This machine couldn't be resized to that size.",
        reason: "SIZE_REFUSED",
        detail: "Disk never shrinks: 28 is below the current 56",
      },
    });
  });

  it("hands on a request nothing answered", () => {
    expect(
      resizeRefusalOf({ status: 0, body: null, answeredBy: "nobody" }),
    ).toEqual({ ok: false, status: 0, body: null, answeredBy: "nobody" });
  });
});
