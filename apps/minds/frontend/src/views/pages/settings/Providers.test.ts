// The providers in Settings (specs/account-settings-and-providers, 4.5 and
// 4.6): an account's on its Account tab, this computer's own and the local
// account's connections under Studio > This computer. Each section's view is
// drawn directly, since there is no DOM to mount into, over a backend that
// answers the requests its controls send.

import m from "mithril";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { clearAppContextForTests } from "../../../app-context";
import type { UiAccountProvidersEntry, UiConnectionEntry } from "../../../generated/ui";
import { errorDialogs } from "../../../models/errorDialog";
import type { ConnectionPasswordModel } from "../../../models/masterPassword";
import type { UiProvidersMessage } from "../../../platform/feed/messages";
import type { AnyVnode, SentRequest } from "../../../testing";
import {
  accountEntry,
  accountsMessage,
  allText,
  attrsOf,
  byId,
  classesOf,
  collectVnodes,
  createFormDefaults,
  jsonResponse,
  renderDeep,
  required,
  sentRequest,
  settle,
  updatesShell,
  withAttr,
} from "../../../testing";
import { BTN_VARIANTS } from "../../components/constants";
import type { CloudAccountsModalAttrs } from "../create/CloudAccountsModal";
import { CloudAccountsModal } from "../create/CloudAccountsModal";
import { ConnectionPasswordDialog } from "./ConnectionPasswordDialog";
import type { AccountProvidersAttrs } from "./Providers";
import { AccountProviders, ComputerProviders } from "./Providers";
import {
  accountProvidersEntry,
  connectionEntry,
  deviceProviderEntries,
  deviceProviderEntriesWithLimaFailed,
  erroredConnectionEntry,
  localConnectionEntry,
  localProvidersEntry,
  profileMissingConnectionEntry,
  providersMessage,
  rowOrder,
} from "./Providers.testing";

const ALICE = accountEntry();
const ALICE_OWNER = { userId: ALICE.user_id, label: ALICE.email };
const LOCAL = "local";
const KEPT_HERE = localConnectionEntry();
const NO_MASTER_PASSWORD = accountProvidersEntry({ is_connection_owner_eligible: false });
const LOCKED = accountProvidersEntry({ state: "LOCKED", is_connection_owner_eligible: false });
const FORM_DEFAULTS_PATH = "/ui/api/create/form-defaults";
const SET_PASSWORD_URL = `/ui/api/accounts/${ALICE.user_id}/master-password/set`;
const ENTER_PASSWORD_URL = `/ui/api/accounts/${ALICE.user_id}/master-password/unlock`;

beforeEach(() => {
  errorDialogs.attachHost();
});

afterEach(() => {
  while (errorDialogs.current !== null) errorDialogs.dismiss();
  errorDialogs.detachHost();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  clearAppContextForTests();
});

type Answer = (request: SentRequest) => Response | Promise<Response> | undefined;

interface Section {
  view: () => AnyVnode;
  /** Every request the section's controls sent, in order. */
  requests: SentRequest[];
  /** How often the section asked for Studio > This computer to be shown. */
  shownComputer: { count: number };
  /** How often the section said the account's master password was set or entered from it. */
  masterPasswordChanges: { count: number };
}

/** A window on `accountId` that was sent `frame`, over a backend that answers what `answer` leaves unanswered:
 * the connection form's defaults, a master password that is taken, and any connection route with an empty OK. */
function windowOn(accountId: string, frame: UiProvidersMessage, answer?: Answer): SentRequest[] {
  const shell = updatesShell({}, false);
  shell.stores.accounts.applyAccountsMessage(accountsMessage([ALICE], accountId));
  shell.accountId = accountId;
  shell.stores.providers.applyProvidersMessage(frame);
  const requests: SentRequest[] = [];
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const request = sentRequest(String(input), init);
    requests.push(request);
    const answered = answer?.(request);
    if (answered !== undefined) return Promise.resolve(answered);
    if (request.url.startsWith(FORM_DEFAULTS_PATH)) return Promise.resolve(jsonResponse(createFormDefaults()));
    if (request.url.includes("/master-password/"))
      return Promise.resolve(jsonResponse({ state: "SET", removal_blockers: [] }));
    if (request.url.includes("/cloud-accounts/local-profiles")) return Promise.resolve(jsonResponse({ profiles: [] }));
    return Promise.resolve(jsonResponse({}));
  });
  vi.spyOn(m, "redraw").mockImplementation(() => undefined);
  return requests;
}

/** Answer every confirm the window raises with `isConfirmed`: the questions it was asked, and the window's alert,
 * which nothing should call. */
function answeringConfirms(isConfirmed: boolean) {
  const asked: string[] = [];
  const alert = vi.fn();
  vi.stubGlobal("window", {
    alert,
    confirm: (question: string) => {
      asked.push(question);
      return isConfirmed;
    },
  });
  return { asked, alert };
}

/** Alice's providers on her Account tab, in a window of hers. */
function accountSection(
  entry: UiAccountProvidersEntry = accountProvidersEntry(),
  answer?: Answer,
  frame: Partial<UiProvidersMessage> = {},
): Section {
  const requests = windowOn(ALICE.user_id, providersMessage({ accounts: [entry, localProvidersEntry()], ...frame }), answer);
  const shownComputer = { count: 0 };
  const masterPasswordChanges = { count: 0 };
  const component = AccountProviders();
  const vnode = m(AccountProviders, {
    accountId: ALICE.user_id,
    onShowComputer: () => {
      shownComputer.count += 1;
    },
    onMasterPasswordChanged: () => {
      masterPasswordChanges.count += 1;
    },
  }) as m.Vnode<AccountProvidersAttrs>;
  return {
    view: () => component.view.call(component, vnode) as AnyVnode,
    requests,
    shownComputer,
    masterPasswordChanges,
  };
}

/** This computer's providers, in a window on `accountId`, with `connections` kept in the local account. */
function computerSection(
  connections: UiConnectionEntry[] = [],
  answer?: Answer,
  accountId: string = ALICE.user_id,
  frame: Partial<UiProvidersMessage> = {},
): Section {
  const requests = windowOn(
    accountId,
    providersMessage({ accounts: [accountProvidersEntry(), localProvidersEntry(connections)], ...frame }),
    answer,
  );
  const component = ComputerProviders();
  const vnode = m(ComputerProviders) as m.Vnode;
  return {
    view: () => component.view.call(component, vnode) as AnyVnode,
    requests,
    shownComputer: { count: 0 },
    masterPasswordChanges: { count: 0 },
  };
}

/** The connection's row, drawn the way the reader sees it. */
function connectionRow(root: unknown, instance: string): AnyVnode {
  return renderDeep(
    required(
      withAttr(root, "data-connection-instance").find((row) => attrsOf(row)["data-connection-instance"] === instance),
    ),
  ) as AnyVnode;
}

/** A provider's own row (an account's Imbue Cloud, or one of this computer's providers), as the reader sees it. */
function providerRow(root: unknown, name: string): AnyVnode {
  return renderDeep(
    required(withAttr(root, "data-provider-name").find((row) => attrsOf(row)["data-provider-name"] === name)),
  ) as AnyVnode;
}

function editButton(root: unknown, instance: string): AnyVnode {
  return required(
    withAttr(root, "data-connection-edit").find((button) => attrsOf(button)["data-connection-edit"] === instance),
  );
}

function removeButton(root: unknown, instance: string): AnyVnode {
  return required(
    withAttr(root, "data-connection-remove").find((button) => attrsOf(button)["data-connection-remove"] === instance),
  );
}

/** The Check again button of a row's problem notice. */
function recheckButton(root: unknown, instance: string): AnyVnode {
  return required(byId(noticeButtons(root, instance), `connection-recheck-${instance}`));
}

/** The group of rows the section draws for `owner`: an owner's id, or "device" for this computer's own providers. */
function ownerGroup(root: unknown, owner: string): AnyVnode {
  return required(
    withAttr(root, "data-account-section").find((group) => attrsOf(group)["data-account-section"] === owner),
  );
}

function press(vnode: AnyVnode | undefined): void {
  (attrsOf(required(vnode)).onclick as () => void)();
}

/** The buttons of a row's problem notice, without its See details toggle. */
function noticeButtons(root: unknown, instance: string): AnyVnode[] {
  return collectVnodes(byId(connectionRow(root, instance), `connection-problem-${instance}`)).filter(
    (vnode) => vnode.tag === "button" && !allText(vnode).includes("See details"),
  );
}

/** The connection dialog the section draws, by what it was handed. */
function connectionDialog(root: unknown): CloudAccountsModalAttrs {
  const dialogs = collectVnodes(root).filter((vnode) => vnode.tag === CloudAccountsModal);
  expect(dialogs).toHaveLength(1);
  return attrsOf(dialogs[0]) as unknown as CloudAccountsModalAttrs;
}

/** The master password question the section draws; undefined for a section that never asks one. */
function passwordQuestion(root: unknown): ConnectionPasswordModel | undefined {
  const dialogs = collectVnodes(root).filter((vnode) => vnode.tag === ConnectionPasswordDialog);
  expect(dialogs.length).toBeLessThanOrEqual(1);
  return dialogs[0] === undefined ? undefined : (attrsOf(dialogs[0]).model as ConnectionPasswordModel);
}

function formDefaultsReads(requests: SentRequest[]): string[] {
  return requests.filter((request) => request.url.startsWith(FORM_DEFAULTS_PATH)).map((request) => request.url);
}

function masterPasswordRequests(requests: SentRequest[]): SentRequest[] {
  return requests.filter((request) => request.url.includes("/master-password/"));
}

/** Each request as its method and URL. */
function sentLines(requests: SentRequest[]): string[] {
  return requests.map((request) => `${request.method} ${request.url}`);
}

describe("an account's providers", () => {
  const SPARE = connectionEntry({
    id: "conn-2",
    instance: "modal_" + "2".repeat(32),
    backend: "modal",
    backend_label: "Modal",
    alias: "spare",
    identifier: "ak…9999",
    placement: {},
  });

  it("are headed Providers, with what they are for and Add connection", () => {
    const root = accountSection().view();

    expect(attrsOf(root).id).toBe("account-providers");
    expect(attrsOf(root)["data-account-section"]).toBe(ALICE.user_id);
    expect(allText(required(collectVnodes(root).find((vnode) => vnode.tag === "h2")))).toBe("Providers");
    expect(allText(root)).toContain("Where this account's workspaces can run.");
    expect(allText(required(byId(root, "account-add-connection")))).toBe("Add connection");
  });

  it("list the account's Imbue Cloud first, then each connection it owns, and nothing of this computer's or the local account's", () => {
    const own = connectionEntry();
    const { view, requests } = accountSection(accountProvidersEntry({ connections: [own, SPARE] }), undefined, {
      accounts: [accountProvidersEntry({ connections: [own, SPARE] }), localProvidersEntry([KEPT_HERE])],
    });
    const root = view();

    expect(rowOrder(root)).toEqual([`imbue_cloud_${ALICE.user_id}`, own.instance, SPARE.instance]);
    const text = allText(renderDeep(root));
    expect(text).not.toContain("kept here");
    expect(text).not.toContain("docker");
    expect(text).not.toContain("lima");
    expect(requests).toEqual([]);
  });

  it("draw the Imbue Cloud row with its name, backend and status, and no controls", () => {
    const row = providerRow(accountSection().view(), `imbue_cloud_${ALICE.user_id}`);

    expect(allText(row)).toBe(`imbue_cloud_${ALICE.user_id} imbue_cloud OK`);
    expect(collectVnodes(row).filter((vnode) => vnode.tag === "button")).toEqual([]);
  });

  it("say that the account could not be checked on its Imbue Cloud row, with the raw error behind See details", () => {
    const section = accountSection(
      accountProvidersEntry({
        imbue_cloud: {
          name: `imbue_cloud_${ALICE.user_id}`,
          backend: "imbue_cloud",
          status: "ERROR",
          error_type: "ProviderUnavailableError",
          error_message: "The connector did not answer",
        },
      }),
    );
    const root = section.view();

    const row = allText(providerRow(root, `imbue_cloud_${ALICE.user_id}`));
    expect(row).toContain("Error");
    expect(row).toContain("The connector did not answer. Workspaces on it may be missing from the list.");
    expect(row).not.toContain("ProviderUnavailableError");
    expect(row).toContain("Report a bug");
    const notice = required(byId(root, `provider-problem-imbue_cloud_${ALICE.user_id}`));
    expect((attrsOf(notice).error as { details: string }).details).toBe(
      "ProviderUnavailableError: The connector did not answer",
    );
  });

  it("draw each connection with its name, backend, placement, identifier, status, Edit and Remove", () => {
    const own = connectionEntry();
    const root = accountSection(accountProvidersEntry({ connections: [own, SPARE] })).view();

    expect(allText(connectionRow(root, own.instance))).toBe("team aws AWS us-west-2 AKIA…1234 OK Edit Remove");
    // A connection with no pinned placement names none.
    expect(allText(connectionRow(root, SPARE.instance))).toBe("spare Modal ak…9999 OK Edit Remove");
    expect(attrsOf(editButton(root, own.instance))).toMatchObject({
      disabled: false,
      title: "Replace this connection's credentials",
    });
    expect(attrsOf(removeButton(root, own.instance))).toMatchObject({
      disabled: false,
      title: "Remove this connection",
    });
  });

  it("place a zone-pinned connection by its zone", () => {
    const zoned = connectionEntry({ backend: "gcp", backend_label: "GCP", placement: { default_zone: "us-central1-a" } });

    const root = accountSection(accountProvidersEntry({ connections: [zoned] })).view();

    expect(allText(connectionRow(root, zoned.instance))).toContain("GCP us-central1-a");
  });

  it("say there are no connections yet under the Imbue Cloud row, and nothing of the kind once there is one", () => {
    const none = accountSection().view();
    expect(withAttr(none, "data-no-connections").map(allText)).toEqual(["No connections yet."]);
    expect(rowOrder(none)).toEqual([`imbue_cloud_${ALICE.user_id}`]);

    const one = accountSection(accountProvidersEntry({ connections: [connectionEntry()] })).view();
    expect(withAttr(one, "data-no-connections")).toEqual([]);
    expect(allText(one)).not.toContain("No connections yet.");
  });

  it("close by saying where this computer's providers and local connections are, with a link that shows them", () => {
    const section = accountSection();
    const root = section.view();

    expect(allText(root)).toContain(
      "This computer's own providers, and connections kept on this computer alone, are in  Studio › This computer .",
    );
    const link = required(byId(root, "account-show-computer"));
    expect(link.tag).toBe("button");
    expect(allText(link)).toBe("Studio › This computer");

    press(link);

    expect(section.shownComputer.count).toBe(1);
  });

  it("draw nothing for an account the providers frame has no entry for", () => {
    const { view } = accountSection(accountProvidersEntry(), undefined, { accounts: [localProvidersEntry()] });

    expect(view()).toBeNull();
  });

  it("leads a failed check's row with the provider's reason and fix, keeping the raw error behind See details", () => {
    const errored = erroredConnectionEntry();
    const root = accountSection(accountProvidersEntry({ connections: [errored, connectionEntry()] })).view();

    const row = allText(connectionRow(root, errored.instance));
    expect(row).toContain("The SSO session for profile 'work' has expired.");
    // The fix is set apart and the command it names is set as code, so
    // neither the asterisks nor the backticks are text on screen.
    expect(row).toContain("To fix it,");
    expect(row).toContain("aws sso login --profile work");
    expect(row).not.toContain("`aws sso login");
    expect(row).not.toContain("*run");
    expect(row).not.toContain("ProviderNotAuthorizedError");
    const notices = withAttr(root, "error").map((vnode) => attrsOf(vnode).error as { details: string });
    expect(notices.map((error) => error.details)).toEqual([
      "ProviderNotAuthorizedError: The SSO session for profile 'work' has expired",
    ]);
    // A connection whose check passed says nothing under its name line.
    expect(byId(root, `connection-problem-${connectionEntry().instance}`)).toBeUndefined();
  });

  it("offers a report on a failed check's row, but not on a login to set up, whose own Check again is the next step", () => {
    const errored = erroredConnectionEntry();
    const missing = profileMissingConnectionEntry();
    const root = accountSection(accountProvidersEntry({ connections: [errored, missing] })).view();

    expect(allText(connectionRow(root, errored.instance))).toContain("Report a bug");
    const setupRow = connectionRow(root, missing.instance);
    const setupNotice = allText(byId(setupRow, `connection-problem-${missing.instance}`));
    expect(setupNotice).toContain("not set up on this computer");
    expect(setupNotice).toContain("Check again");
    expect(allText(setupRow)).not.toContain("Report a bug");
  });

  it.each([
    [
      "a login to set up",
      profileMissingConnectionEntry(),
      ["Check again"],
      "Check again whether the login is set up on this computer",
    ],
    ["a failed check", erroredConnectionEntry(), ["Check again", "Report a bug"], "Check this connection again"],
  ])("offers %s a Check again that waits on the login, and checks the connection again", (_, connection, labels, tooltip) => {
    const { instance } = connection;
    const section = accountSection(accountProvidersEntry({ connections: [connection] }));

    expect(noticeButtons(section.view(), instance).map(allText)).toEqual(labels);
    expect(attrsOf(recheckButton(section.view(), instance))["data-tooltip"]).toBe(tooltip);
    // Both rows ask the user to run a login first; Check again only confirms
    // it, so nothing here is the dark button.
    expect(
      noticeButtons(section.view(), instance)
        .filter((button) => classesOf(button).includes(BTN_VARIANTS.primary))
        .map(allText),
    ).toEqual([]);

    press(recheckButton(section.view(), instance));

    expect(sentLines(section.requests)).toEqual([
      `POST /api/v1/desktop/cloud-accounts/${instance}/recheck`,
    ]);
    expect(attrsOf(recheckButton(section.view(), instance)).disabled).toBe(true);
    // A second press while the first is on its way checks nothing again.
    press(recheckButton(section.view(), instance));
    expect(section.requests).toHaveLength(1);
  });

  it("offers no Check again on a row that has nothing to be checked again for", () => {
    const locked = connectionEntry({ status: "LOCKED" });
    const root = accountSection(accountProvidersEntry({ connections: [locked] })).view();

    expect(byId(root, `connection-problem-${locked.instance}`)).toBeUndefined();
    expect(allText(connectionRow(root, locked.instance))).toContain("Locked");
    expect(allText(connectionRow(root, locked.instance))).not.toContain("Check again");
  });

  it.each([
    ["NO_CREDENTIALS", "This connection's credentials are not available on this device."],
    ["READ_ONLY", "This connection was added by a newer version of the app."],
  ] as const)("keeps Edit held, and says why, on a %s row that no password brings back", async (status, tooltip) => {
    const held = connectionEntry({ status });
    const section = accountSection(accountProvidersEntry({ connections: [held] }));

    expect(attrsOf(editButton(section.view(), held.instance))).toMatchObject({ disabled: true, title: tooltip });
  });

  it("holds Remove, and says why, while workspaces are on the connection", () => {
    const inUse = connectionEntry({ workspace_count: 2 });
    const root = accountSection(accountProvidersEntry({ connections: [inUse] })).view();

    expect(attrsOf(removeButton(root, inUse.instance))).toMatchObject({
      disabled: true,
      title: "In use by 2 workspaces. Remove them first.",
    });
  });
});

describe("removing and re-checking an account's connection", () => {
  const CONNECTION = connectionEntry({
    instance: "modal_" + "0".repeat(32),
    backend: "modal",
    backend_label: "Modal",
    alias: "team modal",
    identifier: "ak…1234",
    placement: {},
    status: "PROFILE_MISSING",
  });

  /** Alice's section with her one connection, whose routes `answer` serves, and what the confirm box was asked. */
  function sectionWith(answer: () => Response, isConfirmed = true, connection = CONNECTION) {
    const connectionUrl = `/api/v1/desktop/cloud-accounts/${connection.instance}`;
    const section = accountSection(accountProvidersEntry({ connections: [connection] }), (request) =>
      request.url.startsWith(connectionUrl) ? answer() : undefined,
    );
    return { ...section, ...answeringConfirms(isConfirmed) };
  }

  /** Press the row's button labelled `label`; the row's notice draws its actions only once rendered. */
  function pressLabelled(view: () => AnyVnode, label: string): void {
    press(
      collectVnodes(renderDeep(view())).find(
        (node) => node.tag === "button" && allText(node) === label && attrsOf(node).onclick !== undefined,
      ),
    );
  }

  it("asks before removing, saying the keys are forgotten on every device that syncs the account, then removes it", async () => {
    const { view, requests, asked } = sectionWith(() => jsonResponse({}), true, connectionEntry());
    const { instance } = connectionEntry();

    press(removeButton(view(), instance));

    expect(asked).toHaveLength(1);
    expect(asked[0]).toContain('Remove "team aws" (AWS) from Imbue Studio?');
    expect(asked[0]).toContain("The stored keys are forgotten on every device that syncs this account.");
    expect(asked[0]).not.toContain("on this computer.");
    expect(sentLines(requests)).toEqual([
      `DELETE /api/v1/desktop/cloud-accounts/${instance}`,
    ]);
    // Held until the next providers frame takes the row away.
    expect(attrsOf(removeButton(view(), instance))).toMatchObject({ disabled: true, title: "Removing this connection" });
    expect(attrsOf(editButton(view(), instance))).toMatchObject({ disabled: true, title: "Removing this connection" });
    await settle();
    expect(errorDialogs.current).toBeNull();
    expect(attrsOf(removeButton(view(), instance)).disabled).toBe(true);
  });

  it("removes a connection once however often Remove is pressed, and holds its Check again meanwhile", () => {
    const errored = erroredConnectionEntry();
    const { view, requests } = sectionWith(() => jsonResponse({}), true, errored);

    press(removeButton(view(), errored.instance));
    press(removeButton(view(), errored.instance));

    expect(sentLines(requests)).toEqual([`DELETE /api/v1/desktop/cloud-accounts/${errored.instance}`]);
    expect(attrsOf(recheckButton(view(), errored.instance))).toMatchObject({
      disabled: true,
      "data-tooltip": "Removing this connection",
    });
  });

  it("says a connection that uses a login leaves that login alone on each device", () => {
    const login = profileMissingConnectionEntry();
    const { view, asked } = sectionWith(() => jsonResponse({}), false, login);

    press(removeButton(view(), login.instance));

    expect(asked[0]).toContain(
      "The connection is removed from every device that syncs this account; the login it uses on each device is untouched.",
    );
  });

  it("removes nothing when the question is answered no", () => {
    const { view, requests } = sectionWith(() => jsonResponse({}), false);

    press(removeButton(view(), CONNECTION.instance));

    expect(requests).toEqual([]);
    expect(attrsOf(removeButton(view(), CONNECTION.instance)).disabled).toBe(false);
  });

  it("shows a refused removal's own sentence in the styled dialog and lets the row be removed again", async () => {
    const refusal = "This connection still has 1 active workspace. Remove it first, then remove the connection.";
    const { view } = sectionWith(() => jsonResponse({ error: refusal, code: "connection_in_use" }, 409));

    press(removeButton(view(), CONNECTION.instance));
    expect(attrsOf(removeButton(view(), CONNECTION.instance)).disabled).toBe(true);
    await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());

    expect(errorDialogs.current?.error.message).toBe(refusal);
    expect(errorDialogs.current?.error.details).toContain("HTTP 409");
    expect(attrsOf(removeButton(view(), CONNECTION.instance)).disabled).toBe(false);
  });

  it("tells a re-check the app refused in the styled dialog, with the answer behind See details", async () => {
    const { view, alert } = sectionWith(() =>
      jsonResponse({ error: `Unknown cloud account '${CONNECTION.instance}'.` }, 404),
    );

    pressLabelled(view, "Check again");

    await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());
    expect(errorDialogs.current?.title).toBe("Couldn't check team modal again");
    expect(errorDialogs.current?.error).toEqual({
      message: "Try again. If this persists, report a bug.",
      details: `HTTP 404\nUnknown cloud account '${CONNECTION.instance}'.`,
    });
    expect(alert).not.toHaveBeenCalled();
    // The row can be checked again once the refusal was read.
    expect(attrsOf(recheckButton(view(), CONNECTION.instance)).disabled).toBe(false);
  });

  it("says to update Imbue Studio when a newer version wrote the connection", async () => {
    const tooNew = "This connection was added by a newer version of the app; update the app to manage it.";
    const { view } = sectionWith(() => jsonResponse({ error: tooNew, code: "connection_too_new" }, 409));

    pressLabelled(view, "Remove");

    await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());
    expect(errorDialogs.current?.title).toBe("Couldn't remove team modal");
    expect(errorDialogs.current?.error.message).toBe(
      "A newer version of Imbue Studio added team modal, so this version can't remove it. " +
        "*Update Imbue Studio, then try again.*",
    );
    expect(errorDialogs.current?.error.details).toContain(tooNew);
  });

  it("names the connection for any other refused removal, keeping the server's text behind See details", async () => {
    const { view } = sectionWith(() => jsonResponse({ error: "Could not write the provider settings." }, 500));

    pressLabelled(view, "Remove");

    await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());
    expect(errorDialogs.current?.title).toBe("Couldn't remove team modal");
    expect(errorDialogs.current?.error).toEqual({
      message: "Try again. If this persists, report a bug.",
      details: "HTTP 500\nCould not write the provider settings.",
    });
  });

  it.each(["Check again", "Remove"])(
    "keeps the app-wide 500's plain text behind See details when %s fails",
    async (label) => {
      const { view } = sectionWith(() => new Response("Internal Server Error: OSError('disk full')", { status: 500 }));

      pressLabelled(view, label);

      await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());
      expect(errorDialogs.current?.title).toMatch(/^Couldn't (check|remove) team modal/);
      expect(errorDialogs.current?.error.message).toBe("Try again. If this persists, report a bug.");
      expect(errorDialogs.current?.error.details).toBe("HTTP 500\nInternal Server Error: OSError('disk full')");
    },
  );
});

describe("adding a connection to an account", () => {
  it("opens the connection dialog at once for an account that can own one, offering that account alone", async () => {
    const { view, requests, masterPasswordChanges } = accountSection();
    expect(connectionDialog(view()).state.isOpen).toBe(false);

    press(byId(view(), "account-add-connection"));
    await settle();

    const dialog = connectionDialog(view());
    expect(dialog.state.isOpen).toBe(true);
    expect(dialog.state.mode).toBe("add");
    expect(dialog.state.view).toBe("form");
    expect(dialog.state.ownerUserId).toBe(ALICE.user_id);
    expect(dialog.ownerOptions).toEqual([ALICE_OWNER]);
    expect(dialog.isOwnerFixed).toBe(true);
    expect(dialog.state.ineligibleOwnerNote).toBe("");
    // The dialog's backend and region tables are the create form's, read as the window's account.
    expect(formDefaultsReads(requests)).toEqual([`${FORM_DEFAULTS_PATH}?account=${ALICE.user_id}`]);
    expect(dialog.backends).toEqual(createFormDefaults().connection_backends);
    expect(dialog.state.backend).toBe(createFormDefaults().connection_backends[0].name);
    expect(required(passwordQuestion(view())).isAsking).toBe(false);
    expect(masterPasswordRequests(requests)).toEqual([]);
    expect(masterPasswordChanges.count).toBe(0);
  });

  it("draws the open dialog with the account as its fixed owner and no choice of another", async () => {
    const { view } = accountSection();
    press(byId(view(), "account-add-connection"));
    await settle();

    const drawn = renderDeep(view());

    expect(allText(required(byId(drawn, "ca-owner-fixed")))).toBe(ALICE.email);
    expect(byId(drawn, "ca-owner")).toBeUndefined();
    expect(allText(drawn)).not.toContain("Local account");
  });

  it("reads the connection form's defaults once, however often the dialog is opened", async () => {
    const { view, requests } = accountSection();

    press(byId(view(), "account-add-connection"));
    await settle();
    connectionDialog(view()).state.close();
    press(byId(view(), "account-add-connection"));
    await settle();

    expect(formDefaultsReads(requests)).toHaveLength(1);
    expect(connectionDialog(view()).state.isOpen).toBe(true);
  });

  it("is offered to an account with no master password, and to a locked one, as to any other", () => {
    for (const entry of [NO_MASTER_PASSWORD, LOCKED]) {
      const add = required(byId(accountSection(entry).view(), "account-add-connection"));

      expect(allText(add)).toBe("Add connection");
      expect(attrsOf(add).disabled).toBeUndefined();
    }
  });

  it("asks an account with no master password to set one first, then opens the connection dialog", async () => {
    const { view, requests, masterPasswordChanges } = accountSection(NO_MASTER_PASSWORD);

    press(byId(view(), "account-add-connection"));
    await settle();

    const question = required(passwordQuestion(view()));
    expect(question.isAsking).toBe(true);
    expect(question.accountId).toBe(ALICE.user_id);
    expect(question.need).toBe("SET_MASTER_PASSWORD");
    // Nothing of the connection dialog yet: not its form defaults, and not the dialog.
    expect(requests).toEqual([]);
    expect(connectionDialog(view()).state.isOpen).toBe(false);
    expect(masterPasswordChanges.count).toBe(0);

    question.draft = { password: "correct horse", confirmation: "correct horse" };
    await question.submit();
    await settle();

    expect(masterPasswordRequests(requests)).toEqual([
      { method: "POST", url: SET_PASSWORD_URL, body: { password: "correct horse" } },
    ]);
    expect(question.isAsking).toBe(false);
    const dialog = connectionDialog(view());
    expect(dialog.state.isOpen).toBe(true);
    expect(dialog.state.mode).toBe("add");
    expect(dialog.state.ownerUserId).toBe(ALICE.user_id);
    expect(dialog.ownerOptions).toEqual([ALICE_OWNER]);
    // The account was not replaced by the local account for having been ineligible when the button was pressed.
    expect(dialog.state.ineligibleOwnerNote).toBe("");
    // The page is told, once, so that what else shows the master password reads it again.
    expect(masterPasswordChanges.count).toBe(1);
  });

  it("asks a locked account to enter its master password first, then opens the connection dialog", async () => {
    const { view, requests, masterPasswordChanges } = accountSection(LOCKED);

    press(byId(view(), "account-add-connection"));
    await settle();

    const question = required(passwordQuestion(view()));
    expect(question.isAsking).toBe(true);
    expect(question.need).toBe("ENTER_MASTER_PASSWORD");
    expect(connectionDialog(view()).state.isOpen).toBe(false);

    question.password = "correct horse";
    await question.submit();
    await settle();

    expect(masterPasswordRequests(requests)).toEqual([
      { method: "POST", url: ENTER_PASSWORD_URL, body: { password: "correct horse" } },
    ]);
    expect(connectionDialog(view()).state.isOpen).toBe(true);
    expect(connectionDialog(view()).state.ownerUserId).toBe(ALICE.user_id);
    expect(masterPasswordChanges.count).toBe(1);
  });

  it("tells the page when the account turns out to have a master password, and opens the connection dialog once it is entered", async () => {
    const { view, requests, masterPasswordChanges } = accountSection(NO_MASTER_PASSWORD, (request) =>
      request.url === SET_PASSWORD_URL
        ? jsonResponse(
            { refusal: "ALREADY_SET", error: "This account already has a master password", removal_blockers: [] },
            409,
          )
        : undefined,
    );
    press(byId(view(), "account-add-connection"));
    const question = required(passwordQuestion(view()));
    question.draft = { password: "a new horse", confirmation: "a new horse" };

    await question.submit();
    await settle();

    // Another device set one since this computer last heard: what else shows where it stands reads it again.
    expect(question.isAsking).toBe(true);
    expect(question.need).toBe("ENTER_MASTER_PASSWORD");
    expect(masterPasswordChanges.count).toBe(1);
    expect(connectionDialog(view()).state.isOpen).toBe(false);

    question.password = "correct horse";
    await question.submit();
    await settle();

    expect(masterPasswordRequests(requests).map((request) => request.url)).toEqual([
      SET_PASSWORD_URL,
      ENTER_PASSWORD_URL,
    ]);
    expect(connectionDialog(view()).state.isOpen).toBe(true);
    expect(connectionDialog(view()).state.ownerUserId).toBe(ALICE.user_id);
    expect(masterPasswordChanges.count).toBe(2);
  });

  it("opens nothing, and sends nothing, when the master password dialog is put away", async () => {
    const { view, requests, masterPasswordChanges } = accountSection(NO_MASTER_PASSWORD);
    press(byId(view(), "account-add-connection"));
    const question = required(passwordQuestion(view()));
    question.draft = { password: "correct horse", confirmation: "correct horse" };

    question.cancel();
    await settle();

    expect(question.isAsking).toBe(false);
    expect(connectionDialog(view()).state.isOpen).toBe(false);
    expect(requests).toEqual([]);
    expect(masterPasswordChanges.count).toBe(0);
  });

  it("opens nothing when the master password is refused, and keeps the dialog with what was typed", async () => {
    const { view, requests, masterPasswordChanges } = accountSection(LOCKED, (request) =>
      request.url === ENTER_PASSWORD_URL
        ? jsonResponse({ refusal: "WRONG_PASSWORD", error: "That is not it.", removal_blockers: [] }, 403)
        : undefined,
    );
    press(byId(view(), "account-add-connection"));
    const question = required(passwordQuestion(view()));
    question.password = "wrong horse";

    await question.submit();
    await settle();

    expect(question.isAsking).toBe(true);
    expect(question.error).toBe("That is not it.");
    expect(question.password).toBe("wrong horse");
    expect(connectionDialog(view()).state.isOpen).toBe(false);
    expect(formDefaultsReads(requests)).toEqual([]);
    expect(masterPasswordChanges.count).toBe(0);
  });

  it("says in the styled dialog that the connection form couldn't open, with the failed request behind See details", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const { view } = accountSection(accountProvidersEntry(), (request) =>
      request.url.startsWith(FORM_DEFAULTS_PATH) ? jsonResponse({ error: "boom" }, 500) : undefined,
    );

    press(byId(view(), "account-add-connection"));
    await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());

    expect(errorDialogs.current?.title).toBe("Couldn't open the connection form");
    expect(errorDialogs.current?.error.message).toBe("Try again. If this persists, report a bug.");
    expect(errorDialogs.current?.error.details).toContain("failed (500)");
    expect(connectionDialog(view()).state.isOpen).toBe(false);
  });

  it("says there is no cloud provider to add one for when the form's defaults list none", async () => {
    const { view } = accountSection(accountProvidersEntry(), (request) =>
      request.url.startsWith(FORM_DEFAULTS_PATH)
        ? jsonResponse(createFormDefaults({ connection_backends: [] }))
        : undefined,
    );

    press(byId(view(), "account-add-connection"));
    await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());

    expect(errorDialogs.current?.title).toBe("Couldn't add a connection");
    expect(errorDialogs.current?.error.message).toBe(
      "Imbue Studio couldn't find a cloud provider to add one for. If this persists, report a bug.",
    );
    expect(connectionDialog(view()).state.isOpen).toBe(false);
  });
});

describe("editing an account's connection", () => {
  it("opens the connection dialog on the row's connection, with its owner fixed", async () => {
    const own = connectionEntry();
    const { view, requests } = accountSection(accountProvidersEntry({ connections: [own] }));

    press(editButton(view(), own.instance));
    await settle();

    const dialog = connectionDialog(view());
    expect(dialog.state.isOpen).toBe(true);
    expect(dialog.state.mode).toBe("edit");
    expect(dialog.state.editInstance).toBe(own.instance);
    expect(dialog.state.editOwnerLabel).toBe(ALICE.email);
    expect(dialog.state.ownerUserId).toBe(ALICE.user_id);
    expect(dialog.state.alias).toBe("team aws");
    expect(dialog.state.region).toBe("us-west-2");
    expect(dialog.ownerOptions).toEqual([ALICE_OWNER]);
    expect(required(passwordQuestion(view())).isAsking).toBe(false);
    expect(masterPasswordRequests(requests)).toEqual([]);
  });

  it("keeps Edit live on a locked account's row, asks for the master password first, then opens the edit", async () => {
    const locked = connectionEntry({ status: "LOCKED" });
    const { view, requests, masterPasswordChanges } = accountSection(
      { ...LOCKED, connections: [locked] },
    );
    const edit = editButton(view(), locked.instance);
    expect(attrsOf(edit)).toMatchObject({
      disabled: false,
      title: "Enter your master password to edit this connection",
    });

    press(edit);
    await settle();

    const question = required(passwordQuestion(view()));
    expect(question.isAsking).toBe(true);
    expect(question.need).toBe("ENTER_MASTER_PASSWORD");
    expect(question.accountId).toBe(ALICE.user_id);
    expect(connectionDialog(view()).state.isOpen).toBe(false);
    expect(requests).toEqual([]);

    question.password = "correct horse";
    await question.submit();
    await settle();

    expect(masterPasswordRequests(requests)).toEqual([
      { method: "POST", url: ENTER_PASSWORD_URL, body: { password: "correct horse" } },
    ]);
    const dialog = connectionDialog(view());
    expect(dialog.state.isOpen).toBe(true);
    expect(dialog.state.mode).toBe("edit");
    expect(dialog.state.editInstance).toBe(locked.instance);
    expect(masterPasswordChanges.count).toBe(1);
  });

  it("opens no edit when the master password dialog of a locked row is put away", async () => {
    const locked = connectionEntry({ status: "LOCKED" });
    const { view, requests } = accountSection(
      { ...LOCKED, connections: [locked] },
    );
    press(editButton(view(), locked.instance));

    required(passwordQuestion(view())).cancel();
    await settle();

    expect(connectionDialog(view()).state.isOpen).toBe(false);
    expect(requests).toEqual([]);
  });

  // A login-backed row holds nothing sealed, so its status is never Locked, yet its account must be able to own a
  // connection here for an edit of it to be saved.
  it.each([
    ["an account whose master password was not entered here", LOCKED, "ENTER_MASTER_PASSWORD"],
    ["an account with no master password", NO_MASTER_PASSWORD, "SET_MASTER_PASSWORD"],
  ] as const)("asks %s for it before editing a row that is not locked itself", async (_account, entry, need) => {
    const login = profileMissingConnectionEntry();
    const { view, requests } = accountSection({ ...entry, connections: [login] });

    press(editButton(view(), login.instance));
    await settle();

    const question = required(passwordQuestion(view()));
    expect(question.isAsking).toBe(true);
    expect(question.need).toBe(need);
    expect(question.accountId).toBe(ALICE.user_id);
    expect(connectionDialog(view()).state.isOpen).toBe(false);
    expect(requests).toEqual([]);
  });

  it("opens a login-backed connection on the login it names, and lists this computer's logins", async () => {
    const login = profileMissingConnectionEntry({ placement: { aws_profile: "home", default_region: "us-east-1" } });
    const { view, requests } = accountSection(accountProvidersEntry({ connections: [login] }));

    press(editButton(view(), login.instance));
    await settle();

    const { state } = connectionDialog(view());
    expect(state.credentialSource).toBe("local_profile");
    expect(state.awsProfile).toBe("home");
    expect(requests.map((request) => request.url)).toContain(
      "/api/v1/desktop/cloud-accounts/local-profiles?backend=aws",
    );
  });

  it("says to update Imbue Studio for a connection on a backend this version cannot edit", async () => {
    const unknown = connectionEntry({ backend: "oracle", backend_label: "Oracle Cloud" });
    const { view } = accountSection(accountProvidersEntry({ connections: [unknown] }));

    press(editButton(view(), unknown.instance));
    await vi.waitFor(() => expect(errorDialogs.current).not.toBeNull());

    expect(errorDialogs.current?.title).toBe("Couldn't edit team aws");
    expect(errorDialogs.current?.error.message).toBe(
      "This version of Imbue Studio can't edit Oracle Cloud connections. *Update Imbue Studio, then try again.*",
    );
    expect(errorDialogs.current?.isBugReportOffered).toBe(false);
    expect(connectionDialog(view()).state.isOpen).toBe(false);
  });
});

describe("this computer's providers", () => {
  const LOCAL_OWNER = { userId: LOCAL, label: "Local account" };

  it("are headed Providers, and say they are the same whichever account a window shows", () => {
    const root = computerSection().view();

    expect(attrsOf(root).id).toBe("computer-providers");
    expect(allText(required(collectVnodes(root).find((vnode) => vnode.tag === "h3")))).toBe("Providers");
    expect(allText(root)).toContain("Where workspaces can run from this computer, whichever account a window shows.");
  });

  it("list this computer's own providers, each with its name, backend and status, and no controls", () => {
    const root = computerSection([KEPT_HERE]).view();
    const device = ownerGroup(root, "device");

    expect(rowOrder(device)).toEqual(["docker", "lima"]);
    expect(allText(providerRow(device, "docker"))).toBe("docker docker OK");
    expect(allText(providerRow(device, "lima"))).toBe("lima lima OK");
    const drawn = renderDeep(device);
    expect(collectVnodes(drawn).filter((vnode) => vnode.tag === "button")).toEqual([]);
    expect(withAttr(device, "data-connection-edit")).toEqual([]);
    expect(withAttr(device, "data-connection-remove")).toEqual([]);
  });

  it("list Vultr beside Docker and Lima, as the provider of this computer it is", () => {
    const section = computerSection([], undefined, ALICE.user_id, {
      device_providers: [...deviceProviderEntries(), { name: "vultr", backend: "vultr", status: "OK" }],
    });

    expect(rowOrder(section.view())).toEqual(["docker", "lima", "vultr"]);
    expect(allText(providerRow(section.view(), "vultr"))).toBe("vultr vultr OK");
  });

  it("say under a provider's row why its last check failed, with a report and the raw error behind See details", () => {
    const section = computerSection([], undefined, ALICE.user_id, {
      device_providers: deviceProviderEntriesWithLimaFailed(),
    });
    const root = section.view();

    const row = allText(providerRow(root, "lima"));
    expect(row).toContain("Error");
    expect(row).toContain("limactl list timed out. Workspaces on it may be missing from the list.");
    expect(row).not.toContain("DiscoveryError");
    expect(row).toContain("Report a bug");
    expect((attrsOf(required(byId(root, "provider-problem-lima"))).error as { details: string }).details).toBe(
      "DiscoveryError: limactl list timed out",
    );
    expect(byId(root, "provider-problem-docker")).toBeUndefined();
  });

  it("names a provider that gave no reason as a provider, not as an account", () => {
    const section = computerSection([], undefined, ALICE.user_id, {
      device_providers: [{ name: "docker", backend: "docker", status: "ERROR" }],
    });

    expect(allText(providerRow(section.view(), "docker"))).toContain("Couldn't check this provider.");
  });

  it("list the local account's connections under their own heading, with the rows and controls an account's have", () => {
    const errored = erroredConnectionEntry();
    const root = computerSection([KEPT_HERE, errored]).view();
    const group = ownerGroup(root, LOCAL);

    expect(allText(required(collectVnodes(group).find((vnode) => vnode.tag === "h4")))).toBe(
      "Connections on this computer only",
    );
    expect(allText(group)).toContain(
      "Offered when you create a workspace from any account's window. Their keys never leave this computer.",
    );
    expect(allText(required(byId(group, "computer-add-connection")))).toBe("Add connection");
    expect(rowOrder(group)).toEqual([KEPT_HERE.instance, errored.instance]);
    expect(allText(connectionRow(group, KEPT_HERE.instance))).toBe("kept here AWS us-west-2 AKIA…1234 OK Edit Remove");
    expect(attrsOf(editButton(group, KEPT_HERE.instance)).disabled).toBe(false);
    expect(attrsOf(removeButton(group, KEPT_HERE.instance)).disabled).toBe(false);
    const problem = allText(connectionRow(group, errored.instance));
    expect(problem).toContain("The SSO session for profile 'work' has expired.");
    expect(noticeButtons(group, errored.instance).map(allText)).toEqual(["Check again", "Report a bug"]);
    // The window's account's own Imbue Cloud and connections are its Account tab's.
    expect(allText(renderDeep(root))).not.toContain("imbue_cloud");
  });

  it("say the local account has no connections yet, and still offer to add one", () => {
    const root = computerSection([]).view();

    expect(withAttr(root, "data-no-connections").map(allText)).toEqual(["No connections yet."]);
    expect(byId(root, "computer-add-connection")).toBeDefined();
  });

  it("check a local connection again from its row", () => {
    const missing = profileMissingConnectionEntry();
    const section = computerSection([missing]);

    press(recheckButton(section.view(), missing.instance));

    expect(sentLines(section.requests)).toEqual([
      `POST /api/v1/desktop/cloud-accounts/${missing.instance}/recheck`,
    ]);
  });

  it("asks before removing a local connection, saying its keys are forgotten on this computer, then removes it", () => {
    const section = computerSection([KEPT_HERE]);
    const { asked } = answeringConfirms(true);

    press(removeButton(section.view(), KEPT_HERE.instance));

    expect(asked[0]).toContain("The stored keys are forgotten on this computer.");
    expect(asked[0]).not.toContain("every device that syncs this account");
    expect(sentLines(section.requests)).toEqual([
      `DELETE /api/v1/desktop/cloud-accounts/${KEPT_HERE.instance}`,
    ]);
  });

  it("says a local connection that uses a login leaves that login alone", () => {
    const login = profileMissingConnectionEntry();
    const section = computerSection([login]);
    const { asked } = answeringConfirms(false);

    press(removeButton(section.view(), login.instance));

    expect(asked[0]).toContain("The connection is removed from this computer; the login it uses is untouched.");
    expect(section.requests).toEqual([]);
  });

  it("opens the connection dialog from Add connection with the local account as its one, fixed owner", async () => {
    const { view, requests } = computerSection([KEPT_HERE]);

    press(byId(view(), "computer-add-connection"));
    await settle();

    const dialog = connectionDialog(view());
    expect(dialog.state.isOpen).toBe(true);
    expect(dialog.state.mode).toBe("add");
    expect(dialog.state.ownerUserId).toBe(LOCAL);
    expect(dialog.ownerOptions).toEqual([LOCAL_OWNER]);
    expect(dialog.isOwnerFixed).toBe(true);
    expect(formDefaultsReads(requests)).toHaveLength(1);
    const drawn = renderDeep(view());
    expect(allText(required(byId(drawn, "ca-owner-fixed")))).toBe("Local account");
    expect(byId(drawn, "ca-owner")).toBeUndefined();
    // Nothing about a master password, which the local account never needs: the owner was fixed by the caller.
    expect(byId(drawn, "ca-owner-note")).toBeUndefined();
  });

  it("opens the connection dialog from a local row's Edit, on that connection", async () => {
    const { view } = computerSection([KEPT_HERE]);

    press(editButton(view(), KEPT_HERE.instance));
    await settle();

    const dialog = connectionDialog(view());
    expect(dialog.state.mode).toBe("edit");
    expect(dialog.state.editInstance).toBe(KEPT_HERE.instance);
    expect(dialog.state.editOwnerLabel).toBe("Local account");
    expect(dialog.state.ownerUserId).toBe(LOCAL);
  });

  it("never asks for a master password: not from Add connection, and not in a window whose own account cannot own a connection yet", async () => {
    // The window's account cannot own a connection yet, which says nothing of the local account's.
    const { view, requests } = computerSection([KEPT_HERE], undefined, ALICE.user_id, {
      accounts: [
        LOCKED,
        localProvidersEntry([KEPT_HERE]),
      ],
    });
    expect(passwordQuestion(view())).toBeUndefined();

    press(byId(view(), "computer-add-connection"));
    await settle();
    expect(connectionDialog(view()).state.isOpen).toBe(true);
    connectionDialog(view()).state.close();
    press(editButton(view(), KEPT_HERE.instance));
    await settle();

    expect(connectionDialog(view()).state.mode).toBe("edit");
    expect(passwordQuestion(view())).toBeUndefined();
    expect(masterPasswordRequests(requests)).toEqual([]);
  });

  it("draw the same in an account's window and in the local account's", () => {
    const frame: Partial<UiProvidersMessage> = { device_providers: deviceProviderEntriesWithLimaFailed() };
    const drawnIn = (accountId: string): { text: string; rows: string[] } => {
      const root = computerSection([KEPT_HERE, erroredConnectionEntry()], undefined, accountId, frame).view();
      const result = { text: allText(renderDeep(root)), rows: rowOrder(root) };
      clearAppContextForTests();
      return result;
    };

    const inAccountWindow = drawnIn(ALICE.user_id);
    const inLocalWindow = drawnIn(LOCAL);

    expect(inLocalWindow).toEqual(inAccountWindow);
    expect(inAccountWindow.rows).toEqual(["docker", "lima", KEPT_HERE.instance, erroredConnectionEntry().instance]);
  });

  it("draw the local account's connections in a window that was sent no entry for a signed-in account", () => {
    // The local account's own window: the frame holds the local entry and this computer's providers alone.
    const root = computerSection([KEPT_HERE], undefined, LOCAL, { accounts: [localProvidersEntry([KEPT_HERE])] }).view();

    expect(rowOrder(root)).toEqual(["docker", "lima", KEPT_HERE.instance]);
  });

  it("draw this computer's own providers alone before the local account's entry has arrived", () => {
    const root = computerSection([], undefined, ALICE.user_id, { accounts: [accountProvidersEntry()] }).view();

    expect(rowOrder(root)).toEqual(["docker", "lima"]);
    expect(byId(root, "computer-add-connection")).toBeUndefined();
    expect(allText(root)).not.toContain("Connections on this computer only");
  });

  it("draw nothing before any providers frame has named a provider or the local account", () => {
    const section = computerSection([], undefined, ALICE.user_id, { accounts: [], device_providers: [] });

    expect(section.view()).toBeNull();
  });
});
