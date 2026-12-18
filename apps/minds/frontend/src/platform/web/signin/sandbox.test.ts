// The tab's client of a sandbox's own service, against a stand-in sandbox:
// what each call sends, how a refusal and an answer it cannot read come back,
// and that no call waits on a sandbox that has stopped answering.

import { describe, expect, it } from "vitest";
import { refusalCodeOf } from "../../machine/sender";
import { FakeClock } from "../fakeConnector.testing";
import { FakeSandboxHost } from "./fakeSandbox.testing";
import type { FakeSandbox } from "./fakeSandbox.testing";
import { createSandboxClient } from "./sandbox";
import type { CancellableSchedule, SandboxClient } from "./sandbox";
import { tokenSha256 } from "./secrets";

const CONTROL_TOKEN = "control-token";
const SESSION = {
  latchkey_key: "BwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwc=",
  browser_state: null,
  fingerprint_seed: "host-1",
  timezone: "Europe/Berlin",
};

interface Scene {
  clock: FakeClock;
  sandbox: FakeSandbox;
  client: SandboxClient;
}

async function scene(controlToken = CONTROL_TOKEN): Promise<Scene> {
  const clock = new FakeClock();
  const host = new FakeSandboxHost(clock.now);
  const sandbox = host.create(
    {
      controlTokenSha256: await tokenSha256(CONTROL_TOKEN),
      screenTokenSha256: await tokenSha256("screen-token"),
    },
    clock.now() + 20 * 60_000,
  );
  const schedule: CancellableSchedule = (callback, delayMs) => {
    let isCalledOff = false;
    clock.schedule(() => {
      if (!isCalledOff) callback();
    }, delayMs);
    return () => {
      isCalledOff = true;
    };
  };
  const client = createSandboxClient({
    controlUrl: sandbox.controlUrl,
    controlToken,
    fetch: host.fetch,
    schedule,
  });
  return { clock, sandbox, client };
}

const SLACK_SIGN_IN = {
  service: "slack",
  account: null,
  is_new_account: false,
  registration: null,
  method: null,
};

describe("a call to a sandbox's service", () => {
  it("names the sandbox's own address, carries the token and a JSON body, and never the page's cookies", async () => {
    const { sandbox, client } = await scene();

    const installed = await client.putSession(SESSION);
    const asked = await client.startSignIn({
      service: "slack",
      account: null,
      is_new_account: false,
      registration: null,
      method: null,
      browser: "SANDBOX",
    });
    const status = await client.signInStatus();

    expect(installed).toEqual({ ok: true, status: 200, body: { signInBrowsers: ["SANDBOX", "OWN"] } });
    expect(asked).toMatchObject({ ok: true, status: 202 });
    expect(status).toEqual({
      ok: true,
      status: 200,
      body: { state: "RUNNING", account: null, detail: null, authorizationUrl: null },
    });
    expect(sandbox.requests).toEqual([
      {
        method: "PUT",
        path: "/session",
        body: SESSION,
        authorization: `Bearer ${CONTROL_TOKEN}`,
        credentials: "omit",
      },
      {
        method: "POST",
        path: "/sign-in",
        body: {
          service: "slack",
          account: null,
          is_new_account: false,
          registration: null,
          method: null,
          browser: "SANDBOX",
        },
        authorization: `Bearer ${CONTROL_TOKEN}`,
        credentials: "omit",
      },
      {
        method: "GET",
        path: "/sign-in",
        body: null,
        authorization: `Bearer ${CONTROL_TOKEN}`,
        credentials: "omit",
      },
    ]);
  });

  it("asks the health route with no token, and reads a sandbox that is not up yet as a failure", async () => {
    const { sandbox, client } = await scene();
    sandbox.isScreenUp = false;

    const notUp = await client.health();
    sandbox.isScreenUp = true;
    const up = await client.health();

    expect(notUp).toMatchObject({ ok: false, status: 503 });
    expect(up).toMatchObject({ ok: true, body: { signInMethodsByService: { github: ["APP"] } } });
    expect(sandbox.requests.map((request) => request.authorization)).toEqual([
      "",
      "",
    ]);
  });

  it("answers the sandbox's refusal with its code", async () => {
    const stranger = await scene("another-token");
    const { client } = await scene();

    expect(refusalCodeOf(await stranger.client.signInStatus())).toBe(
      "UNAUTHORIZED",
    );
    expect(refusalCodeOf(await client.result())).toBe("NOT_SIGNED_IN");
    expect(refusalCodeOf(await client.browserState())).toBe("NOT_SIGNED_IN");
  });

  it("reads a sandbox whose health lists no sign-in methods as one that has none", async () => {
    const { sandbox, client } = await scene();
    sandbox.answerNext("GET /health", 200, {});

    expect(await client.health()).toEqual({ ok: true, status: 200, body: { signInMethodsByService: {} } });
  });

  it("reads the account a sign-in stored and the browser it left, and ends a sign-in", async () => {
    const { sandbox, client } = await scene();
    await client.putSession(SESSION);
    await client.startSignIn({
      service: "slack",
      account: null,
      is_new_account: false,
      registration: null,
      method: null,
      browser: "SANDBOX",
    });
    sandbox.succeed("me");

    const result = await client.result();
    const browserState = await client.browserState();
    const cancelled = await client.cancelSignIn();

    expect(result).toMatchObject({
      ok: true,
      body: {
        account: "me",
        bundle: {
          store: sandbox.store,
          data_format_version: sandbox.dataFormatVersion,
        },
      },
    });
    expect(browserState).toMatchObject({
      ok: true,
      body: { browser_state: sandbox.browserStateAfter },
    });
    expect(cancelled).toMatchObject({ ok: true });
    // A sign-in that succeeded a moment earlier stays succeeded.
    expect(sandbox.state).toBe("SUCCEEDED");
  });

  it("reads a sandbox from before the choice of a browser as one that offers its own alone, with no login page", async () => {
    const { sandbox, client } = await scene();
    sandbox.signInBrowsers = null;

    const installed = await client.putSession(SESSION);
    await client.startSignIn({ ...SLACK_SIGN_IN, browser: "SANDBOX" });
    const status = await client.signInStatus();

    expect(installed).toEqual({ ok: true, status: 200, body: { signInBrowsers: [] } });
    expect(status).toMatchObject({ ok: true, body: { state: "RUNNING", authorizationUrl: null } });
  });

  it("answers the login page of a sign-in in the owner's own browser once latchkey has built it, and hands its callback over", async () => {
    const { sandbox, client } = await scene();
    await client.putSession(SESSION);
    await client.startSignIn({ ...SLACK_SIGN_IN, browser: "OWN" });

    const statusBefore = await client.signInStatus();
    sandbox.openLoginPage("nonce.payload.41873");
    const statusAfter = await client.signInStatus();
    const delivered = await client.deliverCallback("code=c-7731&state=nonce.payload.41873");

    expect(statusBefore).toMatchObject({ ok: true, body: { authorizationUrl: null } });
    expect(statusAfter).toMatchObject({
      ok: true,
      body: { authorizationUrl: "https://provider.example/authorize?client_id=web&state=nonce.payload.41873" },
    });
    expect(delivered).toMatchObject({ ok: true, status: 200 });
    expect(sandbox.requests[sandbox.requests.length - 1]).toEqual({
      method: "POST",
      path: "/sign-in/callback",
      body: { parameters: "code=c-7731&state=nonce.payload.41873" },
      authorization: `Bearer ${CONTROL_TOKEN}`,
      credentials: "omit",
    });
  });

  it("reads an answer that is not of the shape it reads as a failure", async () => {
    const { sandbox, client } = await scene();
    sandbox.answerNext("GET /sign-in", 200, { state: 7 });
    sandbox.answerNext("GET /result", 200, { account: "me" });

    expect(await client.signInStatus()).toMatchObject({
      ok: false,
      status: 502,
    });
    expect(await client.result()).toMatchObject({ ok: false, status: 502 });
  });

  it("reads a request nothing answered as one nobody answered", async () => {
    const { sandbox, client } = await scene();
    sandbox.dropNext("GET /sign-in");

    expect(await client.signInStatus()).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });

  it("is given up after a time of its own, so that nothing waits on a sandbox that stopped answering", async () => {
    const { clock, sandbox, client } = await scene();
    sandbox.isDropping = true;
    let answer: unknown = null;

    void client.signInStatus().then((result) => {
      answer = result;
    });
    await clock.advance(9_000);
    const answerBeforeItsTime = answer;
    await clock.advance(1_000);

    expect(answerBeforeItsTime).toBeNull();
    expect(answer).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });
});
