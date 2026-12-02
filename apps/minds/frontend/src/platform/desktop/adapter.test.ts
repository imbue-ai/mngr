// The desktop's adapter: which connector client an account is given.

import { describe, expect, it } from "vitest";
import { platformOverFetch, sharedWorkspace } from "../../testing";
import { SharedWithMeServers } from "../connector/sharedWithMe.testing";
import { DEVICE_ACCOUNT_ID } from "../deviceAccount";

const ACCOUNT_ID = "user-me";

describe("the desktop's connector client", () => {
  it("is one for an account, so what it read for one action is held for the next", async () => {
    const share = sharedWorkspace({ status: "accepted" });
    const servers = new SharedWithMeServers({
      accountId: ACCOUNT_ID,
      shares: [share],
    });
    const platform = platformOverFetch(
      async (url, init) =>
        servers.answer(String(url), init) ?? new Response("", { status: 404 }),
    );

    const first = await platform
      .connector(ACCOUNT_ID)
      ?.sharedWithMe.recordVerdict(share.share_key, "admitted");
    const second = await platform
      .connector(ACCOUNT_ID)
      ?.sharedWithMe.recordVerdict(share.share_key, "refused");

    expect(first).toMatchObject({ ok: true });
    expect(second).toMatchObject({ ok: true });
    expect(servers.entries()[share.share_key]).toMatchObject({
      last_verdict: "refused",
    });
    expect(servers.count("GET /shares/shared-with-me")).toBe(1);
    expect(servers.count("GET /sync/documents/shared_with_me")).toBe(1);
  });

  it("is none for the device's own account, which has no connector to ask", () => {
    const platform = platformOverFetch(async () => new Response("", { status: 404 }));

    expect(platform.connector(DEVICE_ACCOUNT_ID)).toBeNull();
  });
});
