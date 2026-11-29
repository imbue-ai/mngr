import { describe, expect, it } from "vitest";
import type { RequestOutcome } from "../result";
import {
  sharingFailureOfConnector,
  sharingOutcomeOfConnector,
} from "./sharingFailures";

function fromConnector(status: number, detail: unknown): RequestOutcome {
  return { status, body: { detail }, answeredBy: "upstream" };
}

/** An answer of the desktop's pass-through itself, which never reached the connector. */
function fromPassthrough(status: number, code: string): RequestOutcome {
  return { status, body: { error: "refused", code }, answeredBy: "backend" };
}

describe("a failed connector call as a sharing failure", () => {
  it("names what failed, in the connector's own words, with the reason the panel words", () => {
    expect(
      sharingFailureOfConnector("Could not invite", fromConnector(500, "boom")),
    ).toEqual({
      ok: false,
      status: 502,
      body: { error: "Could not invite: boom", reason: "CONNECTOR_FAILED" },
    });
  });

  it("reads each failure of the account's sign-in as its own reason", () => {
    const reasonOf = (outcome: RequestOutcome): unknown =>
      (sharingFailureOfConnector("x", outcome).body as { reason?: unknown })
        .reason;

    expect(reasonOf(fromConnector(401, "Invalid token"))).toBe("SIGN_IN_EXPIRED");
    expect(reasonOf(fromPassthrough(409, "SESSION_REJECTED"))).toBe(
      "SIGN_IN_EXPIRED",
    );
    expect(reasonOf(fromPassthrough(404, "UNKNOWN_ACCOUNT"))).toBe(
      "OWNER_SIGNED_OUT",
    );
    expect(reasonOf(fromPassthrough(503, "NOT_CONFIGURED"))).toBe("UNAVAILABLE");
    expect(
      reasonOf(
        fromConnector(403, { code: "email_not_verified", message: "Verify." }),
      ),
    ).toBe("EMAIL_NOT_VERIFIED");
  });

  it("leaves a request nothing answered, and a refusal of the window's own login, as they are", () => {
    const unanswered: RequestOutcome = {
      status: 0,
      body: null,
      answeredBy: "nobody",
    };
    const windowLogin = fromPassthrough(401, "NOT_AUTHENTICATED");

    expect(sharingFailureOfConnector("x", unanswered)).toEqual({
      ok: false,
      ...unanswered,
    });
    expect(sharingFailureOfConnector("x", windowLogin)).toEqual({
      ok: false,
      ...windowLogin,
    });
  });
});

describe("a failed connector call as the outcome the share panel words", () => {
  it("gives a failure of the account's sign-in its reason", () => {
    expect(
      sharingOutcomeOfConnector("Could not invite", fromConnector(401, "Invalid token")),
    ).toMatchObject({ status: 502, body: { reason: "SIGN_IN_EXPIRED" } });
  });

  it("leaves any other failure the connector's own answer", () => {
    const refused = fromConnector(403, {
      code: "email_not_verified",
      message: "Verify.",
    });
    const failed = fromConnector(500, "boom");

    expect(sharingOutcomeOfConnector("Could not invite", refused)).toBe(refused);
    expect(sharingOutcomeOfConnector("Could not invite", failed)).toBe(failed);
  });
});
