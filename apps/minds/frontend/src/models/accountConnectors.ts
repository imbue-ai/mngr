// Whether a workspace's agents load the connectors of their own AI accounts (claude.ai connectors, ChatGPT apps)
// in place of connecting services through Imbue Studio. The setting lives only in the workspace, which the
// workspace client reads and writes.

import m from "mithril";
import type { UserFacingError } from "./errors";
import { errorFromSentenceResponse } from "./errors";
import type { PlatformAdapter } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import type { AccountConnectorsSetting } from "../platform/workspace/accountConnectors";

/**
 * Where the section stands: `loading` until the workspace has answered, `ready` with its setting, or `unavailable`
 * when it gave none (it is not running, or it is from before the setting).
 */
export type AccountConnectorsStatus = "loading" | "ready" | "unavailable";

export interface AccountConnectorsModelOptions {
  platform?: PlatformAdapter;
  redraw?: () => void;
}

const WRITE_FAILURE = "Couldn't save this workspace's connectors setting";

/** One workspace's setting as the Permissions tab's section draws it, and the write its switch sends. */
export class AccountConnectorsModel {
  readonly agentId: string;
  status: AccountConnectorsStatus = "loading";
  setting: AccountConnectorsSetting | null = null;
  /** Why the last flip did not take; cleared by the next one, and on leaving the section. */
  writeError: UserFacingError | null = null;
  isWriting = false;
  /** Whether a flip took since the section was opened. No chat is restarted for it, and one that is running goes
   * on with what it started with, so the section says so until it is left. */
  isRestartNeeded = false;
  /** How many writes the workspace has answered with the setting they left. */
  private writesAnswered = 0;
  private readsSent = 0;
  /** Which of the reads sent, counted from one, is the newest the workspace has answered. */
  private newestReadAnswered = 0;
  private readonly platform: PlatformAdapter;
  private readonly redrawImpl: () => void;

  constructor(agentId: string, dependencies: AccountConnectorsModelOptions = {}) {
    this.agentId = agentId;
    this.platform = dependencies.platform ?? getPlatform();
    this.redrawImpl = dependencies.redraw ?? m.redraw;
  }

  /** Whether the agents load their accounts' connectors; null until the workspace has said. */
  get isOn(): boolean | null {
    return this.setting === null ? null : this.setting.is_enabled;
  }

  /**
   * Read the setting. The chat changes it too, so the section reads it each time it is opened, and keeps showing
   * what it last read meanwhile.
   */
  async load(): Promise<void> {
    const writesAnsweredBefore = this.writesAnswered;
    this.readsSent += 1;
    const readNumber = this.readsSent;
    const result = await this.platform.workspace.accountConnectors.get(this.agentId);
    // A read sent after this one has answered already, with a setting newer than this read's.
    if (readNumber < this.newestReadAnswered) return;
    this.newestReadAnswered = readNumber;
    // A write that went out since answers the setting as it left it, which is newer than this read.
    if (this.isWriting || this.writesAnswered !== writesAnsweredBefore) return;
    this.setting = result.ok ? result.body : null;
    this.status = result.ok ? "ready" : "unavailable";
    this.redrawImpl();
  }

  /**
   * Flip the switch: shown at once, written at once, and put back with the reason if the write fails. A flip
   * while a write is still out is dropped.
   */
  async flip(isOn: boolean): Promise<void> {
    if (this.setting === null || this.isWriting) return;
    const settingBefore = this.setting;
    this.isWriting = true;
    this.setting = { ...settingBefore, is_enabled: isOn };
    this.writeError = null;
    const result = await this.platform.workspace.accountConnectors.put(this.agentId, isOn);
    this.isWriting = false;
    if (result.ok) {
      this.setting = result.body;
      this.status = "ready";
      this.writesAnswered += 1;
      this.isRestartNeeded = true;
    } else {
      this.setting = settingBefore;
      this.writeError = errorFromSentenceResponse(WRITE_FAILURE, result);
    }
    this.redrawImpl();
  }

  /** What the section said of the last flip stands only while the section stays open. */
  forgetLastFlip(): void {
    this.writeError = null;
    this.isRestartNeeded = false;
  }
}
