import { describe, expect, it, vi } from "vitest";
import type { ErrorAction } from "../../../models/errors";
import { InboxModel } from "../../../models/inbox";
import type { InboxDetail, MachineUnreadableDetail } from "../../../models/inbox";
import { inboxBackend, machineRoute, slackRequest, writesOf } from "../../../models/inbox.testing";
import type { SentRequest } from "../../../models/inbox.testing";
import type { AnyVnode } from "../../../testing";
import { allText, attrsOf, collectVnodes, jsonResponse, settle, withMindsNative } from "../../../testing";
import { ErrorNotice } from "../../components/ErrorDisplay";
import { PredefinedPermissionDetailView } from "./PredefinedPermissionDetail";
import { requestDetailView } from "./RequestDetail";

describe("requestDetailView", () => {
  it("dispatches each detail kind to its own dialog", () => {
    const model = new InboxModel();

    const unavailable = requestDetailView(model, {
      kind: "unavailable",
      message: "It has already been processed.",
    });
    expect(allText(unavailable)).toContain("This permission request is no longer available");
    expect(allText(unavailable)).toContain("It has already been processed.");

  });

  it("shows a request no handler owns as a bug, with the handler's reason behind See details and Close instead of Deny", () => {
    const onClose = vi.fn();
    const model = new InboxModel({ onClose });

    const unsupported = requestDetailView(model, { kind: "unsupported", message: "Unsupported request type" });

    const notice = collectVnodes(unsupported).find((vnode) => vnode.tag === ErrorNotice);
    if (notice === undefined) throw new Error("no error notice");
    // Opening it again fails the same way, so the sentence asks for no retry.
    expect(attrsOf(notice).error).toEqual({
      message: "Imbue Studio couldn't show this request. If this persists, report a bug.",
      details: "Unsupported request type",
    });
    const actions = attrsOf(notice).actions as ErrorAction[];
    expect(actions.map((action) => action.label)).toEqual(["Close"]);
    actions[0].onclick();
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("shows a scope the catalog does not carry as a bug, still offering Deny", () => {
    // The gateway refuses such a scope when it is filed, so reaching here is a
    // bug; Deny stays, since no action at all would strand the agent waiting.
    const model = new InboxModel();

    const unknown = requestDetailView(model, { kind: "unknown_scope", request_id: "evt-a", scope: "zzz-api" });

    const notice = collectVnodes(unknown).find((vnode) => vnode.tag === ErrorNotice);
    if (notice === undefined) throw new Error("no error notice");
    expect(attrsOf(notice).error).toEqual({
      message: "Imbue Studio couldn't show this request. If this persists, report a bug.",
      details: "Scope 'zzz-api' is not in the catalog.",
    });
    // The error's own action, in the danger color as every Deny is.
    const actions = attrsOf(notice).actions as ErrorAction[];
    expect(actions.map(({ label, id, isDestructive }) => ({ label, id, isDestructive }))).toEqual([
      { label: "Deny", id: "permissions-deny-btn", isDestructive: true },
    ]);
  });

  it("says a request for another computer is one, with the computers it names, and offers Deny alone", () => {
    const onClose = vi.fn();
    const model = new InboxModel({ onClose });

    const view = requestDetailView(model, {
      kind: "other_computer",
      rationale: "I need the notes on the office machine.",
      device_ids: ["host-office", "host-studio"],
      is_client_without_computer: false,
    });

    const text = allText(view);
    expect(text).toContain("This request is for another computer");
    expect(text).toContain(
      "It asks for something on another of your computers (host-office, host-studio). Approve it from Imbue Studio " +
        "on that computer, or deny it here.",
    );
    expect(text).toContain("I need the notes on the office machine.");
    const buttons = collectVnodes(view).filter((vnode) => typeof attrsOf(vnode).id === "string");
    expect(buttons.map((vnode) => attrsOf(vnode).id)).toContain("permissions-deny-btn");
    expect(buttons.map((vnode) => attrsOf(vnode).id)).not.toContain("permissions-approve-btn");
  });

  it("says a request for a computer's own feature is approved on the computer it is for, on a client with no computer, and offers Deny alone", () => {
    const onClose = vi.fn();
    const model = new InboxModel({ onClose });

    const view = requestDetailView(model, {
      kind: "other_computer",
      rationale: "I need the notes on the office machine.",
      device_ids: [],
      is_client_without_computer: true,
    });

    const text = allText(view);
    expect(text).toContain("This request is for one of your computers");
    expect(text).not.toContain("another computer");
    expect(text).toContain(
      "It asks for something on a computer of yours, which can't be granted from here. Approve it from Imbue " +
        "Studio on the computer it is for, or deny it here.",
    );
    const ids = collectVnodes(view).map((vnode) => attrsOf(vnode).id);
    expect(ids).toContain("permissions-deny-btn");
    expect(ids).not.toContain("permissions-approve-btn");
  });

  it("addresses a bug report about a request it can't show to the workspace the request came from", () => {
    const model = new InboxModel();
    model.cards = [
      {
        id: "evt-a",
        ws_name: "alpha",
        accent: "",
        workspace_agent_id: "agent-alpha",
        refusal_notice: null,
      },
    ];
    model.selectedId = "evt-a";

    const unshowable = [
      requestDetailView(model, { kind: "unsupported", message: "Unsupported request type" }),
      requestDetailView(model, { kind: "unknown_scope", request_id: "evt-a", scope: "zzz-api" }),
      requestDetailView(model, {
        kind: "machine_unreadable",
        error: { message: "Permissions can't be loaded right now.", details: "HTTP 502" },
        remedy: null,
        isReportable: true,
      }),
    ];

    expect(
      unshowable.map((view) => collectVnodes(view).find((vnode) => vnode.tag === ErrorNotice)?.attrs?.workspaceAgentId),
    ).toEqual(["agent-alpha", "agent-alpha", "agent-alpha"]);
  });
});

describe("requestDetailView for a request that could not be read", () => {
  it("says why in an error notice, and offers only to read it again", () => {
    const model = new InboxModel();
    const reloadDetail = vi.spyOn(model, "reloadDetail").mockResolvedValue();
    const error = { message: "Imbue Studio didn't respond. Try again in a moment.", details: "No response." };

    const view = requestDetailView(model, { kind: "request_unread", error });

    const notice = collectVnodes(view).find((vnode) => vnode.tag === ErrorNotice);
    if (notice === undefined) throw new Error("no error notice");
    expect(attrsOf(notice).id).toBe("permissions-request-unread");
    expect(attrsOf(notice).error).toEqual(error);
    expect(attrsOf(notice).isBugReportOffered).toBe(false);
    // Nothing is known of the request, so there is nothing to deny.
    const actions = attrsOf(notice).actions as ErrorAction[];
    expect(actions.map((action) => action.label)).toEqual(["Try again"]);
    actions[0].onclick();
    expect(reloadDetail).toHaveBeenCalledOnce();
  });
});

describe("requestDetailView for a request whose machine could not be read", () => {
  const UNREADABLE: MachineUnreadableDetail = {
    kind: "machine_unreadable",
    error: {
      message: "Imbue Studio couldn't get this workspace's permissions from its machine. Try again in a moment.",
      details: "HTTP 502",
    },
    remedy: null,
    isReportable: true,
  };

  function noticeOf(view: unknown): AnyVnode {
    const notice = collectVnodes(view).find((vnode) => vnode.tag === ErrorNotice);
    if (notice === undefined) throw new Error("no error notice");
    return notice;
  }

  function actionsOf(view: unknown): ErrorAction[] {
    return attrsOf(noticeOf(view)).actions as ErrorAction[];
  }

  function actionLabelled(view: unknown, label: string): ErrorAction {
    const action = actionsOf(view).find((entry) => entry.label === label);
    if (action === undefined) throw new Error(`no ${label} action`);
    return action;
  }

  it("says why in an error notice, and offers to read the machine again or to deny", () => {
    const view = requestDetailView(new InboxModel(), UNREADABLE);

    const notice = noticeOf(view);
    expect(attrsOf(notice).id).toBe("permissions-machine-unreadable");
    expect(attrsOf(notice).error).toEqual(UNREADABLE.error);
    expect(actionsOf(view).map(({ label, id, isDestructive }) => ({ label, id, isDestructive }))).toEqual([
      { label: "Try again", id: undefined, isDestructive: undefined },
      { label: "Deny", id: "permissions-deny-btn", isDestructive: true },
    ]);
  });

  it("offers a bug report only for a failure that may be one", () => {
    const reportable = requestDetailView(new InboxModel(), UNREADABLE);
    const usersOwn = requestDetailView(new InboxModel(), { ...UNREADABLE, isReportable: false });

    expect(attrsOf(noticeOf(reportable)).isBugReportOffered).toBe(true);
    expect(attrsOf(noticeOf(usersOwn)).isBugReportOffered).toBe(false);
  });

  it("puts the fix the failure names ahead of trying again", async () => {
    await withMindsNative({ retry: () => undefined }, async () => {
      const view = requestDetailView(new InboxModel(), { ...UNREADABLE, remedy: "RESTART_APP" });

      expect(actionsOf(view).map((action) => action.label)).toEqual(["Restart Imbue Studio", "Try again", "Deny"]);
    });
  });

  /** A Slack request opened while its machine's snapshot cannot be read.
   * `machine.isDown` says whether it still cannot. */
  async function openOnUnreadableMachine(onClose: () => void = () => undefined): Promise<{
    model: InboxModel;
    sent: SentRequest[];
    machine: { isDown: boolean };
    shown: () => InboxDetail;
  }> {
    const machine = { isDown: true };
    const { platform, sent } = inboxBackend({ requests: [slackRequest()] }, (request) =>
      machine.isDown && request.path === machineRoute("agent-alpha", "snapshot")
        ? jsonResponse({ code: "UPSTREAM_UNREACHABLE", error: "The machine did not answer.", detail: null }, 502)
        : null,
    );
    const model = new InboxModel({ platform, onClose });
    await model.loadList();
    await model.select("evt-a");
    await settle();
    const shown = (): InboxDetail => {
      if (model.detail === null) throw new Error("nothing is on screen");
      return model.detail;
    };
    return { model, sent, machine, shown };
  }

  it("draws the notice in place of the dialog while the machine cannot be read", async () => {
    const { model, shown } = await openOnUnreadableMachine();

    const notice = noticeOf(requestDetailView(model, shown()));

    expect(attrsOf(notice).id).toBe("permissions-machine-unreadable");
    expect((attrsOf(notice).error as { message: string }).message).toBe(UNREADABLE.error.message);
    expect(attrsOf(notice).workspaceAgentId).toBe("agent-alpha");
  });

  it("reads the request again from Try again, and draws its dialog once the machine answers", async () => {
    const { model, sent, machine, shown } = await openOnUnreadableMachine();
    const readsBefore = sent.length;

    // Still down: the notice stays, and stays pressable.
    actionLabelled(requestDetailView(model, shown()), "Try again").onclick();
    await settle();
    expect(sent.length).toBeGreaterThan(readsBefore);
    expect(shown().kind).toBe("machine_unreadable");

    machine.isDown = false;
    actionLabelled(requestDetailView(model, shown()), "Try again").onclick();
    await settle();

    const dialog = requestDetailView(model, shown()) as AnyVnode;
    expect(dialog.tag).toBe(PredefinedPermissionDetailView);
    expect(writesOf(sent)).toEqual([]);
  });

  it("denies the request from Deny, with the verdict alone, and closes", async () => {
    const onClose = vi.fn();
    const { model, sent, shown } = await openOnUnreadableMachine(onClose);

    actionLabelled(requestDetailView(model, shown()), "Deny").onclick();
    await settle();

    expect(writesOf(sent)).toEqual([
      {
        path: machineRoute("agent-alpha", "requests/evt-a/resolve"),
        method: "POST",
        body: { verdict: "DENIED", notice: expect.stringContaining("(resolution: denied, request_id: evt-a)") },
        isKeptAlive: true,
      },
    ]);
    expect(onClose).toHaveBeenCalledOnce();
  });
});
