import { describe, expect, it } from "vitest";
import { TextResponseBody } from "../result";
import type { RequestOutcome } from "../result";
import { planSwitchRefusalReasonOf } from "./plan";

function fromConnector(status: number, detail: unknown): RequestOutcome {
  return { status, body: { detail } as never, answeredBy: "upstream" };
}

describe("planSwitchRefusalReasonOf", () => {
  it("reads a waitlisted account's refusal by the connector's own sentence", () => {
    expect(
      planSwitchRefusalReasonOf(
        fromConnector(403, {
          code: "waitlisted",
          message: "You're on the waitlist. We'll email you when a spot opens.",
        }),
      ),
    ).toBe("You're on the waitlist. We'll email you when a spot opens.");
    expect(
      planSwitchRefusalReasonOf(fromConnector(403, { code: "waitlisted" })),
    ).toBe("This account is on the waitlist.");
  });

  it("reads a 403 with a sentence for a detail as the reason", () => {
    expect(
      planSwitchRefusalReasonOf(
        fromConnector(403, "The 'ally' plan requires partner access"),
      ),
    ).toBe("The 'ally' plan requires partner access");
  });

  it.each([
    {
      name: "a refusal for an unverified address",
      outcome: fromConnector(403, {
        code: "email_not_verified",
        message: "This action requires a verified email address",
        email: "alice@example.com",
      }),
    },
    {
      name: "a refusal for a quota",
      outcome: fromConnector(403, {
        code: "quota_exceeded",
        message: "Over the limit.",
        limit: 2,
        current: 2,
      }),
    },
    {
      name: "a refusal with a code this build does not know",
      outcome: fromConnector(403, {
        code: "account_suspended",
        message: "This account is suspended.",
      }),
    },
    { name: "a 403 with an empty detail", outcome: fromConnector(403, "") },
    {
      name: "a 403 that is not JSON",
      outcome: {
        status: 403,
        body: new TextResponseBody("Forbidden"),
        answeredBy: "upstream",
      } satisfies RequestOutcome,
    },
    {
      name: "a 403 with no body",
      outcome: {
        status: 403,
        body: null,
        answeredBy: "upstream",
      } satisfies RequestOutcome,
    },
    {
      name: "a sentence on any other status",
      outcome: fromConnector(400, "Plan 'guest' cannot be selected"),
    },
    {
      name: "the session refused",
      outcome: fromConnector(401, "Invalid token"),
    },
    {
      name: "the local backend's own refusal",
      outcome: {
        status: 403,
        body: {
          error: "Only Imbue Studio's own page may send this request",
          code: "REFUSED",
        },
        answeredBy: "backend",
      } satisfies RequestOutcome,
    },
    {
      name: "a refusal nothing marked as the connector's",
      outcome: {
        status: 403,
        body: { detail: "The 'ally' plan requires partner access" },
      } satisfies RequestOutcome,
    },
    {
      name: "no response",
      outcome: {
        status: 0,
        body: null,
        answeredBy: "nobody",
      } satisfies RequestOutcome,
    },
  ])("reads $name as stating no reason", ({ outcome }) => {
    expect(planSwitchRefusalReasonOf(outcome)).toBeNull();
  });
});
