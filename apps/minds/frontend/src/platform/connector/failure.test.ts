import { describe, expect, it } from "vitest";
import { TextResponseBody } from "../result";
import type { RequestOutcome } from "../result";
import { connectorFailureOf, connectorReadFailureKindOf } from "./failure";

function fromConnector(status: number, detail: unknown): RequestOutcome {
  return { status, body: { detail } as never, answeredBy: "upstream" };
}

/** A refusal of the local backend's own; `detail` is what failed, verbatim,
 * which the backend sends beside its sentence for some refusals. */
function fromBackend(
  status: number,
  code: string,
  detail?: string,
): RequestOutcome {
  return {
    status,
    body: {
      error: "A sentence.",
      code,
      ...(detail === undefined ? {} : { detail }),
    },
    answeredBy: "backend",
  };
}

describe("connectorFailureOf", () => {
  it("reads a structured detail's code, message and other fields", () => {
    const failure = connectorFailureOf(
      fromConnector(403, {
        code: "quota_exceeded",
        message: "Over the limit.",
        limit: 2,
        current: 2,
      }),
    );

    expect(failure).toEqual({
      code: "quota_exceeded",
      message: "Over the limit.",
      fields: { limit: 2, current: 2 },
    });
  });

  it("reads a sentence detail as the message, with no code", () => {
    expect(connectorFailureOf(fromConnector(401, "Invalid token"))).toEqual({
      code: null,
      message: "Invalid token",
      fields: {},
    });
  });

  it("reads the local backend's own refusal by its code and sentence", () => {
    expect(connectorFailureOf(fromBackend(503, "NOT_CONFIGURED"))).toEqual({
      code: "NOT_CONFIGURED",
      message: "A sentence.",
      fields: {},
    });
  });

  it("reads the local backend's code and sentence when a detail rides beside them", () => {
    expect(
      connectorFailureOf(
        fromBackend(
          409,
          "SESSION_UNAVAILABLE",
          "could not refresh the session for account user-1: exit 1",
        ),
      ),
    ).toEqual({
      code: "SESSION_UNAVAILABLE",
      message: "A sentence.",
      fields: {},
    });
  });

  it("reads a text body as the message, and no body as nothing", () => {
    expect(
      connectorFailureOf({
        status: 502,
        body: new TextResponseBody("Bad Gateway"),
        answeredBy: "upstream",
      }).message,
    ).toBe("Bad Gateway");
    expect(
      connectorFailureOf({ status: 0, body: null, answeredBy: "nobody" }),
    ).toEqual({
      code: null,
      message: "",
      fields: {},
    });
  });
});

describe("connectorReadFailureKindOf", () => {
  it.each([
    [
      "an app the connector calls too old",
      fromConnector(426, { code: "client_too_old", message: "Update." }),
      "CLIENT_TOO_OLD",
    ],
    [
      "a too-old refusal with no structured detail",
      fromConnector(426, "Upgrade Required"),
      "CLIENT_TOO_OLD",
    ],
    [
      "an unverified email",
      fromConnector(403, { code: "email_not_verified", message: "Verify." }),
      "EMAIL_NOT_VERIFIED",
    ],
    [
      "a token the connector refuses",
      fromConnector(401, "Invalid token"),
      "SESSION_REJECTED",
    ],
    [
      "a 403 with no stated reason",
      fromConnector(403, "Forbidden"),
      "SESSION_REJECTED",
    ],
    [
      "a quota refusal",
      fromConnector(403, { code: "quota_exceeded", message: "Over." }),
      "FAILED",
    ],
    [
      "a suspended account",
      fromConnector(403, { code: "account_suspended", message: "Suspended." }),
      "FAILED",
    ],
    [
      "a deleted account",
      fromConnector(403, { code: "account_deleted", message: "Deleted." }),
      "FAILED",
    ],
    [
      "an unreachable sign-in service",
      fromConnector(503, {
        code: "auth_upstream_unavailable",
        message: "Retry.",
      }),
      "FAILED",
    ],
    [
      "a server error",
      fromConnector(500, { code: "internal_error", message: "Oops." }),
      "FAILED",
    ],
    [
      "an install with no connector",
      fromBackend(503, "NOT_CONFIGURED"),
      "NOT_CONFIGURED",
    ],
    [
      "an account not signed in here",
      fromBackend(404, "UNKNOWN_ACCOUNT"),
      "NOT_SIGNED_IN",
    ],
    [
      "a token that could not be read",
      fromBackend(409, "SESSION_UNAVAILABLE"),
      "NOT_SIGNED_IN",
    ],
    [
      "a token that could not be refreshed, with what failed beside the sentence",
      fromBackend(
        409,
        "SESSION_UNAVAILABLE",
        "could not refresh the session for account user-1: exit 1",
      ),
      "NOT_SIGNED_IN",
    ],
    [
      "a token whose refresh the connector refused",
      fromBackend(
        409,
        "SESSION_REJECTED",
        "Imbue Cloud refused to refresh the session for account user-1",
      ),
      "SESSION_REJECTED",
    ],
    [
      "a connector that could not be reached",
      fromBackend(502, "UPSTREAM_UNREACHABLE", "ConnectError"),
      "FAILED",
    ],
    [
      "no response at all",
      { status: 0, body: null, answeredBy: "nobody" } as RequestOutcome,
      "FAILED",
    ],
  ])("sorts %s", (_name, outcome, expected) => {
    expect(connectorReadFailureKindOf(outcome)).toBe(expected);
  });

  it("does not take the local backend's own 401 for a refused account session", () => {
    expect(
      connectorReadFailureKindOf(fromBackend(401, "NOT_AUTHENTICATED")),
    ).toBe("FAILED");
  });
});
