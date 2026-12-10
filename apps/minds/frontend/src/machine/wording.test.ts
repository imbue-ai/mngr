import { describe, expect, it } from "vitest";
import type { RequestOutcome } from "../models/errors";
import { TextResponseBody } from "../models/errors";
import { wordsOfDoorwayType } from "../platform/machine/doorwaySource.testing";
import { DEFAULT_ACCOUNT } from "./accounts";
import {
  APPROVE_REQUEST,
  DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE,
  LOAD_PERMISSIONS,
  RESOLVE_REQUEST,
  SAVE_CHANGE,
  SET_OWN_PERMISSION,
  SHARE_PATH,
  STOP_SHARING_PATH,
  WITHDRAW_ROUTE_AGREEMENT,
  accountNameMissingSentence,
  agentNotToldNotice,
  alreadyResolvedNotice,
  approvalGrantAction,
  approvalRouteAction,
  approvalSignInAction,
  computerRequestDeniedMessage,
  computerRequestSentence,
  connectionSetupAction,
  customServiceCredentialsRejectedSentence,
  customServiceDeniedCannotSetUpMessage,
  customServiceDeniedMessage,
  customServiceDeniedNeedsBrowserSignInMessage,
  customServiceGrantAction,
  customServiceGrantedMessage,
  customServiceRefusedSignInMessage,
  customServiceSignInAction,
  deniedElsewhereGrantedHereNotice,
  disconnectAction,
  gatewayNotRunningNotice,
  grantWithVerdictAction,
  incompleteCredentialsSentence,
  isChangeUnconfirmedCode,
  isScopesNotGrantedFailure,
  latchkeyDetailOf,
  loginMismatchReason,
  machineFailure,
  otherComputerRequestSentence,
  predefinedDeniedCannotSetUpMessage,
  predefinedDeniedMessage,
  predefinedDeniedNeedsBrowserSignInMessage,
  limitedGrantLabel,
  limitedGrantNote,
  predefinedGrantedMessage,
  removeRegistrationAction,
  requestAnsweredMessage,
  resolutionNotice,
  resolutionNoticeFrom,
  revokeAllAction,
  signInAction,
  storeCredentialsAction,
  takingAwayAction,
  typedCredentialsRejectedSentence,
  withGrantOnThisComputer,
} from "./wording";

const BASE_API_URL = "https://api.example.com/";

const UNTICKED_CONSENT_DETAIL =
  "Error: Slack login did not grant all the permissions it asked for. Not granted: channels:read. " +
  "Run the login again and allow every permission it requests.";

function refusal(code: string, status = 409, detail: string | null = null): RequestOutcome {
  return { status, body: { code, error: `A plain sentence about ${code}.`, detail }, answeredBy: "upstream" };
}

describe("a refusal with a code", () => {
  it("reads as our sentence for the code, with the refusal's own behind See details", () => {
    const failure = machineFailure(SAVE_CHANGE, refusal("ACCOUNT_NOT_STORED"));

    expect(failure).toEqual({
      error: {
        message: "That account isn't connected to this workspace any more. Connect it again first.",
        details: 'HTTP 409\nA plain sentence about ACCOUNT_NOT_STORED.\n{"code":"ACCOUNT_NOT_STORED","detail":null}',
      },
      remedy: null,
      isReportable: false,
      code: "ACCOUNT_NOT_STORED",
    });
  });

  it("reads as the action's own sentence where the action has one for the code", () => {
    const unreachable: RequestOutcome = {
      status: 502,
      body: { error: "Couldn't reach this workspace's machine.", code: "UPSTREAM_UNREACHABLE" },
      answeredBy: "backend",
    };

    expect(machineFailure(LOAD_PERMISSIONS, unreachable).error.message).toBe(
      "Imbue Studio couldn't get this workspace's permissions from its machine. Try again in a moment.",
    );
    expect(machineFailure(SAVE_CHANGE, unreachable).error.message).toBe(
      "Imbue Studio couldn't apply that change to the workspace. Try again.",
    );
    expect(machineFailure(STOP_SHARING_PATH, unreachable).error.message).toBe(
      "Couldn't reach this workspace's machine. Make sure it's running, then try again.",
    );
  });

  it("reads as the general sentence of the action for a code this build does not know", () => {
    const failure = machineFailure(revokeAllAction("Slack"), refusal("SOMETHING_NEW", 418));

    expect(failure.error.message).toBe("Imbue Studio couldn't turn off Slack. Try again. If this persists, report a bug.");
    expect(failure.error.details).toContain("A plain sentence about SOMETHING_NEW.");
    expect(failure.isReportable).toBe(true);
    expect(failure.code).toBe("SOMETHING_NEW");
  });

  it.each(["constructor", "__proto__", "toString"])(
    "reads a code that names what every object inherits (%s) as one this build does not know",
    (code) => {
      const failure = machineFailure(SET_OWN_PERMISSION, refusal(code));

      expect(failure.error.message).toBe(SET_OWN_PERMISSION.generalSentence);
      expect(failure.remedy).toBeNull();
      expect(failure.isReportable).toBe(true);
    },
  );

  it("offers the update for a policy a newer app wrote, and the restart for a lapsed login", () => {
    const newer = machineFailure(SAVE_CHANGE, refusal("POLICY_FORMAT_NEWER"));
    const lapsed = machineFailure(SAVE_CHANGE, {
      status: 401,
      body: { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
      answeredBy: "backend",
    });

    expect(newer.remedy).toBe("UPDATE_APP");
    expect(newer.error.message).toBe(
      "This workspace's machine was set up by a newer Imbue Studio. Update Imbue Studio to manage its permissions here.",
    );
    expect(lapsed.remedy).toBe("RESTART_APP");
    expect(lapsed.error.message).toBe("Imbue Studio needs to restart to reconnect this window.");
  });

  it("offers to ask the agent for a grant the policy no longer defines", () => {
    const failure = machineFailure(SET_OWN_PERMISSION, refusal("NOT_FOUND", 404, "its definition is gone"));

    expect(failure.error.message).toBe("Imbue Studio no longer knows what this permission covers.");
    expect(failure.remedy).toBe("ASK_AGENT");
    expect(latchkeyDetailOf(refusal("NOT_FOUND", 404, "its definition is gone"))).toBe("its definition is gone");
  });

  it("says a route through this computer can no longer be set", () => {
    expect(machineFailure(SAVE_CHANGE, refusal("INVALID_ROUTE", 422)).error.message).toBe(
      "This workspace can't send its requests through this computer any more.",
    );
    expect(machineFailure(approvalRouteAction("Slack"), refusal("INVALID_ROUTE", 422)).error.message).toBe(
      'This workspace can\'t send its requests through this computer any more. Turn off "Proxy through my desktop" ' +
        "and approve again.",
    );
  });
});

describe("a workspace whose machine the app has not located", () => {
  const notLocated: RequestOutcome = {
    status: 404,
    body: { error: "This app has not located the machine this workspace runs on.", code: "WORKSPACE_NOT_LOCATED" },
    answeredBy: "backend",
  };
  const CHANGE_NOT_SAVED =
    "Imbue Studio hasn't located the machine this workspace runs on yet, so the change wasn't saved. " +
    "Try again in a moment.";
  const APPROVE_AGAIN =
    "Imbue Studio is still finding the machine this workspace runs on. *Wait a moment, then approve again.*";

  it("says the permissions can't be loaded right now for a read", () => {
    expect(machineFailure(LOAD_PERMISSIONS, notLocated)).toEqual({
      error: {
        message: "Permissions can't be loaded right now. Try again in a moment.",
        details:
          'HTTP 404\nThis app has not located the machine this workspace runs on.\n{"code":"WORKSPACE_NOT_LOCATED"}',
      },
      remedy: null,
      isReportable: false,
      code: "WORKSPACE_NOT_LOCATED",
    });
  });

  it.each([
    ["a switch of the tab", SAVE_CHANGE],
    ["a grant for this computer's own feature", SET_OWN_PERMISSION],
    ["turning a service off", revokeAllAction("Slack")],
    ["disconnecting an account", disconnectAction("me@example.com", "Slack")],
    ["stopping the sharing of a folder", STOP_SHARING_PATH],
    ["a browser sign-in from Add connection", signInAction("Slack", "")],
    ["typed credentials from Add connection", storeCredentialsAction("AWS")],
  ])("says the change wasn't saved for %s", (_what, action) => {
    const failure = machineFailure(action, notLocated);

    expect(failure.error.message).toBe(CHANGE_NOT_SAVED);
    expect(failure.isReportable).toBe(false);
  });

  it("says the folder wasn't shared for sharing one", () => {
    expect(machineFailure(SHARE_PATH, notLocated).error.message).toBe(
      "Imbue Studio hasn't located the machine this workspace runs on yet, so the folder wasn't shared. " +
        "Try again in a moment.",
    );
  });

  it.each([
    ["a step nothing on screen caused to fail", APPROVE_REQUEST],
    ["its sign-in", approvalSignInAction("Slack", "")],
    ["its grant", approvalGrantAction("Slack")],
    ["its grant on a machine that keeps its requests", grantWithVerdictAction(approvalGrantAction("Slack"))],
    ["its route", approvalRouteAction("Slack")],
    ["registering a custom service", connectionSetupAction("api.example.com")],
    ["a custom service's sign-in", customServiceSignInAction("api.example.com")],
    ["a custom service's grant", customServiceGrantAction("api.example.com")],
  ])("says to wait and approve again for an approval: %s", (_what, action) => {
    const failure = machineFailure(action, notLocated);

    expect(failure.error.message).toBe(APPROVE_AGAIN);
    expect(failure.isReportable).toBe(false);
  });
});

describe("a store that cannot be used", () => {
  const unavailable = refusal("STORE_UNAVAILABLE", 503);

  it("reads as connections that can't be read for a read", () => {
    const failure = machineFailure(LOAD_PERMISSIONS, unavailable);

    expect(failure.error.message).toBe(
      "Imbue Studio can't read this workspace's connections right now. Try again in a moment.",
    );
    expect(failure.remedy).toBeNull();
  });

  it.each([
    [SAVE_CHANGE, "Imbue Studio couldn't save that change. Try again. If this persists, report a bug."],
    [SET_OWN_PERMISSION, "Imbue Studio couldn't save that change. Try again. If this persists, report a bug."],
    [SHARE_PATH, "Imbue Studio couldn't share that folder. Try again. If this persists, report a bug."],
    [approvalGrantAction("Slack"), "Imbue Studio couldn't save this permission just now. *Try approving again in a moment.*"],
    [
      grantWithVerdictAction(approvalGrantAction("Slack")),
      "Imbue Studio couldn't save this permission just now. *Try approving again in a moment.*",
    ],
    [
      approvalRouteAction("Slack"),
      "Imbue Studio couldn't send Slack's requests through this computer, so nothing was approved yet. Try again, " +
        'or turn off "Proxy through my desktop" and approve without it.',
    ],
    [
      customServiceGrantAction("api.example.com"),
      "Imbue Studio couldn't save the permission for api.example.com just now. *Try approving again in a moment.*",
    ],
  ])("reads as the write's own sentence for a write it refused", (action, sentence) => {
    const failure = machineFailure(action, unavailable);

    expect(failure.error.message).toBe(sentence);
    expect(failure.error.message).not.toContain("can't read");
    expect(failure.isReportable).toBe(true);
  });
});

describe("this computer's permission service not running", () => {
  const notRunning = refusal("PERMISSION_SERVICE_NOT_RUNNING", 503, "LatchkeyGatewayClient is not initialized yet.");

  it.each([SAVE_CHANGE, SHARE_PATH, STOP_SHARING_PATH, approvalGrantAction("Slack"), customServiceGrantAction("x.dev")])(
    "says a change couldn't be saved, and offers the restart",
    (action) => {
      const failure = machineFailure(action, notRunning);

      expect(failure.error.message).toBe(
        "Imbue Studio's permission service isn't running, so this couldn't be saved. *Restart Imbue Studio and try " +
          "again.* If this persists, report a bug.",
      );
      expect(failure.remedy).toBe("RESTART_APP");
      expect(failure.isReportable).toBe(true);
    },
  );

  it("says the permissions can't be shown for a read, and offers the restart", () => {
    const failure = machineFailure(LOAD_PERMISSIONS, notRunning);

    expect(failure.error.message).toBe(
      "Imbue Studio's permission service isn't running, so this workspace's permissions can't be shown. " +
        "*Restart Imbue Studio and try again.* If this persists, report a bug.",
    );
    expect(failure.remedy).toBe("RESTART_APP");
    expect(failure.error.details).toContain("LatchkeyGatewayClient is not initialized yet.");
  });
});

describe("a refusal with no code", () => {
  it("keeps the sentence the backend worded its own failure with, its detail behind See details, and its remedy", () => {
    const failure = machineFailure(SAVE_CHANGE, {
      status: 502,
      body: {
        error: "Imbue Studio is still locating the machine this workspace runs on. Try again in a moment.",
        detail: "provider not loaded",
      },
      answeredBy: "backend",
    });
    const newer = machineFailure(LOAD_PERMISSIONS, {
      status: 502,
      body: { error: "This workspace's machine was set up by a newer Imbue Studio.", remedy: "UPDATE_APP" },
    });

    expect(failure).toEqual({
      error: {
        message: "Imbue Studio is still locating the machine this workspace runs on. Try again in a moment.",
        details: "HTTP 502\nprovider not loaded",
      },
      remedy: null,
      isReportable: true,
      code: null,
    });
    expect(newer.error.message).toBe("This workspace's machine was set up by a newer Imbue Studio.");
    expect(newer.remedy).toBe("UPDATE_APP");
    expect(newer.isReportable).toBe(false);
  });

  it("reads as the general sentence when something other than the backend answered it", () => {
    const forwarded = machineFailure(SAVE_CHANGE, {
      status: 500,
      body: { error: "TypeError: cannot read properties of undefined" },
      answeredBy: "upstream",
    });
    const text = machineFailure(SAVE_CHANGE, {
      status: 500,
      body: new TextResponseBody("Internal Server Error"),
      answeredBy: "backend",
    });

    expect(forwarded.error.message).toBe("Imbue Studio couldn't save that change. Try again. If this persists, report a bug.");
    expect(forwarded.error.details).toContain("TypeError");
    expect(text.error).toEqual({
      message: "Imbue Studio couldn't save that change. Try again. If this persists, report a bug.",
      details: "HTTP 500\nInternal Server Error",
    });
  });
});

describe("a request nobody answered", () => {
  it("says the app did not respond, and asks for no bug report", () => {
    const failure = machineFailure(disconnectAction("me@example.com", "Slack"), { status: 0, body: null });

    expect(failure).toEqual({
      error: { message: "Imbue Studio didn't respond. Try again in a moment.", details: "No response." },
      remedy: null,
      isReportable: false,
      code: null,
    });
  });

  it("says to approve again for a step of an approval", () => {
    expect(machineFailure(APPROVE_REQUEST, { status: 0, body: null }).error.message).toBe(
      "Imbue Studio didn't respond just now. Approve again in a moment.",
    );
    expect(machineFailure(approvalGrantAction("Slack"), { status: 0, body: null }).error.message).toBe(
      "Imbue Studio didn't respond just now. Approve again in a moment.",
    );
  });
});

describe("taking back this computer's agreement to send a service's requests out", () => {
  it("says the route was saved however the withdrawal failed, and never that the change was not", () => {
    const sentence = WITHDRAW_ROUTE_AGREEMENT.generalSentence;
    expect(sentence).toContain("The route was saved");
    const outcomes: RequestOutcome[] = [
      { status: 0, body: null },
      refusal("PERMISSION_SERVICE_NOT_RUNNING", 503),
      refusal("UPSTREAM_UNREACHABLE", 502),
      refusal("UPSTREAM_TIMEOUT", 504),
      refusal("WORKSPACE_NOT_LOCATED", 404),
      refusal("INTERNAL_ERROR", 500),
    ];
    for (const outcome of outcomes) {
      expect(machineFailure(WITHDRAW_ROUTE_AGREEMENT, outcome).error.message).toBe(sentence);
    }
    // The fix the code names is still offered.
    expect(machineFailure(WITHDRAW_ROUTE_AGREEMENT, refusal("PERMISSION_SERVICE_NOT_RUNNING", 503)).remedy).toBe(
      "RESTART_APP",
    );
  });
});

describe("connecting a service", () => {
  it("words a sign-in that failed, and one left with access unticked", () => {
    const failed = refusal("SIGN_IN_FAILED", 422, "The browser was closed.");
    const unticked = "slack login did not grant all the permissions it asked for. Not granted: chat:write";

    expect(machineFailure(signInAction("Slack", latchkeyDetailOf(failed)), failed).error.message).toBe(
      "Imbue Studio couldn't finish signing in to Slack.",
    );
    expect(machineFailure(signInAction("Slack", unticked), refusal("SIGN_IN_FAILED", 422, unticked)).error.message).toBe(
      "Slack wasn't given all the access this needs.",
    );
  });

  it("words a sign-in that finished without it being known which account it stored", () => {
    const unknown = refusal("SIGN_IN_ACCOUNT_UNKNOWN", 422);
    const fromTheTab = machineFailure(signInAction("Slack", latchkeyDetailOf(unknown)), unknown);
    const inAnApproval = machineFailure(approvalSignInAction("Slack", latchkeyDetailOf(unknown)), unknown);

    expect(fromTheTab.error.message).toBe(
      "Could not tell which Slack account was signed in, so no account was added. Try again and sign in to the " +
        "account you want to add.",
    );
    expect(inAnApproval.error.message).toBe(
      "Could not tell which Slack account was signed in, so the permission was not granted. *Try approving again " +
        "and picking the account explicitly.*",
    );
    expect([fromTheTab.isReportable, inAnApproval.isReportable]).toEqual([false, false]);
  });

  it("words typed credentials the machine would not store, and ones the service did not accept", () => {
    const refused = machineFailure(storeCredentialsAction("AWS"), refusal("CREDENTIALS_REFUSED", 422, "bad key id"));
    const unusable = machineFailure(storeCredentialsAction("AWS"), refusal("CREDENTIALS_UNUSABLE", 422));

    expect(refused.error.message).toBe("Imbue Studio couldn't store those AWS credentials. Check them and try again.");
    expect(refused.error.details).toContain("bad key id");
    expect(refused.isReportable).toBe(false);
    expect(unusable.error.message).toBe(
      "AWS did not accept those credentials. They may be mistyped or no longer valid (revoked, rotated or expired), " +
        "or Imbue Studio could not reach AWS to check them. Correct them if needed and try again.",
    );
  });

  it("asks for a name for a further account of a service", () => {
    expect(accountNameMissingSentence("Slack")).toBe("Enter a name for the new Slack account.");
  });

  it("words the same refusals for the credential form of a request", () => {
    expect(typedCredentialsRejectedSentence("AWS", "CREDENTIALS_REFUSED")).toBe(
      "Imbue Studio couldn't store those AWS credentials. *Check them and approve again.*",
    );
    expect(typedCredentialsRejectedSentence("AWS", "CREDENTIALS_UNUSABLE")).toBe(
      "AWS did not accept those credentials. They may be mistyped or no longer valid (revoked, rotated or expired), " +
        "or Imbue Studio could not reach AWS to check them. Correct them if needed and approve again.",
    );
    expect(typedCredentialsRejectedSentence("AWS", "INTERNAL_ERROR")).toBeNull();
    expect(incompleteCredentialsSentence("AWS", ["Access key id", "Secret access key"])).toBe(
      "The AWS credentials are incomplete: no value was supplied for: Access key id, Secret access key. " +
        "Fill them in and approve again.",
    );
  });

  it("words them apart for the credential form of a custom service's request too", () => {
    expect(customServiceCredentialsRejectedSentence("api.example.com", "CREDENTIALS_REFUSED")).toBe(
      "Imbue Studio couldn't store those credentials for api.example.com. *Check them and approve again.*",
    );
    // Credentials that failed their check were stored, so nothing says they were not.
    expect(customServiceCredentialsRejectedSentence("api.example.com", "CREDENTIALS_UNUSABLE")).toBe(
      "api.example.com did not accept those credentials. They may be mistyped or no longer valid (revoked, rotated " +
        "or expired), or Imbue Studio could not reach api.example.com to check them. Correct them if needed and " +
        "approve again.",
    );
    expect(customServiceCredentialsRejectedSentence("api.example.com", "INTERNAL_ERROR")).toBeNull();
    expect(customServiceCredentialsRejectedSentence("api.example.com", null)).toBeNull();
  });
});

describe("what the dialog says of a sign-in that failed during an approval", () => {
  it("recognises a consent screen left with some of the asked-for access unticked", () => {
    expect(isScopesNotGrantedFailure(UNTICKED_CONSENT_DETAIL)).toBe(true);
    expect(isScopesNotGrantedFailure("user cancelled")).toBe(false);
  });

  it("names the unticked consent rather than a failed sign-in", () => {
    expect(approvalSignInAction("Slack", UNTICKED_CONSENT_DETAIL).sentenceByCode?.SIGN_IN_FAILED).toBe(
      "Slack wasn't given all the access this needs. Approve again and allow everything on Slack's sign-in page.",
    );
  });

  it("says a sign-in that did not finish granted nothing, and can be tried again", () => {
    expect(approvalSignInAction("Slack", "user cancelled").sentenceByCode?.SIGN_IN_FAILED).toBe(
      "Signing in to Slack didn't finish, so nothing was granted. *Try approving again* -- a sign-in window will open.",
    );
  });

  it.each(["BUNDLE_UNREADABLE", "UPSTREAM_UNREACHABLE", "UPSTREAM_TIMEOUT"])(
    "says the request is still waiting when the machine would not take the sign-in (%s)",
    (code) => {
      expect(approvalSignInAction("Slack", "").sentenceByCode?.[code]).toBe(
        "Imbue Studio couldn't apply this permission to the workspace, so the agent can't use Slack yet. The " +
          "request is still waiting -- try approving again.",
      );
    },
  );
});

describe("why a sign-in was refused", () => {
  it("names the endpoints the server publishes", () => {
    const reason = loginMismatchReason(
      "https://mcp.example.com/mcp",
      "example.com",
      [
        {
          issuer: "https://auth.example.com",
          authorization_endpoint: "https://auth.example.com/authorize",
          token_endpoint: "https://auth.example.com/token",
          registration_endpoint: null,
        },
        {
          issuer: "https://login.example.org/tenant",
          authorization_endpoint: "https://login.example.org/tenant/authorize",
          token_endpoint: "https://login.example.org/tenant/token",
          registration_endpoint: "https://login.example.org/tenant/register",
        },
      ],
      "",
    );
    const message = customServiceRefusedSignInMessage("https://mcp.example.com/", reason);

    expect(reason).toBe(
      "https://mcp.example.com/mcp publishes different OAuth endpoints than the request names. Published:\n" +
        "https://auth.example.com: authorization endpoint https://auth.example.com/authorize, " +
        "token endpoint https://auth.example.com/token, registration endpoint none published\n" +
        "https://login.example.org/tenant: authorization endpoint https://login.example.org/tenant/authorize, " +
        "token endpoint https://login.example.org/tenant/token, " +
        "registration endpoint https://login.example.org/tenant/register",
    );
    expect(message).toContain("could not be trusted");
    expect(message).toContain(reason);
  });

  it("says its endpoints have to stay with the domain for a server that publishes none", () => {
    const reason = loginMismatchReason(
      "https://mcp.example.com/mcp",
      "example.com",
      [],
      "token_endpoint is on another domain.",
    );
    const message = customServiceRefusedSignInMessage("https://mcp.example.com/", reason);

    expect(reason).toBe(
      "https://mcp.example.com/mcp publishes no OAuth metadata to check the sign-in against, so its endpoints " +
        "have to stay with example.com: token_endpoint is on another domain.",
    );
    expect(message).toContain("could not be trusted");
    expect(message).toContain(reason);
  });
});

describe("this computer's gateway not running", () => {
  const GENERAL = gatewayNotRunningNotice("A_WORD_OF_A_LATER_DOORWAY");

  it("says so, why, and to restart the app", () => {
    const notice = gatewayNotRunningNotice("LISTEN_FAILED");

    expect(notice.error.message).toBe(
      "This computer's gateway isn't running, so this workspace's agents can't use their permissions. " +
        "It couldn't open the port agents reach it on. *Restart Imbue Studio.* If this persists, report a bug.",
    );
    expect(notice.error.details).toBe("Agent listener not serving: LISTEN_FAILED");
    expect(notice.remedy).toBe("RESTART_APP");
  });

  it("has a sentence of its own for each reason the doorway names", () => {
    const reasons = [
      ...wordsOfDoorwayType("gateway.ts", "GatewayFailureReason"),
      ...wordsOfDoorwayType("status.ts", "AgentListenerReason"),
    ];
    const messages = reasons.map((reason) => gatewayNotRunningNotice(reason).error.message);

    expect(reasons).toEqual(expect.arrayContaining(["INVALID_KEY", "LISTEN_FAILED"]));
    expect(new Set(messages).size).toBe(reasons.length);
    expect(messages).not.toContain(GENERAL.error.message);
  });

  it("reads as the general sentence for a reason this build does not know, and for none", () => {
    expect(GENERAL.error.message).toBe(
      "This computer's gateway isn't running, so this workspace's agents can't use their permissions. " +
        "Imbue Studio can't tell why. *Restart Imbue Studio.* If this persists, report a bug.",
    );
    expect(GENERAL.error.details).toBe("Agent listener not serving: A_WORD_OF_A_LATER_DOORWAY");
    expect(GENERAL.remedy).toBe("RESTART_APP");
    expect(gatewayNotRunningNotice(null).error).toEqual({ message: GENERAL.error.message, details: "" });
  });

  it.each(["constructor", "__proto__"])("reads as the general sentence for the reason %s", (reason) => {
    expect(gatewayNotRunningNotice(reason).error.message).toBe(GENERAL.error.message);
  });
});

describe("a verdict a machine records with its grant", () => {
  const action = grantWithVerdictAction(approvalGrantAction("Slack"));

  it("words a grant the machine could not take as the grant is worded", () => {
    expect(machineFailure(action, refusal("UPSTREAM_UNREACHABLE", 502)).error.message).toBe(
      "Imbue Studio couldn't apply this permission to the workspace, so the agent can't use Slack yet. " +
        "The request is still waiting -- try approving again.",
    );
    expect(machineFailure(action, refusal("SOMETHING_NEW", 500)).error.message).toBe(
      "Imbue Studio couldn't save this permission just now. *Try approving again in a moment.*",
    );
  });

  it("says a request that already has a verdict was answered, with no bug report to file", () => {
    for (const code of ["UNKNOWN_REQUEST", "REQUEST_RESOLVED"]) {
      const failure = machineFailure(action, refusal(code));
      expect(failure.error.message).toBe("This request was already answered.");
      expect(failure.isReportable).toBe(false);
      expect(machineFailure(RESOLVE_REQUEST, refusal(code)).error.message).toBe("This request was already answered.");
    }
  });

  it("says to turn the proxy off when the machine cannot take the route", () => {
    expect(machineFailure(action, refusal("INVALID_ROUTE", 422)).error.message).toBe(
      'This workspace can\'t send its requests through this computer any more. Turn off "Proxy through my desktop" ' +
        "and approve again.",
    );
  });
});

describe("what is said once a request's dialog has closed", () => {
  it("names the verdict another client gave first", () => {
    expect(alreadyResolvedNotice("GRANTED")).toEqual({
      title: "Already answered",
      message: "This request was already approved from another window or device, so your answer changed nothing.",
    });
    expect(alreadyResolvedNotice("DENIED").message).toBe(
      "This request was already denied from another window or device, so your answer changed nothing.",
    );
  });

  it.each(["file-sharing", "remote-execution", "workspace"])(
    "says a %s permission this computer turned on stands after a denial given elsewhere, and where to turn it off",
    (kind) => {
      expect(deniedElsewhereGrantedHereNotice(kind)).toEqual({
        title: "Already denied elsewhere",
        message:
          "This request was already denied from another window or device. Your approval still turned the permission " +
          "on for this computer. You can turn it off in the workspace's Permissions.",
      });
    },
  );

  it("sends nobody to the workspace's Permissions for a permission it has no switch for", () => {
    expect(deniedElsewhereGrantedHereNotice("accounts").message).toBe(
      "This request was already denied from another window or device. Your approval still turned the permission " +
        "on for this computer.",
    );
    expect(withGrantOnThisComputer({ message: "This request was already answered.", details: "404" }, "accounts")).toEqual({
      message: "This request was already answered. The permission is already on for this computer.",
      details: "404",
    });
  });

  it("says an account the approval connected stays after a denial given elsewhere, and where to disconnect it", () => {
    expect(DENIED_ELSEWHERE_ACCOUNT_CONNECTED_NOTICE).toEqual({
      title: "Already denied elsewhere",
      message:
        "This request was already denied from another window or device, so nothing was granted. The account you " +
        "connected stays connected to this workspace. You can disconnect it in the workspace's Permissions.",
    });
  });

  it("adds to a verdict that was not recorded that this computer's permission is on, and where to turn it off", () => {
    expect(withGrantOnThisComputer({ message: "This request was already answered.", details: "404" }, "workspace")).toEqual({
      message:
        "This request was already answered. The permission is already on for this computer. You can turn it off " +
        "in the workspace's Permissions.",
      details: "404",
    });
  });

  it("says the answer was saved and the workspace was not reached to tell the agent", () => {
    expect(agentNotToldNotice("GRANTED", "NOT_REACHED")).toEqual({
      title: "Couldn't tell the agent",
      message:
        "Your approval was saved, but Imbue Studio couldn't reach the workspace to tell the agent. The request's " +
        "card in the chat shows your answer once the workspace is open. If the agent is still waiting, tell it yourself.",
    });
    expect(agentNotToldNotice("DENIED", "NOT_REACHED").message).toContain("Your denial was saved");
  });

  it("says the chat is gone, and promises no card in it, when the workspace has no such chat", () => {
    expect(agentNotToldNotice("GRANTED", "CHAT_NOT_FOUND")).toEqual({
      title: "Couldn't tell the agent",
      message: "Your approval was saved. The chat that asked for it no longer exists, so there was no agent to tell.",
    });
    expect(agentNotToldNotice("DENIED", "CHAT_NOT_FOUND").message).toContain("Your denial was saved");
  });

  it("blames nothing in particular when the workspace answered and did not take the notice", () => {
    expect(agentNotToldNotice("DENIED", "NOT_TAKEN")).toEqual({
      title: "Couldn't tell the agent",
      message: "Your denial was saved, but the agent couldn't be told. If it's still waiting, tell it yourself.",
    });
  });

  it("names the computers a request for another computer was addressed to, when it names any", () => {
    expect(otherComputerRequestSentence(["host-office"])).toBe(
      "It asks for something on another of your computers (host-office). Approve it from Imbue Studio on that " +
        "computer, or deny it here.",
    );
    expect(otherComputerRequestSentence([])).toBe(
      "It asks for something on another of your computers. Approve it from Imbue Studio on that computer, or deny it here.",
    );
  });
});

describe("the notice an agent is sent for an answered request", () => {
  it("ends with the verdict and the request's id, after the message as it was", () => {
    const notice = resolutionNotice("Your permission request for Slack was granted.", "granted", "evt-abc123");

    expect(notice).toBe(
      "Your permission request for Slack was granted. (resolution: granted, request_id: evt-abc123)",
    );
    expect(resolutionNotice("No.", "denied", "evt-d")).toBe("No. (resolution: denied, request_id: evt-d)");
    // The message is also shown to the user as it is, so the tag only ever follows it.
    expect(notice.startsWith("Your permission request for Slack was granted.")).toBe(true);
  });
});

describe("what the Permissions tab says of a permission allowed for a number of requests", () => {
  it("labels it once for one request, and by the number for more", () => {
    expect(limitedGrantLabel(1)).toBe("Allowed once");
    expect(limitedGrantLabel(3)).toBe("Allowed 3 more times");
  });

  it("says why a request goes through although the switch is off", () => {
    expect(limitedGrantNote(1)).toBe(
      "The next request that needs this permission goes through, although the switch is off. " +
        "After that the agent has to ask again.",
    );
    expect(limitedGrantNote(3)).toBe(
      "The next 3 requests that need this permission go through, although the switch is off. " +
        "After that the agent has to ask again.",
    );
  });
});

describe("what an agent is told of a predefined request", () => {
  it("names the service and the permissions that were granted", () => {
    const message = predefinedGrantedMessage("Slack", ["slack-read-all", "slack-write-all"], DEFAULT_ACCOUNT);

    expect(message).toBe(
      "Your permission request for Slack was granted with the following permissions: slack-read-all, slack-write-all.",
    );
    expect(message.toLowerCase()).toContain("granted");
  });

  it.each([
    { useLimit: 1, count: "one request" },
    { useLimit: 3, count: "3 requests" },
  ])("says how many requests a grant holds for, and what counts as one: $count", ({ useLimit, count }) => {
    const message = predefinedGrantedMessage("Slack", ["slack-chat-write"], DEFAULT_ACCOUNT, useLimit);

    expect(message).toBe(
      "Your permission request for Slack was granted with the following permissions: slack-chat-write. " +
        `The grant holds for ${count} only: each request these permissions let through counts, ` +
        "whether or not the service then answers it, and so does a dry run. Ask again when you need more.",
    );
  });

  it("names the account a grant was made for, when it is a named one", () => {
    const message = predefinedGrantedMessage("Slack", ["slack-read-all"], "carol@x");

    expect(message).toBe(
      "Your permission request for Slack was granted for account 'carol@x' with the following permissions: " +
        "slack-read-all.",
    );
  });

  it("names only what the user chose, never the handshake a grant carries beside it", () => {
    const message = predefinedGrantedMessage("Notion (MCP)", ["notion-mcp-search"], DEFAULT_ACCOUNT);

    expect(message).toContain("notion-mcp-search");
    expect(message).not.toContain("notion-mcp-session");
  });

  it("says a request was denied", () => {
    expect(predefinedDeniedMessage("Slack")).toBe("Your permission request for Slack was denied.");
  });

  it("names a scope the catalog does not have by the scope itself", () => {
    const message = predefinedDeniedMessage("not-in-catalog-scope");

    expect(message.toLowerCase()).toContain("denied");
    expect(message).toContain("not-in-catalog-scope");
  });

  it("says why when the dialog offered nothing but Deny", () => {
    const message = predefinedDeniedCannotSetUpMessage("Slack");

    expect(message).toBe(
      "Your permission request for Slack was denied: Slack has no browser sign-in, and Imbue Studio can't tell " +
        "which credentials it needs, so the user cannot set it up from the permission dialog.",
    );
    expect(message).toContain("Imbue Studio can't tell which credentials it needs");
    expect(message).toContain("was denied");
  });

  it("gives no such reason for a denial the user chose", () => {
    const message = predefinedDeniedMessage("Slack");

    expect(message).not.toContain("Imbue Studio can't tell which credentials it needs");
    expect(message).toContain("was denied");
  });
});

describe("what an agent is told of a custom-service request", () => {
  it("names the origin whose credentials were stored", () => {
    expect(customServiceGrantedMessage(BASE_API_URL)).toBe(
      "Your request to store credentials for https://api.example.com/ was granted. They are stored securely and " +
        "this workspace can use them; requests to https://api.example.com/ will have them attached.",
    );
  });

  it("says a request was denied", () => {
    const message = customServiceDeniedMessage(BASE_API_URL);

    expect(message).toBe("Your request to store credentials for https://api.example.com/ was denied.");
    expect(message).not.toContain("Imbue Studio can't tell which credentials it needs");
  });

  it("says why when the dialog offered no way to connect the service", () => {
    const message = customServiceDeniedCannotSetUpMessage(BASE_API_URL);

    expect(message).toBe(
      "Your request to store credentials for https://api.example.com/ was denied: it has no browser sign-in, and " +
        "Imbue Studio can't tell which credentials it needs, so the user cannot set it up from the permission dialog.",
    );
  });

  it("says a sign-in that could not be trusted stored nothing, and can be asked for again", () => {
    expect(customServiceRefusedSignInMessage(BASE_API_URL, "The test says so.")).toBe(
      "Your request to store credentials for https://api.example.com/ was denied because its sign-in could not be " +
        "trusted: The test says so. Nothing was stored. You can ask again with a corrected sign-in.",
    );
  });
});

describe("what an agent is told of a request for a computer's own feature", () => {
  it("has a denial of its own for each such kind, and general words for any other", () => {
    const kinds = ["file-sharing", "remote-execution", "workspace", "accounts"];
    const denials = kinds.map((kind) => computerRequestDeniedMessage(kind, {}));

    expect(new Set(denials).size).toBe(kinds.length);
    expect(denials.every((denial) => denial.includes("was denied"))).toBe(true);
    expect(computerRequestDeniedMessage("a-kind-of-a-later-build", {})).toBe("Your permission request was denied.");
    expect(requestAnsweredMessage("granted")).toBe("Your permission request was granted.");
  });

  it("names what was asked for where the request names it", () => {
    expect(computerRequestDeniedMessage("file-sharing", { path: "/home/me/notes", access: "WRITE" })).toBe(
      "Your read & write file-sharing permission request for '/home/me/notes' was denied.",
    );
    expect(computerRequestDeniedMessage("file-sharing", { path: "/home/me/notes", access: "LATER" })).toBe(
      "Your file-sharing permission request for '/home/me/notes' was denied.",
    );
    for (const access of ["constructor", "__proto__"])
      expect(computerRequestDeniedMessage("file-sharing", { path: "/home/me/notes", access })).toBe(
        "Your file-sharing permission request for '/home/me/notes' was denied.",
      );
    expect(computerRequestDeniedMessage("remote-execution", { program: "git" })).toBe(
      "Your request to run git on the user's computer was denied. Do not ask again unless the user raises it.",
    );
    expect(computerRequestDeniedMessage("remote-execution", {})).toBe(
      "Your request to run commands on the user's computer was denied. Do not ask again unless the user raises it.",
    );
  });

  it("tags a sentence the backend worded, and leaves one that carries the request's tag as it is", () => {
    const tagged = resolutionNotice("Granted.", "granted", "req-1");

    expect(resolutionNoticeFrom("Granted.", "granted", "req-1")).toBe("Granted. (resolution: granted, request_id: req-1)");
    expect(resolutionNoticeFrom(tagged, "granted", "req-1")).toBe(tagged);
    // Another request's tag is no tag of this one.
    expect(resolutionNoticeFrom(tagged, "granted", "req-2")).toBe(`${tagged} (resolution: granted, request_id: req-2)`);
  });
});

describe("a failure of the path a page a server serves reaches a machine by", () => {
  it.each([
    ["NO_MACHINE_ORIGIN", "make sure it has web access"],
    ["NO_SIGNING_KEY", "couldn't read this workspace's key"],
    ["NO_ANSWER_KEY", "Open it in Imbue Studio on a computer and manage them there"],
    // Worded as this action words a machine a backend could not reach.
    ["MACHINE_NOT_REACHED", "from its machine"],
    ["MACHINE_ANSWER_UNVERIFIED", "couldn't verify"],
    ["OPERATION_NOT_SERVED", "has to be updated"],
    ["WEB_ACCESS_CLOSED", "has no web access right now"],
    ["SIGNATURE_REFUSED", "didn't accept the key"],
    ["CLOCK_REFUSED", "clock is too far"],
  ])("%s has a sentence of its own, which names no restart and no update of an app", (code, ownWords) => {
    const failure = machineFailure(LOAD_PERMISSIONS, refusal(code, 502));

    expect(failure.code).toBe(code);
    expect(failure.error.message).toContain(ownWords);
    expect(failure.error.message).not.toBe(LOAD_PERMISSIONS.generalSentence);
    expect(failure.error.message).not.toMatch(/Restart Imbue Studio|Update Imbue Studio/);
    expect(failure.remedy).toBeNull();
  });

  it.each(["KEY_UNKNOWN", "BAD_ENVELOPE", "BODY_TOO_LARGE"])(
    "%s, which a machine refuses a request with before it opens it, reads as the action's general sentence",
    (code) => {
      expect(machineFailure(LOAD_PERMISSIONS, refusal(code, 400)).error.message).toBe(LOAD_PERMISSIONS.generalSentence);
    },
  );

  it("says what the user can do for a record that names no answer key", () => {
    expect(machineFailure(SAVE_CHANGE, refusal("NO_ANSWER_KEY", 502)).error.message).toBe(
      "This workspace's permissions can't be managed from here yet. Open it in Imbue Studio on a computer and " +
        "manage them there.",
    );
  });

  it("says of an operation a machine does not serve that the workspace has to be updated first, which updates its machine software", () => {
    const failure = machineFailure(SAVE_CHANGE, refusal("OPERATION_NOT_SERVED", 501));

    expect(failure.error.message).toBe(
      "This workspace has to be updated before this can be done: updating it also updates its machine software. " +
        "Update it under Updates in this workspace's settings, then try again.",
    );
    expect(failure).toMatchObject({ code: "OPERATION_NOT_SERVED", remedy: null, isReportable: false });
  });

  it("says so whatever the user was doing, whatever more the refusal says, and on a page as in an app", () => {
    const sentences = [
      machineFailure(LOAD_PERMISSIONS, refusal("OPERATION_NOT_SERVED", 501)),
      machineFailure(RESOLVE_REQUEST, refusal("OPERATION_NOT_SERVED", 501, "ANY_DETAIL")),
      machineFailure(SAVE_CHANGE, refusal("OPERATION_NOT_SERVED", 501), "RELOAD_PAGE"),
    ].map((failure) => failure.error.message);

    expect(new Set(sentences).size).toBe(1);
  });

  it("words a machine that was not reached as the action words one a backend could not reach", () => {
    expect(machineFailure(SAVE_CHANGE, refusal("MACHINE_NOT_REACHED", 502)).error.message).toBe(
      machineFailure(SAVE_CHANGE, refusal("UPSTREAM_UNREACHABLE", 502)).error.message,
    );
    // An action with no sentence of its own for either reads as the common one.
    expect(machineFailure(RESOLVE_REQUEST, refusal("MACHINE_NOT_REACHED", 502)).error.message).toBe(
      "Couldn't reach this workspace's machine. Make sure the workspace is running, then try again.",
    );
  });

  it.each([
    "NO_MACHINE_ORIGIN",
    "NO_SIGNING_KEY",
    "NO_ANSWER_KEY",
    "MACHINE_NOT_REACHED",
    "MACHINE_ANSWER_UNVERIFIED",
    "OPERATION_NOT_SERVED",
    "WEB_ACCESS_CLOSED",
    "SIGNATURE_REFUSED",
    "CLOCK_REFUSED",
  ])("%s says of a registration that could not be taken back that it stays, and nothing of trying again", (code) => {
    const action = removeRegistrationAction("api.example.com");

    const failure = machineFailure(action, refusal(code, 502), "RELOAD_PAGE");

    expect(failure.error.message).toBe(action.generalSentence);
    expect(failure.error.message).toContain("It stays on the workspace's machine");
    expect(failure.error.message).not.toMatch(/try again/i);
  });
});

describe("a failure shown in a page a server serves", () => {
  it("says to reload where an installed app is told to update, and offers no update of an app", () => {
    const installed = machineFailure(LOAD_PERMISSIONS, refusal("POLICY_FORMAT_NEWER"));
    const served = machineFailure(LOAD_PERMISSIONS, refusal("POLICY_FORMAT_NEWER"), "RELOAD_PAGE");

    expect(installed.remedy).toBe("UPDATE_APP");
    expect(installed.error.message).toContain("Update Imbue Studio");
    expect(served.remedy).toBeNull();
    expect(served.error.message).toBe(
      "This workspace's machine was set up by a newer Imbue Studio. Reload this page to manage its permissions here.",
    );
  });

  it("reads every other code as an installed app reads it", () => {
    expect(machineFailure(SAVE_CHANGE, refusal("ACCOUNT_NOT_STORED"), "RELOAD_PAGE")).toEqual(
      machineFailure(SAVE_CHANGE, refusal("ACCOUNT_NOT_STORED")),
    );
  });
});

describe("a change that takes access away", () => {
  it("says the machine did not confirm it when the machine was not reached, and is marked as taking away", () => {
    const action = takingAwayAction(revokeAllAction("Slack"));

    const failure = machineFailure(action, refusal("MACHINE_NOT_REACHED", 502));

    expect(action.isTakingAway).toBe(true);
    expect(failure.error.message).toBe(
      "This workspace's machine didn't confirm that change, so agents may still have this access. Try again, or " +
        "stop the workspace to cut their access off now.",
    );
  });

  it.each([
    "MACHINE_ANSWER_UNVERIFIED",
    "NO_MACHINE_ORIGIN",
    "WEB_ACCESS_CLOSED",
    "SIGNATURE_REFUSED",
    "CLOCK_REFUSED",
    "KEY_UNKNOWN",
    "BAD_ENVELOPE",
    "BODY_TOO_LARGE",
  ])("says the same of %s, which the workspace's own container can bring about", (code) => {
    const failure = machineFailure(takingAwayAction(revokeAllAction("Slack")), refusal(code, 401));

    expect(isChangeUnconfirmedCode(code)).toBe(true);
    expect(failure.error.message).toBe(
      machineFailure(takingAwayAction(revokeAllAction("Slack")), refusal("MACHINE_NOT_REACHED", 502)).error.message,
    );
  });

  it.each(["NO_SIGNING_KEY", "NO_ANSWER_KEY", "OPERATION_NOT_SERVED", "ACCOUNT_NOT_STORED"])(
    "reads as the action it wraps for %s, which leaves nothing in doubt",
    (code) => {
      expect(isChangeUnconfirmedCode(code)).toBe(false);
      expect(machineFailure(takingAwayAction(SAVE_CHANGE), refusal(code)).error).toEqual(
        machineFailure(SAVE_CHANGE, refusal(code)).error,
      );
    },
  );

  it("leaves a refusal with no code in no doubt", () => {
    expect(isChangeUnconfirmedCode(null)).toBe(false);
  });
});

describe("what a client with no browser to sign in with, or no computer, says", () => {
  it("tells the agent a denied request can be approved from a computer", () => {
    expect(predefinedDeniedNeedsBrowserSignInMessage("Slack")).toBe(
      "Your permission request for Slack was denied: connecting Slack needs a browser sign-in, which the client " +
        "the user answered from does not have. The user can approve it from Imbue Studio on a computer, so ask " +
        "again only if they say they are at one.",
    );
    expect(customServiceDeniedNeedsBrowserSignInMessage(BASE_API_URL)).toContain(
      `Your request to store credentials for ${BASE_API_URL} was denied: connecting it needs a browser sign-in`,
    );
  });

  it("says a request for a computer's own feature is approved on the computer it is for", () => {
    expect(computerRequestSentence([])).toBe(
      "It asks for something on a computer of yours, which can't be granted from here. Approve it from Imbue " +
        "Studio on the computer it is for, or deny it here.",
    );
    expect(computerRequestSentence(["host-office"])).toContain("a computer of yours (host-office)");
  });

  it("names the computer a workspace runs on, and offers no restart, for a gateway that is not this client's", () => {
    const notice = gatewayNotRunningNotice("LISTEN_FAILED", false);

    expect(notice.remedy).toBeNull();
    expect(notice.error.message).toBe(
      "The gateway of the computer this workspace runs on isn't running, so this workspace's agents can't use " +
        "their permissions. *Restart Imbue Studio on that computer.*",
    );
    expect(notice.error.details).toBe("Agent listener not serving: LISTEN_FAILED");
  });
});
