// A workspace's microphone where no gate outside the page decides it: Imbue
// Studio in a browser (specs/workspace-microphone-permission/spec.md, D18). A
// browser keys a frame's microphone to the top-level page, which is Studio's
// own, so a frame Studio delegated it to could use every Allow the user ever
// gave Studio. Each workspace's frame, the user's own and one shared with
// them alike, is therefore framed without the microphone until the user
// allows it for that workspace, and Studio asks when a page of the workspace
// asks for it (minds:request-microphone).
//
// Where the account keeps answers (the web, D19), Studio's prompt offers to
// remember one, and a remembered answer holds in every browser of the
// account. An unremembered Allow lasts for as long as this page stays open,
// and an unremembered Don't allow refuses once. In the desktop app the gate
// in its main process decides every request instead, so every frame is given
// the microphone.

import m from "mithril";
import type { ClientPermissionAnswer, NativeToast } from "../electron-bridge";
import type {
  ClientPermissionDecision,
  UiWorkspaceEntry,
} from "../generated/ui";
import type { ConnectorClientPermissions } from "../platform/connector/clientPermissions";
import { ClientPermissionPromptModel } from "./clientPermissions";
import { errorMessageFromBody } from "./errors";
import { isSharedEntry } from "./sharedWithMe";

const MICROPHONE = "microphone";

/** How long a read of the account's answers stands without another: a page's
 * asks are what read them, and a page may ask as often as it likes. */
const ACCOUNT_READ_FRESH_MS = 5000;

/** Where the account keeps its answers about workspaces' microphones. */
export interface WorkspaceMicrophoneStore {
  /** The decision stored for a workspace's microphone, as last read; null
   * when none is. */
  stored(workspaceId: string): ClientPermissionDecision | null;
  /** Read the stored decisions again, since another browser may have
   * answered, unless the account was asked a moment ago; answers whether the
   * account answered. */
  refresh(): Promise<boolean>;
  /** Store a decision for a workspace's microphone; rejects with the reason
   * it was not stored. */
  remember(
    workspaceId: string,
    decision: ClientPermissionAnswer["decision"],
  ): Promise<void>;
}

/** The id the account keeps a workspace's microphone decision under, which
 * the prompt and the frame name it by. A share's key is its owner's workspace
 * id, which the account may own too, so a shared workspace's decision is kept
 * apart, under the `shared-` alias of its key that its routes also accept. */
export function microphoneDecisionId(entry: UiWorkspaceEntry): string {
  return isSharedEntry(entry) ? `shared-${entry.share.share_key}` : entry.id;
}

/** The toast shown when the account's Don't allow turns a page's ask down:
 * the page's own notice cannot tell Studio's refusal from the browser's, so
 * Studio says where the answer is changed, and those words link there. A
 * shared workspace's answer is changed on its About page. */
export function describeMicrophoneRefusal(
  entry: UiWorkspaceEntry,
): NativeToast {
  const place = isSharedEntry(entry)
    ? "Settings > About"
    : "Permissions > Client permissions";
  return {
    title: `Microphone blocked for "${entry.name}"`,
    body: `Blocked for your account. Change it under ${place}.`,
    link: {
      kind: "client-permissions",
      workspaceId: microphoneDecisionId(entry),
      text: place,
    },
  };
}

/** The account's documents, as the microphone's store. */
export function accountMicrophoneStore(
  permissions: ConnectorClientPermissions,
): WorkspaceMicrophoneStore {
  return {
    stored: (workspaceId) => permissions.held(workspaceId)[MICROPHONE] ?? null,
    // A read that fails leaves the decisions as last read.
    refresh: async () =>
      (await permissions.read(ACCOUNT_READ_FRESH_MS)) === null,
    remember: async (workspaceId, decision) => {
      const result = await permissions.write(workspaceId, MICROPHONE, decision);
      if (!result.ok)
        throw new Error(
          result.status === 0
            ? "Imbue Cloud didn't answer."
            : errorMessageFromBody(result.body, `HTTP ${result.status}`),
        );
    },
  };
}

/** Where the frame is, as the microphone's decision reads it. */
export interface FrameMicrophoneContext {
  /** Whether a gate outside the page decides each request: the desktop app's. */
  hasClientPermissionGate: boolean;
}

/** A workspace as the prompt and the refusal name it. */
export interface MicrophoneWorkspace {
  /** The id its decision is kept under (`microphoneDecisionId`). */
  id: string;
  name: string;
}

export interface WorkspaceMicrophoneOptions {
  /** Where this page keeps the user's answers, or null where it keeps none. */
  store: () => WorkspaceMicrophoneStore | null;
  /** Tell the user that the workspace's stored answer turned its page down;
   * called for every ask it turns down, and a page may ask in a loop. */
  showRefusal: (workspace: MicrophoneWorkspace) => void;
  newPromptId?: () => string;
  redraw?: () => void;
}

interface PendingAsk {
  promptId: string;
  workspaceId: string;
  onAllowed: () => void;
}

export class WorkspaceMicrophone {
  /** The prompt this page draws for a workspace's ask. */
  readonly prompt: ClientPermissionPromptModel;
  private readonly sessionAllowedIds = new Set<string>();
  /** The workspaces whose ask waits on a read of the account. */
  private readonly readingIds = new Set<string>();
  private pending: PendingAsk | null = null;
  private isPrepared = false;
  private readonly store: () => WorkspaceMicrophoneStore | null;
  private readonly showRefusal: (workspace: MicrophoneWorkspace) => void;
  private readonly newPromptId: () => string;
  private readonly redraw: () => void;

  constructor(options: WorkspaceMicrophoneOptions) {
    this.store = options.store;
    this.showRefusal = options.showRefusal;
    this.newPromptId = options.newPromptId ?? (() => crypto.randomUUID());
    this.redraw = options.redraw ?? m.redraw;
    this.prompt = new ClientPermissionPromptModel({
      redraw: this.redraw,
      answer: (answer) => this.answered(answer),
      remember: (ask, decision) => {
        const store = this.store();
        if (store === null)
          return Promise.reject(new Error("Nothing here keeps your answers."));
        return store.remember(ask.workspaceId, decision);
      },
      keptIn: "account",
    });
  }

  /** Read the account's answers, once a page, so a frame is framed by them
   * from its first load; redraws once they are read. A read the account did
   * not answer is tried again at a later call. A page of Studio is for one
   * account. */
  prepare(): void {
    if (this.isPrepared) return;
    const store = this.store();
    if (store === null) return;
    this.isPrepared = true;
    void store.refresh().then((isAnswered) => {
      if (!isAnswered) this.isPrepared = false;
      this.redraw();
    });
  }

  /** Whether the workspace's frame is given the microphone: a stored Allow
   * or Don't allow decides, and with neither, an Allow this page was given. */
  isGiven(workspaceId: string, context: FrameMicrophoneContext): boolean {
    if (context.hasClientPermissionGate) return true;
    const stored = this.store()?.stored(workspaceId) ?? null;
    if (stored === "granted" || stored === "denied")
      return stored === "granted";
    return this.sessionAllowedIds.has(workspaceId);
  }

  /** A page of the workspace asked for the microphone, its frame not given
   * it. The account is read again first, for an answer another browser gave:
   * an Allow is taken at once, a Don't allow turns the page down with a word
   * of where to change it, and with neither kept, an Allow this page was
   * given is taken as it stands, else Studio asks. While a prompt is up, or
   * the account is read for one, a repeated ask raises none; `onAllowed` runs
   * once the workspace may have the microphone. */
  async ask(
    workspace: MicrophoneWorkspace,
    onAllowed: () => void,
  ): Promise<void> {
    if (this.pending !== null || this.readingIds.has(workspace.id)) return;
    const store = this.store();
    if (store !== null) {
      this.readingIds.add(workspace.id);
      await store.refresh();
      // Withdrawn while the account was read.
      if (!this.readingIds.delete(workspace.id)) return;
      if (this.pending !== null) return;
      const stored = store.stored(workspace.id);
      if (stored === "granted") {
        onAllowed();
        return;
      }
      if (stored === "denied") {
        this.showRefusal(workspace);
        return;
      }
    }
    if (this.sessionAllowedIds.has(workspace.id)) {
      onAllowed();
      return;
    }
    const promptId = this.newPromptId();
    this.pending = { promptId, workspaceId: workspace.id, onAllowed };
    this.prompt.show({
      promptId,
      workspaceId: workspace.id,
      permission: MICROPHONE,
      workspaceName: workspace.name,
      isRememberable: store !== null,
    });
  }

  /** The frame left the workspace: a question it asked is taken down unanswered. */
  withdraw(workspaceId: string): void {
    this.readingIds.delete(workspaceId);
    if (this.pending === null || this.pending.workspaceId !== workspaceId)
      return;
    this.pending = null;
    this.prompt.dismiss();
  }

  private answered(answer: ClientPermissionAnswer): void {
    const pending = this.pending;
    if (pending === null || pending.promptId !== answer.promptId) return;
    this.pending = null;
    if (answer.decision !== "granted") return;
    if (!answer.isRemembered) this.sessionAllowedIds.add(pending.workspaceId);
    pending.onAllowed();
  }
}
