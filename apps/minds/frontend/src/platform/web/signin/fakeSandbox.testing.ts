// A stand-in for a sign-in sandbox's own service, for the tests of the web's
// browser sign-in: the seven routes of section 4.5 of
// specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md and what
// section 4.6 of specs/web-own-browser-sign-in/spec.md adds to them, with the
// rules of the real one that the tab relies on.
//
// - Every route but the health one needs the token whose digest the claim
//   named, and is refused without it.
// - A session is taken while no sign-in runs and none has succeeded.
// - A sign-in is taken once a session is installed, and again after one that
//   failed or was cancelled.
// - The result and the browser state are answered once a sign-in succeeded.
// - A callback is taken while a sign-in in the owner's own browser runs and
//   has a login page, and only one that carries that page's `state`.
//
// A test ends the login itself (`succeed`, `fail`), as the person in the
// streamed browser would, and can have the sandbox stop answering. For a
// sign-in in the owner's own browser it has latchkey build the login page's
// address (`openLoginPage`), and says how the sign-in ends once the callback
// was handed over (`endsAfterCallback`).
//
// Deliberately NOT named *.test.ts so vitest does not collect it.

import { jsonResponse } from "../../../testing";
import type { JsonObject } from "../../result";
import type { AddressFetcher, SandboxSignInState } from "./sandbox";
import { tokenSha256 } from "./secrets";

/** One request as a sandbox received it. */
export interface SandboxRequest {
  readonly method: string;
  readonly path: string;
  readonly body: JsonObject | null;
  /** The `Authorization` header, or "" for a request that carried none. */
  readonly authorization: string;
  readonly credentials: RequestCredentials | undefined;
}

function refusal(status: number, code: string): Response {
  return jsonResponse(
    { code, error: `the sandbox refused: ${code}`, detail: null },
    status,
  );
}

export class FakeSandbox {
  readonly id: string;
  /** The bare origins the Screen and the service answer at. */
  readonly screenUrl: string;
  readonly controlUrl: string;
  /** The digests the claim named. */
  readonly controlTokenSha256: string;
  readonly screenTokenSha256: string;
  /** Whether the connector has destroyed the sandbox. */
  isDestroyed = false;
  /** When the sandbox ends by itself, in milliseconds since the epoch. */
  endsAt: number;
  /** Whether the Screen is up, which the service's health answers for. */
  isScreenUp = true;
  /** The sign-in methods the sandbox's health lists, by service. A sandbox
   * from before methods lists none. */
  signInMethods: Record<string, string[]> | null = { github: ["APP"] };
  /** The browsers the sandbox's answer to a session lists. A sandbox from
   * before the choice lists none. */
  signInBrowsers: string[] | null = ["SANDBOX", "OWN"];
  /** The login page of the sign-in that runs, once latchkey has built it. */
  authorizationUrl: string | null = null;
  /** The queries of the callbacks handed over, oldest first. */
  readonly callbacks: string[] = [];
  /** How a sign-in in the owner's own browser ends once its callback was
   * handed over, or null for one that goes on running. */
  endsAfterCallback: { account: string } | { detail: string } | null = { account: "" };
  /** Whether requests are accepted and never answered. */
  isDropping = false;
  state: SandboxSignInState = "IDLE";
  account: string | null = null;
  detail: string | null = null;
  /** The session as last installed, or null before one was. */
  session: JsonObject | null = null;
  /** Every session installed, oldest first. */
  readonly sessions: JsonObject[] = [];
  /** Every sign-in asked for, oldest first. */
  readonly signIns: JsonObject[] = [];
  /** What the store holds of the account a sign-in stored, as base64. */
  store = "c3RvcmUtdW5kZXItSw==";
  dataFormatVersion = "MQ==";
  /** The browser state a sign-in leaves, as base64. */
  browserStateAfter: string | null = "YnJvd3Nlci1hZnRlcg==";
  readonly requests: SandboxRequest[] = [];
  /** How many of the requests have been answered, or failed. */
  answeredCount = 0;
  private readonly nextAnswers = new Map<string, Response[]>();
  private readonly now: () => number;

  constructor(
    id: string,
    origins: { screenUrl: string; controlUrl: string },
    digests: { controlTokenSha256: string; screenTokenSha256: string },
    endsAt: number,
    now: () => number,
  ) {
    this.id = id;
    this.screenUrl = origins.screenUrl;
    this.controlUrl = origins.controlUrl;
    this.controlTokenSha256 = digests.controlTokenSha256;
    this.screenTokenSha256 = digests.screenTokenSha256;
    this.endsAt = endsAt;
    this.now = now;
  }

  /** Whether the sandbox still runs. */
  get isLive(): boolean {
    return !this.isDestroyed && this.now() < this.endsAt;
  }

  /** Every request received, as "METHOD path". */
  lines(): string[] {
    return this.requests.map((request) => `${request.method} ${request.path}`);
  }

  /** Answer the next request for "METHOD path" with this instead. */
  answerNext(line: string, status: number, body: unknown): void {
    const queued = this.nextAnswers.get(line) ?? [];
    queued.push(jsonResponse(body, status));
    this.nextAnswers.set(line, queued);
  }

  /** Leave the next request for "METHOD path" unanswered, as a connection
   * that dropped. */
  dropNext(line: string): void {
    const queued = this.nextAnswers.get(line) ?? [];
    queued.push(Response.error());
    this.nextAnswers.set(line, queued);
  }

  /** The person finished logging in, and latchkey stored the account. */
  succeed(account = ""): void {
    this.state = "SUCCEEDED";
    this.account = account;
    this.detail = null;
  }

  /** The login ended with no account stored. */
  fail(detail: string | null): void {
    this.state = "FAILED";
    this.account = null;
    this.detail = detail;
  }

  /** Latchkey built the login page of the sign-in that runs, whose `state`
   * is `state`. */
  openLoginPage(state: string, address = "https://provider.example/authorize"): void {
    this.authorizationUrl = `${address}?client_id=web&state=${encodeURIComponent(state)}`;
  }

  private isOwnBrowserSignIn(): boolean {
    return this.signIns[this.signIns.length - 1]?.["browser"] === "OWN";
  }

  private takeCallback(body: JsonObject | null): Response {
    const parameters = body?.["parameters"];
    if (typeof parameters !== "string") return refusal(400, "BAD_REQUEST");
    if (this.state !== "RUNNING" || !this.isOwnBrowserSignIn() || this.authorizationUrl === null)
      return refusal(409, "CALLBACK_NOT_EXPECTED");
    const expected = new URL(this.authorizationUrl).searchParams.get("state");
    if (new URLSearchParams(parameters).get("state") !== expected)
      return refusal(409, "CALLBACK_NOT_EXPECTED");
    this.callbacks.push(parameters);
    const ending = this.endsAfterCallback;
    if (ending !== null && "account" in ending) this.succeed(ending.account);
    else if (ending !== null) this.fail(ending.detail);
    return jsonResponse({});
  }

  private isNewAccount(): boolean {
    return this.signIns[this.signIns.length - 1]?.["is_new_account"] === true;
  }

  readonly answer = async (
    method: string,
    path: string,
    init: RequestInit,
  ): Promise<Response> => {
    const body =
      typeof init.body === "string" && init.body !== ""
        ? (JSON.parse(init.body) as JsonObject)
        : null;
    const authorization = new Headers(init.headers).get("Authorization") ?? "";
    this.requests.push({
      method,
      path,
      body,
      authorization,
      credentials: init.credentials,
    });
    if (this.isDropping) return new Promise<Response>(() => undefined);
    try {
      return await this.respond(`${method} ${path}`, body, authorization);
    } finally {
      this.answeredCount += 1;
    }
  };

  /** Whether every request that will be answered has been. */
  get isIdle(): boolean {
    return this.isDropping || this.answeredCount === this.requests.length;
  }

  private async respond(
    line: string,
    body: JsonObject | null,
    authorization: string,
  ): Promise<Response> {
    const queued = this.nextAnswers.get(line)?.shift();
    if (queued?.type === "error") throw new TypeError("Failed to fetch");
    if (queued !== undefined) return queued;
    if (line === "GET /health")
      return this.isScreenUp
        ? jsonResponse(this.signInMethods === null ? {} : { sign_in_methods: this.signInMethods })
        : jsonResponse({}, 503);
    const token = authorization.startsWith("Bearer ")
      ? authorization.slice("Bearer ".length)
      : "";
    if ((await tokenSha256(token)) !== this.controlTokenSha256)
      return refusal(401, "UNAUTHORIZED");
    switch (line) {
      case "PUT /session":
        if (this.state === "RUNNING") return refusal(409, "SIGN_IN_RUNNING");
        if (this.state === "SUCCEEDED") return refusal(409, "SIGNED_IN");
        this.session = body;
        this.sessions.push(body ?? {});
        return jsonResponse(this.signInBrowsers === null ? {} : { sign_in_browsers: this.signInBrowsers });
      case "POST /sign-in":
        if (this.session === null) return refusal(409, "NO_SESSION");
        if (this.state === "RUNNING") return refusal(409, "SIGN_IN_RUNNING");
        if (this.state === "SUCCEEDED") return refusal(409, "SIGNED_IN");
        // An account is a name or null: the unnamed default is not named "".
        if (body?.["account"] === "") return refusal(400, "BAD_REQUEST");
        if (body?.["browser"] === "OWN" && !(this.signInBrowsers ?? []).includes("OWN"))
          return refusal(400, "BAD_REQUEST");
        this.signIns.push(body ?? {});
        this.state = "RUNNING";
        this.account = null;
        this.detail = null;
        this.authorizationUrl = null;
        return jsonResponse({}, 202);
      case "GET /sign-in":
        return jsonResponse({
          state: this.state,
          account: this.account,
          detail: this.detail,
          // A sandbox from before the choice answers neither member.
          ...(this.signInBrowsers === null
            ? {}
            : {
                browser: this.isOwnBrowserSignIn() ? "OWN" : "SANDBOX",
                authorization_url: this.isOwnBrowserSignIn() ? this.authorizationUrl : null,
              }),
        });
      case "POST /sign-in/callback":
        return this.takeCallback(body);
      case "POST /sign-in/cancel":
        if (this.state === "RUNNING") this.state = "CANCELLED";
        return jsonResponse({});
      case "GET /result":
        if (this.state !== "SUCCEEDED") return refusal(409, "NOT_SIGNED_IN");
        return jsonResponse({
          account: this.account,
          bundle: {
            store: this.store,
            data_format_version: this.dataFormatVersion,
          },
        });
      case "GET /browser-state":
        if (this.state !== "SUCCEEDED") return refusal(409, "NOT_SIGNED_IN");
        return jsonResponse({
          browser_state: this.isNewAccount() ? null : this.browserStateAfter,
        });
      default:
        return refusal(404, "NOT_FOUND");
    }
  }
}

/** What runs the sandboxes and serves each at addresses of its own. */
export class FakeSandboxHost {
  readonly sandboxes: FakeSandbox[] = [];
  /** The browsers each sandbox made from now on lists in its answer to a
   * session, or null for sandboxes from before the choice. */
  signInBrowsers: string[] | null = ["SANDBOX", "OWN"];
  private readonly now: () => number;

  constructor(now: () => number) {
    this.now = now;
  }

  create(
    digests: { controlTokenSha256: string; screenTokenSha256: string },
    endsAt: number,
  ): FakeSandbox {
    const index = this.sandboxes.length + 1;
    const sandbox = new FakeSandbox(
      `auth-sandbox-${index}`,
      {
        screenUrl: `https://ta-screen-${index}.w.modal.host`,
        controlUrl: `https://ta-control-${index}.w.modal.host`,
      },
      digests,
      endsAt,
      this.now,
    );
    sandbox.signInBrowsers = this.signInBrowsers;
    this.sandboxes.push(sandbox);
    return sandbox;
  }

  /** The sandbox made last. */
  get latest(): FakeSandbox {
    const sandbox = this.sandboxes[this.sandboxes.length - 1];
    if (sandbox === undefined) throw new Error("no sandbox was made");
    return sandbox;
  }

  /** How a tab reaches a sandbox's service. One that has ended answers nobody. */
  readonly fetch: AddressFetcher = (address, init) => {
    const { origin, pathname } = new URL(address);
    const sandbox = this.sandboxes.find((each) => each.controlUrl === origin);
    if (sandbox === undefined || !sandbox.isLive)
      return Promise.reject(new TypeError("Failed to fetch"));
    return sandbox.answer(init.method ?? "GET", pathname, init);
  };
}
