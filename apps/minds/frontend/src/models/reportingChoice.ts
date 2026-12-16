// The signed-in account's choice on whether the client reports its errors,
// as a page holds it on a platform where that choice is the account's: what
// the page asks for once a failure of its own waits on the answer, and what
// Settings shows and changes
// (specs/web-desktop-consolidation/phase_5_web_error_reporting.md, sections
// 7.1 and 7.2). On a platform where the choice belongs to the app's own
// settings this holds nothing, and nothing is asked.

import m from "mithril";
import type { PlatformAdapter } from "../platform/adapter";
import type { AccountReportingChoice } from "../platform/account/reportingChoice";
import { getPlatform } from "../platform/current";
import { SETTINGS_TOO_NEW_REASON, settingsRequestFailure } from "./settings";
import type { SettingsRequestFailure } from "./settings";

const SAVE_ANSWER_FAILURE = "Couldn't save your answer";
const READ_ANSWER_FAILURE = "Couldn't load this setting";
/** The refusals of a write whose own sentence says what to do. */
const EXPLAINED_REASONS = [
  SETTINGS_TOO_NEW_REASON,
  "SETTINGS_UNREADABLE",
  "CONFLICT",
];

export class ReportingChoiceModel {
  /** The account's stored answer: null for an account that never gave one,
   * and undefined until the page has read it or the platform has the
   * account asked. */
  answer: boolean | null | undefined = undefined;
  isBusy = false;
  /** Why the last answer was not stored. */
  failure: SettingsRequestFailure | null = null;
  /** Why the stored answer could not be read, for a page that shows it. */
  readFailure: SettingsRequestFailure | null = null;

  private accountId = "";
  /** Whether the platform has the account asked: a failure of the page
   * waits on the answer. */
  private isAsked = false;
  private isListening = false;

  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;

  constructor(
    platform: PlatformAdapter = getPlatform(),
    redraw: () => void = () => m.redraw(),
  ) {
    this.platform = platform;
    this.redraw = redraw;
    const choice = this.choice;
    choice?.onAsked((accountId) => this.asked(choice, accountId));
  }

  private get choice(): AccountReportingChoice | null {
    return this.platform.capabilities.hasAccountReportingChoice
      ? this.platform.account.reportingChoice
      : null;
  }

  /** Whether the choice is the account's own on this platform. */
  get isOffered(): boolean {
    return this.choice !== null;
  }

  /** Whether the account is to be asked now: a failure of the page waits on
   * an answer it never gave. */
  get isQuestionDue(): boolean {
    return this.isAsked && this.answer === null;
  }

  /** The platform asks `accountId` for its answer, or nobody when null. */
  private asked(
    choice: AccountReportingChoice,
    accountId: string | null,
  ): void {
    if (accountId === null && !this.isAsked) return;
    this.isAsked = accountId !== null;
    if (accountId !== null) {
      this.accountId = accountId;
      // Only an account that never answered is asked.
      this.answer = null;
      this.listen(choice);
    }
    this.redraw();
  }

  /** Read the stored answer now, for a page that shows it: `accountId`'s,
   * or that of the account read before when none is named. */
  async read(accountId?: string): Promise<void> {
    const choice = this.choice;
    if (accountId !== undefined) this.accountId = accountId;
    if (choice === null || this.accountId === "") return;
    this.listen(choice);
    const read = await choice.read(this.accountId);
    if (read.ok) {
      this.answer = read.body;
      this.readFailure = null;
    } else {
      const failure = settingsRequestFailure(READ_ANSWER_FAILURE, read);
      this.readFailure = failure.isReconnectNeeded
        ? failure
        : { ...failure, retry: () => void this.read() };
    }
    this.redraw();
  }

  /** Another tab of the browser may answer while this one asks. */
  private listen(choice: AccountReportingChoice): void {
    if (this.isListening) return;
    this.isListening = true;
    choice.onLearnedElsewhere((accountId, answer) => {
      if (accountId !== this.accountId) return;
      this.answer = answer;
      this.redraw();
    });
  }

  /** Store the account's answer. One that was not stored leaves the answer
   * as it was, with the reason. */
  async choose(isAllowed: boolean): Promise<void> {
    const choice = this.choice;
    if (choice === null || this.accountId === "" || this.isBusy) return;
    this.isBusy = true;
    this.failure = null;
    this.redraw();
    const written = await choice.write(this.accountId, isAllowed);
    if (written.ok) {
      this.answer = written.body;
    } else {
      this.failure = settingsRequestFailure(SAVE_ANSWER_FAILURE, written, {
        explainedReasons: EXPLAINED_REASONS,
      });
    }
    this.isBusy = false;
    this.redraw();
  }
}
