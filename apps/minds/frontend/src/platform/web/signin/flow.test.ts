// The web's browser sign-in over a connector that lends sandboxes, a sandbox
// that runs the sign-in, and a machine behind the signed path: each step of
// section 4.1 of
// specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md, each
// failure and what trying again does, a tab that was out of sight, an account
// that is new, a machine that keeps no browser, a browser too large to keep,
// and each of the web's own refusals. Then a sign-in whose login page opens
// in the owner's own browser (specs/web-own-browser-sign-in/spec.md, section
// 4.8), from the address the sandbox answers to the callback it is handed.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MockInstance } from "vitest";
import {
  catalogScope,
  catalogService,
  machineCatalog,
  machineSnapshot,
} from "../../machine/fixtures.testing";
import { BROWSER_STATE_TAKE_BACK_LIMIT_BYTES } from "../../machine/operations";
import type {
  CatalogRegistration,
  CredentialsSignInAnswer,
  CredentialsSignInBody,
} from "../../machine/operations";
import { refusalCodeOf } from "../../machine/sender";
import type { SignInSession } from "../../machine/signInSession";
import type { ClientResult } from "../../result";
import { until } from "../fakeConnector.testing";
import type { FakeMachine } from "../machine/fakeMachine.testing";
import { WebWorld, count } from "../world.testing";
import type { Browser } from "../world.testing";
import type { FakeSandbox } from "./fakeSandbox.testing";
import { tokenSha256 } from "./secrets";

const SLACK: CredentialsSignInBody = {
  service: "slack",
  account: null,
  is_new_account: false,
  method: null,
};

const MACHINE_STATE = "bWFjaGluZS1zdGF0ZQ==";
const MINT = "POST /auth-sandboxes";
const MINT_IN_PROGRESS = {
  detail: {
    code: "auth_sandbox_mint_in_progress",
    message: "Another sign-in is starting.",
  },
};
const ADD = "/doorway/v1/credentials/add";
const EXPORT = "/doorway/v1/browser-state/export";
const IMPORT = "/doorway/v1/browser-state/import";
const SECOND_MS = 1_000;
const MINUTE_MS = 60 * SECOND_MS;

interface Scene {
  world: WebWorld;
  browser: Browser;
  workspaceId: string;
  machine: FakeMachine;
  /** The session the shell would draw. */
  session(): SignInSession | null;
  /** The sandbox the connector made last. */
  sandbox(): FakeSandbox;
  signIn(
    request?: CredentialsSignInBody,
  ): Promise<ClientResult<CredentialsSignInAnswer>>;
  /** Start a sign-in and wait until the browser is shown. `ending` is what
   * the sign-in answers. */
  signingIn(
    request?: CredentialsSignInBody,
  ): Promise<{ ending: Promise<ClientResult<CredentialsSignInAnswer>> }>;
  /** Have the tab learn how the sandbox's sign-in stands now: from an ask
   * that was under way, or from the next one, a second on. */
  askedAgain(): Promise<void>;
  /** Move the clock on in steps, letting what each step started settle: the
   * sandbox and the machine answer off the clock. */
  passing(ms: number, stepMs?: number): Promise<void>;
  /** Wait until every sandbox the connector made has been destroyed. */
  allDestroyed(): Promise<void>;
}

async function scene(): Promise<Scene> {
  const world = new WebWorld();
  const browser = world.openBrowser();
  await browser.openAccount();
  const { workspaceId, machine } =
    await world.createWorkspaceWithMachine(browser);
  const credentials = browser.platform.machine.credentials;
  const sandbox = (): FakeSandbox => world.connector.sandboxHost.latest;
  const session = (): SignInSession | null => credentials.signInSession();
  const signIn = (request: CredentialsSignInBody = SLACK) =>
    credentials.signIn(workspaceId, request);
  const settled = (): Promise<void> => world.sandboxesSettled();
  const passing = async (ms: number, stepMs = SECOND_MS): Promise<void> => {
    for (let passed = 0; passed < ms; passed += stepMs) {
      await settled();
      await world.clock.advance(stepMs);
    }
    await settled();
  };
  return {
    world,
    browser,
    workspaceId,
    machine,
    session,
    sandbox,
    signIn,
    async signingIn(request = SLACK) {
      const ending = signIn(request);
      await until(() => session()?.phase === "SIGNING_IN");
      // The first ask, which follows at once, has been answered too.
      await until(() => sandbox().lines().includes("GET /sign-in"));
      await settled();
      return { ending };
    },
    passing,
    async allDestroyed() {
      const { sandboxes } = world.connector.sandboxHost;
      await until(
        () =>
          sandboxes.length > 0 && sandboxes.every((each) => each.isDestroyed),
      );
    },
    async askedAgain() {
      // An ask that was under way may have brought the news already.
      await settled();
      const asked = count(sandbox().lines(), "GET /sign-in");
      const isFollowing = (): boolean => session()?.phase === "SIGNING_IN";
      if (isFollowing()) await world.clock.advance(SECOND_MS);
      await until(
        () =>
          count(sandbox().lines(), "GET /sign-in") > asked || !isFollowing(),
      );
    },
  };
}

function bodiesOf(machine: FakeMachine, path: string): unknown[] {
  return machine.carried
    .filter((each) => each.path === path)
    .map((each) => each.body);
}

function sessionsOf(sandbox: FakeSandbox): unknown[] {
  return sandbox.sessions.map((session) => session["browser_state"]);
}

function refuse(machine: FakeMachine, path: string, code: string): void {
  machine.onOperation = (inner) =>
    inner.path === path
      ? { status: 422, body: { code, error: "refused", detail: null } }
      : null;
}

describe("a sign-in from start to end", () => {
  it("claims a sandbox, shows its browser, carries the account to the machine, has the browser remembered and destroys the sandbox", async () => {
    const { world, machine, session, sandbox, signingIn, askedAgain } =
      await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    machine.snapshot = machineSnapshot({
      accounts: [{ service: "slack", account: "me", credential_type: "oauth" }],
    });

    const askedAt = world.clock.now();
    const { ending } = await signingIn();
    const shown = session();
    sandbox().succeed("me");
    await askedAgain();
    const result = await ending;

    const [exported] = bodiesOf(machine, EXPORT) as { key: string }[];
    const key = exported.key;
    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { snapshot: machine.snapshot, account: "me" },
    });
    // The key is a latchkey key: 32 bytes, base64.
    expect(atob(key)).toHaveLength(32);
    expect(
      sandbox()
        .lines()
        .filter((line) => line !== "GET /sign-in"),
    ).toEqual([
      "PUT /session",
      "PUT /session",
      "POST /sign-in",
      "GET /result",
      "GET /browser-state",
    ]);
    // Nothing of the owner's reaches the sandbox before the sign-in is asked for.
    expect(sandbox().sessions).toEqual([
      {
        latchkey_key: key,
        browser_state: null,
        fingerprint_seed: machine.hostId,
        timezone: "Europe/Berlin",
      },
      {
        latchkey_key: key,
        browser_state: MACHINE_STATE,
        fingerprint_seed: machine.hostId,
        timezone: "Europe/Berlin",
      },
    ]);
    expect(sandbox().signIns).toEqual([
      {
        service: "slack",
        account: null,
        is_new_account: false,
        registration: null,
        method: null,
        browser: "SANDBOX",
      },
    ]);
    expect(bodiesOf(machine, ADD)).toEqual([
      {
        service: "slack",
        account: "me",
        bundle: {
          store: sandbox().store,
          data_format_version: sandbox().dataFormatVersion,
          key,
        },
      },
    ]);
    expect(bodiesOf(machine, IMPORT)).toEqual([
      { key, browser_state: sandbox().browserStateAfter },
    ]);
    expect(machine.browserState).toBe(sandbox().browserStateAfter);
    expect(shown).toMatchObject({
      service: "Slack",
      phase: "SIGNING_IN",
      expiresAt: askedAt + 10 * MINUTE_MS,
      remember: { isOn: true },
      failure: null,
    });
    expect(session()).toBeNull();
    await until(() => sandbox().isDestroyed);
    expect(
      world.connector.lines().filter((line) => line.includes("auth-sandboxes")),
    ).toEqual([
      MINT,
      `POST /auth-sandboxes/${sandbox().id}/start`,
      `DELETE /auth-sandboxes/${sandbox().id}`,
    ]);
  });

  it("gives the connector the digests of its two tokens, and never a token or the key", async () => {
    const { world, machine, session, sandbox, signingIn } = await scene();
    machine.browserStateChoice = "KEEP";

    await signingIn();

    const frame = new URL(session()?.frameUrl ?? "");
    const screenToken = frame.searchParams.get("owner_token") ?? "";
    const controlToken = sandbox().requests[0].authorization.replace(
      "Bearer ",
      "",
    );
    const [{ key }] = bodiesOf(machine, EXPORT) as { key: string }[];
    const mint = world.connector.sent.find(
      (request) => request.path === "/auth-sandboxes",
    );
    expect(mint?.body).toEqual({
      control_token_sha256: await tokenSha256(controlToken),
      screen_token_sha256: await tokenSha256(screenToken),
      timezone: "Europe/Berlin",
      workspace_host_id: machine.hostId,
      channel: "stable",
    });
    // Each token is 32 bytes as URL-safe base64 without padding.
    for (const token of [screenToken, controlToken])
      expect(token).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(screenToken).not.toBe(controlToken);
    const sent = JSON.stringify(
      world.connector.sent.map((request) => [request.path, request.body]),
    );
    for (const secret of [key, screenToken, controlToken])
      expect(sent).not.toContain(secret);
    expect(
      `${frame.origin}${frame.pathname}?strip=${frame.searchParams.get("strip")}`,
    ).toBe(`${sandbox().screenUrl}/?strip=off`);
    expect(session()?.tabUrl).toBe(session()?.frameUrl);
  });

  it("names the release channel the browser follows, as a create does", async () => {
    const { world, browser, signingIn } = await scene();
    browser.channel = "beta";

    await signingIn();

    const mint = world.connector.sent.find(
      (request) => request.path === "/auth-sandboxes",
    );
    expect(mint?.body).toMatchObject({ channel: "beta" });
  });

  it("calls the sandbox with its token and without the page's cookies", async () => {
    const { sandbox, signingIn } = await scene();

    await signingIn();

    expect(sandbox().requests.map((request) => request.credentials)).toEqual(
      sandbox().requests.map(() => "omit"),
    );
    expect(
      sandbox().requests.every((request) =>
        request.authorization.startsWith("Bearer "),
      ),
    ).toBe(true);
  });

  it("names the registration of a service the machine registered itself", async () => {
    const { machine, sandbox, session, signingIn } = await scene();
    const registration: CatalogRegistration = {
      origin: "https://api.example.com",
      login: {
        url: "https://api.example.com/sso",
        flow: "cookie-capture",
        flow_params: {},
      },
      credential_header: null,
    };
    machine.catalog = machineCatalog([
      catalogService(),
      catalogService({
        name: "custom_https_api_example_com",
        display_name: "https://api.example.com/",
        kind: "REGISTERED",
        scopes: [
          catalogScope({
            scope: "custom_https_api_example_com",
            permissions: [],
          }),
        ],
        registration,
      }),
    ]);

    await signingIn({
      service: "custom_https_api_example_com",
      account: null,
      is_new_account: false,
      method: null,
    });

    expect(sandbox().signIns).toEqual([
      {
        service: "custom_https_api_example_com",
        account: null,
        is_new_account: false,
        registration,
        method: null,
        browser: "SANDBOX",
      },
    ]);
    expect(session()?.service).toBe("https://api.example.com/");
  });

  it("asks the sandbox for a service's unnamed default account with no name", async () => {
    const { sandbox, signingIn } = await scene();

    await signingIn({
      service: "slack",
      account: "",
      is_new_account: false,
      method: null,
    });

    expect(sandbox().signIns).toEqual([
      {
        service: "slack",
        account: null,
        is_new_account: false,
        registration: null,
        method: null,
        browser: "SANDBOX",
      },
    ]);
  });

  it("refuses a service the machine's catalog does not list, and leaves no sandbox behind", async () => {
    const { browser, workspaceId, session, sandbox, signIn, allDestroyed } =
      await scene();
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => (session()?.frameUrl ?? null) !== null);

    const result = await signIn({
      service: "nowhere",
      account: null,
      is_new_account: false,
      method: null,
    });

    expect(refusalCodeOf(result)).toBe("UNKNOWN_SERVICE");
    await allDestroyed();
    expect(sandbox().signIns).toEqual([]);
  });

  const GITHUB_APP: CredentialsSignInBody = {
    service: "github",
    account: null,
    is_new_account: false,
    method: "APP",
  };

  function listGithub(machine: Scene["machine"]): void {
    machine.catalog = machineCatalog([
      catalogService(),
      catalogService({ name: "github", display_name: "GitHub" }),
    ]);
  }

  it("asks a sandbox that lists the method for the service to sign in by it", async () => {
    const { machine, sandbox, signingIn } = await scene();
    listGithub(machine);

    await signingIn(GITHUB_APP);

    expect(sandbox().signIns).toEqual([
      {
        service: "github",
        account: null,
        is_new_account: false,
        registration: null,
        method: "APP",
        browser: "SANDBOX",
      },
    ]);
  });

  it.each([
    ["from before methods, which lists none", null],
    ["that lists the method for another service alone", { slack: ["APP"] }],
    ["that lists another method for the service", { github: ["OTHER"] }],
  ])("refuses a sign-in by a method in a sandbox %s, which would run the service's own, and gives the sandbox up", async (_which, listed) => {
    const { machine, browser, workspaceId, session, sandbox, signIn, allDestroyed } =
      await scene();
    listGithub(machine);
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => (session()?.frameUrl ?? null) !== null);
    sandbox().signInMethods = listed;

    const result = await signIn(GITHUB_APP);

    expect(refusalCodeOf(result)).toBe("SIGN_IN_FAILED");
    expect(result).toMatchObject({
      ok: false,
      body: { detail: expect.stringContaining("cannot sign in to GitHub that way yet") },
    });
    expect(sandbox().signIns).toEqual([]);
    await allDestroyed();
  });

  it("asks no sandbox for a method that did not say what it can do, and gives it up", async () => {
    const { machine, browser, workspaceId, session, sandbox, signIn, allDestroyed } =
      await scene();
    listGithub(machine);
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => (session()?.frameUrl ?? null) !== null);
    sandbox().dropNext("GET /health");

    const result = await signIn(GITHUB_APP);

    expect(refusalCodeOf(result)).toBe("SANDBOX_NOT_REACHED");
    expect(sandbox().signIns).toEqual([]);
    await allDestroyed();
  });

  it("draws the page again as the session changes", async () => {
    const { browser, sandbox, signingIn, askedAgain } = await scene();
    const drawnBefore = browser.redrawCount;

    const { ending } = await signingIn();
    const drawnWhileShown = browser.redrawCount;
    sandbox().succeed();
    await askedAgain();
    await ending;

    expect(drawnWhileShown).toBeGreaterThan(drawnBefore);
    expect(browser.redrawCount).toBeGreaterThan(drawnWhileShown);
  });

  it("refuses a second sign-in while one is under way", async () => {
    const { world, signIn, signingIn } = await scene();
    await signingIn();

    const second = await signIn();

    expect(second).toMatchObject({
      ok: false,
      body: { code: "SIGN_IN_FAILED" },
    });
    expect(count(world.connector.lines(), MINT)).toBe(1);
  });
});

describe("a sandbox made ready before the sign-in is asked for", () => {
  it("is claimed and given the key, loads its frame out of sight, and is the one the sign-in then runs in", async () => {
    const {
      world,
      browser,
      workspaceId,
      machine,
      session,
      sandbox,
      signingIn,
    } = await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;

    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => (session()?.frameUrl ?? null) !== null);
    const prepared = session();
    const frameUrl = prepared?.frameUrl;
    const sentBeforeAsked = sessionsOf(sandbox());
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await signingIn();

    expect(prepared).toMatchObject({
      service: null,
      phase: "PREPARING",
      expiresAt: null,
      remember: null,
    });
    expect(sentBeforeAsked).toEqual([null]);
    expect(sandbox().signIns).toHaveLength(1);
    expect(sessionsOf(sandbox())).toEqual([null, MACHINE_STATE]);
    expect(session()?.frameUrl).toBe(frameUrl);
    expect(count(world.connector.lines(), MINT)).toBe(1);
    // The session's clock starts with the sign-in, not with the claim.
    expect(world.connector.lines()).toContain(
      `POST /auth-sandboxes/${sandbox().id}/start`,
    );
  });

  it("is destroyed when nobody asks for the sign-in after all", async () => {
    const { browser, workspaceId, session, sandbox } = await scene();
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => (session()?.frameUrl ?? null) !== null);

    session()?.cancel();

    expect(session()).toBeNull();
    await until(() => sandbox().isDestroyed);
    // No browser was opened in it, so there is none to end first.
    expect(sandbox().lines()).not.toContain("POST /sign-in/cancel");
  });

  it("is destroyed when it is given up before the connector has answered the claim", async () => {
    const { world, browser, workspaceId, session, sandbox } = await scene();
    const answer = world.connector.holdNext(MINT);
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => world.connector.lines().includes(MINT));

    session()?.cancel();
    answer();

    await until(() => sandbox().isDestroyed);
    expect(sandbox().sessions).toEqual([]);
  });

  it("is given up for another workspace's, and for a sign-in to another workspace", async () => {
    const {
      world,
      browser,
      workspaceId,
      machine,
      session,
      sandbox,
      signingIn,
    } = await scene();
    const other = await world.createWorkspaceWithMachine(browser, "Beta");
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => (session()?.frameUrl ?? null) !== null);
    const first = sandbox();

    browser.platform.machine.credentials.prepareSignIn(other.workspaceId);
    await until(
      () =>
        world.connector.sandboxHost.sandboxes.length === 2 &&
        (session()?.frameUrl ?? null) !== null,
    );

    await until(() => first.isDestroyed);
    const second = sandbox();
    expect(second.sessions[0]).toMatchObject({
      fingerprint_seed: other.machine.hostId,
    });

    await signingIn();

    await until(() => second.isDestroyed);
    expect(second.signIns).toEqual([]);
    expect(world.connector.sandboxHost.sandboxes).toHaveLength(3);
    expect(sandbox().sessions[0]).toMatchObject({
      fingerprint_seed: machine.hostId,
    });
    expect(sandbox().signIns).toHaveLength(1);
  });

  it("is forgotten when its claim ends before anyone asked, and the sign-in claims another", async () => {
    const {
      world,
      browser,
      workspaceId,
      session,
      sandbox,
      signingIn,
      passing,
    } = await scene();
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => (session()?.frameUrl ?? null) !== null);
    const first = sandbox();

    await passing(20 * MINUTE_MS, MINUTE_MS);
    const afterItsClaim = session();
    await signingIn();

    expect(afterItsClaim).toBeNull();
    expect(sandbox()).not.toBe(first);
    expect(count(world.connector.lines(), MINT)).toBe(2);
  });

  it("shows nothing when it cannot be made ready, and is tried once more by the sign-in, whose failure is the answer", async () => {
    const { world, browser, workspaceId, session, signIn } = await scene();
    world.connector.answerNext(MINT, 503, {
      detail: { code: "auth_sandbox_unavailable", message: "No image." },
    });
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(
      () => count(world.connector.lines(), MINT) === 1 && session() === null,
    );

    world.connector.answerNext(MINT, 503, {
      detail: { code: "auth_sandbox_unavailable", message: "No image." },
    });
    const result = await signIn();

    expect(result).toMatchObject({
      ok: false,
      status: 503,
      body: { code: "SANDBOX_UNAVAILABLE", detail: "No image." },
    });
    expect(count(world.connector.lines(), MINT)).toBe(2);
    expect(session()).toBeNull();
  });

  it("is tried once more by a sign-in that was asked for while it was still being made ready", async () => {
    const { world, browser, workspaceId, signingIn } = await scene();
    world.connector.answerNext(MINT, 503, {
      detail: { code: "auth_sandbox_unavailable", message: "No image." },
    });
    const answer = world.connector.holdNext(MINT);
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => world.connector.lines().includes(MINT));

    const shown = signingIn();
    answer();
    await shown;

    expect(count(world.connector.lines(), MINT)).toBe(2);
  });
});

describe("a sandbox that was made for this sign-in", () => {
  it("is waited for, asked once a second whether it is up, while the layer says a browser is being prepared", async () => {
    const { world, session, sandbox, signIn, passing } = await scene();
    world.connector.isSandboxPooled = false;

    void signIn();
    await until(
      () =>
        world.connector.sandboxHost.sandboxes.length === 1 &&
        sandbox().lines().length === 1,
    );
    await until(() => session()?.service === "Slack");
    const whileWaiting = session();
    await passing(3 * SECOND_MS);
    const asked = count(sandbox().lines(), "GET /health");
    sandbox().isScreenUp = true;
    await passing(SECOND_MS);
    await until(() => session()?.phase === "SIGNING_IN");

    expect(whileWaiting).toMatchObject({
      service: "Slack",
      phase: "PREPARING",
      frameUrl: null,
    });
    expect(asked).toBe(4);
    // The health route takes no token.
    expect(sandbox().requests[0]).toMatchObject({
      path: "/health",
      authorization: "",
    });
    expect(sandbox().sessions).toHaveLength(2);
  });

  it("is given up after 180 seconds, and the sign-in says no browser could be started", async () => {
    const { world, sandbox, signIn, session, passing, allDestroyed } =
      await scene();
    world.connector.isSandboxPooled = false;

    const ending = signIn();
    await until(() => world.connector.sandboxHost.sandboxes.length === 1);
    const askedAt = world.clock.now();
    let isEnded = false;
    void ending.then(() => {
      isEnded = true;
    });
    for (let turn = 0; turn < 60 && !isEnded; turn += 1)
      await passing(10 * SECOND_MS, 10 * SECOND_MS);
    const waitedMs = world.clock.now() - askedAt;
    const result = await ending;

    expect(refusalCodeOf(result)).toBe("SANDBOX_UNAVAILABLE");
    expect(waitedMs).toBeGreaterThanOrEqual(180 * SECOND_MS);
    await allDestroyed();
    expect(sandbox().sessions).toEqual([]);
    expect(session()).toBeNull();
  });
});

describe("a claim the connector refuses", () => {
  it.each([
    [
      503,
      {
        detail: {
          code: "auth_sandbox_unavailable",
          message: "Sign-in sandboxes are not set up.",
        },
      },
      "SANDBOX_UNAVAILABLE",
    ],
    [
      429,
      { detail: { code: "auth_sandbox_limit", message: "Too many sign-ins." } },
      "SANDBOX_LIMIT",
    ],
  ])(
    "answered %i reads as the web's own refusal",
    async (status, body, code) => {
      const { world, signIn, session } = await scene();
      world.connector.answerNext(MINT, status, body);

      const result = await signIn();

      expect(refusalCodeOf(result)).toBe(code);
      expect(session()).toBeNull();
      expect(world.connector.sandboxHost.sandboxes).toEqual([]);
    },
  );

  it("is answered as the connector answered it where the web has no word of its own", async () => {
    const { world, signIn } = await scene();
    const refused = {
      detail: {
        code: "quota_exceeded",
        message: "This plan cannot share a workspace.",
      },
    };
    world.connector.answerNext(MINT, 403, refused);

    const result = await signIn();

    expect(result).toMatchObject({ ok: false, status: 403, body: refused });
    expect(count(world.connector.lines(), MINT)).toBe(1);
  });
});

describe("a claim refused while another of the account's is under way", () => {
  it("is sent again a second later, and the sign-in goes on once one is taken", async () => {
    const { world, session, signIn, passing } = await scene();
    world.connector.answerNext(MINT, 429, MINT_IN_PROGRESS);
    world.connector.answerNext(MINT, 429, MINT_IN_PROGRESS);

    const askedAt = world.clock.now();
    void signIn();
    await until(() => count(world.connector.lines(), MINT) === 1);
    const whileWaiting = session();
    for (
      let turn = 0;
      turn < 20 && count(world.connector.lines(), MINT) < 3;
      turn += 1
    )
      await passing(SECOND_MS);
    const waitedMs = world.clock.now() - askedAt;
    await until(() => session()?.phase === "SIGNING_IN");

    expect(whileWaiting).toMatchObject({ phase: "PREPARING", failure: null });
    expect(waitedMs).toBeGreaterThanOrEqual(2 * SECOND_MS);
    expect(count(world.connector.lines(), MINT)).toBe(3);
    expect(world.connector.sandboxHost.sandboxes).toHaveLength(1);
  });

  it("is answered as the connector answered it once it has been sent again ten times", async () => {
    const { world, session, signIn } = await scene();
    for (let sent = 0; sent < 11; sent += 1)
      world.connector.answerNext(MINT, 429, MINT_IN_PROGRESS);

    const askedAt = world.clock.now();
    const result = await world.followed(signIn());

    expect(result).toMatchObject({
      ok: false,
      status: 429,
      body: MINT_IN_PROGRESS,
    });
    expect(count(world.connector.lines(), MINT)).toBe(11);
    expect(world.clock.now() - askedAt).toBeGreaterThanOrEqual(10 * SECOND_MS);
    expect(session()).toBeNull();
    expect(world.connector.sandboxHost.sandboxes).toEqual([]);
  });

  it("is not sent again once the sign-in is ended while it waits", async () => {
    const { world, session, signIn, passing } = await scene();
    world.connector.answerNext(MINT, 429, MINT_IN_PROGRESS);

    const ending = signIn();
    await until(() => count(world.connector.lines(), MINT) === 1);
    // The refusal has been read, and the wait before the next mint begun.
    await passing(0);
    session()?.cancel();
    const result = await ending;
    await passing(3 * SECOND_MS);

    expect(refusalCodeOf(result)).toBe("SIGN_IN_CANCELLED");
    expect(session()).toBeNull();
    expect(count(world.connector.lines(), MINT)).toBe(1);
    expect(world.connector.sandboxHost.sandboxes).toEqual([]);
  });
});

describe("a machine a sign-in cannot be delivered to", () => {
  it("is refused as any operation its doorway does not name, before a sandbox is claimed", async () => {
    const { world, machine, signIn } = await scene();
    machine.operations = machine.operations.filter(
      (operation) => operation !== "credentials.add",
    );

    const result = await signIn();

    expect(refusalCodeOf(result)).toBe("OPERATION_NOT_SERVED");
    expect(world.connector.lines()).not.toContain(MINT);
  });
});

describe("following a sign-in", () => {
  it("asks the sandbox how it stands once a second while the tab is seen", async () => {
    const { sandbox, signingIn, passing } = await scene();
    await signingIn();
    await until(() => count(sandbox().lines(), "GET /sign-in") === 1);

    await passing(3 * SECOND_MS);

    await until(() => count(sandbox().lines(), "GET /sign-in") === 4);
  });

  it("asks nothing while the tab is out of sight, and asks at once when it is seen again", async () => {
    const { browser, sandbox, signingIn, passing } = await scene();
    const { ending } = await signingIn();
    await until(() => count(sandbox().lines(), "GET /sign-in") === 1);

    browser.setVisible(false);
    await passing(5 * MINUTE_MS, 10 * SECOND_MS);
    const askedWhileHidden = count(sandbox().lines(), "GET /sign-in");
    // The person finished logging in while they were away.
    sandbox().succeed("me");
    browser.setVisible(true);
    const result = await ending;

    // The wait that was under way when the tab was hidden ends in one more ask, and none follows it.
    expect(askedWhileHidden).toBeLessThanOrEqual(2);
    expect(count(sandbox().lines(), "GET /sign-in")).toBe(askedWhileHidden + 1);
    expect(result).toMatchObject({ ok: true, body: { account: "me" } });
  });

  it("goes on asking after an ask that got no answer", async () => {
    const { sandbox, session, signingIn, askedAgain } = await scene();
    const { ending } = await signingIn();
    await until(() => count(sandbox().lines(), "GET /sign-in") === 1);

    sandbox().dropNext("GET /sign-in");
    await askedAgain();
    const phaseAfterTheDrop = session()?.phase;
    sandbox().succeed();
    await askedAgain();

    expect(phaseAfterTheDrop).toBe("SIGNING_IN");
    expect(await ending).toMatchObject({ ok: true });
  });

  it("says the sandbox stopped answering once it has not answered five times, and asks again on a retry", async () => {
    const { world, sandbox, session, signingIn, passing } = await scene();
    const { ending } = await signingIn();
    await until(() => count(sandbox().lines(), "GET /sign-in") === 1);

    sandbox().isDropping = true;
    for (
      let turn = 0;
      turn < 120 && session()?.phase === "SIGNING_IN";
      turn += 1
    )
      await passing(SECOND_MS);
    const failed = session();
    sandbox().isDropping = false;
    sandbox().succeed();
    failed?.retry();

    expect(failed).toMatchObject({
      phase: "FAILED",
      failure: { body: { code: "SANDBOX_NOT_REACHED" } },
    });
    expect(world.connector.lines()).toContain(
      `GET /auth-sandboxes/${sandbox().id}`,
    );
    expect(await ending).toMatchObject({ ok: true });
  });

  it("says its time ran out for a sandbox the connector says is gone", async () => {
    const { sandbox, session, signingIn, passing } = await scene();
    await signingIn();
    await until(() => count(sandbox().lines(), "GET /sign-in") === 1);

    sandbox().isDestroyed = true;
    for (
      let turn = 0;
      turn < 30 && session()?.phase === "SIGNING_IN";
      turn += 1
    )
      await passing(SECOND_MS);

    expect(session()).toMatchObject({ phase: "EXPIRED", frameUrl: null });
  });
});

describe("a login that fails", () => {
  it("is shown with latchkey's reason, and is tried again in the same sandbox", async () => {
    const { world, machine, sandbox, session, signingIn, askedAgain } =
      await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    const { ending } = await signingIn();

    sandbox().fail("The login window was closed.");
    await askedAgain();
    await until(() => session()?.phase === "FAILED");
    const failed = session();
    failed?.retry();
    await until(() => session()?.phase === "SIGNING_IN");
    sandbox().succeed("me");
    await askedAgain();
    const result = await ending;

    expect(failed).toMatchObject({
      phase: "FAILED",
      failure: {
        ok: false,
        body: {
          code: "SIGN_IN_FAILED",
          detail: "The login window was closed.",
        },
      },
    });
    // The session is sent again before the second try, as a sandbox takes one after a sign-in that failed.
    expect(sessionsOf(sandbox())).toEqual([null, MACHINE_STATE, MACHINE_STATE]);
    expect(sandbox().signIns).toHaveLength(2);
    expect(count(world.connector.lines(), MINT)).toBe(1);
    expect(result).toMatchObject({ ok: true, body: { account: "me" } });
  });

  it("reads as a sign-in that failed when the sandbox's service started again and lost it", async () => {
    const { sandbox, session, signingIn, askedAgain } = await scene();
    await signingIn();

    sandbox().state = "IDLE";
    await askedAgain();
    await until(() => session()?.phase === "FAILED");

    expect(session()?.failure).toMatchObject({
      body: { code: "SIGN_IN_FAILED" },
    });
  });
});

describe("ending a sign-in", () => {
  it("from the layer ends the sandbox's browser, destroys the sandbox and answers that the sign-in was cancelled", async () => {
    const { world, sandbox, session, signingIn } = await scene();
    const { ending } = await signingIn();

    session()?.cancel();
    const result = await ending;

    expect(refusalCodeOf(result)).toBe("SIGN_IN_CANCELLED");
    expect(session()).toBeNull();
    await until(() => sandbox().isDestroyed);
    expect(sandbox().lines()).toContain("POST /sign-in/cancel");
    expect(sandbox().state).toBe("CANCELLED");
    expect(world.connector.lines()).toContain(
      `DELETE /auth-sandboxes/${sandbox().id}`,
    );
  });

  it("from the dialog that asked for it does the same", async () => {
    const { browser, workspaceId, sandbox, signingIn } = await scene();
    const { ending } = await signingIn();

    const cancelled =
      await browser.platform.machine.credentials.cancelSignIn(workspaceId);
    const again =
      await browser.platform.machine.credentials.cancelSignIn(workspaceId);

    expect(cancelled).toMatchObject({ ok: true });
    expect(again).toMatchObject({ ok: true });
    expect(refusalCodeOf(await ending)).toBe("SIGN_IN_CANCELLED");
    await until(() => sandbox().isDestroyed);
  });

  it("after a login that failed answers that the sign-in was cancelled", async () => {
    const { sandbox, session, signingIn, askedAgain } = await scene();
    const { ending } = await signingIn();
    sandbox().fail(null);
    await askedAgain();
    await until(() => session()?.phase === "FAILED");

    session()?.cancel();

    expect(refusalCodeOf(await ending)).toBe("SIGN_IN_CANCELLED");
  });
});

describe("a session whose time runs out", () => {
  it("ends the sandbox's browser, destroys the sandbox, and says so until the person starts over or closes it", async () => {
    const { world, sandbox, session, signingIn, passing } = await scene();
    const { ending } = await signingIn();
    const first = sandbox();
    // A sandbox outlives its session by a moment: the connector's sweep is not instant.
    first.endsAt += MINUTE_MS;

    await passing(10 * MINUTE_MS, 10 * SECOND_MS);
    await until(() => session()?.phase === "EXPIRED");
    const expired = session();
    expired?.retry();
    await until(() => session()?.phase === "SIGNING_IN");
    const second = sandbox();
    await passing(10 * MINUTE_MS, 10 * SECOND_MS);
    await until(() => session()?.phase === "EXPIRED");
    session()?.cancel();
    const result = await ending;

    expect(expired).toMatchObject({
      phase: "EXPIRED",
      frameUrl: null,
      expiresAt: null,
      failure: { body: { code: "SANDBOX_EXPIRED" } },
    });
    expect(first.lines()).toContain("POST /sign-in/cancel");
    expect(world.connector.lines()).toContain(
      `DELETE /auth-sandboxes/${first.id}`,
    );
    expect(second).not.toBe(first);
    expect(second.signIns).toHaveLength(1);
    expect(refusalCodeOf(result)).toBe("SANDBOX_EXPIRED");
    expect(session()).toBeNull();
  });

  it("keeps what the person set of remembering the browser when they start over", async () => {
    const { machine, sandbox, session, signingIn, passing, askedAgain } =
      await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    const { ending } = await signingIn();
    sandbox().endsAt += MINUTE_MS;
    session()?.remember?.set(false);

    await passing(10 * MINUTE_MS, 10 * SECOND_MS);
    await until(() => session()?.phase === "EXPIRED");
    session()?.retry();
    await until(() => session()?.phase === "SIGNING_IN");
    const isOn = session()?.remember?.isOn;
    sandbox().succeed();
    await askedAgain();
    await ending;

    expect(isOn).toBe(false);
    expect(machine.browserStateChoice).toBe("DISCARD");
    expect(machine.browserState).toBeNull();
  });

  it("takes the account of a sign-in that had succeeded by then", async () => {
    const { browser, sandbox, signingIn, passing } = await scene();
    const { ending } = await signingIn();
    await until(() => count(sandbox().lines(), "GET /sign-in") === 1);
    // Nobody sees the tab, so nothing asks how the sign-in stands until its time is up.
    browser.setVisible(false);
    await passing(2 * SECOND_MS);
    sandbox().succeed("me");
    sandbox().endsAt += MINUTE_MS;

    await passing(10 * MINUTE_MS, 10 * SECOND_MS);

    expect(await ending).toMatchObject({ ok: true, body: { account: "me" } });
  });
});

describe("a delivery that does not reach the machine", () => {
  it("keeps the sandbox, and is delivered again without a second login", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    const { ending } = await signingIn();
    refuse(machine, ADD, "INTERNAL_ERROR");

    sandbox().succeed("me");
    await askedAgain();
    await until(() => session()?.phase === "FAILED");
    const failed = session();
    const wasDestroyed = sandbox().isDestroyed;
    machine.onOperation = () => null;
    failed?.retry();
    const result = await ending;

    expect(failed?.failure).toMatchObject({
      status: 422,
      body: { code: "INTERNAL_ERROR" },
    });
    expect(wasDestroyed).toBe(false);
    expect(result).toMatchObject({ ok: true, body: { account: "me" } });
    expect(sandbox().signIns).toHaveLength(1);
    expect(count(sandbox().lines(), "GET /result")).toBe(1);
    expect(bodiesOf(machine, ADD)).toHaveLength(2);
  });

  it("reads the sandbox's result again when that is what failed", async () => {
    const { sandbox, session, signingIn, askedAgain } = await scene();
    const { ending } = await signingIn();
    sandbox().dropNext("GET /result");

    sandbox().succeed("me");
    await askedAgain();
    await until(() => session()?.phase === "FAILED");
    const failed = session();
    failed?.retry();

    expect(failed?.failure).toMatchObject({
      body: { code: "SANDBOX_NOT_REACHED" },
    });
    expect(await ending).toMatchObject({ ok: true });
    expect(count(sandbox().lines(), "GET /result")).toBe(2);
  });

  it("says the account is being delivered while the machine has not answered", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    const { ending } = await signingIn();
    const release = machine.holdOperation(ADD);

    sandbox().succeed("me");
    await askedAgain();
    await until(() => session()?.phase === "DELIVERING");
    release();

    expect(await ending).toMatchObject({ ok: true });
  });
});

describe("a sign-in of an account that is new", () => {
  it("starts from an empty browser, offers no remembering, and neither takes the machine's browser nor brings one back", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;

    const { ending } = await signingIn({
      service: "slack",
      account: null,
      is_new_account: true,
      method: null,
    });
    const remember = session()?.remember;
    sandbox().succeed("second");
    await askedAgain();
    const result = await ending;

    expect(remember).toBeNull();
    expect(sessionsOf(sandbox())).toEqual([null, null]);
    expect(sandbox().signIns[0]).toMatchObject({ is_new_account: true });
    expect(sandbox().lines()).not.toContain("GET /browser-state");
    expect(bodiesOf(machine, IMPORT)).toEqual([]);
    expect(machine.browserState).toBe(MACHINE_STATE);
    expect(result).toMatchObject({ ok: true, body: { account: "second" } });
  });
});

describe("a machine whose doorway serves no browser state", () => {
  it("is asked for none, signs in from an empty browser and offers no remembering", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.operations = machine.operations.filter(
      (operation) => !operation.startsWith("browser-state."),
    );

    const { ending } = await signingIn();
    const remember = session()?.remember;
    sandbox().succeed("me");
    await askedAgain();
    const result = await ending;

    expect(remember).toBeNull();
    expect(
      machine.lines().filter((line) => line.includes("browser-state")),
    ).toEqual([]);
    expect(sessionsOf(sandbox())).toEqual([null, null]);
    expect(sandbox().lines()).not.toContain("GET /browser-state");
    expect(result).toMatchObject({ ok: true, body: { account: "me" } });
    expect(session()).toBeNull();
  });
});

describe("what the machine keeps of the browser", () => {
  it("starts on unless the machine's owner chose to keep none", async () => {
    const kept = await scene();
    kept.machine.browserStateChoice = "KEEP";
    const neverAsked = await scene();
    const discarded = await scene();
    discarded.machine.browserStateChoice = "DISCARD";

    await kept.signingIn();
    await neverAsked.signingIn();
    await discarded.signingIn();

    expect(kept.session()?.remember?.isOn).toBe(true);
    expect(neverAsked.session()?.remember?.isOn).toBe(true);
    expect(discarded.session()?.remember?.isOn).toBe(false);
  });

  it("is the sandbox's browser once the person turns remembering on", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "DISCARD";
    const { ending } = await signingIn();

    session()?.remember?.set(true);
    const isOn = session()?.remember?.isOn;
    sandbox().succeed();
    await askedAgain();
    await ending;

    expect(isOn).toBe(true);
    expect(machine.browserStateChoice).toBe("KEEP");
    expect(machine.browserState).toBe(sandbox().browserStateAfter);
  });

  it("is nothing once the person turns remembering off, which the machine is told", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    const { ending } = await signingIn();

    session()?.remember?.set(false);
    sandbox().succeed();
    await askedAgain();
    await ending;

    const [{ key }] = bodiesOf(machine, EXPORT) as { key: string }[];
    expect(bodiesOf(machine, IMPORT)).toEqual([{ key, browser_state: null }]);
    expect(sandbox().lines()).not.toContain("GET /browser-state");
    expect(machine.browserStateChoice).toBe("DISCARD");
    expect(machine.browserState).toBeNull();
  });

  it("is the sandbox's browser for a machine whose owner was never asked and left remembering on", async () => {
    const { machine, sandbox, signingIn, askedAgain } = await scene();
    const { ending } = await signingIn();

    sandbox().succeed();
    await askedAgain();
    await ending;

    expect(machine.browserStateChoice).toBe("KEEP");
    expect(machine.browserState).toBe(sandbox().browserStateAfter);
  });

  it("is recorded as nothing for a machine whose owner was never asked and turned remembering off", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    const { ending } = await signingIn();

    session()?.remember?.set(false);
    sandbox().succeed();
    await askedAgain();
    await ending;

    expect(sandbox().lines()).not.toContain("GET /browser-state");
    expect(machine.browserStateChoice).toBe("DISCARD");
    expect(machine.browserState).toBeNull();
  });

  it("is left alone for a machine whose owner already chose to keep none", async () => {
    const { machine, sandbox, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "DISCARD";
    const { ending } = await signingIn();

    sandbox().succeed();
    await askedAgain();
    await ending;

    expect(bodiesOf(machine, IMPORT)).toEqual([]);
  });

  it("is not asked of a machine that did not say what it keeps", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    refuse(machine, EXPORT, "INTERNAL_ERROR");

    const { ending } = await signingIn();
    const remember = session()?.remember;
    machine.onOperation = () => null;
    sandbox().succeed();
    await askedAgain();
    const result = await ending;

    // The machine's browser is left as it is: forgetting it for want of an answer would lose it.
    expect(remember).toBeNull();
    expect(bodiesOf(machine, IMPORT)).toEqual([]);
    expect(machine.browserState).toBe(MACHINE_STATE);
    expect(result).toMatchObject({ ok: true });
  });
});

describe("a browser that is not remembered", () => {
  /** The console line a browser the machine could not keep, or could not forget, is reported with (D15). */
  let warn: MockInstance<typeof console.warn>;

  beforeEach(() => {
    warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
  });

  afterEach(() => {
    warn.mockRestore();
  });

  /** What was warned, each call's sentence. */
  function warnings(): string[] {
    return warn.mock.calls.map((call) => String(call[0]));
  }

  it("is not sent when it holds more than a machine takes back, and the sign-in ends all the same", async () => {
    const { machine, sandbox, session, signingIn, askedAgain, allDestroyed } =
      await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    const { ending } = await signingIn();
    // One byte over the limit, as base64.
    sandbox().browserStateAfter = btoa(
      "a".repeat(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES + 1),
    );

    sandbox().succeed("me");
    await askedAgain();
    const result = await ending;

    expect(result).toMatchObject({ ok: true, body: { account: "me" } });
    expect(bodiesOf(machine, IMPORT)).toEqual([]);
    expect(machine.browserState).toBe(MACHINE_STATE);
    expect(session()).toBeNull();
    expect(warnings()).toEqual([
      "The sign-in browser was not remembered: it holds more than a workspace takes back",
    ]);
    await allDestroyed();
  });

  // Carrying 4 MiB of browser state through the flow takes under a second
  // alone, but past the default time on a machine busy with the other files.
  it(
    "is sent when it is exactly as large as a machine takes back",
    { timeout: 20_000 },
    async () => {
      const { machine, sandbox, signingIn, askedAgain } = await scene();
      machine.browserStateChoice = "KEEP";
      const { ending } = await signingIn();
      sandbox().browserStateAfter = btoa(
        "a".repeat(BROWSER_STATE_TAKE_BACK_LIMIT_BYTES),
      );

      sandbox().succeed();
      await askedAgain();
      await ending;

      expect(machine.browserState).toBe(sandbox().browserStateAfter);
      expect(warnings()).toEqual([]);
    },
  );

  it.each([
    [
      "the machine refuses it",
      (machine: FakeMachine) =>
        refuse(machine, IMPORT, "BROWSER_STATE_UNREADABLE"),
      "the workspace refused it",
    ],
    [
      "the sandbox does not hand it out",
      (_machine: FakeMachine, sandbox: FakeSandbox) =>
        sandbox.dropNext("GET /browser-state"),
      "the sandbox's browser state could not be read",
    ],
    [
      "the sandbox has none",
      (_machine: FakeMachine, sandbox: FakeSandbox) => {
        sandbox.browserStateAfter = null;
      },
      "the sandbox handed out no browser state",
    ],
  ])("does not fail the sign-in when %s", async (_name, arrange, reason) => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    const { ending } = await signingIn();
    arrange(machine, sandbox());

    sandbox().succeed("me");
    await askedAgain();
    const result = await ending;

    expect(result).toMatchObject({ ok: true, body: { account: "me" } });
    expect(session()).toBeNull();
    expect(machine.browserState).toBe(MACHINE_STATE);
    expect(warnings()).toEqual([
      `The sign-in browser was not remembered: ${reason}`,
    ]);
  });

  it("ends the sign-in when the machine could not be told to forget the browser it remembers", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "KEEP";
    machine.browserState = MACHINE_STATE;
    const { ending } = await signingIn();
    session()?.remember?.set(false);
    refuse(machine, IMPORT, "INTERNAL_ERROR");

    sandbox().succeed("me");
    await askedAgain();
    const result = await ending;

    expect(result).toMatchObject({ ok: true });
    expect(session()).toBeNull();
    expect(machine.browserState).toBe(MACHINE_STATE);
    expect(warnings()).toEqual([
      "The workspace could not be told to forget its sign-in browser",
    ]);
  });

  it("answers with the account when the layer is closed while the machine is still being told", async () => {
    const { machine, sandbox, session, signingIn, askedAgain } = await scene();
    machine.browserStateChoice = "KEEP";
    const { ending } = await signingIn();
    machine.holdOperation(IMPORT);

    sandbox().succeed("me");
    await askedAgain();
    await until(() => session()?.phase === "REMEMBERING");
    session()?.cancel();

    expect(await ending).toMatchObject({ ok: true, body: { account: "me" } });
    expect(session()).toBeNull();
  });
});

describe("a sign-in in the owner's own browser", () => {
  const NOTION: CredentialsSignInBody = {
    service: "notion-mcp",
    account: null,
    is_new_account: false,
    method: null,
  };
  const STATE = "7b1d0c52.cGF5bG9hZA.41873";
  const CALLBACK = `code=c-7731&state=${STATE}`;
  const CALLBACK_KEY = `minds.signInCallback.${STATE}`;
  const CALLBACK_ROUTE = "POST /sign-in/callback";

  /** A scene whose machine lists a service that signs in through a plain
   * redirect, and keeps a browser it would hand to a sandbox. */
  async function ownBrowserScene(): Promise<Scene> {
    const made = await scene();
    made.machine.catalog = machineCatalog([
      catalogService(),
      catalogService({
        name: "notion-mcp",
        display_name: "Notion",
        sign_in: {
          is_browser_supported: true,
          is_system_browser_supported: true,
          credential_fields: [],
        },
      }),
    ]);
    made.machine.browserStateChoice = "KEEP";
    made.machine.browserState = MACHINE_STATE;
    return made;
  }

  /** Start a sign-in and wait until the tab has the login page's address. */
  async function withLoginPage(made: Scene): Promise<{ ending: Promise<ClientResult<CredentialsSignInAnswer>> }> {
    const started = await made.signingIn(NOTION);
    made.sandbox().openLoginPage(STATE);
    await made.askedAgain();
    await until(() => made.session()?.ownBrowser?.url != null);
    return started;
  }

  it("opens no browser of the sandbox's, hands the callback over, carries the account to the machine and remembers nothing", async () => {
    const made = await ownBrowserScene();
    const { world, machine, session, sandbox, signingIn, askedAgain, allDestroyed } = made;
    machine.snapshot = machineSnapshot({
      accounts: [{ service: "notion-mcp", account: "me", credential_type: "oauth" }],
    });

    const { ending } = await signingIn(NOTION);
    const shownBeforeTheAddress = session();
    sandbox().openLoginPage(STATE);
    await askedAgain();
    await until(() => session()?.ownBrowser?.url != null);
    const shownWithTheAddress = session();
    sandbox().endsAfterCallback = { account: "me" };
    const sentence = world.visitCallbackAddress(`#${CALLBACK}`);
    const result = await world.followed(ending);
    await allDestroyed();

    expect(shownBeforeTheAddress).toMatchObject({
      service: "Notion",
      phase: "SIGNING_IN",
      frameUrl: null,
      tabUrl: null,
      remember: null,
      ownBrowser: { url: null, isOpened: false },
    });
    expect(shownWithTheAddress?.ownBrowser?.url).toBe(sandbox().authorizationUrl);
    expect(sentence).toBe("You're almost done. Go back to the Imbue Studio tab to finish. You can close this tab.");
    expect(result).toEqual({ ok: true, status: 200, body: { snapshot: machine.snapshot, account: "me" } });
    // One session, sent while the sandbox was made ready: the browser the machine handed out never leaves the tab.
    expect(sandbox().lines().filter((line) => line !== "GET /sign-in")).toEqual([
      "PUT /session",
      "POST /sign-in",
      CALLBACK_ROUTE,
      "GET /result",
    ]);
    expect(sessionsOf(sandbox())).toEqual([null]);
    expect(sandbox().signIns).toEqual([
      { service: "notion-mcp", account: null, is_new_account: false, registration: null, method: null, browser: "OWN" },
    ]);
    expect(sandbox().callbacks).toEqual([CALLBACK]);
    expect(bodiesOf(machine, ADD)).toHaveLength(1);
    expect(bodiesOf(machine, IMPORT)).toEqual([]);
    expect(machine.browserState).toBe(MACHINE_STATE);
    expect(world.originStorage.getItem(CALLBACK_KEY)).toBeNull();
    expect(session()).toBeNull();
  });

  it("is drawn with no frame as soon as it is asked for, before the sandbox has said what it offers", async () => {
    const { world, browser, workspaceId, session, signIn } = await ownBrowserScene();
    // The page that asks for the sign-in has read the catalog.
    await browser.platform.machine.state.catalog(workspaceId);
    world.connector.holdNext(MINT);

    void signIn(NOTION);
    const shown = session();
    session()?.cancel();

    expect(shown).toMatchObject({ service: "Notion", phase: "PREPARING", frameUrl: null, ownBrowser: { url: null } });
  });

  it("loads the sandbox's browser out of sight while it is made ready ahead, and drops the frame once the sign-in is asked for", async () => {
    const { browser, workspaceId, session, sandbox, signingIn } = await ownBrowserScene();
    browser.platform.machine.credentials.prepareSignIn(workspaceId);
    await until(() => session()?.frameUrl != null);
    const readyAhead = session();

    await signingIn(NOTION);

    expect(readyAhead).toMatchObject({ service: null, ownBrowser: null });
    expect(session()).toMatchObject({ service: "Notion", frameUrl: null, ownBrowser: { url: null } });
    expect(sandbox().signIns[0]?.["browser"]).toBe("OWN");
  });

  it.each<[string, string[] | null]>([
    ["offers its own browser alone", ["SANDBOX"]],
    ["is from before it said what it offers", null],
  ])("runs in the sandbox's browser where the sandbox %s", async (_case, offered) => {
    const { world, session, sandbox, signingIn } = await ownBrowserScene();
    world.connector.sandboxHost.signInBrowsers = offered;

    await signingIn(NOTION);

    expect(session()?.ownBrowser).toBeNull();
    expect(session()?.frameUrl).toContain(sandbox().screenUrl);
    expect(sandbox().signIns[0]?.["browser"]).toBe("SANDBOX");
    expect(sessionsOf(sandbox())).toEqual([null, MACHINE_STATE]);
  });

  it("runs another account of the service in the sandbox's empty browser", async () => {
    const { session, sandbox, signingIn } = await ownBrowserScene();

    await signingIn({ ...NOTION, is_new_account: true });

    expect(session()?.ownBrowser).toBeNull();
    expect(sandbox().signIns[0]).toMatchObject({ browser: "SANDBOX", is_new_account: true });
  });

  it.each(["http://provider.example/authorize", "javascript:alert(1)//", "not an address"])(
    "opens nothing for the address %s, ends the login the sandbox waits on, and starts another on a retry",
    async (address) => {
      const { session, sandbox, signingIn, askedAgain } = await ownBrowserScene();
      await signingIn(NOTION);

      sandbox().authorizationUrl = `${address}?state=${STATE}`;
      await askedAgain();
      await until(() => session()?.phase === "FAILED");
      const failed = session();
      failed?.retry();
      await until(() => session()?.phase === "SIGNING_IN");

      expect(failed).toMatchObject({ ownBrowser: { url: null }, failure: { body: { code: "SIGN_IN_FAILED" } } });
      expect(sandbox().lines()).toContain("POST /sign-in/cancel");
      expect(sandbox().signIns.map((asked) => asked["browser"])).toEqual(["OWN", "OWN"]);
    },
  );

  it("opens nothing for an address with no state to tell its callback by", async () => {
    const { session, sandbox, signingIn, askedAgain } = await ownBrowserScene();
    await signingIn(NOTION);

    sandbox().authorizationUrl = "https://provider.example/authorize?client_id=web";
    await askedAgain();
    await until(() => session()?.phase === "FAILED");

    expect(session()).toMatchObject({ ownBrowser: { url: null }, failure: { body: { code: "SIGN_IN_FAILED" } } });
  });

  it("notes that the owner opened the login page", async () => {
    const made = await ownBrowserScene();
    await withLoginPage(made);

    made.session()?.ownBrowser?.markOpened();

    expect(made.session()?.ownBrowser).toMatchObject({ url: made.sandbox().authorizationUrl, isOpened: true });
  });

  it("takes the callback when the tab hears of the entry, though nobody looks at it", async () => {
    const made = await ownBrowserScene();
    const { world, browser, sandbox } = made;
    const { ending } = await withLoginPage(made);
    browser.setVisible(false);
    await made.passing(5 * SECOND_MS);

    world.visitCallbackAddress(`#${CALLBACK}`);
    const result = await world.followed(ending);

    expect(sandbox().callbacks).toEqual([CALLBACK]);
    expect(result).toMatchObject({ ok: true });
  });

  it("takes a callback it did not hear of when the tab is seen again", async () => {
    const made = await ownBrowserScene();
    const { world, browser, sandbox } = made;
    const { ending } = await withLoginPage(made);
    browser.setVisible(false);
    await made.passing(5 * SECOND_MS);

    world.visitCallbackAddress(`#${CALLBACK}`, false);
    await made.passing(30 * SECOND_MS);
    const handedOverWhileHidden = [...sandbox().callbacks];
    browser.setVisible(true);
    const result = await world.followed(ending);

    expect(handedOverWhileHidden).toEqual([]);
    expect(sandbox().callbacks).toEqual([CALLBACK]);
    expect(result).toMatchObject({ ok: true });
  });

  it("takes a callback it did not hear of the next time it asks the sandbox", async () => {
    const made = await ownBrowserScene();
    const { world, sandbox } = made;
    const { ending } = await withLoginPage(made);

    world.visitCallbackAddress(`#${CALLBACK}`, false);
    const handedOverAtOnce = [...sandbox().callbacks];
    const result = await world.followed(ending);

    expect(handedOverAtOnce).toEqual([]);
    expect(sandbox().callbacks).toEqual([CALLBACK]);
    expect(result).toMatchObject({ ok: true });
  });

  it("leaves the entry of another tab's sign-in alone", async () => {
    const made = await ownBrowserScene();
    const { world, sandbox, session } = made;
    await withLoginPage(made);
    const otherState = "0aa3f6c1.cGF5bG9hZA.50112";

    world.visitCallbackAddress(`#code=c-9&state=${otherState}`);
    await made.passing(5 * SECOND_MS);

    expect(sandbox().callbacks).toEqual([]);
    expect(sandbox().lines()).not.toContain(CALLBACK_ROUTE);
    expect(world.originStorage.getItem(`minds.signInCallback.${otherState}`)).not.toBeNull();
    expect(session()?.phase).toBe("SIGNING_IN");
  });

  it("keeps the entry of a handover that was not answered, and hands it over again", async () => {
    const made = await ownBrowserScene();
    const { world, sandbox } = made;
    const { ending } = await withLoginPage(made);
    sandbox().dropNext(CALLBACK_ROUTE);

    world.visitCallbackAddress(`#${CALLBACK}`);
    await until(() => count(sandbox().lines(), CALLBACK_ROUTE) === 1);
    await world.sandboxesSettled();
    const keptAfterTheDrop = world.originStorage.getItem(CALLBACK_KEY);
    const result = await world.followed(ending);

    expect(keptAfterTheDrop).not.toBeNull();
    expect(count(sandbox().lines(), CALLBACK_ROUTE)).toBe(2);
    expect(sandbox().callbacks).toEqual([CALLBACK]);
    expect(world.originStorage.getItem(CALLBACK_KEY)).toBeNull();
    expect(result).toMatchObject({ ok: true });
  });

  it("goes on asking a sandbox it handed the callback to while nobody looks at the tab, and delivers the account", async () => {
    const made = await ownBrowserScene();
    const { world, browser, machine, sandbox } = made;
    const { ending } = await withLoginPage(made);
    // Latchkey takes a while to exchange the code.
    sandbox().endsAfterCallback = null;
    browser.setVisible(false);
    await made.passing(5 * SECOND_MS);

    world.visitCallbackAddress(`#${CALLBACK}`);
    await until(() => sandbox().callbacks.length === 1);
    const askedAtTheHandover = count(sandbox().lines(), "GET /sign-in");
    await made.passing(5 * SECOND_MS);
    const askedWhileHidden = count(sandbox().lines(), "GET /sign-in") - askedAtTheHandover;
    sandbox().succeed("me");
    const result = await world.followed(ending);

    expect(askedWhileHidden).toBeGreaterThanOrEqual(4);
    expect(browser.isVisible).toBe(false);
    expect(result).toMatchObject({ ok: true, body: { account: "me" } });
    expect(bodiesOf(machine, ADD)).toHaveLength(1);
  });

  it("removes the entry of a callback that came after the sign-in ended", async () => {
    const made = await ownBrowserScene();
    const { world, browser, sandbox, session } = made;
    await withLoginPage(made);
    browser.setVisible(false);
    await made.passing(5 * SECOND_MS);
    sandbox().fail("The login timed out.");

    world.visitCallbackAddress(`#${CALLBACK}`);
    await until(() => session()?.phase === "FAILED");

    expect(sandbox().callbacks).toEqual([]);
    expect(count(sandbox().lines(), CALLBACK_ROUTE)).toBe(1);
    expect(world.originStorage.getItem(CALLBACK_KEY)).toBeNull();
    expect(session()?.failure).toMatchObject({ body: { code: "SIGN_IN_FAILED", detail: "The login timed out." } });
  });

  it("shows the provider's refusal as a login that failed, and opens a new address on a retry in the same sandbox", async () => {
    const made = await ownBrowserScene();
    const { world, sandbox, session, askedAgain } = made;
    await withLoginPage(made);
    sandbox().endsAfterCallback = { detail: "The provider refused the sign-in: access_denied" };

    world.visitCallbackAddress(`#error=access_denied&state=${STATE}`);
    await until(() => session()?.phase === "FAILED");
    const failed = session();
    failed?.retry();
    await until(() => session()?.phase === "SIGNING_IN");
    const shownAfterTheRetry = session();
    const secondState = "c41e77a0.cGF5bG9hZA.38021";
    sandbox().openLoginPage(secondState);
    await askedAgain();
    await until(() => session()?.ownBrowser?.url != null);

    expect(failed?.failure).toMatchObject({
      body: { code: "SIGN_IN_FAILED", detail: "The provider refused the sign-in: access_denied" },
    });
    expect(shownAfterTheRetry?.ownBrowser).toMatchObject({ url: null, isOpened: false });
    expect(session()?.ownBrowser?.url).toContain(encodeURIComponent(secondState));
    expect(sandbox().signIns.map((asked) => asked["browser"])).toEqual(["OWN", "OWN"]);
    expect(count(world.connector.lines(), MINT)).toBe(1);
    // The session of the first try stands: none is sent for the second.
    expect(sessionsOf(sandbox())).toEqual([null]);
  });

  it("removes the entries nobody took within twenty minutes as the web client starts", async () => {
    const world = new WebWorld();
    world.originStorage.setItem(
      "minds.signInCallback.old",
      JSON.stringify({ parameters: "code=1&state=old", receivedAt: world.clock.now() - 21 * MINUTE_MS }),
    );
    world.originStorage.setItem(
      "minds.signInCallback.recent",
      JSON.stringify({ parameters: "code=2&state=recent", receivedAt: world.clock.now() - MINUTE_MS }),
    );

    world.openBrowser();

    expect(world.originStorage.getItem("minds.signInCallback.old")).toBeNull();
    expect(world.originStorage.getItem("minds.signInCallback.recent")).not.toBeNull();
  });
});
