// An account's profile changes: the shared code over a platform's connector
// client and its way of reading the account's identity again, and the
// desktop's wiring of both.

import { describe, expect, it, vi } from "vitest";
import {
  connectorPassthroughUrl,
  forwardedResponse,
  jsonResponse,
  ownProfile,
  platformOverConnector,
  settle,
} from "../../testing";
import { DEVICE_ACCOUNT_ID } from "../deviceAccount";
import { connectorReadFailureKindOf } from "../connector/failure";
import type { ConnectorProfile, OwnProfile } from "../connector/profile";
import type { ClientResult } from "../result";
import { createAccountProfile } from "./profile";

const USER_ID = "user-1";

const RECORD = ownProfile({
  display_name: "Alice Liddell",
  profile_picture_url: "https://pictures.example/alice-0a1b.jpg",
});

const SAVED: ClientResult<OwnProfile> = { ok: true, status: 200, body: RECORD };
const REFUSED: ClientResult<OwnProfile> = {
  ok: false,
  status: 400,
  body: { detail: "Display name must be at most 80 characters" },
  answeredBy: "upstream",
};

/** The shared profile over a connector that answers every change with `answer`, with each call it was sent and
 * each account whose identity was asked to be read again. */
function harness(
  answer: ClientResult<OwnProfile>,
  identityChanged: (accountId: string) => Promise<unknown> = () => Promise.resolve(),
) {
  const calls: unknown[][] = [];
  const reread: string[] = [];
  const connector: ConnectorProfile = {
    setDisplayName: async (displayName) => {
      calls.push(["setDisplayName", displayName]);
      return answer;
    },
    setPicture: async (picture) => {
      calls.push(["setPicture", picture]);
      return answer;
    },
    removePicture: async () => {
      calls.push(["removePicture"]);
      return answer;
    },
  };
  const profile = createAccountProfile({
    connector: (accountId) => (accountId === USER_ID ? connector : null),
    identityChanged: (accountId) => {
      reread.push(accountId);
      return identityChanged(accountId);
    },
  });
  return { profile, calls, reread };
}

describe("an account's profile changes", () => {
  it("send each change to the account's connector, and answer what it answered", async () => {
    const { profile, calls } = harness(SAVED);
    const picture = new Blob(["x"], { type: "image/jpeg" });

    expect(await profile.setDisplayName(USER_ID, "Alice Liddell")).toBe(SAVED);
    expect(await profile.setDisplayName(USER_ID, null)).toBe(SAVED);
    expect(await profile.setPicture(USER_ID, picture)).toBe(SAVED);
    expect(await profile.removePicture(USER_ID)).toBe(SAVED);

    expect(calls).toEqual([
      ["setDisplayName", "Alice Liddell"],
      ["setDisplayName", null],
      ["setPicture", picture],
      ["removePicture"],
    ]);
  });

  it("have the account's identity read again after each change that was saved", async () => {
    const { profile, reread } = harness(SAVED);

    await profile.setDisplayName(USER_ID, "Alice Liddell");
    expect(reread).toEqual([USER_ID]);
    await profile.setPicture(USER_ID, new Blob(["x"], { type: "image/jpeg" }));
    await profile.removePicture(USER_ID);

    expect(reread).toEqual([USER_ID, USER_ID, USER_ID]);
  });

  it("read nothing again after a change the connector refused", async () => {
    const { profile, reread } = harness(REFUSED);

    expect(await profile.setDisplayName(USER_ID, "x".repeat(81))).toBe(REFUSED);
    expect(await profile.setPicture(USER_ID, new Blob(["x"], { type: "image/gif" }))).toBe(REFUSED);
    expect(await profile.removePicture(USER_ID)).toBe(REFUSED);

    expect(reread).toEqual([]);
  });

  it("answer a saved change without waiting for the identity to be read again", async () => {
    // A read that never ends would otherwise hold the page's spinner for good.
    const { profile, reread } = harness(SAVED, () => new Promise(() => undefined));

    expect(await profile.setDisplayName(USER_ID, "Alice Liddell")).toBe(SAVED);
    expect(reread).toEqual([USER_ID]);
  });

  it("stay saved when the identity cannot be read again, which is logged and reported to nobody", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const failure = new Error("the backend is restarting");
    const { profile } = harness(SAVED, () => Promise.reject(failure));

    const result = await profile.setDisplayName(USER_ID, "Alice Liddell");
    await settle();

    expect(result).toBe(SAVED);
    expect(logged).toHaveBeenCalledTimes(1);
    expect(logged.mock.calls[0]).toContain(failure);
    logged.mockRestore();
  });

  it("answer an account with no connector as one that is not signed in, asking the connector and the platform nothing", async () => {
    const { profile, calls, reread } = harness(SAVED);

    const results = [
      await profile.setDisplayName(DEVICE_ACCOUNT_ID, "Local"),
      await profile.setPicture(DEVICE_ACCOUNT_ID, new Blob(["x"], { type: "image/jpeg" })),
      await profile.removePicture(DEVICE_ACCOUNT_ID),
    ];

    for (const result of results) {
      if (result.ok) throw new Error("expected the change to fail");
      expect(result.answeredBy).toBe("backend");
      expect(connectorReadFailureKindOf(result)).toBe("NOT_SIGNED_IN");
    }
    expect(calls).toEqual([]);
    expect(reread).toEqual([]);
  });
});

describe("an account's profile on the desktop", () => {
  const PROFILE_URL = connectorPassthroughUrl(USER_ID, "/accounts/api/profile");
  const PICTURE_URL = connectorPassthroughUrl(USER_ID, "/accounts/api/profile/picture");
  const REFRESH_URL = `/ui/api/accounts/${USER_ID}/identity/refresh`;

  /** The desktop's adapter over a backend whose connector pass-through answers `connector` and whose own routes
   * answer `backend`, with every request recorded as its method and path. */
  function desktop(connector: () => Response, backend?: () => Response | Promise<Response>) {
    const { platform, sent } = platformOverConnector(connector, backend);
    return { profile: platform.account.profile, lines: () => sent.map((request) => request.line) };
  }

  it("changes the name through the account's pass-through, then has the backend read the identity again", async () => {
    const { profile, lines } = desktop(() => forwardedResponse(RECORD));

    const result = await profile.setDisplayName(USER_ID, "Alice Liddell");
    await settle();

    expect(result).toEqual(SAVED);
    expect(lines()).toEqual([`PUT ${PROFILE_URL}`, `POST ${REFRESH_URL}`]);
  });

  it("sets and removes the picture through the account's pass-through, with a refresh after each", async () => {
    const { profile, lines } = desktop(() => forwardedResponse(RECORD));

    await profile.setPicture(USER_ID, new Blob(["x"], { type: "image/jpeg" }));
    await settle();
    await profile.removePicture(USER_ID);
    await settle();

    expect(lines()).toEqual([
      `PUT ${PICTURE_URL}`,
      `POST ${REFRESH_URL}`,
      `DELETE ${PICTURE_URL}`,
      `POST ${REFRESH_URL}`,
    ]);
  });

  it("asks for no refresh after a change the connector refused", async () => {
    const { profile, lines } = desktop(() => forwardedResponse({ detail: "Unsupported image type" }, 400));

    const result = await profile.setPicture(USER_ID, new Blob(["x"], { type: "image/gif" }));
    await settle();

    expect(result.ok).toBe(false);
    expect(lines()).toEqual([`PUT ${PICTURE_URL}`]);
  });

  it("keeps a change saved, and logs the refresh, when the refresh is refused or goes unanswered", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const results: ClientResult<OwnProfile>[] = [];
    for (const backend of [
      () => jsonResponse({ error: "The plugin could not read the identity." }, 502),
      () => Promise.reject(new TypeError("Failed to fetch")),
    ]) {
      const { profile } = desktop(() => forwardedResponse(RECORD), backend);

      results.push(await profile.setDisplayName(USER_ID, "Alice Liddell"));
      await settle();
    }
    const failures = logged.mock.calls.map((call) => (call.at(-1) as Error).cause);
    logged.mockRestore();

    expect(results).toEqual([SAVED, SAVED]);
    expect(failures).toMatchObject([
      { ok: false, status: 502, body: { error: "The plugin could not read the identity." } },
      { ok: false, status: 0, answeredBy: "nobody" },
    ]);
  });

  it("answers the local account, which has no session with the connector, as not signed in and sends nothing", async () => {
    const { profile, lines } = desktop(() => forwardedResponse(RECORD));

    const result = await profile.setDisplayName(DEVICE_ACCOUNT_ID, "Local");

    if (result.ok) throw new Error("expected the change to fail");
    expect(connectorReadFailureKindOf(result)).toBe("NOT_SIGNED_IN");
    expect(lines()).toEqual([]);
  });
});
