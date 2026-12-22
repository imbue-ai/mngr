// The account card on Settings' Account tab: its plan switcher, where
// switching TO explorer is the analytics consent, so the Switch plan button
// must stay refused until the explicit agreement box is checked -- and a new
// dropdown pick must invalidate a previously-checked agreement; and its
// profile block, which shows and changes the account's picture and display
// name and words each refusal.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  clearAppContextForTests,
  registerAppContext,
} from "../../../app-context";
import { PLAN_DISPLAY_NAME_BY_NAME } from "../../../platform/account/planView";
import type { OwnProfile } from "../../../platform/account/profile";
import type { UiAccountEntry } from "../../../platform/feed/messages";
import type { AccountReadFailure } from "../../../models/accountsDetail";
import { AccountsDetailModel } from "../../../models/accountsDetail";
import type { ErrorAction, UserFacingError } from "../../../models/errors";
import { createEmptyStores } from "../../../models/boot";
import { webLogin } from "../../../models/webLogin";
import { setPhoneLayoutForTests } from "../../shell/phone";
import { ShellState } from "../../shell/shell-state";
import type { AnyVnode } from "../../../testing";
import {
  accountEntry,
  allText,
  answeringInTurn,
  attrsOf,
  byId,
  classTokensOf,
  collectText,
  collectVnodes,
  connectorPassthroughUrl,
  forwardedResponse,
  jsonResponse,
  ownProfile,
  platformOverConnector,
  platformOverFetch,
  renderDeep,
  required,
  settle,
  withMindsNative,
} from "../../../testing";
import { Avatar } from "../../components/Avatar";
import { Spinner } from "../../components/Spinner";
import { AccountCard } from "./AccountCard";
import type { ProfilePictureDialogAttrs } from "./ProfilePictureDialog";
import { ProfilePictureDialog } from "./ProfilePictureDialog";

const ACCOUNT = accountEntry({ email: "person@example.com" });

const PRIVACY_POLICY_URL = "https://accounts.example.com/privacy-policy";

function modelOnPlan(
  planName: string,
  fetchImpl?: typeof fetch,
): AccountsDetailModel {
  const model = new AccountsDetailModel(
    fetchImpl === undefined ? undefined : platformOverFetch(fetchImpl),
    () => {},
  );
  const state = model.planStateFor(ACCOUNT.user_id);
  state.isLoaded = true;
  state.planView = {
    plan_name: planName,
    plan_display_name: PLAN_DISPLAY_NAME_BY_NAME[planName] ?? planName,
    available_plans: ["free", "explorer"],
    usage_rows: [],
    is_over_storage_quota: false,
    is_at_bucket_quota: false,
    is_sharing_workspaces: false,
  };
  state.privacyPolicyUrl = PRIVACY_POLICY_URL;
  return model;
}

/** One mounted AccountCard whose re-renders keep the closure's draft state
 * (the picked plan and the checked agreement), the way mithril redraws do --
 * `renderRoot` would instantiate a fresh closure per call and lose it. */
function mountCard(
  model: AccountsDetailModel,
  account: UiAccountEntry = ACCOUNT,
): () => m.Vnode {
  const instance = AccountCard() as unknown as m.Component;
  return () =>
    (instance.view as unknown as (v: m.Vnode) => m.Vnode).call(
      instance,
      m(instance, { model, account } as m.Attributes) as m.Vnode,
    );
}

afterEach(() => {
  clearAppContextForTests();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setPhoneLayoutForTests(null);
});

function switchPlanButton(root: m.Vnode): AnyVnode {
  const button = collectVnodes(root).find(
    (node) => collectText(node).join("").trim() === "Switch plan",
  );
  expect(button).toBeDefined();
  return button as AnyVnode;
}

function pickPlan(root: m.Vnode, planName: string): void {
  const select = collectVnodes(root).find(
    (node) => attrsOf(node).name === "plan",
  );
  expect(select).toBeDefined();
  const onchange = attrsOf(select as AnyVnode).onchange as (
    event: Event,
  ) => void;
  onchange({ target: { value: planName } } as unknown as Event);
}

function agreementCheckbox(root: m.Vnode): AnyVnode | undefined {
  return collectVnodes(root).find(
    (node) => attrsOf(node).id === "explorer-agreement-checkbox",
  );
}

function checkAgreement(root: m.Vnode): void {
  const checkbox = agreementCheckbox(root);
  expect(checkbox).toBeDefined();
  const onchange = attrsOf(checkbox as AnyVnode).onchange as (
    event: Event,
  ) => void;
  onchange({ target: { checked: true } } as unknown as Event);
}

describe("the plan switcher's explorer agreement", () => {
  it("refuses Switch plan until the agreement is checked, then allows it", () => {
    const render = mountCard(modelOnPlan("free"));
    pickPlan(render(), "explorer");

    const pending = render();
    expect(collectText(pending).join(" ")).toContain("share product data");
    expect(
      collectVnodes(pending).some(
        (node) => attrsOf(node).href === PRIVACY_POLICY_URL,
      ),
    ).toBe(true);
    expect(attrsOf(switchPlanButton(pending)).disabled).toBe(true);

    checkAgreement(pending);
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(false);
  });

  it("invalidates a checked agreement when the pick changes", () => {
    const render = mountCard(modelOnPlan("free"));
    pickPlan(render(), "explorer");
    checkAgreement(render());
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(false);

    pickPlan(render(), "free");
    pickPlan(render(), "explorer");
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(true);
  });

  it("needs no agreement for a non-explorer pick", () => {
    const render = mountCard(modelOnPlan("explorer"));
    pickPlan(render(), "free");

    const pending = render();
    expect(collectText(pending).join(" ")).toContain("1 free cloud workspace");
    expect(agreementCheckbox(pending)).toBeUndefined();
    expect(attrsOf(switchPlanButton(pending)).disabled).toBe(false);
  });

  it("refuses Switch plan while the pick equals the current plan", () => {
    const render = mountCard(modelOnPlan("free"));
    // The resting state (no pick yet) is the current plan.
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(true);

    // Picking away enables; picking back to the current plan disables again.
    pickPlan(render(), "explorer");
    checkAgreement(render());
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(false);
    pickPlan(render(), "free");
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(true);
  });

  it("shows a busy spinner and refuses clicks while a switch is in flight", () => {
    const model = modelOnPlan("explorer");
    const render = mountCard(model);
    pickPlan(render(), "free");
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(false);

    model.switchingPlanUserIds.add(ACCOUNT.user_id);
    const busy = collectVnodes(render()).find(
      (node) => collectText(node).join("").trim() === "Switching…",
    );
    expect(busy).toBeDefined();
    expect(attrsOf(busy as AnyVnode).disabled).toBe(true);

    model.switchingPlanUserIds.delete(ACCOUNT.user_id);
    expect(attrsOf(switchPlanButton(render())).disabled).toBe(false);
  });
});

describe("a cached plan being refreshed", () => {
  function refreshIndicator(root: m.Vnode): AnyVnode | undefined {
    return collectVnodes(root).find(
      (node) => attrsOf(node)["aria-label"] === "Refreshing plan and usage",
    );
  }

  it("shows a quiet spinner beside the plan while the fresh read is in flight", () => {
    const model = modelOnPlan("free");
    model.planStateFor(ACCOUNT.user_id).isRefreshing = true;
    const render = mountCard(model);

    const root = render();
    expect(refreshIndicator(root)).toBeDefined();
    expect(collectText(root).join(" ")).toContain("Plan:  Basic");

    model.planStateFor(ACCOUNT.user_id).isRefreshing = false;
    expect(refreshIndicator(render())).toBeUndefined();
  });

  it("says the figures may be out of date when the refresh failed, with a Try again that re-reads", () => {
    const model = modelOnPlan("free");
    model.planStateFor(ACCOUNT.user_id).isRefreshFailed = true;
    const reads: string[] = [];
    vi.spyOn(model, "loadPlan").mockImplementation(async (userId) => {
      reads.push(userId);
    });

    const root = mountCard(model)();
    const text = collectText(root).join(" ");
    vnodeButtonLabelled(root, "Try again").click();

    expect(text).toContain("Couldn't refresh -- these figures may be out of date.");
    expect(text).toContain("Plan:  Basic");
    expect(reads).toEqual([ACCOUNT.user_id]);
  });
});

/** The button in a rendered vnode tree whose text is exactly `label`. */
function vnodeButtonLabelled(root: m.Vnode, label: string): { click: () => void } {
  const button = collectVnodes(root).find(
    (node) =>
      (node.tag === "button" || attrsOf(node).onclick !== undefined) &&
      collectText(node).join("").trim() === label,
  );
  expect(button).toBeDefined();
  return { click: () => (attrsOf(button as AnyVnode).onclick as () => void)() };
}

describe("a plan that could not be read", () => {
  function modelWithPlanFailure(
    failure: AccountReadFailure,
  ): AccountsDetailModel {
    const model = new AccountsDetailModel(undefined, () => {});
    const state = model.planStateFor(ACCOUNT.user_id);
    state.isLoaded = true;
    state.isUnavailable = true;
    state.readFailure = failure;
    return model;
  }

  it("says so with a Try again that re-runs the read, and keeps the reason behind See details", () => {
    const model = modelWithPlanFailure({
      kind: "FAILED",
      details: "account show failed (exit 1)",
    });
    const reads: string[] = [];
    vi.spyOn(model, "loadPlan").mockImplementation(async (userId) => {
      reads.push(userId);
    });

    const root = renderDeep(mountCard(model)()) as m.Vnode;
    const text = collectText(root).join(" ");
    vnodeButtonLabelled(root, "Try again").click();

    expect(text).toContain(
      "Couldn't load your plan and usage. Try again. If this persists, report a bug.",
    );
    expect(text).not.toContain("could not reach Imbue Cloud");
    expect(text).toContain("Report a bug");
    expect(reads).toEqual([ACCOUNT.user_id]);
  });

  it("asks for a fresh sign-in when Imbue Cloud no longer accepts the account's", () => {
    const start = vi
      .spyOn(webLogin, "start")
      .mockImplementation(() => Promise.resolve());
    const root = renderDeep(
      mountCard(
        modelWithPlanFailure({ kind: "SESSION_REJECTED", details: "" }),
      )(),
    ) as m.Vnode;

    vnodeButtonLabelled(root, "Sign in").click();

    expect(collectText(root).join(" ")).toContain(
      "Your Imbue Cloud sign-in has expired.  Sign in again  to see your plan.",
    );
    expect(start).toHaveBeenCalledWith("", { isClosedOnSignIn: true });
  });
});

describe("plan and notification reads that failed", () => {
  function modelWithFailures(
    planFailure: AccountReadFailure,
    notificationFailure: AccountReadFailure,
  ): AccountsDetailModel {
    const model = new AccountsDetailModel(undefined, () => {});
    const plan = model.planStateFor(ACCOUNT.user_id);
    plan.isLoaded = true;
    plan.isUnavailable = true;
    plan.readFailure = planFailure;
    const preferences = model.notificationPreferencesFor(ACCOUNT.user_id);
    preferences.isLoaded = true;
    preferences.readFailure = notificationFailure;
    return model;
  }

  it("says a reason both share once, and Try again re-reads both", () => {
    const model = modelWithFailures(
      { kind: "FAILED", details: "account show failed (exit 1)" },
      { kind: "FAILED", details: "notification read failed (exit 1)" },
    );
    const reads: string[] = [];
    vi.spyOn(model, "loadPlan").mockImplementation(async () => {
      reads.push("plan");
    });
    vi.spyOn(model, "loadNotificationPreferences").mockImplementation(async () => {
      reads.push("notifications");
    });

    const root = renderDeep(mountCard(model)()) as m.Vnode;
    const text = collectText(root).join(" ");
    vnodeButtonLabelled(root, "Try again").click();

    const sentence =
      "Couldn't load your plan, usage and notification settings. Try again. If this persists, report a bug.";
    expect(text.split(sentence)).toHaveLength(2);
    expect(text).not.toContain("Couldn't load your plan and usage.");
    expect(text).not.toContain("Couldn't load your notification settings.");
    expect(reads).toEqual(["plan", "notifications"]);
  });

  it("keeps two notices when the reads failed for different reasons", () => {
    const text = collectText(
      renderDeep(
        mountCard(
          modelWithFailures({ kind: "SESSION_REJECTED", details: "" }, { kind: "FAILED", details: "" }),
        )(),
      ),
    ).join(" ");

    expect(text).toContain("Your Imbue Cloud sign-in has expired.  Sign in again  to see your plan.");
    expect(text).toContain("Couldn't load your notification settings.");
  });

  it("offers Update Imbue Studio in the desktop app when this version is too old for both", async () => {
    const shell = new ShellState(createEmptyStores());
    shell.accountId = "user-cd34";
    registerAppContext({ stores: shell.stores, shell });
    const routed = vi.spyOn(m.route, "set").mockImplementation(() => undefined);
    await withMindsNative({}, async () => {
      const root = renderDeep(
        mountCard(
          modelWithFailures({ kind: "CLIENT_TOO_OLD", details: "" }, { kind: "CLIENT_TOO_OLD", details: "" }),
        )(),
      ) as m.Vnode;

      expect(collectText(root).join(" ")).toContain(
        "This version of Imbue Studio is too old to show your plan and notification settings.  Update Imbue Studio. ",
      );
      vnodeButtonLabelled(root, "Update Imbue Studio").click();
    });
    expect(routed).toHaveBeenCalledWith(
      "/settings",
      { tab: "studio", section: "updates", account: "user-cd34" },
      undefined,
    );
  });
});

describe("the plan switcher's plan names", () => {
  it("offers the free plan as Basic and the explorer plan as Pioneer, keeping their stored names", () => {
    const render = mountCard(modelOnPlan("explorer"));
    const root = render();
    const options = collectVnodes(root).filter(
      (node) => node.tag === "option",
    );
    const labelOf = (value: string): string =>
      collectText(required(options.find((node) => attrsOf(node).value === value))).join("").trim();

    expect(labelOf("free")).toBe("Basic");
    expect(labelOf("explorer")).toBe("Pioneer");
    expect(collectText(root).join(" ")).toContain("Plan:  Pioneer");
  });

  it("names the Pioneer edition in the agreement to switch to explorer", () => {
    const render = mountCard(modelOnPlan("free"));
    pickPlan(render(), "explorer");

    expect(collectText(render()).join(" ")).toContain(
      "I agree to the privacy policy for the Pioneer edition, which includes sharing product data from my workspace with Imbue.",
    );
  });
});

describe("the email notifications switch", () => {
  function modelWithChannels(
    channels: { email_enabled: boolean; in_app_enabled: boolean } | null,
    isLoaded = true,
  ): AccountsDetailModel {
    const model = new AccountsDetailModel(undefined, () => {});
    const state = model.notificationPreferencesFor(ACCOUNT.user_id);
    state.isLoaded = isLoaded;
    state.channels = channels;
    return model;
  }

  function emailSwitch(root: m.Vnode): AnyVnode | undefined {
    return collectVnodes(root).find(
      (node) => attrsOf(node)["data-email-notifications"] !== undefined,
    );
  }

  it("reads the account's email channel, and flips it when pressed", () => {
    const model = modelWithChannels({
      email_enabled: true,
      in_app_enabled: true,
    });
    const flips: boolean[] = [];
    vi.spyOn(model, "setEmailNotifications").mockImplementation(
      async (_userId, isEnabled) => {
        flips.push(isEnabled);
      },
    );
    const root = mountCard(model)();

    const toggle = emailSwitch(root);
    expect(toggle).toBeDefined();
    expect(attrsOf(toggle as AnyVnode)["aria-checked"]).toBe("true");
    expect(attrsOf(toggle as AnyVnode)["aria-label"]).toBe(
      "Receive email notifications?",
    );
    expect(collectText(root)).toContain("Receive email notifications?");
    expect(collectText(root)).toContain("Yes");
    expect(collectText(root)).not.toContain("On");
    (attrsOf(toggle as AnyVnode).onclick as () => void)();

    expect(flips).toEqual([false]);
  });

  it("reads No beside a switch that is off, and asks for it on when pressed", () => {
    const model = modelWithChannels({
      email_enabled: false,
      in_app_enabled: true,
    });
    const flips: boolean[] = [];
    vi.spyOn(model, "setEmailNotifications").mockImplementation(
      async (_userId, isEnabled) => {
        flips.push(isEnabled);
      },
    );
    const root = mountCard(model)();

    const toggle = emailSwitch(root) as AnyVnode;
    expect(attrsOf(toggle)["aria-checked"]).toBe("false");
    expect(collectText(root)).toContain("No");
    expect(collectText(root)).not.toContain("Off");
    (attrsOf(toggle).onclick as () => void)();

    expect(flips).toEqual([true]);
  });

  it("spins in the switch's knob while the preference is written, and holds it", () => {
    const model = modelWithChannels({
      email_enabled: true,
      in_app_enabled: true,
    });
    const spinnersBefore = collectVnodes(mountCard(model)()).filter(
      (node) => node.tag === Spinner,
    ).length;
    model.notificationPreferencesFor(ACCOUNT.user_id).isWriting = true;

    const root = mountCard(model)();

    const toggle = emailSwitch(root) as AnyVnode;
    expect(attrsOf(toggle)["aria-busy"]).toBe("true");
    expect(attrsOf(toggle).disabled).toBe(true);
    expect(
      String(attrsOf(toggle).className ?? attrsOf(toggle).class),
    ).toContain("is-settling");
    expect(
      collectVnodes(root).filter((node) => node.tag === Spinner),
    ).toHaveLength(spinnersBefore);
  });

  it("says the settings could not be loaded rather than drawing a switch, and re-reads on Try again", () => {
    const model = modelWithChannels(null);
    const reads: string[] = [];
    vi.spyOn(model, "loadNotificationPreferences").mockImplementation(
      async (userId) => {
        reads.push(userId);
      },
    );
    const root = renderDeep(mountCard(model)()) as m.Vnode;

    vnodeButtonLabelled(root, "Try again").click();

    expect(emailSwitch(root)).toBeUndefined();
    expect(collectText(root).join(" ")).toContain(
      "Couldn't load your notification settings. Try again. If this persists, report a bug.",
    );
    expect(reads).toEqual([ACCOUNT.user_id]);
  });

  it("waits in words before the channels are known", () => {
    const root = mountCard(modelWithChannels(null, false))();

    expect(emailSwitch(root)).toBeUndefined();
    expect(collectText(root).join(" ")).toContain(
      "Loading notification settings",
    );
  });
});

describe("AccountCard backup cleanup", () => {
  it("says an unfinished cleanup in our words and offers it again", () => {
    // An over-quota plan links its destroyed-workspace backups through the registered shell.
    const stores = createEmptyStores();
    registerAppContext({ stores, shell: new ShellState(stores) });
    const model = modelOnPlan("free");
    const state = model.planStateFor(ACCOUNT.user_id);
    state.planView = { ...state.planView!, is_over_storage_quota: true };
    state.trimStatus = {
      is_running: false,
      detail: "Backup cleanup didn't finish. Try again. If this persists, report a bug.",
      error_detail: "restic forget failed (exit 1): repository is locked",
    };
    const trimmed: string[] = [];
    vi.spyOn(model, "trimBackups").mockImplementation(async (userId: string) => {
      trimmed.push(userId);
    });

    const notice = collectVnodes(mountCard(model)()).find(
      (node) => attrsOf(node).id === `trim-error-${ACCOUNT.user_id}`,
    );
    expect(notice).toBeDefined();
    const noticeAttrs = attrsOf(notice!) as {
      error: { message: string; details: string };
      actions: Array<{ label: string; onclick: () => void }>;
    };
    expect(noticeAttrs.error.details).toContain("repository is locked");
    const [tryAgain] = noticeAttrs.actions;
    expect(tryAgain.label).toBe("Try again");
    tryAgain.onclick();
    expect(trimmed).toEqual([ACCOUNT.user_id]);
  });
});

describe("the usage figures", () => {
  /** A card over a plan with one row that has a note and one that has none. */
  function drawnUsage(): AnyVnode {
    const model = modelOnPlan("free");
    const state = model.planStateFor(ACCOUNT.user_id);
    state.planView = {
      ...state.planView!,
      usage_rows: [
        { label: "Backup storage", used: "0.0 GB", limit: "25.0 GB", note: "Total across all workspace backups." },
        { label: "Backup repositories", used: "0", limit: "3", note: "" },
      ],
    };
    return required(byId(collectVnodes(mountCard(model)()), "account-usage"));
  }

  it("is a three-column table in a wide window", () => {
    const usage = drawnUsage();

    expect(usage.tag).toBe("table");
    const cells = collectVnodes(usage).filter((node) => node.tag === "td");
    expect(cells.map((cell) => allText(cell))).toEqual([
      "Backup storage",
      "0.0 GB of 25.0 GB",
      "Total across all workspace backups.",
      "Backup repositories",
      "0 of 3",
      "",
    ]);
  });

  it("puts each row's label and figure on one line on a phone, with its note under them at full width", () => {
    setPhoneLayoutForTests(true);
    const usage = drawnUsage();

    expect(usage.tag).toBe("dl");
    expect(collectVnodes(usage).some((node) => node.tag === "table")).toBe(false);
    const [storage, repositories] = (usage.children as AnyVnode[]);
    // Each row is a group the list holds directly, so it stays a list a screen reader can read.
    expect([storage.tag, repositories.tag]).toEqual(["div", "div"]);
    const [label, figure, note] = storage.children as AnyVnode[];
    expect([label, figure].map((node) => [node.tag, allText(node)])).toEqual([
      ["dt", "Backup storage"],
      ["dd", "0.0 GB of 25.0 GB"],
    ]);
    // The note is the row's own line across both columns, not a squeezed column beside the figure.
    expect([note.tag, allText(note)]).toEqual(["dd", "Total across all workspace backups."]);
    expect(classTokensOf(note)).toContain("col-span-2");
    // A row with no note draws no empty line.
    expect((repositories.children as AnyVnode[]).filter((node) => node !== null)).toHaveLength(2);
  });
});

describe("the shared-workspaces link", () => {
  it("is offered only while the account holds a share", () => {
    // The link is the window's account's hub page, read off the registered shell.
    const stores = createEmptyStores();
    registerAppContext({ stores, shell: new ShellState(stores) });
    const model = modelOnPlan("free");
    const state = model.planStateFor(ACCOUNT.user_id);
    expect(
      collectVnodes(mountCard(model)()).some(
        (node) => attrsOf(node).id === "account-shared-workspaces-link",
      ),
    ).toBe(false);

    state.planView = { ...state.planView!, is_sharing_workspaces: true };
    const link = collectVnodes(mountCard(model)()).find(
      (node) => attrsOf(node).id === "account-shared-workspaces-link",
    );
    expect(link).toBeDefined();
    expect(attrsOf(link as AnyVnode).href).toBe(
      "/account/local/workspaces/shared",
    );
  });
});

describe("the profile block", () => {
  const PICTURE_URL = "https://pictures.example/person-0a1b.jpg";
  const NAMED = accountEntry({ email: "person@example.com", display_name: "Pat Person", workspace_count: 2 });
  const PICTURED = { ...NAMED, profile_picture_url: PICTURE_URL };
  const PROFILE_ROUTE = connectorPassthroughUrl(NAMED.user_id, "/accounts/api/profile");
  const PICTURE_ROUTE = connectorPassthroughUrl(NAMED.user_id, "/accounts/api/profile/picture");
  const CROPPED = new Blob([new Uint8Array([0xff, 0xd8])], { type: "image/jpeg" });
  const CHOSEN = new File(["png"], "photo.png", { type: "image/png" });

  function identity(overrides: Partial<OwnProfile> = {}): OwnProfile {
    return ownProfile({ email: NAMED.email, display_name: NAMED.display_name, ...overrides });
  }

  /** The card of `account` over a desktop whose connector answers each profile change from `answer`, with every
   * change it was sent as its method and path. */
  function cardOver(account: UiAccountEntry, answer: () => Response | Promise<Response> = () => forwardedResponse(identity())) {
    const { platform, sentToConnector: sent } = platformOverConnector(answer);
    const model = new AccountsDetailModel(platform, () => {});
    return { render: mountCard(model, account), sent, model };
  }

  function typeName(root: m.Vnode, name: string): void {
    (attrsOf(required(byId(root, "profile-name"))).oninput as (event: unknown) => void)({ target: { value: name } });
  }

  /** Submit the name form, as Save and Enter in the field both do. Answers whether the page load was held off. */
  function submitName(root: m.Vnode): boolean {
    let isDefaultPrevented = false;
    (attrsOf(required(byId(root, "profile-name-form"))).onsubmit as (event: unknown) => void)({
      preventDefault: () => {
        isDefaultPrevented = true;
      },
    });
    return isDefaultPrevented;
  }

  /** Type `name` in the field and submit the form, then let the answer land. */
  async function saveName(render: () => m.Vnode, name: string): Promise<void> {
    typeName(render(), name);
    submitName(render());
    await settle();
  }

  function pressById(root: m.Vnode, id: string): void {
    (attrsOf(required(byId(root, id))).onclick as () => void)();
  }

  /** The notice of a change that failed for another reason than the connector's own refusal. */
  function profileError(root: m.Vnode): { error: UserFacingError; actions: ErrorAction[] } {
    return attrsOf(required(byId(root, "profile-error"))) as unknown as {
      error: UserFacingError;
      actions: ErrorAction[];
    };
  }

  function avatarOf(root: m.Vnode): Record<string, unknown> {
    return attrsOf(required(collectVnodes(root).find((node) => node.tag === Avatar)));
  }

  function cropDialog(root: m.Vnode): ProfilePictureDialogAttrs {
    return attrsOf(
      required(collectVnodes(root).find((node) => node.tag === ProfilePictureDialog)),
    ) as unknown as ProfilePictureDialogAttrs;
  }

  /** Choose `file` in the system picker the block's hidden file input opens. Answers what the input then holds. */
  function chooseFile(root: m.Vnode, file: File | undefined): string {
    const target = { files: file === undefined ? [] : [file], value: "C:\\fakepath\\photo.png" };
    (attrsOf(required(byId(root, "profile-picture-file"))).onchange as (event: unknown) => void)({ target });
    return target.value;
  }

  function disabledOf(root: m.Vnode, ids: readonly string[]): unknown[] {
    return ids.map((id) => attrsOf(required(byId(root, id))).disabled);
  }

  it("stacks the picture over the name's field, and Log out under both, on a phone", () => {
    /** The class tokens of the row holding the profile and Log out, and of the row holding the picture and the form. */
    const rows = (root: m.Vnode): { header: string[]; profile: string[] } => {
      const nodes = collectVnodes(root);
      const block = required(byId(root, "account-profile"));
      const blockParent = required(
        nodes.find((node) => Array.isArray(node.children) && (node.children as unknown[]).includes(block)),
      );
      const header = required(
        nodes.find((node) => Array.isArray(node.children) && (node.children as unknown[]).includes(blockParent)),
      );
      const form = required(byId(block, "profile-name-form"));
      const profile = required(
        collectVnodes(block).find((node) => Array.isArray(node.children) && (node.children as unknown[]).includes(form)),
      );
      return { header: classTokensOf(header), profile: classTokensOf(profile) };
    };

    const wide = rows(cardOver(PICTURED).render());
    expect(wide.header).toContain("justify-between");
    expect(wide.profile).not.toContain("flex-col");
    clearAppContextForTests();

    setPhoneLayoutForTests(true);
    const phone = rows(cardOver(PICTURED).render());
    expect(phone.header).toContain("flex-col");
    expect(phone.header).not.toContain("justify-between");
    expect(phone.profile).toContain("flex-col");
  });

  it("heads the card with the picture at 64px, the name in its field, the email and the workspace count", () => {
    const root = cardOver(PICTURED).render();
    const block = required(byId(root, "account-profile"));

    expect(avatarOf(root)).toMatchObject({ id: "profile-picture", src: PICTURE_URL, label: "Pat Person", size: 64 });
    const field = attrsOf(required(byId(block, "profile-name")));
    expect(field.value).toBe("Pat Person");
    expect(field.maxlength).toBe(80);
    expect(allText(required(byId(block, "account-email")))).toBe("person@example.com");
    expect(allText(block)).toContain("2 workspace(s)");
    expect(allText(renderDeep(block))).toContain("Name");
  });

  it("draws a monogram of the email for an account with no picture and no name, and offers no Remove photo", () => {
    const root = cardOver(ACCOUNT).render();

    expect(avatarOf(root)).toMatchObject({ src: null, label: "person@example.com", size: 64 });
    expect(attrsOf(required(byId(root, "profile-name"))).value).toBe("");
    expect(byId(root, "profile-picture-remove")).toBeUndefined();
    expect(allText(required(byId(root, "profile-picture-change")))).toBe("Change photo");
  });

  it("monograms the name of an account that has one", () => {
    expect(avatarOf(cardOver(NAMED).render()).label).toBe("Pat Person");
  });

  it("offers Remove photo only while the account has a picture, and removes it at the connector", async () => {
    const { render, sent } = cardOver(PICTURED);
    expect(allText(required(byId(render(), "profile-picture-remove")))).toBe("Remove photo");

    pressById(render(), "profile-picture-remove");
    await settle();

    expect(sent.map((request) => request.line)).toEqual([`DELETE ${PICTURE_ROUTE}`]);
    // The connector's answer is shown at once, before the accounts frame follows it.
    const after = render();
    expect(avatarOf(after).src).toBeNull();
    expect(byId(after, "profile-picture-remove")).toBeUndefined();
  });

  it("enables Save only while the field differs from the saved name", () => {
    const { render } = cardOver(NAMED);
    expect(attrsOf(required(byId(render(), "profile-name-save"))).disabled).toBe(true);

    typeName(render(), "Pat P.");
    expect(attrsOf(required(byId(render(), "profile-name"))).value).toBe("Pat P.");
    expect(attrsOf(required(byId(render(), "profile-name-save"))).disabled).toBe(false);

    typeName(render(), "Pat Person");
    expect(attrsOf(required(byId(render(), "profile-name-save"))).disabled).toBe(true);
  });

  it("saves the name from its form, so Enter in the field saves, and shows the saved name at once", async () => {
    const { render, sent } = cardOver(NAMED, () => forwardedResponse(identity({ display_name: "Pat P." })));
    typeName(render(), "Pat P.");
    const form = required(byId(render(), "profile-name-form"));
    expect(form.tag).toBe("form");
    // Save is the form's own submit button, with no click handler of its own to run beside the submit.
    expect(attrsOf(required(byId(form, "profile-name-save"))).onclick).toBeUndefined();

    expect(submitName(render())).toBe(true);
    await settle();

    expect(sent.map((request) => request.line)).toEqual([`PUT ${PROFILE_ROUTE}`]);
    expect(JSON.parse(String(sent[0].body))).toEqual({ display_name: "Pat P." });
    const after = render();
    expect(attrsOf(required(byId(after, "profile-name"))).value).toBe("Pat P.");
    expect(avatarOf(after).label).toBe("Pat P.");
    expect(attrsOf(required(byId(after, "profile-name-save"))).disabled).toBe(true);
  });

  it("clears the name when an emptied field is saved", async () => {
    const { render, sent } = cardOver(NAMED, () => forwardedResponse(identity({ display_name: null })));

    await saveName(render, "");

    expect(JSON.parse(String(sent[0].body))).toEqual({ display_name: null });
    expect(avatarOf(render()).label).toBe("person@example.com");
  });

  it("holds all three controls and the field, and spins in the one that is saving, while a change is on its way", async () => {
    const controls = ["profile-picture-change", "profile-picture-remove", "profile-name", "profile-name-save"];
    const { render } = cardOver(PICTURED, () => new Promise<Response>(() => undefined));
    typeName(render(), "Pat P.");
    expect(disabledOf(render(), controls)).toEqual([false, false, false, false]);

    submitName(render());
    await settle();

    const saving = render();
    expect(disabledOf(saving, controls)).toEqual([true, true, true, true]);
    const save = required(byId(saving, "profile-name-save"));
    expect(allText(save)).toBe("Saving…");
    expect(collectVnodes(save).some((node) => node.tag === Spinner)).toBe(true);
    for (const idle of ["profile-picture-change", "profile-picture-remove"]) {
      expect(collectVnodes(required(byId(saving, idle))).some((node) => node.tag === Spinner), idle).toBe(false);
    }
  });

  it.each([
    ["profile-picture-change", "Saving…", (dialog: ProfilePictureDialogAttrs) => dialog.onUse(CROPPED)],
    ["profile-picture-remove", "Removing…", (_: ProfilePictureDialogAttrs, root: m.Vnode) =>
      pressById(root, "profile-picture-remove")],
  ] as const)("spins in %s while the picture is on its way", async (id, label, start) => {
    const { render } = cardOver(PICTURED, () => new Promise<Response>(() => undefined));
    const root = render();

    start(cropDialog(root), root);
    await settle();

    const busy = required(byId(render(), id));
    expect(allText(busy)).toBe(label);
    expect(collectVnodes(busy).some((node) => node.tag === Spinner)).toBe(true);
    expect(attrsOf(required(byId(render(), "profile-name-save"))).disabled).toBe(true);
  });

  it("opens the system file picker for an image from Change photo", () => {
    const clicked: string[] = [];
    vi.stubGlobal("document", {
      getElementById: (id: string) => ({ click: () => clicked.push(id) }),
    });
    const root = cardOver(NAMED).render();
    const input = attrsOf(required(byId(root, "profile-picture-file")));
    expect(input.type).toBe("file");
    expect(input.accept).toBe("image/*");

    pressById(root, "profile-picture-change");

    expect(clicked).toEqual(["profile-picture-file"]);
  });

  it("opens the crop dialog on the chosen image, and sends the picture it hands back", async () => {
    const { render, sent } = cardOver(NAMED, () => forwardedResponse(identity({ profile_picture_url: PICTURE_URL })));
    expect(cropDialog(render()).file).toBeNull();

    // The input is emptied, so that choosing the same file again is still a change.
    expect(chooseFile(render(), CHOSEN)).toBe("");
    expect(cropDialog(render()).file).toBe(CHOSEN);
    expect(sent).toEqual([]);

    cropDialog(render()).onUse(CROPPED);
    await settle();

    expect(cropDialog(render()).file).toBeNull();
    expect(sent.map((request) => request.line)).toEqual([`PUT ${PICTURE_ROUTE}`]);
    expect(sent[0].body).toBe(CROPPED);
    expect(avatarOf(render()).src).toBe(PICTURE_URL);
    expect(byId(render(), "profile-picture-remove")).toBeDefined();
  });

  it("opens nothing when the picker is put away with no file chosen", () => {
    const { render } = cardOver(NAMED);

    chooseFile(render(), undefined);

    expect(cropDialog(render()).file).toBeNull();
  });

  it("closes the crop dialog on Cancel and sends nothing", async () => {
    const { render, sent } = cardOver(NAMED);
    chooseFile(render(), CHOSEN);

    cropDialog(render()).onCancel();
    await settle();

    expect(cropDialog(render()).file).toBeNull();
    expect(sent).toEqual([]);
  });

  it("says under the controls why a chosen file was not used, until another is chosen", () => {
    const { render } = cardOver(NAMED);
    chooseFile(render(), new File(["not an image"], "notes.txt", { type: "text/plain" }));

    cropDialog(render()).onRefused("Imbue Studio can't read that file as an image.");

    expect(cropDialog(render()).file).toBeNull();
    const problem = required(byId(render(), "profile-picture-problem"));
    expect(attrsOf(problem).role).toBe("alert");
    expect(allText(renderDeep(problem))).toContain("Imbue Studio can't read that file as an image.");

    chooseFile(render(), CHOSEN);
    expect(byId(render(), "profile-picture-problem")).toBeUndefined();
  });

  it("shows the connector's own sentence inline for a name it refused, keeps what was typed, and offers no retry", async () => {
    const refusal = "Display name must be at most 80 characters";
    const { render } = cardOver(NAMED, () => forwardedResponse({ detail: refusal }, 400));

    await saveName(render, "x".repeat(81));

    const root = render();
    const notice = required(byId(root, "profile-refusal"));
    expect(attrsOf(notice).role).toBe("alert");
    expect(allText(renderDeep(notice))).toContain(refusal);
    expect(byId(root, "profile-error")).toBeUndefined();
    expect(allText(renderDeep(required(byId(root, "account-profile"))))).not.toContain("Try again");
    expect(attrsOf(required(byId(root, "profile-name"))).value).toBe("x".repeat(81));
    expect(attrsOf(required(byId(root, "profile-name-save"))).disabled).toBe(false);
  });

  it("offers Sign in, then Try again, when Imbue Cloud no longer accepts the account's sign-in", async () => {
    const start = vi.spyOn(webLogin, "start").mockImplementation(() => Promise.resolve());
    const { render, sent } = cardOver(NAMED, () => forwardedResponse({ detail: "unauthorised" }, 401));
    await saveName(render, "Pat P.");

    const root = render();
    expect(byId(root, "profile-refusal")).toBeUndefined();
    const notice = profileError(root);
    expect(notice.error.message).toBe("Your Imbue Cloud sign-in has expired. *Sign in again*, then try again.");
    expect(notice.actions.map((action) => action.label)).toEqual(["Sign in", "Try again"]);

    notice.actions[0].onclick();
    expect(start).toHaveBeenCalledWith("", { isClosedOnSignIn: true });

    notice.actions[1].onclick();
    await settle();
    expect(sent.map((request) => request.line)).toEqual([`PUT ${PROFILE_ROUTE}`, `PUT ${PROFILE_ROUTE}`]);
  });

  it("names what failed for any other answer, with the response behind See details and a Try again that repeats it", async () => {
    const { render, sent } = cardOver(
      NAMED,
      answeringInTurn(
        () => forwardedResponse({ detail: "Imbue Cloud is not answering" }, 502),
        () => forwardedResponse(identity({ profile_picture_url: PICTURE_URL })),
      ),
    );
    cropDialog(render()).onUse(CROPPED);
    await settle();

    const notice = profileError(render());
    expect(notice.error.message).toBe("Couldn't update your photo. Try again. If this persists, report a bug.");
    expect(notice.error.details).toContain("Imbue Cloud is not answering");
    expect(notice.actions.map((action) => action.label)).toEqual(["Try again"]);

    notice.actions[0].onclick();
    await settle();

    expect(sent.map((request) => request.body)).toEqual([CROPPED, CROPPED]);
    expect(byId(render(), "profile-error")).toBeUndefined();
    expect(avatarOf(render()).src).toBe(PICTURE_URL);
  });

  it("offers Update Imbue Studio in the desktop app when this version is too old to change the profile", async () => {
    const shell = new ShellState(createEmptyStores());
    registerAppContext({ stores: shell.stores, shell });
    const { render } = cardOver(NAMED, () => forwardedResponse({ detail: "Upgrade required" }, 426));
    await saveName(render, "Pat P.");

    await withMindsNative({}, async () => {
      const notice = profileError(render());
      expect(notice.error.message).toBe(
        "This version of Imbue Studio is too old to change your profile. *Update Imbue Studio.*",
      );
      expect(notice.actions.map((action) => action.label)).toEqual(["Update Imbue Studio"]);
    });
  });

  it("offers a restart, and no second try, when this window's own login with the app lapsed", async () => {
    const { render } = cardOver(NAMED, () => jsonResponse({ error: "Not authenticated" }, 401));
    await saveName(render, "Pat P.");

    await withMindsNative({}, async () => {
      const notice = profileError(render());
      expect(notice.error.message).toBe("Imbue Studio needs to restart to reconnect this window.");
      expect(notice.actions.map((action) => action.label)).toEqual(["Restart Imbue Studio"]);
    });
  });

  it("keeps each account's profile to itself: what is typed for one is not in another's field", () => {
    const other = accountEntry({ user_id: "user-2", email: "other@example.com", display_name: "Other" });
    const { model, render } = cardOver(NAMED);
    typeName(render(), "Pat P.");

    const otherCard = mountCard(model, other)();

    expect(attrsOf(required(byId(otherCard, "profile-name"))).value).toBe("Other");
    expect(attrsOf(required(byId(otherCard, "profile-name-save"))).disabled).toBe(true);
    expect(attrsOf(required(byId(render(), "profile-name"))).value).toBe("Pat P.");
  });
});
