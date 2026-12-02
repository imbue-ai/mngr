// An account's plan as the desktop reads it: the shared read over the
// account's pass-through, with the backend's own part beside it.

import { describe, expect, it } from "vitest";
import {
  accountInfo,
  forwardedResponse,
  jsonResponse,
  planReadResponse,
  planReadUrls,
  platformOverFetch,
} from "../../testing";
import type { PlanReadAnswers } from "../../testing";
import { noAnswerReasonOf } from "../answers";
import { DEVICE_ACCOUNT_ID } from "../deviceAccount";
import { TextResponseBody } from "../result";
import type { RequestResult } from "../result";
import type { AccountPlanAnswer } from "./plan";
import { accountPlanViewOf } from "./planView";

const USER_ID = "user-1";
const GB = 1024 ** 3;
const [CONTEXT_URL, ACCOUNT_URL, USAGE_URL] = planReadUrls(USER_ID);

const INFO = accountInfo({
  usage: { total_bucket_bytes: 3 * GB, buckets: 2 },
  entitlements: { max_total_bucket_bytes: 25 * GB, max_buckets: 5 },
} as Partial<ReturnType<typeof accountInfo>>);

const TRIMMING = {
  trim_status: { is_running: true, detail: "Trimming", error_detail: "" },
  privacy_policy_url: "https://accounts.example.com/privacy-policy",
};

/** The plan read over a backend that answers the read's requests with
 * `answers`, or with what `override` answers for a request. */
async function read(
  answers: PlanReadAnswers,
  override: (url: string) => Response | null = () => null,
  accountId = USER_ID,
): Promise<{ result: RequestResult; urls: string[] }> {
  const urls: string[] = [];
  const platform = platformOverFetch(async (input) => {
    const url = String(input);
    urls.push(url);
    const answer = override(url) ?? planReadResponse(url, answers);
    if (answer === null) throw new Error(`no answer for ${url}`);
    return answer;
  });
  return { result: await platform.account.plan.get(accountId), urls };
}

function answerOf(result: RequestResult): AccountPlanAnswer {
  if (!result.ok) throw new Error(`the read failed with HTTP ${result.status}`);
  return result.body as AccountPlanAnswer;
}

function storageRowOf(answer: AccountPlanAnswer): {
  used: string;
  limit: string;
} {
  const row = answer.plan_view?.usage_rows.find(
    (each) => each.label === "Backup storage",
  );
  if (row === undefined) throw new Error("the plan has no storage row");
  return { used: row.used, limit: row.limit };
}

describe("an account's plan on the desktop", () => {
  it("is the connector's account answer, with the backend's part beside it", async () => {
    const { result, urls } = await read({ account: INFO, context: TRIMMING });

    expect(urls).toEqual([CONTEXT_URL, ACCOUNT_URL, USAGE_URL]);
    expect(answerOf(result)).toEqual({
      plan_view: accountPlanViewOf(INFO),
      ...TRIMMING,
    });
    expect(storageRowOf(answerOf(result))).toEqual({
      used: "3.0 GB",
      limit: "25.0 GB",
    });
  });

  it("shows the backup store's own count in place of the account's, and judges the room by it", async () => {
    const { result } = await read({
      account: INFO,
      usage: {
        used_bytes: 30 * GB,
        quota_bytes: 20 * GB,
        hard_limit_bytes: 40 * GB,
        mode: "active",
      },
    });

    expect(storageRowOf(answerOf(result))).toEqual({
      used: "30.0 GB",
      limit: "20.0 GB",
    });
    expect(answerOf(result).plan_view?.is_over_storage_quota).toBe(true);
    expect(answerOf(result).plan_view?.is_at_bucket_quota).toBe(false);
  });

  it("keeps the account's own figures when the store answers nothing it can read", async () => {
    const { result } = await read({ account: INFO }, (url) =>
      url === USAGE_URL ? forwardedResponse({ used_bytes: "many" }) : null,
    );

    expect(storageRowOf(answerOf(result))).toEqual({
      used: "3.0 GB",
      limit: "25.0 GB",
    });
  });

  it.each([
    {
      name: "an app with no Imbue Cloud",
      answer: jsonResponse(
        { error: "Imbue Cloud is not set up here", code: "NOT_CONFIGURED" },
        503,
      ),
      kind: "NOT_CONFIGURED",
      detail: "Imbue Cloud is not set up here",
    },
    {
      name: "an account that is not signed in on this computer",
      answer: jsonResponse(
        {
          error: "That account is not signed in on this computer",
          code: "UNKNOWN_ACCOUNT",
        },
        404,
      ),
      kind: "NOT_SIGNED_IN",
      detail: "That account is not signed in on this computer",
    },
    {
      name: "a session Imbue Cloud would not refresh",
      answer: jsonResponse(
        { error: "Sign in again.", code: "SESSION_REJECTED" },
        409,
      ),
      kind: "SESSION_REJECTED",
      detail: "Sign in again.",
    },
    {
      name: "a session the connector refused",
      answer: forwardedResponse({ detail: "unauthorised" }, 401),
      kind: "SESSION_REJECTED",
      detail: "unauthorised",
    },
    {
      name: "a client the connector no longer supports",
      answer: forwardedResponse(
        { detail: "This version is no longer supported" },
        426,
      ),
      kind: "CLIENT_TOO_OLD",
      detail: "This version is no longer supported",
    },
    {
      name: "an account whose email is not verified",
      answer: forwardedResponse(
        {
          detail: {
            code: "email_not_verified",
            message: "Verify your email first",
          },
        },
        403,
      ),
      kind: "EMAIL_NOT_VERIFIED",
      detail: "Verify your email first",
    },
    {
      name: "a connector that failed",
      answer: forwardedResponse({ detail: "connector returned 500" }, 500),
      kind: "FAILED",
      detail: "connector returned 500",
    },
    {
      name: "a failure that says nothing",
      answer: new Response("", { status: 502 }),
      kind: "FAILED",
      detail: "HTTP 502",
    },
  ])(
    "names why the plan could not be read: $name",
    async ({ answer, kind, detail }) => {
      const { result } = await read({ context: TRIMMING }, (url) =>
        url === ACCOUNT_URL ? answer : null,
      );

      expect(answerOf(result)).toEqual({
        plan_view: null,
        failure: { kind, detail },
        ...TRIMMING,
      });
    },
  );

  it("asks the connector nothing about the device's own account, which has no session with it", async () => {
    const { result, urls } = await read(
      { context: TRIMMING },
      () => null,
      DEVICE_ACCOUNT_ID,
    );

    expect(urls).toEqual([planReadUrls(DEVICE_ACCOUNT_ID)[0]]);
    expect(answerOf(result)).toEqual({
      plan_view: null,
      failure: {
        kind: "NOT_SIGNED_IN",
        detail:
          "The account is not in this computer's account list, or the list could not be read.",
      },
      ...TRIMMING,
    });
  });

  it.each([
    { name: "the backend's own route", url: CONTEXT_URL },
    { name: "the pass-through", url: ACCOUNT_URL },
  ])(
    "answers a refusal of the window's own login by $name as that refusal",
    async ({ url: refusing }) => {
      const { result } = await read({ account: INFO }, (url) =>
        url === refusing
          ? jsonResponse({ error: "Not authenticated" }, 401)
          : null,
      );

      expect(result).toMatchObject({
        ok: false,
        status: 401,
        body: { error: "Not authenticated" },
        answeredBy: "backend",
      });
    },
  );

  it("keeps why no response arrived from a backend that is not there", async () => {
    const platform = platformOverFetch(() => {
      throw new TypeError("Failed to fetch");
    });

    const result = await platform.account.plan.get(USER_ID);

    expect(result).toMatchObject({ ok: false, status: 0 });
    expect(noAnswerReasonOf(result)).toBe("Failed to fetch");
  });

  it("answers a body of the backend's that is no object as it came", async () => {
    const { result } = await read({ account: INFO }, (url) =>
      url === CONTEXT_URL ? new Response("<html>Bad gateway</html>") : null,
    );

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: new TextResponseBody("<html>Bad gateway</html>"),
    });
  });
});
