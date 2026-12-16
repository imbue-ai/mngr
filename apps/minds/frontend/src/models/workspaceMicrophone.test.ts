import { describe, expect, it } from "vitest";
import type { ClientPermissionDecision } from "../generated/ui";
import { createConnectorClientPermissions } from "../platform/connector/clientPermissions";
import { FakeClientPermissionsConnector } from "../platform/connector/clientPermissions.testing";
import { sharedWorkspaceEntry, workspacesMessage } from "../testing";
import {
  WorkspaceMicrophone,
  accountMicrophoneStore,
  describeMicrophoneRefusal,
  microphoneDecisionId,
} from "./workspaceMicrophone";
import type { WorkspaceMicrophoneStore } from "./workspaceMicrophone";

const ALPHA = { id: "agent-5e5e", name: "Ana's notes" };
const BETA = { id: "agent-6f6f", name: "Beta" };
const NO_GATE = { hasClientPermissionGate: false };

/** A store the account keeps decisions in, as another browser of it left them. */
function fakeStore(stored: Record<string, ClientPermissionDecision> = {}) {
  const decisions = new Map(Object.entries(stored));
  const remembered: string[] = [];
  let refreshCount = 0;
  const store: WorkspaceMicrophoneStore = {
    stored: (workspaceId) => decisions.get(workspaceId) ?? null,
    refresh: () => {
      refreshCount += 1;
      return Promise.resolve(true);
    },
    remember: (workspaceId, decision) => {
      remembered.push(`${workspaceId} ${decision}`);
      decisions.set(workspaceId, decision);
      return Promise.resolve();
    },
  };
  return { store, decisions, remembered, refreshCount: () => refreshCount };
}

function makeMicrophone(store: WorkspaceMicrophoneStore | null) {
  let nextPromptId = 0;
  let redrawCount = 0;
  const allowed: string[] = [];
  const refused: string[] = [];
  const microphone = new WorkspaceMicrophone({
    store: () => store,
    showRefusal: (workspace) => refused.push(workspace.id),
    newPromptId: () => `prompt-${++nextPromptId}`,
    redraw: () => {
      redrawCount += 1;
    },
  });
  const ask = (workspace: { id: string; name: string } = ALPHA) =>
    microphone.ask(workspace, () => allowed.push(workspace.id));
  return { microphone, allowed, refused, ask, redrawCount: () => redrawCount };
}

describe("WorkspaceMicrophone.prepare", () => {
  it("reads the account's answers once a page, and redraws when they are read", async () => {
    const { store, refreshCount } = fakeStore();
    const { microphone, redrawCount } = makeMicrophone(store);
    microphone.prepare();
    microphone.prepare();
    await Promise.resolve();
    expect(refreshCount()).toBe(1);
    expect(redrawCount()).toBe(1);
  });

  it("reads again at the next prepare when the account did not answer", async () => {
    const { store, refreshCount } = fakeStore();
    let isAnswered = false;
    const flaky: WorkspaceMicrophoneStore = {
      ...store,
      refresh: async () => {
        await store.refresh();
        return isAnswered;
      },
    };
    const { microphone } = makeMicrophone(flaky);
    microphone.prepare();
    await Promise.resolve();
    await Promise.resolve();
    isAnswered = true;
    microphone.prepare();
    await Promise.resolve();
    await Promise.resolve();
    microphone.prepare();
    expect(refreshCount()).toBe(2);
  });

  it("waits for a store where none keeps answers yet", () => {
    let store: WorkspaceMicrophoneStore | null = null;
    const kept = fakeStore();
    const microphone = new WorkspaceMicrophone({
      store: () => store,
      showRefusal: () => undefined,
      redraw: () => undefined,
    });
    microphone.prepare();
    store = kept.store;
    microphone.prepare();
    expect(kept.refreshCount()).toBe(1);
  });
});

describe("WorkspaceMicrophone.isGiven", () => {
  it("gives every frame the microphone where the desktop app's gate decides each request", () => {
    const { microphone } = makeMicrophone(fakeStore().store);
    expect(
      microphone.isGiven(ALPHA.id, { hasClientPermissionGate: true }),
    ).toBe(true);
  });

  it("gives a workspace the microphone only once its decision is Allow", () => {
    const { store } = fakeStore({
      [ALPHA.id]: "granted",
      [BETA.id]: "denied",
      "agent-7a7a": "ask",
    });
    const { microphone } = makeMicrophone(store);
    expect(microphone.isGiven(ALPHA.id, NO_GATE)).toBe(true);
    expect(microphone.isGiven(BETA.id, NO_GATE)).toBe(false);
    expect(microphone.isGiven("agent-7a7a", NO_GATE)).toBe(false);
    expect(microphone.isGiven("agent-8b8b", NO_GATE)).toBe(false);
  });

  it("holds the microphone back from a workspace the account turned down, though this page allowed it", async () => {
    const { store, decisions } = fakeStore();
    const { microphone, ask } = makeMicrophone(store);
    await ask();
    microphone.prompt.setRemembered(false);
    await microphone.prompt.choose("granted");
    decisions.set(ALPHA.id, "denied");
    expect(microphone.isGiven(ALPHA.id, NO_GATE)).toBe(false);
  });
});

describe("microphoneDecisionId", () => {
  it("keeps a workspace's decision under its id, and a shared one's apart under its share's alias", () => {
    const owned = workspacesMessage().workspaces[0];
    const shared = sharedWorkspaceEntry({ share_key: owned.id });
    expect(microphoneDecisionId(owned)).toBe(owned.id);
    expect(microphoneDecisionId(shared)).toBe(`shared-${owned.id}`);
  });
});

describe("describeMicrophoneRefusal", () => {
  it("says the account blocked the workspace and links to where it is changed", () => {
    const owned = workspacesMessage().workspaces[0];
    expect(describeMicrophoneRefusal(owned)).toEqual({
      title: `Microphone blocked for "${owned.name}"`,
      body: "Blocked for your account. Change it under Permissions > Client permissions.",
      link: {
        kind: "client-permissions",
        workspaceId: owned.id,
        text: "Permissions > Client permissions",
      },
    });
  });

  it("sends a shared workspace's refusal to its About page", () => {
    const shared = sharedWorkspaceEntry({
      share_key: "agent-" + "9".repeat(32),
    });
    expect(describeMicrophoneRefusal(shared)).toEqual({
      title: 'Microphone blocked for "Beta"',
      body: "Blocked for your account. Change it under Settings > About.",
      link: {
        kind: "client-permissions",
        workspaceId: `shared-agent-${"9".repeat(32)}`,
        text: "Settings > About",
      },
    });
  });
});

describe("accountMicrophoneStore", () => {
  it("reads the microphone's decision from the account's document for the workspace, and writes it there", async () => {
    const connector = new FakeClientPermissionsConnector();
    connector.store(BETA.id, {
      settings_format: 1,
      client_permissions: { microphone: "denied" },
    });
    const store = accountMicrophoneStore(
      createConnectorClientPermissions(connector.fetcher),
    );
    expect(store.stored(BETA.id)).toBeNull();

    await store.refresh();
    expect(store.stored(BETA.id)).toBe("denied");
    expect(store.stored(ALPHA.id)).toBeNull();

    await store.remember(ALPHA.id, "granted");
    expect(store.stored(ALPHA.id)).toBe("granted");
    expect(connector.documents.get(ALPHA.id)?.metadata).toEqual({
      settings_format: 1,
      client_permissions: { microphone: "granted" },
    });
  });

  it("reads the account once for refreshes a few seconds apart, and again after", async () => {
    const connector = new FakeClientPermissionsConnector();
    let nowMs = 1_000_000;
    const store = accountMicrophoneStore(
      createConnectorClientPermissions(connector.fetcher, () => nowMs),
    );
    const readCount = () =>
      connector.lines().filter((line) => line.startsWith("GET ")).length;

    expect(await store.refresh()).toBe(true);
    nowMs += 4_000;
    expect(await store.refresh()).toBe(true);
    expect(readCount()).toBe(1);

    nowMs += 2_000;
    expect(await store.refresh()).toBe(true);
    expect(readCount()).toBe(2);
  });

  it("rejects a write the account refused with the reason it gave", async () => {
    const connector = new FakeClientPermissionsConnector();
    connector.store(ALPHA.id, { settings_format: 2, client_permissions: {} });
    const store = accountMicrophoneStore(
      createConnectorClientPermissions(connector.fetcher),
    );
    await expect(store.remember(ALPHA.id, "granted")).rejects.toThrow(
      "saved by a newer version of Imbue Studio",
    );
  });

  it("rejects a write that got no answer, saying Imbue Cloud did not answer", async () => {
    const store = accountMicrophoneStore(
      createConnectorClientPermissions(() =>
        Promise.reject(new TypeError("Failed to fetch")),
      ),
    );
    await expect(store.remember(ALPHA.id, "granted")).rejects.toThrow(
      "Imbue Cloud didn't answer.",
    );
  });
});

describe("WorkspaceMicrophone.ask", () => {
  it("asks in Studio's prompt naming the workspace, offering to remember, when nothing is decided", async () => {
    const { microphone, ask } = makeMicrophone(fakeStore().store);
    await ask();
    expect(microphone.prompt.current).toEqual({
      promptId: "prompt-1",
      workspaceId: ALPHA.id,
      permission: "microphone",
      workspaceName: "Ana's notes",
      isRememberable: true,
    });
    expect(microphone.prompt.isRemembered).toBe(true);
    expect(microphone.prompt.keptIn).toBe("account");
  });

  it("remembers an Allow for the account, and gives the workspace the microphone", async () => {
    const { store, remembered } = fakeStore();
    const { microphone, allowed, ask } = makeMicrophone(store);
    await ask();
    await microphone.prompt.choose("granted");
    expect(remembered).toEqual([`${ALPHA.id} granted`]);
    expect(allowed).toEqual([ALPHA.id]);
    expect(microphone.isGiven(ALPHA.id, NO_GATE)).toBe(true);
    expect(microphone.isGiven(BETA.id, NO_GATE)).toBe(false);
  });

  it("remembers a Don't allow for the account, and turns the next request down without asking", async () => {
    const { store, remembered } = fakeStore();
    const { microphone, allowed, refused, ask } = makeMicrophone(store);
    await ask();
    await microphone.prompt.choose("denied");
    expect(remembered).toEqual([`${ALPHA.id} denied`]);
    expect(allowed).toEqual([]);

    await ask();
    expect(refused).toEqual([ALPHA.id]);
    expect(microphone.prompt.isOpen).toBe(false);
  });

  it("turns down every ask of a workspace the account said Don't allow for, and asks nothing", async () => {
    const { store } = fakeStore({ [ALPHA.id]: "denied", [BETA.id]: "denied" });
    const { microphone, allowed, refused, ask } = makeMicrophone(store);
    await ask();
    await ask();
    await ask(BETA);
    expect(refused).toEqual([ALPHA.id, ALPHA.id, BETA.id]);
    expect(allowed).toEqual([]);
    expect(microphone.prompt.isOpen).toBe(false);
  });

  it("gives the microphone for this page's session on an unremembered Allow, storing nothing", async () => {
    const { store, remembered } = fakeStore();
    const { microphone, allowed, ask } = makeMicrophone(store);
    await ask();
    microphone.prompt.setRemembered(false);
    await microphone.prompt.choose("granted");
    expect(remembered).toEqual([]);
    expect(allowed).toEqual([ALPHA.id]);
    expect(microphone.isGiven(ALPHA.id, NO_GATE)).toBe(true);
  });

  it("takes this page's Allow at once when a page asks again, and raises no second question", async () => {
    const { store, remembered } = fakeStore();
    const { microphone, allowed, ask } = makeMicrophone(store);
    await ask();
    microphone.prompt.setRemembered(false);
    await microphone.prompt.choose("granted");

    await ask();
    expect(allowed).toEqual([ALPHA.id, ALPHA.id]);
    expect(microphone.prompt.isOpen).toBe(false);
    expect(remembered).toEqual([]);
  });

  it("turns a page down on the account's Don't allow though this page allowed it", async () => {
    const { store, decisions } = fakeStore();
    const { microphone, allowed, refused, ask } = makeMicrophone(store);
    await ask();
    microphone.prompt.setRemembered(false);
    await microphone.prompt.choose("granted");
    decisions.set(ALPHA.id, "denied");

    await ask();
    expect(allowed).toEqual([ALPHA.id]);
    expect(refused).toEqual([ALPHA.id]);
    expect(microphone.prompt.isOpen).toBe(false);
  });

  it("refuses once on an unremembered Don't allow, and asks again on the next request", async () => {
    const { microphone, allowed, ask } = makeMicrophone(fakeStore().store);
    await ask();
    microphone.prompt.setRemembered(false);
    await microphone.prompt.choose("denied");
    expect(allowed).toEqual([]);
    await ask();
    expect(microphone.prompt.current?.promptId).toBe("prompt-2");
  });

  it("reads the account again before asking, and takes an Allow another browser gave", async () => {
    const { store, decisions, refreshCount } = fakeStore();
    const { microphone, allowed, ask } = makeMicrophone(store);
    decisions.set(ALPHA.id, "granted");
    await ask();
    expect(refreshCount()).toBe(1);
    expect(allowed).toEqual([ALPHA.id]);
    expect(microphone.prompt.isOpen).toBe(false);
  });

  it("asks with nothing to remember where no store keeps answers", async () => {
    const { microphone, allowed, ask } = makeMicrophone(null);
    await ask();
    expect(microphone.prompt.current?.isRememberable).toBe(false);
    expect(microphone.prompt.isRemembered).toBe(false);
    await microphone.prompt.choose("granted");
    expect(allowed).toEqual([ALPHA.id]);
    expect(microphone.isGiven(ALPHA.id, NO_GATE)).toBe(true);
  });

  it("raises one prompt however often a workspace asks while it is up", async () => {
    const { microphone, allowed, ask } = makeMicrophone(fakeStore().store);
    await ask();
    await ask();
    await ask(BETA);
    expect(microphone.prompt.current?.promptId).toBe("prompt-1");
    await microphone.prompt.choose("granted");
    expect(allowed).toEqual([ALPHA.id]);
    expect(microphone.prompt.isOpen).toBe(false);
  });

  it("raises no question for a workspace the frame left while the account was read", async () => {
    let finishRead = (): void => undefined;
    const { store } = fakeStore();
    const slowStore: WorkspaceMicrophoneStore = {
      ...store,
      refresh: () =>
        new Promise<boolean>((resolve) => (finishRead = () => resolve(true))),
    };
    const { microphone, ask } = makeMicrophone(slowStore);
    const asked = ask();
    microphone.withdraw(ALPHA.id);
    finishRead();
    await asked;
    expect(microphone.prompt.isOpen).toBe(false);
  });

  it("withdraws the question when the frame leaves the workspace that asked, and takes no answer to it", async () => {
    const { store, remembered } = fakeStore();
    const { microphone, allowed, ask } = makeMicrophone(store);
    await ask();
    microphone.withdraw(BETA.id);
    expect(microphone.prompt.current?.promptId).toBe("prompt-1");
    microphone.withdraw(ALPHA.id);
    expect(microphone.prompt.isOpen).toBe(false);
    await microphone.prompt.choose("granted");
    expect(allowed).toEqual([]);
    expect(remembered).toEqual([]);
  });
});
