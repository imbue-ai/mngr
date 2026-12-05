// @vitest-environment jsdom
//
// The account card's "Master password" section, mounted and worked as a
// person works it, on both platforms: the desktop's adapter over a local
// backend the test answers for, and the web's over a fake connector.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AccountsDetailModel } from "../../../models/accountsDetail";
import {
  CONFIRM_REMOVAL_LABEL,
  LOCKED_SENTENCE,
  MASTER_PASSWORD_SET_SENTENCE,
  NO_MASTER_PASSWORD_SENTENCE,
  PASSWORDS_DIFFER_SENTENCE,
  REMOVAL_BLOCKED_SENTENCE,
  REMOVED_ELSEWHERE_SENTENCE,
} from "../../../models/masterPassword";
import type { PlatformAdapter } from "../../../platform/adapter";
import {
  OWNER_EMAIL,
  OWNER_USER_ID,
  until,
} from "../../../platform/web/fakeConnector.testing";
import { MASTER_PASSWORD, WebWorld } from "../../../platform/web/world.testing";
import {
  accountEntry,
  buttonLabelled,
  jsonResponse,
  mountInBody,
  platformOverFetch,
  sentRequest,
  settle,
} from "../../../testing";
import { AccountCard } from "./AccountCard";

// The adapter the card finds as the running app's, which says what the
// platform can do.
const running = vi.hoisted(() => ({
  platform: null as PlatformAdapter | null,
}));
vi.mock("../../../platform/current", async (importOriginal) => {
  const original =
    await importOriginal<typeof import("../../../platform/current")>();
  return { getPlatform: () => running.platform ?? original.getPlatform() };
});

const ACCOUNT = accountEntry({
  user_id: "user-alice",
  email: "alice@example.com",
});
const BASE_PATH = `/ui/api/accounts/${ACCOUNT.user_id}/master-password`;

afterEach(() => {
  document.body.replaceChildren();
  vi.restoreAllMocks();
  running.platform = null;
});

interface BackendStatus {
  state: "NOT_SET" | "SET" | "LOCKED" | "REMOVED_ELSEWHERE";
  removal_blockers: {
    kind: string;
    id: string;
    name: string;
    is_destroyed: boolean;
  }[];
}

interface BackendRefusal {
  status: number;
  body: Record<string, unknown>;
}

/** The local backend's master password routes for one account: the status it
 * holds, the refusal it answers an operation with when the test names one,
 * and every request it was sent. */
class FakeBackend {
  status: BackendStatus;
  /** By operation ("set", "change", "remove", "unlock"): what it is refused with. */
  refusalByOperation = new Map<string, BackendRefusal>();
  /** What the status becomes after an operation that is refused, when it moves. */
  statusAfterRefusal: BackendStatus | null = null;
  isReadFailing = false;
  readonly requests: { method: string; path: string; body: unknown }[] = [];

  constructor(
    state: BackendStatus["state"],
    blockers: BackendStatus["removal_blockers"] = [],
  ) {
    this.status = { state, removal_blockers: blockers };
  }

  readonly fetch = (path: string, init?: RequestInit): Promise<Response> => {
    const { method, body } = sentRequest(path, init);
    this.requests.push({ method, path, body });
    if (method === "GET") {
      return Promise.resolve(
        this.isReadFailing
          ? jsonResponse({ error: "No signed-in account has that id" }, 404)
          : jsonResponse(this.status),
      );
    }
    const operation = path.slice(BASE_PATH.length + 1);
    const refusal = this.refusalByOperation.get(operation);
    if (refusal !== undefined) {
      if (this.statusAfterRefusal !== null)
        this.status = this.statusAfterRefusal;
      return Promise.resolve(jsonResponse(refusal.body, refusal.status));
    }
    this.status = {
      state:
        operation === "remove" || operation === "confirm-removal"
          ? "NOT_SET"
          : "SET",
      removal_blockers: [],
    };
    return Promise.resolve(jsonResponse(this.status));
  };

  get posts(): { path: string; body: unknown }[] {
    return this.requests
      .filter((request) => request.method === "POST")
      .map(({ path, body }) => ({ path, body }));
  }

  get readCount(): number {
    return this.requests.filter((request) => request.method === "GET").length;
  }
}

/** The card of `account`, mounted over `platform`, once its section has read the status. */
async function mountCard(
  platform: PlatformAdapter,
  account = ACCOUNT,
): Promise<HTMLElement> {
  running.platform = platform;
  const model = new AccountsDetailModel(platform, () => m.redraw());
  const root = mountInBody(() => m(AccountCard, { model, account }));
  await until(() => {
    m.redraw.sync();
    return sectionOf(root).dataset.masterPasswordState !== "LOADING";
  });
  return root;
}

async function mountOnDesktop(backend: FakeBackend): Promise<HTMLElement> {
  return mountCard(platformOverFetch(backend.fetch as typeof fetch));
}

function sectionOf(root: ParentNode): HTMLElement {
  const section = root.querySelector<HTMLElement>("#master-password-section");
  if (section === null)
    throw new Error("the card draws no master password section");
  return section;
}

function type(root: ParentNode, selector: string, text: string): void {
  const input = root.querySelector<HTMLInputElement>(selector);
  if (input === null) throw new Error(`no ${selector}`);
  input.value = text;
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

/** Submit a form the way Enter in one of its fields does: the browser submits a form that has a submit button
 * of its own which is not held. Throws for a form Enter would not submit. */
async function pressEnterIn(
  root: ParentNode,
  formSelector: string,
): Promise<void> {
  const form = root.querySelector<HTMLFormElement>(formSelector);
  if (form === null) throw new Error(`no ${formSelector}`);
  const submitButton = form.querySelector<HTMLButtonElement>(
    'button[type="submit"]',
  );
  if (submitButton === null || submitButton.disabled)
    throw new Error(`Enter does not submit ${formSelector}`);
  for (const input of form.querySelectorAll("input"))
    expect(input.form).toBe(form);
  form.requestSubmit();
  await settle();
  m.redraw.sync();
}

function errorOf(root: ParentNode): string {
  return (
    root.querySelector("#master-password-error")?.textContent?.trim() ?? ""
  );
}

describe("the card of an account with no master password", () => {
  it("says what that means and sets the one typed twice, then reads the status again", async () => {
    const backend = new FakeBackend("NOT_SET");
    const root = await mountOnDesktop(backend);
    expect(sectionOf(root).textContent).toContain(NO_MASTER_PASSWORD_SENTENCE);
    expect(sectionOf(root).dataset.masterPasswordState).toBe("NOT_SET");

    type(root, "#master-password-new", " correct horse ");
    type(root, "#master-password-confirm", " correct horse ");
    await pressEnterIn(root, "#master-password-set-form");

    expect(backend.posts).toEqual([
      { path: `${BASE_PATH}/set`, body: { password: " correct horse " } },
    ]);
    expect(backend.readCount).toBe(2);
    expect(sectionOf(root).textContent).toContain(MASTER_PASSWORD_SET_SENTENCE);
    expect(root.querySelector("#master-password-set-form")).toBeNull();
    expect(
      root.querySelector<HTMLInputElement>("#master-password-new")?.value,
    ).toBe("");
    expect(errorOf(root)).toBe("");
  });

  it("sends nothing while the two fields differ, and says so beside the form", async () => {
    const backend = new FakeBackend("NOT_SET");
    const root = await mountOnDesktop(backend);

    type(root, "#master-password-new", "correct horse");
    type(root, "#master-password-confirm", "correct house");
    await pressEnterIn(root, "#master-password-set-form");

    expect(backend.posts).toEqual([]);
    expect(errorOf(root)).toBe(PASSWORDS_DIFFER_SENTENCE);
    expect(
      root.querySelector<HTMLInputElement>("#master-password-new")?.value,
    ).toBe("correct horse");
  });

  it("shows a refused set's sentence beside the form and keeps what was typed", async () => {
    const backend = new FakeBackend("NOT_SET");
    backend.refusalByOperation.set("set", {
      status: 400,
      body: {
        refusal: "PASSWORD_TOO_SHORT",
        error: "A master password has at least 8 characters",
        removal_blockers: [],
      },
    });
    const root = await mountOnDesktop(backend);

    type(root, "#master-password-new", "short");
    type(root, "#master-password-confirm", "short");
    await pressEnterIn(root, "#master-password-set-form");

    expect(errorOf(root)).toBe("A master password has at least 8 characters");
    expect(
      root.querySelector("#master-password-error")?.getAttribute("role"),
    ).toBe("alert");
    expect(
      root.querySelector<HTMLInputElement>("#master-password-new")?.value,
    ).toBe("short");
    expect(backend.readCount).toBe(2);
  });

  it("draws the unlock form once a set finds that another device set one first", async () => {
    const backend = new FakeBackend("NOT_SET");
    backend.refusalByOperation.set("set", {
      status: 409,
      body: {
        refusal: "ALREADY_SET",
        error: "This account already has a master password",
        removal_blockers: [],
      },
    });
    backend.statusAfterRefusal = { state: "LOCKED", removal_blockers: [] };
    const root = await mountOnDesktop(backend);

    type(root, "#master-password-new", "correct horse");
    type(root, "#master-password-confirm", "correct horse");
    await pressEnterIn(root, "#master-password-set-form");

    expect(errorOf(root)).toBe("This account already has a master password");
    expect(root.querySelector("#master-password-unlock-form")).not.toBeNull();
    expect(root.querySelector("#master-password-set-form")).toBeNull();
  });
});

describe("the card of an account with a master password", () => {
  it("changes it to the one typed twice, with no need of the old one", async () => {
    const backend = new FakeBackend("SET");
    const root = await mountOnDesktop(backend);
    expect(sectionOf(root).textContent).toContain(MASTER_PASSWORD_SET_SENTENCE);

    type(root, "#master-password-new", "a newer password");
    type(root, "#master-password-confirm", "a newer password");
    await pressEnterIn(root, "#master-password-change-form");

    expect(backend.posts).toEqual([
      { path: `${BASE_PATH}/change`, body: { password: "a newer password" } },
    ]);
    expect(backend.readCount).toBe(2);
    expect(
      root.querySelector<HTMLInputElement>("#master-password-new")?.value,
    ).toBe("");
  });

  it("removes it only once the confirmation is answered yes", async () => {
    const backend = new FakeBackend("SET");
    const root = await mountOnDesktop(backend);
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
    const remove = buttonLabelled(root, "Remove master password");
    expect(remove.disabled).toBe(false);
    // Remove is no part of the change form, so Enter in a field never removes anything.
    expect(remove.type).toBe("button");
    expect(remove.closest("form")).toBeNull();

    remove.click();
    await settle();
    expect(confirm).toHaveBeenCalledTimes(1);
    expect(backend.posts).toEqual([]);

    confirm.mockReturnValue(true);
    remove.click();
    await settle();
    m.redraw.sync();

    expect(backend.posts).toEqual([
      { path: `${BASE_PATH}/remove`, body: null },
    ]);
    expect(sectionOf(root).textContent).toContain(NO_MASTER_PASSWORD_SENTENCE);
  });

  it("holds Remove while anything stands in the way, and lists each by name and kind", async () => {
    const backend = new FakeBackend("SET", [
      {
        kind: "CONNECTION",
        id: "conn-1",
        name: "team aws",
        is_destroyed: false,
      },
      {
        kind: "WORKSPACE",
        id: "agent-1",
        name: "my laptop workspace",
        is_destroyed: false,
      },
      {
        kind: "WORKSPACE",
        id: "agent-2",
        name: "old experiment",
        is_destroyed: true,
      },
    ]);
    const root = await mountOnDesktop(backend);

    const blocked = root.querySelector<HTMLElement>(
      "#master-password-removal-blocked",
    );
    expect(blocked?.querySelector("p")?.textContent).toBe(
      REMOVAL_BLOCKED_SENTENCE,
    );
    expect(
      [...(blocked?.querySelectorAll("li") ?? [])].map(
        (item) => item.textContent,
      ),
    ).toEqual([
      "team aws (cloud connection)",
      "my laptop workspace (workspace)",
      "old experiment (destroyed workspace, whose backups are still kept)",
    ]);
    expect(buttonLabelled(root, "Remove master password").disabled).toBe(true);
    // Changing it is still offered.
    expect(root.querySelector("#master-password-change-form")).not.toBeNull();
  });

  it("lists what a refused removal names, and holds Remove from then on", async () => {
    const backend = new FakeBackend("SET");
    backend.refusalByOperation.set("remove", {
      status: 409,
      body: {
        refusal: "REMOVAL_BLOCKED",
        error: "The account holds what only a master password may protect",
        removal_blockers: [
          {
            kind: "WORKSPACE",
            id: "agent-9",
            name: "synced meanwhile",
            is_destroyed: false,
          },
        ],
      },
    });
    const root = await mountOnDesktop(backend);
    vi.spyOn(window, "confirm").mockReturnValue(true);

    buttonLabelled(root, "Remove master password").click();
    await settle();
    m.redraw.sync();

    expect(errorOf(root)).toBe(
      "The account holds what only a master password may protect",
    );
    expect(
      root.querySelector("#master-password-removal-blocked")?.textContent,
    ).toContain("synced meanwhile (workspace)");
    expect(buttonLabelled(root, "Remove master password").disabled).toBe(true);
  });
});

describe("the card of an account that is locked on this device", () => {
  it("unlocks it with the password typed, and offers nothing to remember on a desktop", async () => {
    const backend = new FakeBackend("LOCKED");
    const root = await mountOnDesktop(backend);
    expect(sectionOf(root).textContent).toContain(LOCKED_SENTENCE);
    expect(root.querySelector("#master-password-remember")).toBeNull();

    type(root, "#master-password-unlock", "correct horse");
    await pressEnterIn(root, "#master-password-unlock-form");

    expect(backend.posts).toEqual([
      { path: `${BASE_PATH}/unlock`, body: { password: "correct horse" } },
    ]);
    expect(sectionOf(root).textContent).toContain(MASTER_PASSWORD_SET_SENTENCE);
    expect(root.querySelector("#master-password-unlock-form")).toBeNull();
  });

  it("says why a password was not taken, and keeps it in the field", async () => {
    const backend = new FakeBackend("LOCKED");
    backend.refusalByOperation.set("unlock", {
      status: 403,
      body: {
        refusal: "WRONG_PASSWORD",
        error: "That is not the account's master password",
        removal_blockers: [],
      },
    });
    const root = await mountOnDesktop(backend);

    type(root, "#master-password-unlock", "not it");
    await pressEnterIn(root, "#master-password-unlock-form");

    expect(errorOf(root)).toBe("That is not the account's master password");
    expect(
      root.querySelector<HTMLInputElement>("#master-password-unlock")?.value,
    ).toBe("not it");
    expect(root.querySelector("#master-password-unlock-form")).not.toBeNull();
  });
});

describe("the card of an account whose master password the servers no longer store", () => {
  it("says so, and follows the removal once that is chosen", async () => {
    const backend = new FakeBackend("REMOVED_ELSEWHERE");
    const root = await mountOnDesktop(backend);
    expect(sectionOf(root).textContent).toContain(REMOVED_ELSEWHERE_SENTENCE);
    expect(root.querySelector("#master-password-unlock-form")).toBeNull();

    buttonLabelled(root, CONFIRM_REMOVAL_LABEL).click();
    await settle();
    m.redraw.sync();

    expect(backend.posts).toEqual([
      { path: `${BASE_PATH}/confirm-removal`, body: null },
    ]);
    expect(sectionOf(root).textContent).toContain(NO_MASTER_PASSWORD_SENTENCE);
  });

  it("sets a master password again instead, from the same card", async () => {
    const backend = new FakeBackend("REMOVED_ELSEWHERE");
    const root = await mountOnDesktop(backend);

    type(root, "#master-password-new", "correct horse");
    type(root, "#master-password-confirm", "correct horse");
    await pressEnterIn(root, "#master-password-set-form");

    expect(backend.posts).toEqual([
      { path: `${BASE_PATH}/set`, body: { password: "correct horse" } },
    ]);
    expect(sectionOf(root).textContent).toContain(MASTER_PASSWORD_SET_SENTENCE);
  });
});

describe("a refusal of any kind", () => {
  it.each([
    ["set", "NOT_SET", 400, "PASSWORD_TOO_SHORT"],
    ["set", "NOT_SET", 409, "ALREADY_SET"],
    ["set", "NOT_SET", 409, "BLOBS_KEPT_CHANGING"],
    ["set", "NOT_SET", 503, "DEFAULT_KEY_UNAVAILABLE"],
    ["set", "NOT_SET", 502, "REQUEST_FAILED"],
    ["change", "SET", 409, "LOCKED"],
    ["change", "SET", 409, "KEY_NOT_CURRENT"],
    ["change", "SET", 409, "NOT_SET"],
    ["unlock", "LOCKED", 403, "WRONG_PASSWORD"],
    ["unlock", "LOCKED", 422, "DAMAGED_KEY_BUNDLE"],
  ] as const)(
    "of a %s (%s account, HTTP %i %s) is shown in the backend's own sentence",
    async (operation, state, status, refusal) => {
      const backend = new FakeBackend(state);
      const sentence = `The backend's sentence for ${refusal}.`;
      backend.refusalByOperation.set(operation, {
        status,
        body: { refusal, error: sentence, removal_blockers: [] },
      });
      const root = await mountOnDesktop(backend);

      if (operation === "unlock") {
        type(root, "#master-password-unlock", "correct horse");
      } else {
        type(root, "#master-password-new", "correct horse");
        type(root, "#master-password-confirm", "correct horse");
      }
      await pressEnterIn(root, `#master-password-${operation}-form`);

      expect(errorOf(root)).toBe(sentence);
    },
  );

  it("of the read says the settings could not be loaded, and reads again on Try again", async () => {
    const backend = new FakeBackend("SET");
    backend.isReadFailing = true;
    const root = await mountOnDesktop(backend);
    expect(sectionOf(root).dataset.masterPasswordState).toBe("UNREADABLE");
    expect(
      root.querySelector("#master-password-read-error")?.textContent,
    ).toContain(
      "Couldn't load your master password settings. Try again. If this persists, report a bug.",
    );
    expect(root.querySelector("form")).toBeNull();

    backend.isReadFailing = false;
    buttonLabelled(root, "Try again").click();
    await settle();
    m.redraw.sync();

    expect(sectionOf(root).textContent).toContain(MASTER_PASSWORD_SET_SENTENCE);
  });
});

describe("the card on the web", () => {
  const OWNER = accountEntry({ user_id: OWNER_USER_ID, email: OWNER_EMAIL });

  /** Redraw until the section reads `state`. */
  async function untilState(root: HTMLElement, state: string): Promise<void> {
    await until(() => {
      m.redraw.sync();
      return sectionOf(root).dataset.masterPasswordState === state;
    });
  }

  it("sets, changes and removes the signed-in account's master password at the connector", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const root = await mountCard(browser.platform, OWNER);
    expect(sectionOf(root).textContent).toContain(NO_MASTER_PASSWORD_SENTENCE);

    type(root, "#master-password-new", MASTER_PASSWORD);
    type(root, "#master-password-confirm", MASTER_PASSWORD);
    await pressEnterIn(root, "#master-password-set-form");
    await untilState(root, "SET");
    expect(world.connector.keyBundle).not.toBeNull();
    const wrappedUnderTheFirstPassword =
      world.connector.keyBundle?.["wrapped_dek"];

    type(root, "#master-password-new", "another long password");
    type(root, "#master-password-confirm", "another long password");
    await pressEnterIn(root, "#master-password-change-form");
    await until(
      () =>
        world.connector.keyBundle?.["wrapped_dek"] !==
        wrappedUnderTheFirstPassword,
    );
    // The forms are held until the status has been read again.
    await until(() => {
      m.redraw.sync();
      return !buttonLabelled(root, "Remove master password").disabled;
    });
    expect(errorOf(root)).toBe("");

    vi.spyOn(window, "confirm").mockReturnValue(true);
    buttonLabelled(root, "Remove master password").click();
    await untilState(root, "NOT_SET");
    expect(world.connector.keyBundle).toBeNull();
  });

  it("refuses a password that is too short in the tab's own sentence", async () => {
    const world = new WebWorld();
    const browser = world.openBrowser();
    await browser.openAccount();
    const root = await mountCard(browser.platform, OWNER);

    type(root, "#master-password-new", "short");
    type(root, "#master-password-confirm", "short");
    await pressEnterIn(root, "#master-password-set-form");
    await until(() => {
      m.redraw.sync();
      return errorOf(root) !== "";
    });

    expect(errorOf(root)).toBe("A master password has at least 8 characters.");
    expect(world.connector.keyBundle).toBeNull();
  });

  it("unlocks a browser the password was never entered in, and offers to remember it there", async () => {
    const world = new WebWorld();
    await world.openBrowser().setMasterPassword();
    const browser = world.openBrowser();
    // The page reads who is signed in as it loads, which finds the account locked in this browser.
    expect(await browser.platform.account.access.read()).toMatchObject({
      kind: "LOCKED",
    });
    const root = await mountCard(browser.platform, OWNER);
    expect(sectionOf(root).dataset.masterPasswordState).toBe("LOCKED");
    const remember = root.querySelector<HTMLInputElement>(
      "#master-password-remember",
    );
    expect(remember).not.toBeNull();
    expect(remember?.closest("label")?.textContent).toBe(
      "Remember on this device",
    );

    type(root, "#master-password-unlock", "not the password");
    await pressEnterIn(root, "#master-password-unlock-form");
    await until(() => {
      m.redraw.sync();
      return errorOf(root) !== "";
    });
    expect(errorOf(root)).toBe("That is not the account's master password.");

    type(root, "#master-password-unlock", MASTER_PASSWORD);
    await pressEnterIn(root, "#master-password-unlock-form");
    await untilState(root, "SET");
    expect(browser.tabKeys.getItem("minds-web-dek")).not.toBeNull();
  });
});
