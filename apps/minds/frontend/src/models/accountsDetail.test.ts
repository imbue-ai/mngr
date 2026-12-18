import { afterEach, describe, expect, it, vi } from "vitest";
import {
  accountEntry,
  accountInfo,
  connectorPassthroughUrl,
  forwardedResponse,
  jsonResponse,
  memoryStorage,
  planReadResponse,
  planReadUrls,
  platformOverFetch,
  secondAccountEntry,
  settle,
  withReceiverGuardedGlobalFetch,
} from "../testing";
import type { PlanReadAnswers } from "../testing";
import { accountPlanViewOf } from "../platform/account/planView";
import { UPSTREAM_MARK_HEADER } from "../platform/result";
import {
  AccountsDetailModel,
  clearAccountPlanCacheForTests,
  type AccountPlanView,
  type AccountReadFailure,
} from "./accountsDetail";
import { HelpModel, forgetHelpDrafts, setPendingHelpLaunch } from "./help";

const ACCOUNT = accountEntry();

/** Where each of the account's connector calls is sent. */
const PLAN_SWITCH_URL = connectorPassthroughUrl(
  ACCOUNT.user_id,
  "/account/plan",
);
const PREFERENCES_URL = connectorPassthroughUrl(
  ACCOUNT.user_id,
  "/accounts/me/notification-preferences",
);

/** The connector's answer to a plan switch it made. */
function planSwitched(planName: string): Response {
  return forwardedResponse({ plan_name: planName, entitlements: {} });
}

/** An answer of the connector's that is not JSON, as the pass-through forwards it. */
function forwardedText(text: string, status: number): Response {
  return new Response(text, {
    status,
    headers: { [UPSTREAM_MARK_HEADER]: "1" },
  });
}

/** A request's JSON body, or null when it sent none. */
function jsonBodyOf(init: RequestInit | undefined): unknown {
  return typeof init?.body === "string" && init.body !== ""
    ? (JSON.parse(init.body) as unknown)
    : null;
}

/** The connector's answer about the account, and the plan section it reads as. */
const ACCOUNT_INFO = accountInfo();
const PLAN_VIEW: AccountPlanView = accountPlanViewOf(ACCOUNT_INFO);

/** The answer to a request of a read of the account's plan, and `{}` to any other. */
function planReadOr(url: string, answers: PlanReadAnswers): Response {
  return planReadResponse(url, answers) ?? jsonResponse({});
}

/** A model whose every request is answered at once, a read of the plan from `answers`, and whose scheduled
 * work runs at once. */
function modelOverPlan(answers: PlanReadAnswers = {}): AccountsDetailModel {
  return new AccountsDetailModel(
    platformOverFetch(async (input) => planReadOr(String(input), answers)),
    () => {},
    (callback) => callback(),
  );
}

afterEach(() => {
  clearAccountPlanCacheForTests();
});

describe("AccountsDetailModel", () => {
  it("invokes the default fetch as a plain call (Illegal-invocation regression guard)", async () => {
    // Browsers reject the global fetch when it is invoked with any other
    // receiver (as `this.fetchImpl(...)` would if the default were the bare
    // global), so the default must wrap it in a plain call.
    await withReceiverGuardedGlobalFetch(ACCOUNT_INFO, async () => {
      const model = new AccountsDetailModel(
        undefined,
        () => {},
        (callback) => callback(),
      );
      await model.loadPlan(ACCOUNT.user_id);
      expect(model.planStateFor(ACCOUNT.user_id).planView).toEqual(PLAN_VIEW);
    });
  });

  it("loads each listed account's plan section once, and a newly listed account's too", async () => {
    const urls: string[] = [];
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        urls.push(String(input));
        return planReadOr(String(input), {
          context: {
            trim_status: null,
            privacy_policy_url: "https://accounts.example.com/privacy-policy",
          },
        });
      }),
      () => {},
      (callback) => callback(),
    );

    model.syncAccounts([ACCOUNT]);
    await settle();
    model.syncAccounts([ACCOUNT, secondAccountEntry()]);
    await settle();

    // The notification preferences ride along with each plan load.
    expect(urls).toEqual([
      ...planReadUrls("user-1"),
      connectorPassthroughUrl(
        "user-1",
        "/accounts/me/notification-preferences",
      ),
      ...planReadUrls("user-2"),
      connectorPassthroughUrl(
        "user-2",
        "/accounts/me/notification-preferences",
      ),
    ]);
    expect(model.planStateFor("user-1").isUnavailable).toBe(true);
    expect(model.planStateFor("user-1").privacyPolicyUrl).toBe(
      "https://accounts.example.com/privacy-policy",
    );
  });

  it("reloads the plan of an account logged out and added back", async () => {
    const urls: string[] = [];
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        urls.push(String(input));
        return planReadOr(String(input), { account: ACCOUNT_INFO });
      }),
      () => {},
      (callback) => callback(),
    );

    model.syncAccounts([ACCOUNT]);
    await settle();
    expect(model.planStateFor("user-1").planView).toEqual(PLAN_VIEW);

    model.syncAccounts([]);
    model.syncAccounts([ACCOUNT]);
    await settle();

    expect(
      urls.filter((url) => !url.endsWith("/notification-preferences")),
    ).toEqual([...planReadUrls("user-1"), ...planReadUrls("user-1")]);
  });

  it("re-polls the plan section while a trim is running", async () => {
    let planFetchCount = 0;
    const scheduled: (() => void)[] = [];
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        const url = String(input);
        if (!url.endsWith("/plan-context")) return planReadOr(url, {});
        planFetchCount += 1;
        const isStillRunning = planFetchCount === 1;
        return jsonResponse({
          trim_status: {
            is_running: isStillRunning,
            detail: isStillRunning ? "trimming" : "done",
          },
        });
      }),
      () => {},
      (callback) => scheduled.push(callback),
    );

    await model.loadPlan(ACCOUNT.user_id);
    expect(planFetchCount).toBe(1);
    expect(scheduled.length).toBe(1);

    scheduled[0]();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(planFetchCount).toBe(2);
    expect(scheduled.length).toBe(1);
    expect(model.planStateFor("user-1").trimStatus?.detail).toBe("done");
    // The backend's part with no privacy policy in it reads as "".
    expect(model.planStateFor("user-1").privacyPolicyUrl).toBe("");
  });

  it("names the failed action as the page error, with the route's answer behind See details", async () => {
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        const url = String(input);
        if (url === PLAN_SWITCH_URL)
          return forwardedResponse(
            { detail: "Imbue Cloud could not record the plan" },
            502,
          );
        if (url === "/accounts/user-1/logout")
          return new Response("Not authenticated", { status: 403 });
        return jsonResponse({ plan_view: null, trim_status: null });
      }),
      () => {},
      (callback) => callback(),
    );

    await model.switchPlan("user-1", "person@example.com", "free", "Basic");
    const planError = model.actionError;
    await model.logOut("user-1", "person@example.com");

    expect(planError).toEqual({
      message:
        "Couldn't switch person@example.com to the Basic plan. Try again. If this persists, report a bug.",
      details: "HTTP 502\nImbue Cloud could not record the plan",
    });
    expect(model.actionError).toEqual({
      message:
        "Couldn't log out person@example.com. Try again. If this persists, report a bug.",
      details: "HTTP 403\nNot authenticated",
    });
  });

  it("shows the route's own sentence for a refusal it words, and names the action when nothing answers", async () => {
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        if (String(input) === "/accounts/user-1/trim-backups")
          return jsonResponse(
            { error: "Imbue Studio can't do that on this computer." },
            503,
          );
        throw new TypeError("Failed to fetch");
      }),
      () => {},
      (callback) => callback(),
    );

    await model.trimBackups("user-1");
    const refusal = model.actionError;
    await model.logOut("user-1", "person@example.com");

    expect(refusal?.message).toBe(
      "Imbue Studio can't do that on this computer.",
    );
    expect(refusal?.details).toBe("HTTP 503");
    expect(model.actionError?.message).toBe(
      "Couldn't log out person@example.com. Try again. If this persists, report a bug.",
    );
    expect(model.actionError?.details).toContain("Failed to fetch");
  });

  it("switches the plan on the connector, then reloads the account's plan section", async () => {
    const sent: { url: string; method: string; body: unknown }[] = [];
    const model = new AccountsDetailModel(
      platformOverFetch(async (input, init) => {
        const url = String(input);
        sent.push({
          url,
          method: init?.method ?? "GET",
          body: jsonBodyOf(init),
        });
        if (url === PLAN_SWITCH_URL) return planSwitched("explorer");
        return planReadOr(url, { account: ACCOUNT_INFO });
      }),
      () => {},
      (callback) => callback(),
    );

    await model.switchPlan(
      "user-1",
      "person@example.com",
      "explorer",
      "Pioneer",
    );

    expect(sent).toEqual([
      { url: PLAN_SWITCH_URL, method: "POST", body: { plan: "explorer" } },
      ...planReadUrls("user-1").map((url) => ({
        url,
        method: "GET",
        body: null,
      })),
    ]);
    expect(model.actionError).toBeNull();
    expect(model.planStateFor("user-1").planView).toEqual(PLAN_VIEW);
    expect(model.isSwitchingPlan("user-1")).toBe(false);
  });

  it("sends form-encoded bodies to the legacy account routes", async () => {
    let observedBody = "";
    let observedContentType: string | null = null;
    const model = new AccountsDetailModel(
      platformOverFetch(async (input, init) => {
        const url = String(input);
        if (url === "/accounts/user-1/logout") {
          observedBody = String(init?.body);
          observedContentType = new Headers(init?.headers).get("Content-Type");
          return new Response("", { status: 200 });
        }
        throw new Error(`unexpected fetch: ${url}`);
      }),
      () => {},
      (callback) => callback(),
    );

    await model.logOut("user-1", "person@example.com");

    expect(observedBody).toBe("");
    expect(observedContentType).toBe("application/x-www-form-urlencoded");
  });
});

describe("the cached plan", () => {
  const UPDATED_INFO = accountInfo({ plan_name: "paid" });
  const UPDATED_VIEW: AccountPlanView = accountPlanViewOf(UPDATED_INFO);

  /** A model whose plan reads wait until the test answers the connector's
   * part of them: the account, or null for a connector that fails the read.
   * Everything else a sync reads is answered at once. */
  function modelWithHeldReads(): {
    model: AccountsDetailModel;
    answer: (account: typeof ACCOUNT_INFO | null) => void;
  } {
    let release: (response: Response) => void = () => {};
    const model = new AccountsDetailModel(
      platformOverFetch((input) => {
        const url = String(input);
        if (url.endsWith("/notification-preferences")) {
          return Promise.resolve(
            forwardedResponse({ email_enabled: true, in_app_enabled: true }),
          );
        }
        if (!url.endsWith("/account"))
          return Promise.resolve(planReadOr(url, {}));
        return new Promise<Response>((resolve) => {
          release = resolve;
        });
      }),
      () => {},
      (callback) => callback(),
    );
    return {
      model,
      answer: (account) =>
        release(planReadOr(planReadUrls(ACCOUNT.user_id)[1], { account })),
    };
  }

  async function visitOnce(account: typeof ACCOUNT_INFO): Promise<void> {
    const model = modelOverPlan({ account });
    model.syncAccounts([ACCOUNT]);
    await settle();
    model.dispose();
  }

  it("shows a previous visit's plan at once, then replaces it with the fresh read", async () => {
    await visitOnce(ACCOUNT_INFO);
    const { model, answer } = modelWithHeldReads();

    model.syncAccounts([ACCOUNT]);
    const shown = model.planStateFor(ACCOUNT.user_id);
    expect(shown.isLoaded).toBe(true);
    expect(shown.planView).toEqual(PLAN_VIEW);
    expect(shown.isRefreshing).toBe(true);

    answer(UPDATED_INFO);
    await settle();

    expect(shown.planView).toEqual(UPDATED_VIEW);
    expect(shown.isRefreshing).toBe(false);
    expect(shown.isRefreshFailed).toBe(false);
  });

  it("keeps the earlier plan on screen, marked, when the refresh cannot reach the cloud", async () => {
    await visitOnce(ACCOUNT_INFO);
    const { model, answer } = modelWithHeldReads();

    model.syncAccounts([ACCOUNT]);
    answer(null);
    await settle();

    const shown = model.planStateFor(ACCOUNT.user_id);
    expect(shown.planView).toEqual(PLAN_VIEW);
    expect(shown.isUnavailable).toBe(false);
    expect(shown.isRefreshing).toBe(false);
    expect(shown.isRefreshFailed).toBe(true);
  });

  it("drops a logged-out account's plan, so adding it back loads from scratch", async () => {
    await visitOnce(ACCOUNT_INFO);
    const pruner = modelOverPlan();
    pruner.syncAccounts([]);
    const { model } = modelWithHeldReads();

    model.syncAccounts([ACCOUNT]);

    const shown = model.planStateFor(ACCOUNT.user_id);
    expect(shown.isLoaded).toBe(false);
    expect(shown.planView).toBeNull();
  });

  it("keeps the plan of an account that is still signed in while another is the one shown, so coming back shows it at once", async () => {
    await visitOnce(ACCOUNT_INFO);
    const other = secondAccountEntry();
    const signedIn = [ACCOUNT.user_id, other.user_id];
    const elsewhere = modelOverPlan();
    // The window moves to the other account, then shows no account at all: the first stays signed in throughout.
    elsewhere.syncAccounts([other], signedIn);
    elsewhere.syncAccounts([], signedIn);
    const { model } = modelWithHeldReads();

    model.syncAccounts([ACCOUNT], signedIn);

    const shown = model.planStateFor(ACCOUNT.user_id);
    expect(shown.isLoaded).toBe(true);
    expect(shown.planView).toEqual(PLAN_VIEW);
    expect(shown.isRefreshing).toBe(true);
  });

  it("drops the plan of an account that is no longer signed in, though it was never the one shown again", async () => {
    await visitOnce(ACCOUNT_INFO);
    const other = secondAccountEntry();
    const elsewhere = modelOverPlan();
    // The first account is logged out while the window shows the other.
    elsewhere.syncAccounts([other], [other.user_id]);
    const { model } = modelWithHeldReads();

    model.syncAccounts([ACCOUNT], [ACCOUNT.user_id, other.user_id]);

    const shown = model.planStateFor(ACCOUNT.user_id);
    expect(shown.isLoaded).toBe(false);
    expect(shown.planView).toBeNull();
  });
});

describe("an account's profile model", () => {
  it("is one per account for as long as the page's model lives, so nothing typed for one account is another's", () => {
    const model = modelOverPlan();
    const other = secondAccountEntry();

    const profile = model.profileFor(ACCOUNT.user_id);
    profile.nameDraft = "Alice Liddell";

    expect(model.profileFor(ACCOUNT.user_id)).toBe(profile);
    expect(model.profileFor(other.user_id)).not.toBe(profile);
    expect(model.profileFor(other.user_id).nameDraft).toBeNull();
    expect(model.profileFor(other.user_id).nameFieldValue(other)).toBe("");
  });
});

describe("a refused plan switch", () => {
  interface Harness {
    model: AccountsDetailModel;
    /** Every URL requested, in order. */
    urls: string[];
  }

  /** A model whose plan switch is answered by `planResponse`. */
  function makeModelWithPlanResponse(
    planResponse: () => Response | Promise<Response>,
  ): Harness {
    const urls: string[] = [];
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        const url = String(input);
        urls.push(url);
        if (url === PLAN_SWITCH_URL) return planResponse();
        return jsonResponse({ plan_view: null, trim_status: null });
      }),
      () => {},
      (callback) => callback(),
    );
    return { model, urls };
  }

  it.each([
    {
      name: "a sentence",
      answer: () =>
        forwardedResponse(
          { detail: "The 'ally' plan requires partner access" },
          403,
        ),
      reason: "The 'ally' plan requires partner access",
    },
    {
      name: "a guest's refusal",
      answer: () =>
        forwardedResponse(
          {
            detail: {
              code: "waitlisted",
              message:
                "You're on the waitlist. We'll email you when a spot opens.",
            },
          },
          403,
        ),
      reason: "You're on the waitlist. We'll email you when a spot opens.",
    },
  ])(
    "says Imbue Cloud's stated reason for a refused switch, without asking for another try ($name)",
    async ({ answer, reason }) => {
      const { model } = makeModelWithPlanResponse(answer);

      await model.switchPlan("user-1", "alice@example.com", "ally", "Ally");

      expect(model.actionError).toEqual({
        message: `Imbue Cloud won't switch alice@example.com to the Ally plan. It said: "${reason}"`,
        details: "HTTP 403",
      });
      expect(model.actionErrorRetry).toBeNull();
    },
  );

  it.each([
    {
      name: "a 403 that is not the connector's JSON",
      answer: () =>
        forwardedText("The 'ally' plan requires partner access", 403),
      details: "HTTP 403\nThe 'ally' plan requires partner access",
    },
    {
      name: "a refusal for an unverified email",
      answer: () =>
        forwardedResponse(
          {
            detail: {
              code: "email_not_verified",
              message: "This action requires a verified email address",
            },
          },
          403,
        ),
      details:
        'HTTP 403\n{"detail":{"code":"email_not_verified","message":"This action requires a verified email address"}}',
    },
    {
      name: "a 403 for a quota",
      answer: () =>
        forwardedResponse(
          { detail: { code: "quota_exceeded", message: "Over the limit." } },
          403,
        ),
      details:
        'HTTP 403\n{"detail":{"code":"quota_exceeded","message":"Over the limit."}}',
    },
    {
      name: "the connector refusing the account's session",
      answer: () => forwardedResponse({ detail: "Invalid token" }, 401),
      details: "HTTP 401\nInvalid token",
    },
    {
      name: "a plan the connector does not offer",
      answer: () =>
        forwardedResponse({ detail: "Plan 'guest' cannot be selected" }, 400),
      details: "HTTP 400\nPlan 'guest' cannot be selected",
    },
    {
      name: "an install with no Imbue Cloud set up",
      answer: () =>
        jsonResponse(
          {
            error: "Imbue Cloud is not configured on this app",
            code: "NOT_CONFIGURED",
          },
          503,
        ),
      details:
        'HTTP 503\nImbue Cloud is not configured on this app\n{"code":"NOT_CONFIGURED"}',
    },
    {
      name: "a refusal of this window's own login",
      answer: () =>
        jsonResponse(
          { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
          401,
        ),
      details: 'HTTP 401\nNot authenticated\n{"code":"NOT_AUTHENTICATED"}',
    },
    {
      name: "a switch that got no answer",
      answer: () => Promise.reject(new TypeError("Failed to fetch")),
      details: "No response.",
    },
  ])(
    "keeps $name as the page error, its text behind See details",
    async ({ answer, details }) => {
      const { model, urls } = makeModelWithPlanResponse(answer);

      await model.switchPlan("user-1", "alice@example.com", "ally", "Ally");

      expect(model.actionError).toEqual({
        message:
          "Couldn't switch alice@example.com to the Ally plan. Try again. If this persists, report a bug.",
        details,
      });
      // Nothing was switched, so the plan section is not read again.
      expect(urls).toEqual([PLAN_SWITCH_URL]);
    },
  );

  it("asks nobody to switch the plan of the device's own account, which Imbue Cloud does not know", async () => {
    const { model, urls } = makeModelWithPlanResponse(() =>
      planSwitched("ally"),
    );

    await model.switchPlan("local", "this device", "ally", "Ally");

    expect(urls).toEqual([]);
    expect(model.actionError).toEqual({
      message:
        "Couldn't switch this device to the Ally plan. Try again. If this persists, report a bug.",
      details: "This account is not signed in on this computer.",
    });
    expect(model.isSwitchingPlan("local")).toBe(false);
  });
});

describe("log-out busy state", () => {
  it("marks the account busy during the POST and clears it after", async () => {
    let releaseLogout: (response: Response) => void = () => {};
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        const url = String(input);
        if (url === "/accounts/user-1/logout")
          return new Promise<Response>((resolve) => {
            releaseLogout = resolve;
          });
        return jsonResponse({ plan_view: null, trim_status: null });
      }),
      () => {},
      (callback) => callback(),
    );

    const logoutDone = model.logOut("user-1", "alice@example.com");
    expect(model.isLoggingOut("user-1")).toBe(true);
    // A second click while busy is swallowed (no state churn, no extra POST).
    await model.logOut("user-1", "alice@example.com");
    expect(model.isLoggingOut("user-1")).toBe(true);

    releaseLogout(new Response("", { status: 200 }));
    await logoutDone;
    expect(model.isLoggingOut("user-1")).toBe(false);
  });
});

describe("plan-switch busy state", () => {
  it("marks the account busy during the POST and swallows a second click", async () => {
    let releaseSwitch: (response: Response) => void = () => {};
    let switchPostCount = 0;
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        const url = String(input);
        if (url === PLAN_SWITCH_URL) {
          switchPostCount += 1;
          return new Promise<Response>((resolve) => {
            releaseSwitch = resolve;
          });
        }
        return jsonResponse({ plan_view: null, trim_status: null });
      }),
      () => {},
      (callback) => callback(),
    );

    const switchDone = model.switchPlan(
      "user-1",
      "alice@example.com",
      "explorer",
      "Pioneer",
    );
    expect(model.isSwitchingPlan("user-1")).toBe(true);
    // A second click while busy is swallowed (no extra POST).
    await model.switchPlan(
      "user-1",
      "alice@example.com",
      "explorer",
      "Pioneer",
    );
    await vi.waitFor(() => expect(switchPostCount).toBe(1));

    releaseSwitch(planSwitched("explorer"));
    await switchDone;
    expect(switchPostCount).toBe(1);
    expect(model.isSwitchingPlan("user-1")).toBe(false);
  });
});

describe("AccountsDetailModel notification preferences", () => {
  const BOTH_ON = { email_enabled: true, in_app_enabled: true };

  /** A model whose reads of the channels answer `BOTH_ON` and whose writes
   * are answered by `onWrite`. */
  function modelWithWrites(
    onWrite: (body: unknown) => Response | Promise<Response>,
  ): AccountsDetailModel {
    return new AccountsDetailModel(
      platformOverFetch(async (_input, init) =>
        init?.method === "PUT"
          ? onWrite(jsonBodyOf(init))
          : forwardedResponse(BOTH_ON),
      ),
      () => {},
      (callback) => callback(),
    );
  }

  it("loads each listed account's channels beside its plan, and writes the email switch alone, so the connector keeps the in-app one", async () => {
    const calls: { url: string; method: string; body: unknown }[] = [];
    let channels = { email_enabled: true, in_app_enabled: false };
    const model = new AccountsDetailModel(
      platformOverFetch(async (input, init) => {
        const url = String(input);
        const body = jsonBodyOf(init);
        calls.push({ url, method: init?.method ?? "GET", body });
        if (url !== PREFERENCES_URL)
          return jsonResponse({ plan_view: null, trim_status: null });
        // As the connector does, a channel the write leaves out is kept.
        if (init?.method === "PUT")
          channels = { ...channels, ...(body as Partial<typeof channels>) };
        return forwardedResponse(channels);
      }),
      () => {},
      (callback) => callback(),
    );

    model.syncAccounts([ACCOUNT]);
    await settle();

    expect(model.notificationPreferencesFor(ACCOUNT.user_id)).toEqual({
      isLoaded: true,
      channels: { email_enabled: true, in_app_enabled: false },
      readFailure: null,
      isWriting: false,
    });

    await model.setEmailNotifications(ACCOUNT.user_id, false);

    expect(calls.filter((call) => call.url === PREFERENCES_URL)).toEqual([
      { url: PREFERENCES_URL, method: "GET", body: null },
      {
        url: PREFERENCES_URL,
        method: "PUT",
        body: { email_enabled: false },
      },
    ]);
    expect(model.notificationPreferencesFor(ACCOUNT.user_id).channels).toEqual({
      email_enabled: false,
      in_app_enabled: false,
    });
    expect(model.actionError).toBeNull();
  });

  it("keeps why the channels could not be read, and writes nothing then", async () => {
    const methods: string[] = [];
    const model = new AccountsDetailModel(
      platformOverFetch(async (_input, init) => {
        methods.push(init?.method ?? "GET");
        return forwardedResponse({ detail: "Invalid token" }, 401);
      }),
      () => {},
      (callback) => callback(),
    );

    await model.loadNotificationPreferences(ACCOUNT.user_id);
    await model.setEmailNotifications(ACCOUNT.user_id, false);

    expect(model.notificationPreferencesFor(ACCOUNT.user_id)).toEqual({
      isLoaded: true,
      channels: null,
      readFailure: { kind: "SESSION_REJECTED", details: "Invalid token" },
      isWriting: false,
    });
    expect(methods).toEqual(["GET"]);
  });

  it.each<{
    name: string;
    answer: () => Response | Promise<Response>;
    readFailure: AccountReadFailure;
  }>([
    {
      name: "a session the connector no longer accepts",
      answer: () => forwardedResponse({ detail: "Invalid token" }, 401),
      readFailure: { kind: "SESSION_REJECTED", details: "Invalid token" },
    },
    {
      name: "a 403 the connector gives no stated reason for",
      answer: () => forwardedResponse({ detail: "Forbidden" }, 403),
      readFailure: { kind: "SESSION_REJECTED", details: "Forbidden" },
    },
    {
      name: "an unverified email",
      answer: () =>
        forwardedResponse(
          {
            detail: {
              code: "email_not_verified",
              message: "This action requires a verified email address",
              email: "alice@example.com",
            },
          },
          403,
        ),
      readFailure: {
        kind: "EMAIL_NOT_VERIFIED",
        details: "This action requires a verified email address",
      },
    },
    {
      name: "an app the connector has stopped serving",
      answer: () =>
        forwardedResponse(
          {
            detail: {
              code: "client_too_old",
              message: "Update Imbue Studio to keep using Imbue Cloud.",
            },
          },
          426,
        ),
      readFailure: {
        kind: "CLIENT_TOO_OLD",
        details: "Update Imbue Studio to keep using Imbue Cloud.",
      },
    },
    {
      name: "a refusal the connector states for a signed-in account",
      answer: () =>
        forwardedResponse(
          {
            detail: {
              code: "account_suspended",
              message: "This account is suspended. Contact support@imbue.com.",
            },
          },
          403,
        ),
      readFailure: {
        kind: "FAILED",
        details: "This account is suspended. Contact support@imbue.com.",
      },
    },
    {
      name: "a failure of the connector's own",
      answer: () => forwardedResponse({ detail: "boom" }, 500),
      readFailure: { kind: "FAILED", details: "boom" },
    },
    {
      name: "a failure that says nothing",
      answer: () => forwardedText("", 502),
      readFailure: { kind: "FAILED", details: "HTTP 502" },
    },
    {
      name: "an install with no Imbue Cloud set up",
      answer: () =>
        jsonResponse(
          {
            error: "Imbue Cloud is not configured on this app",
            code: "NOT_CONFIGURED",
          },
          503,
        ),
      readFailure: {
        kind: "NOT_CONFIGURED",
        details: "Imbue Cloud is not configured on this app",
      },
    },
    {
      name: "an account that is not signed in on this install",
      answer: () =>
        jsonResponse(
          {
            error: "That account is not signed in on this computer",
            code: "UNKNOWN_ACCOUNT",
          },
          404,
        ),
      readFailure: {
        kind: "NOT_SIGNED_IN",
        details: "That account is not signed in on this computer",
      },
    },
    {
      name: "a sign-in that could not be used",
      answer: () =>
        jsonResponse(
          {
            error:
              "Couldn't use this account's sign-in. Try again, or sign out and sign in again.",
            detail: "could not refresh the session for account user-1: exit 1",
            code: "SESSION_UNAVAILABLE",
          },
          409,
        ),
      readFailure: {
        kind: "NOT_SIGNED_IN",
        details:
          "Couldn't use this account's sign-in. Try again, or sign out and sign in again.",
      },
    },
    {
      name: "a sign-in whose refresh Imbue Cloud refused",
      answer: () =>
        jsonResponse(
          {
            error:
              "Imbue Cloud no longer accepts this account's sign-in. Sign in again.",
            detail:
              "Imbue Cloud refused to refresh the session for account user-1",
            code: "SESSION_REJECTED",
          },
          409,
        ),
      readFailure: {
        kind: "SESSION_REJECTED",
        details:
          "Imbue Cloud no longer accepts this account's sign-in. Sign in again.",
      },
    },
    {
      name: "a connector that could not be reached",
      answer: () =>
        jsonResponse(
          {
            error:
              "Couldn't reach Imbue Cloud. Check your connection, then try again.",
            detail: "ConnectError",
            code: "UPSTREAM_UNREACHABLE",
          },
          502,
        ),
      readFailure: {
        kind: "FAILED",
        details:
          "Couldn't reach Imbue Cloud. Check your connection, then try again.",
      },
    },
    {
      name: "this window's lapsed login",
      answer: () =>
        jsonResponse(
          { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
          401,
        ),
      readFailure: {
        kind: "WINDOW_LOGIN_LAPSED",
        details: "Not authenticated",
      },
    },
    {
      name: "a read that got no answer",
      answer: () => Promise.reject(new TypeError("Failed to fetch")),
      readFailure: { kind: "FAILED", details: "No response." },
    },
    {
      name: "an answer that carries no channels",
      answer: () => forwardedResponse({ email_enabled: true }),
      readFailure: { kind: "FAILED", details: "HTTP 200" },
    },
  ])(
    "reads the channels as unreadable, and says why, for $name",
    async ({ answer, readFailure }) => {
      const model = new AccountsDetailModel(
        platformOverFetch(async () => answer()),
        () => {},
        (callback) => callback(),
      );

      await model.loadNotificationPreferences(ACCOUNT.user_id);

      expect(model.notificationPreferencesFor(ACCOUNT.user_id)).toEqual({
        isLoaded: true,
        channels: null,
        readFailure,
        isWriting: false,
      });
    },
  );

  it("asks nobody for the channels of the device's own account, which Imbue Cloud does not know", async () => {
    const urls: string[] = [];
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) => {
        urls.push(String(input));
        return forwardedResponse(BOTH_ON);
      }),
      () => {},
      (callback) => callback(),
    );

    await model.loadNotificationPreferences("local");

    expect(urls).toEqual([]);
    expect(model.notificationPreferencesFor("local")).toEqual({
      isLoaded: true,
      channels: null,
      readFailure: {
        kind: "NOT_SIGNED_IN",
        details: "This account is not signed in on this computer.",
      },
      isWriting: false,
    });
  });

  it("reads a section answered with text instead of JSON as failed, the text behind See details", async () => {
    const model = new AccountsDetailModel(
      platformOverFetch(
        async () => new Response("<html>Bad gateway</html>", { status: 200 }),
      ),
      () => {},
      (callback) => callback(),
    );

    await model.loadPlan(ACCOUNT.user_id);

    expect(model.planStateFor(ACCOUNT.user_id).isUnavailable).toBe(true);
    expect(model.planStateFor(ACCOUNT.user_id).readFailure).toEqual({
      kind: "FAILED",
      details: "HTTP 200\n<html>Bad gateway</html>",
    });
  });

  it("tells a refusal of this window's own login apart from a failed read", async () => {
    const model = new AccountsDetailModel(
      platformOverFetch(async (input) =>
        String(input).endsWith("/plan-context")
          ? jsonResponse({ error: "Not authenticated" }, 401)
          : forwardedResponse({ detail: "boom" }, 500),
      ),
      () => {},
      (callback) => callback(),
    );

    await model.loadPlan(ACCOUNT.user_id);
    await model.loadNotificationPreferences(ACCOUNT.user_id);

    expect(model.planStateFor(ACCOUNT.user_id).isUnavailable).toBe(true);
    expect(model.planStateFor(ACCOUNT.user_id).readFailure).toEqual({
      kind: "WINDOW_LOGIN_LAPSED",
      details: "HTTP 401\nNot authenticated",
    });
    expect(
      model.notificationPreferencesFor(ACCOUNT.user_id).readFailure,
    ).toEqual({ kind: "FAILED", details: "boom" });
  });

  it.each([
    {
      name: "a write the connector failed",
      answer: () => forwardedResponse({ detail: "boom" }, 502),
      details: "boom",
    },
    {
      name: "a write Imbue Cloud could not be reached for",
      answer: () =>
        jsonResponse(
          {
            error:
              "Couldn't reach Imbue Cloud. Check your connection, then try again.",
            detail: "ConnectError",
            code: "UPSTREAM_UNREACHABLE",
          },
          502,
        ),
      details:
        "Couldn't reach Imbue Cloud. Check your connection, then try again.",
    },
    {
      name: "a write answered without the channels",
      answer: () => forwardedResponse({}),
      details: "HTTP 200",
    },
    {
      name: "a write that got no answer",
      answer: () => Promise.reject(new TypeError("Failed to fetch")),
      details: "No response.",
    },
  ])(
    "leaves the switch where it was and names the failed save for $name, with why behind See details",
    async ({ answer, details }) => {
      const model = modelWithWrites(answer);
      await model.loadNotificationPreferences(ACCOUNT.user_id);

      await model.setEmailNotifications(ACCOUNT.user_id, false);

      expect(
        model.notificationPreferencesFor(ACCOUNT.user_id).channels
          ?.email_enabled,
      ).toBe(true);
      expect(model.notificationPreferencesFor(ACCOUNT.user_id).isWriting).toBe(
        false,
      );
      expect(model.actionError).toEqual({
        message:
          "Couldn't save your notification setting. Try again. If this persists, report a bug.",
        details,
      });
    },
  );

  it("sends the same setting again from the failed save's Try again", async () => {
    const written: unknown[] = [];
    let isWriteFailing = true;
    const model = modelWithWrites((body) => {
      written.push(body);
      return isWriteFailing
        ? forwardedResponse({ detail: "boom" }, 502)
        : forwardedResponse({ email_enabled: false, in_app_enabled: true });
    });
    await model.loadNotificationPreferences(ACCOUNT.user_id);
    await model.setEmailNotifications(ACCOUNT.user_id, false);
    isWriteFailing = false;

    model.actionErrorRetry?.();
    await vi.waitFor(() =>
      expect(
        model.notificationPreferencesFor(ACCOUNT.user_id).channels
          ?.email_enabled,
      ).toBe(false),
    );

    expect(written).toEqual([
      { email_enabled: false },
      { email_enabled: false },
    ]);
    expect(model.actionError).toBeNull();
    expect(model.actionErrorRetry).toBeNull();
  });

  it.each<{
    name: string;
    answer: () => Response;
    readFailure: AccountReadFailure;
  }>([
    {
      name: "an expired Imbue Cloud sign-in",
      answer: () => forwardedResponse({ detail: "Invalid token" }, 401),
      readFailure: { kind: "SESSION_REJECTED", details: "Invalid token" },
    },
    {
      name: "this window's lapsed login",
      answer: () =>
        jsonResponse(
          { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
          401,
        ),
      readFailure: {
        kind: "WINDOW_LOGIN_LAPSED",
        details: "Not authenticated",
      },
    },
  ])(
    "shows the section's read notice, not a failed save, for a write refused for $name",
    async ({ answer, readFailure }) => {
      const model = modelWithWrites(answer);
      await model.loadNotificationPreferences(ACCOUNT.user_id);

      await model.setEmailNotifications(ACCOUNT.user_id, false);

      expect(model.notificationPreferencesFor(ACCOUNT.user_id)).toEqual({
        isLoaded: true,
        channels: null,
        readFailure,
        isWriting: false,
      });
      expect(model.actionError).toBeNull();
    },
  );
});

describe("AccountsDetailModel.logOut and bug report drafts", () => {
  afterEach(() => {
    forgetHelpDrafts();
    vi.unstubAllGlobals();
  });

  it("forgets the drafts the signing-out account left, even when the sign-out fails", async () => {
    vi.stubGlobal("localStorage", memoryStorage());
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "diagnosis",
      isAgentReport: true,
    });
    new HelpModel({ accountId: "user-1" }).retainDraft();
    const model = new AccountsDetailModel(
      platformOverFetch(
        async () => new Response("Not authenticated", { status: 403 }),
      ),
      () => {},
      (callback) => callback(),
    );

    await model.logOut("user-1", "person@example.com");
    forgetHelpDrafts();

    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ accountId: "user-1" }).description).toBe("");
  });
});
