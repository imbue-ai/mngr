// The one-time offer to turn on auto-update, raised over Home or a workspace.
//
// Asked once per install: after the first launch into a new app version, or
// the first time a workspace reads as behind, whichever comes first, and only
// while no answer is recorded. "Not now" is an answer -- the prompt does not
// come back -- and "Turn on auto-updates" turns the setting on as well, and
// saves the quiet hours picked in the prompt.
// Closing it without answering only puts it away for this window's session.

import m from "mithril";
import { electronBridge } from "../electron-bridge";
import type { AutoUpdatePromptDecision } from "../generated/ui";
import { askComputer } from "../platform/adapter";
import type { PlatformAdapter } from "../platform/adapter";
import { jsonOf } from "../platform/answers";
import { getPlatform } from "../platform/current";
import { putAccountSettings } from "./accountSettings";
import type { AccountSettingsWrite } from "./accountSettings";
import type { RunningWorkspaceIds } from "./heldSettings";
import type { SettingsOverview, SettingsRequestFailure } from "./settings";
import { SETTINGS_TOO_NEW_REASON, settingsRequestFailure } from "./settings";

export type { AutoUpdatePromptDecision };

/** Why the prompt is up: the first launch into a new app version, or a
 * workspace reading as behind. */
export type AutoUpdatePromptTrigger = "app-updated" | "out-of-date";

export interface AutoUpdatePromptInputs {
  /** The recorded answer; null when none has been given. */
  decision: AutoUpdatePromptDecision | null;
  isAutoUpdateEnabled: boolean;
  isFirstLaunchAfterAppUpdate: boolean;
  hasOutOfDateWorkspace: boolean;
}

/** Whether the prompt is due, and for which reason. Nothing is offered while
 * auto-update is on, wherever it was turned on; the Settings toggle records no
 * answer, though, so turning it back off can bring the offer back. */
export function autoUpdatePromptTriggerFor(
  inputs: AutoUpdatePromptInputs,
): AutoUpdatePromptTrigger | null {
  if (inputs.decision !== null || inputs.isAutoUpdateEnabled) return null;
  if (inputs.isFirstLaunchAfterAppUpdate) return "app-updated";
  if (inputs.hasOutOfDateWorkspace) return "out-of-date";
  return null;
}

const SAVE_ANSWER_FAILURE = "Couldn't save your answer";

/** What the prompt reads from the settings payload. */
interface PromptSettings {
  decision: AutoUpdatePromptDecision | null;
  startHour: number;
  endHour: number;
}

export class AutoUpdatePromptModel {
  isBusy = false;
  failure: SettingsRequestFailure | null = null;
  /** The quiet hours picked in the prompt, starting from the saved ones;
   * saved only by turning auto-update on. */
  startHour = 0;
  endHour = 0;

  /** Undefined until the settings payload has been read: an unread answer is
   * not "no answer", and asking before the read would ask a user who said no. */
  private decision: AutoUpdatePromptDecision | null | undefined = undefined;
  private isFirstLaunchAfterAppUpdate = false;
  /** The reason it was first raised for, kept while it is up so a sweep that
   * changes a workspace's reading does not pull it out from under the reader. */
  private shownTrigger: AutoUpdatePromptTrigger | null = null;
  private isPutAway = false;
  private loading: Promise<void> | null = null;
  /** The window's account, whose record holds the answer; remembered from
   * load() so a failed read's retry stays on it. */
  private accountId = "local";

  private readonly platform: PlatformAdapter;
  private readonly readIsFirstLaunchAfterAppUpdate: () => Promise<boolean>;
  private readonly redraw: () => void;
  private readonly runningWorkspaceIds: RunningWorkspaceIds;

  /** `runningWorkspaceIds` answers the workspaces an accepted offer's
   * settings are written into; a model built without it writes into none. */
  constructor(
    platform: PlatformAdapter = getPlatform(),
    readIsFirstLaunchAfterAppUpdate: () => Promise<boolean> = () =>
      electronBridge.isFirstLaunchAfterAppUpdate(),
    redraw: () => void = () => m.redraw(),
    runningWorkspaceIds: RunningWorkspaceIds = () => [],
  ) {
    this.platform = platform;
    this.readIsFirstLaunchAfterAppUpdate = readIsFirstLaunchAfterAppUpdate;
    this.redraw = redraw;
    this.runningWorkspaceIds = runningWorkspaceIds;
  }

  /** Read the recorded answer and whether this is a launch into a new app
   * version, once per window. A failed read leaves the prompt down: an offer
   * that may already have been declined is not worth making blind. The next
   * call (the window's next navigation) reads again, so a backend that was not
   * up yet costs the window its prompt only until then. */
  load(accountId?: string): Promise<void> {
    if (accountId !== undefined) this.accountId = accountId;
    this.loading ??= this.readInputs();
    return this.loading;
  }

  private async readInputs(): Promise<void> {
    const [settings, isFirstLaunch] = await Promise.all([
      this.readSettings(),
      this.readIsFirstLaunchAfterAppUpdate().catch((error: unknown) => {
        console.warn(
          "Could not read whether this launch follows an app update",
          error,
        );
        return false;
      }),
    ]);
    if (settings === undefined) {
      this.loading = null;
    } else {
      this.decision = settings.decision;
      this.startHour = settings.startHour;
      this.endHour = settings.endHour;
    }
    this.isFirstLaunchAfterAppUpdate = isFirstLaunch;
    this.redraw();
  }

  private async readSettings(): Promise<PromptSettings | undefined> {
    try {
      // The window's account's record: the answer is saved there, so the
      // read must resolve the same record or a saved answer would be re-asked.
      const result = await askComputer(this.platform, "hasComputer", (computer) =>
        computer.appSettings.get(this.accountId),
      );
      if (!result.ok) {
        console.warn(
          result.status === 0
            ? "Could not read the auto-update prompt's answer: no response"
            : `Could not read the auto-update prompt's answer: HTTP ${result.status}`,
        );
        return undefined;
      }
      const payload = jsonOf(result.body) as Pick<
        SettingsOverview,
        | "auto_update_prompt_decision"
        | "update_window_start_hour"
        | "update_window_end_hour"
      >;
      return {
        decision: payload.auto_update_prompt_decision ?? null,
        startHour: payload.update_window_start_hour,
        endHour: payload.update_window_end_hour,
      };
    } catch (error) {
      console.warn("Could not read the auto-update prompt's answer", error);
      return undefined;
    }
  }

  /** The reason to show the prompt now, or null to keep it down.
   * `isAutoUpdateEnabled` is null until the app has said: offering it before
   * then would ask a user who already turned it on. */
  triggerFor(
    isAutoUpdateEnabled: boolean | null,
    hasOutOfDateWorkspace: boolean,
  ): AutoUpdatePromptTrigger | null {
    if (this.decision === undefined || this.isPutAway || isAutoUpdateEnabled === null) return null;
    const due = autoUpdatePromptTriggerFor({
      decision: this.decision,
      isAutoUpdateEnabled,
      isFirstLaunchAfterAppUpdate: this.isFirstLaunchAfterAppUpdate,
      hasOutOfDateWorkspace,
    });
    if (due === null) {
      // Answered, or turned on elsewhere: nothing is pending any more.
      if (this.decision !== null || isAutoUpdateEnabled)
        this.shownTrigger = null;
      return this.shownTrigger;
    }
    this.shownTrigger ??= due;
    return this.shownTrigger;
  }

  /** Whether the offer has been answered, or null until the answer has been
   * read: a workspace's Updates tab pitches the offer only while it is not. */
  isAnswered(): boolean | null {
    return this.decision === undefined ? null : this.decision !== null;
  }

  /** Pick the quiet hours that turning auto-update on will save. */
  setWindow(startHour: number, endHour: number): void {
    this.startHour = startHour;
    this.endHour = endHour;
  }

  /** Record the answer through the window's account's settings PUT, with the
   * picked quiet hours (and auto-update turned on) when it was accepted.
   * A refused write keeps the prompt up with the reason. */
  async choose(decision: AutoUpdatePromptDecision, accountId: string): Promise<void> {
    this.isBusy = true;
    this.failure = null;
    this.redraw();
    const write: AccountSettingsWrite =
      decision === "accepted"
        ? {
            auto_update_prompt_decision: decision,
            auto_update_workspaces: true,
            update_window_start_hour: this.startHour,
            update_window_end_hour: this.endHour,
          }
        : { auto_update_prompt_decision: decision };
    const result = await putAccountSettings(this.platform, accountId, write, this.runningWorkspaceIds);
    if (result.ok) {
      this.decision = decision;
      this.shownTrigger = null;
    } else {
      this.failure = settingsRequestFailure(SAVE_ANSWER_FAILURE, result, {
        explainedReasons: ["EMPTY_WINDOW", SETTINGS_TOO_NEW_REASON],
      });
    }
    this.isBusy = false;
    this.redraw();
  }

  /** Put the prompt away for this session without answering it. */
  putAway(): void {
    this.isPutAway = true;
    this.shownTrigger = null;
  }
}
