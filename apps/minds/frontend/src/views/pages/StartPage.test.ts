import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests, registerAppContext } from "../../app-context";
import type { AppContext } from "../../app-context";
import { REPORTING_DETAIL_BODY } from "../../models/onboarding";
import { webLogin } from "../../models/webLogin";
import type { CreateFormDefaults } from "../../models/create";
import type { AnyVnode } from "../../testing";
import {
  allText,
  attrsOf,
  byId,
  classTokensOf,
  collectText,
  createFormDefaults,
  createFormDefaultsWithMasterPassword,
  jsonResponse,
  renderDeep,
  settle,
} from "../../testing";
import {
  SIGN_IN_LINE_LEAD,
  SIGN_IN_LINE_REST,
  SIGN_IN_LINE_SECOND,
  SIGN_IN_MESSAGE,
  SIGNIN_LANDING_POLL_MS,
  SIGNIN_LANDING_WAIT_MS,
  StartPage,
  WITHOUT_ACCOUNT_LABEL,
  WITHOUT_ACCOUNT_TIP,
  REPORTING_TIP_HEADING,
  areDefaultsStale,
  cloudCreateBody,
  cloudCreateRefusal,
} from "./StartPage";

describe("cloudCreateBody", () => {
  it("is the create form's remote preset under the flow's account, with its region", () => {
    const body = cloudCreateBody(createFormDefaults(), "user-1");
    expect(body).toMatchObject({
      launch_mode: "IMBUE_CLOUD",
      backup_provider: "IMBUE_CLOUD",
      account_id: "user-1",
      region: "US-WEST-OR",
      git_url: "https://github.com/imbue-ai/default-workspace-template.git",
      branch: "minds-v9.9.9",
      color: "#0b292b",
      host_name: "",
    });
  });

  it("runs under the flow's account", () => {
    const withBob = createFormDefaults({
      account: {
        user_id: "user-2",
        email: "bob@example.com",
        state: "SIGNED_IN",
        is_connection_owner_eligible: true,
      },
    });
    expect(cloudCreateBody(withBob, "user-2")).toMatchObject({
      account_id: "user-2",
    });
  });
});

describe("cloudCreateRefusal", () => {
  it("passes the create form's own sentence through, and words a refusal with none itself", () => {
    const refused = { status: 400, data: { error: "Sharing needs a signed-in account, so turn it off to create this workspace.", field: "enable_web_access" } };
    expect(cloudCreateRefusal(refused)).toBe("Imbue Studio couldn't set up your workspace: Sharing needs a signed-in account, so turn it off to create this workspace.");
    // A 422 lists fields in a shape that carries no sentence of its own.
    const structural = { status: 422, data: { errors: [{ field: "git_url", message: "field required" }] } };
    expect(cloudCreateRefusal(structural)).toBe(
      "Imbue Studio couldn't set up your workspace. Try again. If this persists, report a bug.",
    );
  });

  it("asks for a restart, not the auth layer's words, when the create is refused for this window's lapsed login", () => {
    expect(cloudCreateRefusal({ status: 401, data: { error: "Not authenticated" } })).toBe(
      "Imbue Studio couldn't set up your workspace: Imbue Studio needs to restart to reconnect this window.",
    );
  });

  it("claims nothing about what was created when Imbue Studio did not answer", () => {
    expect(cloudCreateRefusal({ status: 0, data: {} })).toBe("Imbue Studio didn't respond.");
  });
});

describe("areDefaultsStale", () => {
  it("re-reads defaults that do not list the flow's account", () => {
    // The route reads the defaults when it mounts, which on a first run is
    // before the account step; a create built from those could not name the
    // account that signed in since.
    expect(
      areDefaultsStale(createFormDefaults({ account: null }), "user-1"),
    ).toBe(true);
    expect(areDefaultsStale(createFormDefaults(), "user-2")).toBe(true);
  });

  it("keeps defaults that already list the flow's account", () => {
    expect(areDefaultsStale(createFormDefaults(), "user-1")).toBe(false);
  });

  it("has nothing to keep when none were read", () => {
    expect(areDefaultsStale(null, "user-1")).toBe(true);
  });
});

describe("StartPage", () => {
  const SIGNED_IN = { user_id: "user-1", email: "gleb@example.com", display_name: "Gleb Denisov" };

  afterEach(() => {
    webLogin.state = "idle";
    webLogin.userId = "";
    webLogin.email = "";
    webLogin.activeWorkspaceCount = null;
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    clearAppContextForTests();
  });

  /**
   * The page mounted with no account signed in. `handOffCount` is how many workspaces the sign-in's hand-off
   * says the account has (null for a hand-off that does not say); `syncedCount` is what the sign-in landing
   * route reports to a page that has to ask, and `landingState` how far the record sync it reports on has got.
   */
  function mountPage(
    handOffCount: number | null,
    syncedCount = 0,
    landingState: "done" | "failed" | "pending" = "done",
  ) {
    const accounts = { accounts: [] as (typeof SIGNED_IN)[], hasAccounts: false, signedInAccount: () => null };
    const routes: string[] = [];
    const adopted: string[] = [];
    const posted: Record<string, unknown>[] = [];
    const consentAnswers: { report_unexpected_errors: boolean }[] = [];
    const landingAsks: string[] = [];
    const completions: string[] = [];
    registerAppContext({
      stores: { accounts },
      shell: { accountId: "", adoptAccount: (id: string) => adopted.push(id), routeToHub: () => routes.push("hub") },
    } as unknown as AppContext);
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    vi.spyOn(m.route, "set").mockImplementation((route: string) => {
      routes.push(route);
    });
    // The real model redraws through Mithril's mounted renderer, which a unit test has none of.
    vi.spyOn(webLogin, "dismiss").mockImplementation(() => {
      webLogin.state = "idle";
    });
    vi.spyOn(webLogin, "noteSignedIn").mockImplementation(() => undefined);
    const starts: string[] = [];
    vi.spyOn(webLogin, "start").mockImplementation(async (message = "") => {
      starts.push(message);
    });
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url.startsWith("/ui/api/onboarding/signin-landing")) {
        landingAsks.push(url);
        return Promise.resolve(jsonResponse({ state: landingState, workspace_count: syncedCount }));
      }
      if (url.startsWith("/ui/api/onboarding/complete")) {
        completions.push(init?.method ?? "GET");
        return Promise.resolve(jsonResponse({}));
      }
      if (url.startsWith("/ui/api/onboarding/consent")) {
        consentAnswers.push(JSON.parse(init?.body as string) as { report_unexpected_errors: boolean });
        return Promise.resolve(jsonResponse({}));
      }
      if (url.startsWith("/ui/api/create/form-defaults")) return Promise.resolve(jsonResponse(createFormDefaults()));
      if (url === "/api/v1/workspaces") {
        posted.push(JSON.parse(init?.body as string) as Record<string, unknown>);
        return Promise.resolve(jsonResponse({ operation_id: "attempt-1" }, 202));
      }
      return Promise.reject(new Error(`unexpected fetch ${url}`));
    });
    const page = StartPage({ attrs: {} } as m.Vnode) as m.Component;
    (page.oninit as () => void).call(page);
    const render = (): AnyVnode => renderDeep((page.view as () => m.Vnode).call(page)) as AnyVnode;
    /** The browser sign-in reports the account and the channel lists it. */
    const landSignIn = (): void => {
      webLogin.state = "done";
      webLogin.userId = SIGNED_IN.user_id;
      webLogin.email = SIGNED_IN.email;
      webLogin.activeWorkspaceCount = handOffCount;
      accounts.accounts = [SIGNED_IN];
      (page.onupdate as () => void).call(page);
    };
    /** The channel lists the account though no poll of the browser sign-in reported it: its modal was closed. */
    const listSignedInAccount = (): void => {
      accounts.accounts = [SIGNED_IN];
      (page.onupdate as () => void).call(page);
    };
    return {
      page,
      render,
      routes,
      adopted,
      posted,
      starts,
      landSignIn,
      listSignedInAccount,
      consentAnswers,
      landingAsks,
      completions,
    };
  }

  function press(view: AnyVnode, id: string): void {
    (attrsOf(byId(view, id) as AnyVnode).onclick as () => void)();
  }

  it("signs in through the browser and starts a new account's first cloud workspace at once", async () => {
    const { page, render, routes, adopted, posted, starts, landSignIn, landingAsks, completions } = mountPage(0);
    const signInPage = render();
    expect(classTokensOf(signInPage)).toContain("light");
    expect(collectText(byId(signInPage, "start-line")).join("")).toBe(`${SIGN_IN_LINE_LEAD}${SIGN_IN_LINE_REST}${SIGN_IN_LINE_SECOND}`);
    expect(allText(byId(signInPage, "start-without-account"))).toBe(WITHOUT_ACCOUNT_LABEL);
    press(signInPage, "start-sign-in");
    expect(starts).toEqual([SIGN_IN_MESSAGE]);

    landSignIn();
    expect(allText(byId(render(), "start-welcome"))).toBe("Welcome, Gleb!");
    await vi.waitFor(() => expect(routes).toEqual(["/creating/attempt-1"]));
    expect(adopted).toEqual(["user-1"]);
    expect(posted[0]).toMatchObject({ account_id: "user-1", launch_mode: "IMBUE_CLOUD" });
    expect(posted[0]).not.toHaveProperty("is_onboarding_driven_by_agent");
    // The hand-off said the account has no workspaces, so nothing was asked of the record sync.
    expect(landingAsks).toEqual([]);
    // The create's own front door records that the install is past onboarding.
    expect(completions).toEqual([]);
    (page.onremove as () => void).call(page);
  });

  it("records the error-reporting checkbox as it stands when Sign in is pressed: on by default, off when unchecked", () => {
    const kept = mountPage(0);
    press(kept.render(), "start-sign-in");
    expect(kept.consentAnswers).toEqual([{ report_unexpected_errors: true }]);
    (kept.page.onremove as () => void).call(kept.page);

    const declined = mountPage(0);
    const checkbox = byId(declined.render(), "start-reporting-checkbox") as AnyVnode;
    expect(attrsOf(checkbox).checked).toBe(true);
    (attrsOf(checkbox).onchange as (event: unknown) => void)({ target: { checked: false } });
    press(declined.render(), "start-sign-in");
    expect(declined.consentAnswers).toEqual([{ report_unexpected_errors: false }]);
    (declined.page.onremove as () => void).call(declined.page);
  });

  it("labels the checkbox with its toggle, and explains it and the way past sign-in in tips the controls point at", () => {
    const { page, render } = mountPage(0);
    const view = render();
    expect(attrsOf(byId(view, "start-reporting-label") as AnyVnode).for).toBe("start-reporting-checkbox");
    expect(attrsOf(byId(view, "start-reporting-checkbox") as AnyVnode)["aria-describedby"]).toBe("start-reporting-tip");
    const reportingTip = allText(byId(view, "start-reporting-tip"));
    expect(reportingTip.startsWith(`${REPORTING_TIP_HEADING} ${REPORTING_DETAIL_BODY}`)).toBe(true);
    expect(reportingTip).toContain("Our privacy policy is");
    expect(attrsOf(byId(view, "start-without-account") as AnyVnode)["aria-describedby"]).toBe("start-without-account-tip");
    expect(allText(byId(view, "start-without-account-tip"))).toBe(WITHOUT_ACCOUNT_TIP);
    (page.onremove as () => void).call(page);
  });

  it("takes an account that already has workspaces to its home page, creating nothing", async () => {
    const { page, render, routes, posted, landSignIn, landingAsks, completions } = mountPage(2);
    press(render(), "start-sign-in");
    landSignIn();
    expect(routes).toEqual(["/account/user-1/"]);
    // Marked past onboarding, or the home page of an account whose records have not synced would send it back here.
    expect(completions).toEqual(["POST"]);
    expect(posted).toEqual([]);
    expect(landingAsks).toEqual([]);
    (page.onremove as () => void).call(page);
  });

  it("does nothing more for an account it sent home when it is drawn again before the route changes", async () => {
    const { page, render, routes, posted, landSignIn, landingAsks } = mountPage(2);
    press(render(), "start-sign-in");
    landSignIn();

    (page.onupdate as () => void).call(page);
    await settle();

    expect(routes).toEqual(["/account/user-1/"]);
    expect(landingAsks).toEqual([]);
    expect(posted).toEqual([]);
    (page.onremove as () => void).call(page);
  });

  it("asks the record sync about an account whose hand-off carried no count, and follows its answer", async () => {
    const withNone = mountPage(null, 0);
    press(withNone.render(), "start-sign-in");
    withNone.landSignIn();
    expect(attrsOf(withNone.render())["data-stage"]).toBe("landing");
    await vi.waitFor(() => expect(withNone.routes).toEqual(["/creating/attempt-1"]));
    expect(withNone.landingAsks).toHaveLength(1);
    (withNone.page.onremove as () => void).call(withNone.page);

    const withSome = mountPage(null, 1);
    press(withSome.render(), "start-sign-in");
    withSome.landSignIn();
    await vi.waitFor(() => expect(withSome.routes).toEqual(["/account/user-1/"]));
    expect(withSome.posted).toEqual([]);
    (withSome.page.onremove as () => void).call(withSome.page);
  });

  it("creates the first workspace when the record sync it has to ask has failed", async () => {
    const { page, render, routes, posted, landSignIn, landingAsks } = mountPage(null, 0, "failed");
    press(render(), "start-sign-in");
    landSignIn();
    await vi.waitFor(() => expect(routes).toEqual(["/creating/attempt-1"]));
    expect(landingAsks).toHaveLength(1);
    expect(posted).toHaveLength(1);
    (page.onremove as () => void).call(page);
  });

  it("creates the first workspace when the record sync it has to ask does not finish within the wait", async () => {
    vi.useFakeTimers();
    const { page, render, routes, posted, landSignIn, landingAsks } = mountPage(null, 0, "pending");
    press(render(), "start-sign-in");
    landSignIn();

    await vi.advanceTimersByTimeAsync(SIGNIN_LANDING_WAIT_MS - SIGNIN_LANDING_POLL_MS);
    expect(attrsOf(render())["data-stage"]).toBe("landing");
    expect(posted).toEqual([]);

    await vi.advanceTimersByTimeAsync(2 * SIGNIN_LANDING_POLL_MS);
    expect(routes).toEqual(["/creating/attempt-1"]);
    expect(landingAsks.length).toBeGreaterThan(1);
    (page.onremove as () => void).call(page);
  });

  it("asks the record sync about an account that shows up after the sign-in was closed, whatever count is held", async () => {
    const { page, render, routes, posted, listSignedInAccount, landingAsks } = mountPage(null, 2);
    press(render(), "start-sign-in");
    // No poll of this sign-in reported a count, so one the model holds says nothing about this account.
    webLogin.activeWorkspaceCount = 0;

    listSignedInAccount();

    await vi.waitFor(() => expect(routes).toEqual(["/account/user-1/"]));
    expect(landingAsks).toHaveLength(1);
    expect(posted).toEqual([]);
    (page.onremove as () => void).call(page);
  });

  it("goes back to Sign in when the browser sign-in is closed without an account", () => {
    const { page, render } = mountPage(0);
    press(render(), "start-sign-in");
    expect(attrsOf(render())["data-stage"]).toBe("signing-in");
    webLogin.state = "idle";
    (page.onupdate as () => void).call(page);
    expect(attrsOf(render())["data-stage"]).toBe("sign-in");
    (page.onremove as () => void).call(page);
  });
});

describe("StartPage's master password question", () => {
  const SET_PATH = "/ui/api/accounts/user-1/master-password/set";
  const DECLINE_PATH = "/ui/api/accounts/user-1/master-password/decline-local-backups";

  afterEach(() => {
    webLogin.state = "idle";
    webLogin.userId = "";
    webLogin.email = "";
    webLogin.activeWorkspaceCount = null;
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    clearAppContextForTests();
  });

  /** The local backend of a first run on this computer under an account, as it stands for the account's master
   * password: it serves that in the form's defaults, and takes the two answers the way the real one does. */
  class LocalFirstRunBackend {
    isMasterPasswordSet: boolean;
    isDeclined: boolean;
    isFirstRunLocal = true;
    /** What a set is refused with; null for one that is done. */
    setRefusal: Response | null = null;
    /** How many creates are refused for want of an answer before one is accepted. */
    unansweredCreateCount = 0;
    readonly sent: string[] = [];
    readonly setBodies: unknown[] = [];

    constructor(isMasterPasswordSet = false, isDeclined = false) {
      this.isMasterPasswordSet = isMasterPasswordSet;
      this.isDeclined = isDeclined;
    }

    /** The create form's defaults as the backend serves them now. */
    defaults(): CreateFormDefaults {
      return createFormDefaultsWithMasterPassword(this.isMasterPasswordSet, this.isDeclined, {
        is_first_run_local: this.isFirstRunLocal,
        local_launch_mode: "DOCKER",
      });
    }

    /** The answer to any other request; null for one left to the page's usual answers. */
    answer(url: string, init: RequestInit | undefined): Response | null {
      if (url === SET_PATH) {
        this.sent.push("set");
        this.setBodies.push(JSON.parse(init?.body as string) as unknown);
        if (this.setRefusal !== null) return this.setRefusal;
        this.isMasterPasswordSet = true;
        return jsonResponse({ state: "SET", removal_blockers: [] });
      }
      if (url === DECLINE_PATH) {
        this.sent.push("decline");
        this.isDeclined = true;
        return new Response(null, { status: 204 });
      }
      if (url === "/api/v1/workspaces") {
        this.sent.push("create");
        if (this.unansweredCreateCount > 0) {
          this.unansweredCreateCount -= 1;
          return jsonResponse({ error: "A sentence written for an agent.", code: "master_password_required" }, 409);
        }
      }
      return null;
    }
  }

  const SIGNED_IN = { user_id: "user-1", email: "gleb@example.com", display_name: "Gleb Denisov" };

  /** The page of a first run against `backend`, signed in to an account with no workspaces. */
  function signedInPage(backend: LocalFirstRunBackend) {
    const accounts = { accounts: [SIGNED_IN], hasAccounts: true, signedInAccount: () => null };
    const routes: string[] = [];
    const posted: Record<string, unknown>[] = [];
    registerAppContext({
      stores: { accounts },
      shell: { accountId: "", adoptAccount: () => undefined, routeToHub: () => routes.push("hub") },
    } as unknown as AppContext);
    vi.spyOn(m, "redraw").mockImplementation(() => undefined);
    vi.spyOn(m.route, "set").mockImplementation((route: string) => {
      routes.push(route);
    });
    vi.spyOn(webLogin, "dismiss").mockImplementation(() => {
      webLogin.state = "idle";
    });
    vi.spyOn(webLogin, "noteSignedIn").mockImplementation(() => undefined);
    vi.spyOn(webLogin, "start").mockImplementation(async () => undefined);
    vi.stubGlobal("fetch", (url: string, init?: RequestInit) => {
      if (url.startsWith("/ui/api/onboarding/")) return Promise.resolve(jsonResponse({}));
      if (url.startsWith("/ui/api/create/form-defaults")) return Promise.resolve(jsonResponse(backend.defaults()));
      const answered = backend.answer(url, init);
      if (answered !== null) return Promise.resolve(answered);
      if (url === "/api/v1/workspaces") {
        posted.push(JSON.parse(init?.body as string) as Record<string, unknown>);
        return Promise.resolve(jsonResponse({ operation_id: "attempt-1" }, 202));
      }
      return Promise.reject(new Error(`unexpected fetch ${url}`));
    });
    const page = StartPage({ attrs: {} } as m.Vnode) as m.Component;
    (page.oninit as () => void).call(page);
    const render = (): AnyVnode => renderDeep((page.view as () => m.Vnode).call(page)) as AnyVnode;
    (attrsOf(byId(render(), "start-sign-in") as AnyVnode).onclick as () => void)();
    webLogin.state = "done";
    webLogin.userId = SIGNED_IN.user_id;
    webLogin.email = SIGNED_IN.email;
    webLogin.activeWorkspaceCount = 0;
    (page.onupdate as () => void).call(page);
    return { page, render, routes, posted };
  }

  async function untilAsked(render: () => AnyVnode): Promise<AnyVnode> {
    await vi.waitFor(() => expect(attrsOf(render())["data-stage"]).toBe("asking"));
    return render();
  }

  function typeBoth(view: AnyVnode, password: string, confirmation: string): void {
    (attrsOf(byId(view, "start-backups-question-password") as AnyVnode).oninput as (event: unknown) => void)({
      target: { value: password },
    });
    (attrsOf(byId(view, "start-backups-question-confirm") as AnyVnode).oninput as (event: unknown) => void)({
      target: { value: confirmation },
    });
  }

  function submitStep(view: AnyVnode): void {
    (attrsOf(byId(view, "start-backups-question") as AnyVnode).onsubmit as (event: unknown) => void)({
      preventDefault: () => undefined,
    });
  }

  it("asks, as a step of its own, before a first workspace on this computer under an account with no master password", async () => {
    const backend = new LocalFirstRunBackend();
    const { page, render, routes, posted } = signedInPage(backend);

    const asked = await untilAsked(render);

    expect(allText(byId(asked, "start-welcome"))).toBe("Welcome, Gleb!");
    // One line on what the password is for, with the rest in a tip "Learn more" points at.
    expect(allText(byId(asked, "start-backups-question-line"))).toContain(
      "It lets you restore this workspace's backups from any computer.",
    );
    const learnMore = byId(asked, "start-backups-question-learn-more") as AnyVnode;
    expect(allText(learnMore)).toBe("Learn more");
    // In the form, so it must not be the form's submit.
    expect(attrsOf(learnMore).type).toBe("button");
    expect(attrsOf(learnMore)["aria-describedby"]).toBe("start-backups-question-details");
    const details = byId(asked, "start-backups-question-details") as AnyVnode;
    expect(attrsOf(details).role).toBe("tooltip");
    expect(allText(details)).toContain("Without a master password, backups can only be restored from this computer.");
    expect(allText(details)).toContain("Imbue never sees your master password.");
    expect(allText(details)).toContain("You enter it once on each new device.");
    // A form of the step's own: Enter in a field sets the password, and Not now is not its submit.
    const form = byId(asked, "start-backups-question") as AnyVnode;
    expect(form.tag).toBe("form");
    expect(attrsOf(byId(form, "start-backups-question-set") as AnyVnode).type).toBe("submit");
    expect(attrsOf(byId(form, "start-backups-question-decline") as AnyVnode).type).toBe("button");
    expect(allText(byId(form, "start-backups-question-set"))).toBe("Set master password");
    expect(allText(byId(form, "start-backups-question-decline"))).toBe("Not now");
    expect(backend.sent).toEqual([]);
    expect(posted).toEqual([]);
    expect(routes).toEqual([]);
    (page.onremove as () => void).call(page);
  });

  it("records Not now, then creates the workspace on this computer", async () => {
    const backend = new LocalFirstRunBackend();
    const { page, render, routes, posted } = signedInPage(backend);
    const asked = await untilAsked(render);

    (attrsOf(byId(asked, "start-backups-question-decline") as AnyVnode).onclick as () => void)();

    await vi.waitFor(() => expect(routes).toEqual(["/creating/attempt-1"]));
    expect(backend.sent).toEqual(["decline", "create"]);
    expect(posted[0]).toMatchObject({ account_id: "user-1", launch_mode: "DOCKER", backup_provider: "IMBUE_CLOUD" });
    (page.onremove as () => void).call(page);
  });

  it("sets the master password typed twice, then creates the workspace on this computer", async () => {
    const backend = new LocalFirstRunBackend();
    const { page, render, routes, posted } = signedInPage(backend);
    const asked = await untilAsked(render);

    typeBoth(asked, "correct horse battery", "correct horse battery");
    submitStep(asked);

    await vi.waitFor(() => expect(routes).toEqual(["/creating/attempt-1"]));
    expect(backend.sent).toEqual(["set", "create"]);
    expect(backend.setBodies).toEqual([{ password: "correct horse battery" }]);
    expect(posted[0]).toMatchObject({ launch_mode: "DOCKER" });
    (page.onremove as () => void).call(page);
  });

  it("says why a master password was not set, and creates nothing", async () => {
    const backend = new LocalFirstRunBackend();
    backend.setRefusal = jsonResponse(
      { refusal: "PASSWORD_TOO_SHORT", error: "A master password has at least 8 characters", removal_blockers: [] },
      400,
    );
    const { page, render, routes, posted } = signedInPage(backend);
    const asked = await untilAsked(render);

    typeBoth(asked, "short", "short");
    submitStep(asked);
    await vi.waitFor(() =>
      expect(allText(byId(render(), "start-backups-question-error"))).toBe(
        "A master password has at least 8 characters",
      ),
    );

    expect(attrsOf(render())["data-stage"]).toBe("asking");
    expect(backend.sent).toEqual(["set"]);
    expect(posted).toEqual([]);
    expect(routes).toEqual([]);
    (page.onremove as () => void).call(page);
  });

  it("sends nothing while the two fields differ", async () => {
    const backend = new LocalFirstRunBackend();
    const { page, render } = signedInPage(backend);
    const asked = await untilAsked(render);

    typeBoth(asked, "correct horse", "correct house");
    submitStep(asked);
    await settle();

    expect(allText(byId(render(), "start-backups-question-error"))).toBe(
      "The two passwords don't match. Type the same one in both fields.",
    );
    expect(backend.sent).toEqual([]);
    (page.onremove as () => void).call(page);
  });

  it.each([
    ["the account answered Not now on this computer before", new LocalFirstRunBackend(false, true)],
    ["the account has a master password", new LocalFirstRunBackend(true, false)],
  ])("asks nothing when %s", async (_why, backend) => {
    const { page, routes, posted } = signedInPage(backend);

    await vi.waitFor(() => expect(routes).toEqual(["/creating/attempt-1"]));

    expect(backend.sent).toEqual(["create"]);
    expect(posted[0]).toMatchObject({ launch_mode: "DOCKER" });
    (page.onremove as () => void).call(page);
  });

  it("asks nothing of a first workspace on Imbue Cloud", async () => {
    const backend = new LocalFirstRunBackend();
    backend.isFirstRunLocal = false;
    const { page, routes, posted } = signedInPage(backend);

    await vi.waitFor(() => expect(routes).toEqual(["/creating/attempt-1"]));

    expect(backend.sent).toEqual(["create"]);
    expect(posted[0]).toMatchObject({ launch_mode: "IMBUE_CLOUD" });
    (page.onremove as () => void).call(page);
  });

  it("asks when the backend says the account has yet to answer, whatever the page last read", async () => {
    const backend = new LocalFirstRunBackend(true, false);
    backend.unansweredCreateCount = 1;
    const { page, render, routes } = signedInPage(backend);

    const asked = await untilAsked(render);
    expect(byId(asked, "start-refused")).toBeUndefined();
    (attrsOf(byId(asked, "start-backups-question-decline") as AnyVnode).onclick as () => void)();

    await vi.waitFor(() => expect(routes).toEqual(["/creating/attempt-1"]));
    expect(backend.sent).toEqual(["create", "decline", "create"]);
    (page.onremove as () => void).call(page);
  });
});

describe("cloudCreateBody on an operator's local launch", () => {
  it("runs the first workspace on this computer when the defaults say the first run is local", () => {
    const body = cloudCreateBody(createFormDefaults({ is_first_run_local: true, local_launch_mode: "LIMA" }), "user-1");
    expect(body).toMatchObject({ launch_mode: "LIMA" });
  });
});
