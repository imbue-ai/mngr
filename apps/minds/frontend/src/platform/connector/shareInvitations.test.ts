import { describe, expect, it } from "vitest";
import { connectorRefusalResponse, forwardedResponse } from "../../testing";
import { connectorFetcher } from "../desktop/transport";
import { createConnectorSharedMethods } from "./shared";
import { inviteAfterSendingGrants } from "./shareInvitations";

const HOST = "host-" + "a".repeat(32);
const SHARES = `/ui/api/passthrough/connector/user-1/shares/${HOST}`;
const USERS = "/ui/api/passthrough/connector/user-1/users";

interface Sent {
  line: string;
  body: unknown;
}

/** The shared methods over the desktop's connector fetcher for one account,
 * each request recorded as "METHOD path" and answered in turn. */
function harness(...answers: Array<() => Response>) {
  const sent: Sent[] = [];
  const queue = [...answers];
  const methods = createConnectorSharedMethods(
    connectorFetcher(async (path, init) => {
      sent.push({
        line: `${init?.method ?? "GET"} ${path}`,
        body:
          typeof init?.body === "string" && init.body !== ""
            ? JSON.parse(init.body)
            : null,
      });
      const answer = queue.length > 1 ? queue.shift() : queue[0];
      return (answer ?? (() => forwardedResponse({})))();
    }, "user-1"),
  );
  return { methods, sent };
}

const INVITED = { outcome: "invited", invited_at: "2026-11-25T12:00:00+00:00" };

describe("the connector's share and identity operations", () => {
  it("are each sent to the connector's own route under the account's pass-through", async () => {
    const { methods, sent } = harness();

    await methods.shareStatus.get(HOST);
    await methods.shareGrants.push(HOST, {
      workspace: { users: [], emails: ["friend@example.com"], email_domains: [] },
      services: {},
    });
    await methods.shareInvitations.invite(HOST, {
      email: "friend@example.com",
      app: null,
      link: "https://shell-r4nd.m.relay.example/",
      workspace_name: "Alpha",
      app_display_name: null,
    });
    await methods.shareInvitations.outcomes(HOST);
    await methods.shareInvitations.sendMobileAccessLink(HOST, {
      link: "https://web-r4nd.m.relay.example/",
      workspace_name: "Alpha",
      app_name: "Web",
    });
    await methods.users.get("user-2");
    await methods.users.resolve("friend+tag@example.com");

    expect(sent).toEqual([
      { line: `GET ${SHARES}/status`, body: null },
      {
        line: `PUT ${SHARES}/grants`,
        body: {
          workspace: {
            users: [],
            emails: ["friend@example.com"],
            email_domains: [],
          },
          services: {},
        },
      },
      {
        line: `POST ${SHARES}/invitations`,
        body: {
          email: "friend@example.com",
          app: null,
          link: "https://shell-r4nd.m.relay.example/",
          workspace_name: "Alpha",
          app_display_name: null,
        },
      },
      { line: `GET ${SHARES}/invitation-outcomes`, body: null },
      {
        line: `POST ${SHARES}/mobile-access-link`,
        body: {
          link: "https://web-r4nd.m.relay.example/",
          workspace_name: "Alpha",
          app_name: "Web",
        },
      },
      { line: `GET ${USERS}/user-2`, body: null },
      { line: `GET ${USERS}/resolve?email=friend%2Btag%40example.com`, body: null },
    ]);
  });
});

describe("an invitation the connector holds no grant for yet", () => {
  it("is sent again once, after the grants have been sent", async () => {
    const { methods, sent } = harness(
      () => connectorRefusalResponse("grants_out_of_date"),
      () => forwardedResponse(INVITED),
    );
    const steps: string[] = [];

    const result = await inviteAfterSendingGrants(
      () => {
        steps.push("invite");
        return methods.shareInvitations.invite(HOST, { email: "a@b.io" });
      },
      async () => {
        steps.push("send grants");
      },
    );

    expect(steps).toEqual(["invite", "send grants", "invite"]);
    expect(sent).toHaveLength(2);
    expect(result).toEqual({ ok: true, status: 200, body: INVITED });
  });

  it("answers the second refusal when the grants still have not reached the connector", async () => {
    const { methods, sent } = harness(() =>
      connectorRefusalResponse("grants_out_of_date"),
    );
    let sendCount = 0;

    const result = await inviteAfterSendingGrants(
      () => methods.shareInvitations.invite(HOST, { email: "a@b.io" }),
      async () => {
        sendCount += 1;
      },
    );

    expect(sendCount).toBe(1);
    expect(sent).toHaveLength(2);
    expect(result).toMatchObject({ ok: false, status: 409 });
  });

  it("sends no grants for an invitation that went through, or was refused for another reason", async () => {
    for (const answer of [
      () => forwardedResponse(INVITED),
      () => connectorRefusalResponse("not_invitable"),
    ]) {
      const { methods, sent } = harness(answer);
      let sendCount = 0;

      await inviteAfterSendingGrants(
        () => methods.shareInvitations.invite(HOST, { email: "a@b.io" }),
        async () => {
          sendCount += 1;
        },
      );

      expect(sendCount).toBe(0);
      expect(sent).toHaveLength(1);
    }
  });
});
