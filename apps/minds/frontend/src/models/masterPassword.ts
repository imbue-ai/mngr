// What the pages say and keep of an account's master password, which is
// optional (specs/master-password/spec.md): the sentences of section 5.8, a
// new password typed twice, the section of an account's card, and the
// question the backups of a workspace raise (section 5.11).
//
// Every operation goes through `platform.account.masterPassword`, which
// answers the same on every platform and never rejects.

import m from "mithril";
import type { PlatformAdapter } from "../platform/adapter";
import { askComputer } from "../platform/adapter";
import type {
  MasterPasswordRefusal,
  MasterPasswordRemovalBlocker,
  MasterPasswordResult,
  MasterPasswordStatus,
} from "../platform/account/masterPassword";
import { getPlatform } from "../platform/current";
import { outcomeOf } from "../platform/result";
import {
  WINDOW_LOGIN_LAPSED_SENTENCE,
  fallbackErrorSentence,
  responseDetails,
} from "./errors";
import type { UserFacingError } from "./errors";
import { isReconnectNeeded } from "./reconnect";

export const NO_MASTER_PASSWORD_SENTENCE =
  "Your account has no master password. The keys of your Imbue Cloud workspaces are kept with your account, " +
  "so they open on any device you sign in to. Set a master password to sync cloud connections between your " +
  "devices, and to restore the backups of a workspace on your own computer from another one.";

export const MASTER_PASSWORD_SET_SENTENCE =
  "Your account's synced keys are encrypted with your master password, which Imbue never sees. " +
  "You enter it once on each new device.";

export const REMOVAL_BLOCKED_SENTENCE =
  "The master password protects these, so it cannot be removed while they are in your account:";

export const LOCKED_SENTENCE =
  "Your account's synced keys are encrypted with your master password, which Imbue never sees. " +
  "Enter it to unlock them on this device.";

export const REMOVED_ELSEWHERE_SENTENCE =
  "This account had a master password on this device, and Imbue Studio now has none stored for it. " +
  "It was removed on another device, or reset. If that was not you, sign out of all devices from your " +
  "account page, then set a master password again here. None of this account's keys are synced until you choose.";
export const CONFIRM_REMOVAL_LABEL = "Continue without a master password";
export const SET_AGAIN_SENTENCE =
  "Or set a master password again, which keeps what this device still holds under the one before:";

export const PASSWORDS_DIFFER_SENTENCE =
  "The two passwords don't match. Type the same one in both fields.";

export const REMOVE_CONFIRMATION =
  "Remove your master password? The keys of your Imbue Cloud workspaces will be kept with your account again, " +
  "and your other devices will stop asking for it.";

/** What the create form, the first run and the Backup page say when backups
 * raise the question. */
export const BACKUPS_QUESTION_HEADING = "Set a master password?";
export const BACKUPS_QUESTION_SENTENCE =
  "Without a master password, this workspace's backups can only be restored from this computer. " +
  "With one, you can restore them from any computer you sign in to. " +
  "Imbue never sees your master password, and you enter it once on each new device.";
/** The first run's telling of the same question: what a master password is for in one line, and the rest of the
 * sentence above behind "Learn more", for a reader who wants it before answering. */
export const BACKUPS_QUESTION_SHORT_SENTENCE =
  "It lets you restore this workspace's backups from any computer.";
export const BACKUPS_QUESTION_LEARN_MORE_LABEL = "Learn more";
export const BACKUPS_QUESTION_DETAILS: readonly string[] = [
  "Without a master password, backups can only be restored from this computer.",
  "Imbue never sees your master password.",
  "You enter it once on each new device.",
];
export const SET_MASTER_PASSWORD_LABEL = "Set master password";
export const NOT_NOW_LABEL = "Not now";

/** What the Backup page says of backups whose credentials stay on this
 * computer, before its link to the account's card. */
export const RESTORABLE_HERE_ONLY_SENTENCE =
  "These backups can be restored from this computer only.";
export const RESTORABLE_ELSEWHERE_LINK_LABEL =
  "Set a master password to restore them from another one.";

/** What the Backup page says under its storage form of storage of the
 * user's own that an account with no master password may not choose, before
 * its link to the account's card. */
export const OWN_STORAGE_NEEDS_MASTER_PASSWORD_SENTENCE =
  "Storage of your own needs a master password, so that only you hold its keys.";
export const OWN_STORAGE_MASTER_PASSWORD_LINK_LABEL = "Set a master password.";
/** What the create form says of the same choice, under its select and when it refuses a create: it names where a
 * master password is set and links nowhere, since leaving the form would lose it. */
export const OWN_STORAGE_HELD_ON_CREATE_SENTENCE = `${OWN_STORAGE_NEEDS_MASTER_PASSWORD_SENTENCE} Set one under Settings > Account.`;

/** A new master password, typed twice. */
export interface NewPasswordDraft {
  password: string;
  confirmation: string;
}

export function emptyNewPasswordDraft(): NewPasswordDraft {
  return { password: "", confirmation: "" };
}

/** Why a draft is not sent, or "" for one that is: the two fields hold the
 * same password, compared exactly as typed. How long a password must be is
 * the platform's to refuse. */
export function newPasswordDraftProblem(draft: NewPasswordDraft): string {
  return draft.password === draft.confirmation ? "" : PASSWORDS_DIFFER_SENTENCE;
}

/** How a blocker is named in the list under the "Removal blocked" sentence:
 * what it is, and for a workspace, whether it was destroyed. */
export function removalBlockerLabel(
  blocker: MasterPasswordRemovalBlocker,
): string {
  switch (blocker.kind) {
    case "CONNECTION":
      return `${blocker.name} (cloud connection)`;
    case "WORKSPACE":
      return blocker.isDestroyed
        ? `${blocker.name} (destroyed workspace, whose backups are still kept)`
        : `${blocker.name} (workspace)`;
    case "DOCUMENT":
      return `${blocker.name} (synced document)`;
  }
}

/** The sentence a section shows when the account's status could not be read. */
export function masterPasswordReadError(
  refusal: MasterPasswordRefusal,
): UserFacingError {
  return {
    message: fallbackErrorSentence(
      "Couldn't load your master password settings",
    ),
    details:
      refusal.kind === "REQUEST_FAILED"
        ? `${refusal.message} ${responseDetails(refusal.outcome)}`.trim()
        : refusal.message,
  };
}

/** The "Master password" section of one account's card: where the account's
 * master password stands on this device, the forms that set, change, remove
 * and enter it, and the sentence of an operation that was refused. */
export class MasterPasswordSectionModel {
  readonly accountId: string;
  isLoaded = false;
  /** null once loaded: the status could not be read, and `readRefusal` says why. */
  status: MasterPasswordStatus | null = null;
  readRefusal: MasterPasswordRefusal | null = null;
  /** An operation is on its way, and the forms are held. */
  isBusy = false;
  /** The sentence of the last operation that was not carried out; "" when it was. */
  error = "";
  /** The new password of the set form and of the change form. */
  draft: NewPasswordDraft = emptyNewPasswordDraft();
  unlockPassword = "";
  isRemembered = false;

  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;
  /** The state of the last status that was read, which says which forms were drawn. */
  private lastReadState: MasterPasswordStatus["state"] | null = null;
  /** What the last refused removal named, which the status this device reads
   * from its own copies may not list yet. */
  private refusedRemovalBlockers: readonly MasterPasswordRemovalBlocker[] = [];

  constructor(
    accountId: string,
    platform: PlatformAdapter = getPlatform(),
    redraw: () => void = m.redraw,
  ) {
    this.accountId = accountId;
    this.platform = platform;
    this.redraw = redraw;
  }

  /** What stands in the way of removing the master password; empty when
   * nothing does, and for an account that has none. */
  get removalBlockers(): readonly MasterPasswordRemovalBlocker[] {
    if (this.status?.state !== "SET") return [];
    return this.status.removalBlockers.length > 0
      ? this.status.removalBlockers
      : this.refusedRemovalBlockers;
  }

  /** The card was opened: put away what an earlier visit typed or was told,
   * and read the status. What a refused removal named goes too, or Remove
   * would stay held after the user has dealt with it. */
  async open(): Promise<void> {
    this.forgetTypedPasswords();
    this.error = "";
    this.refusedRemovalBlockers = [];
    await this.read();
  }

  async read(): Promise<void> {
    const answered = await this.platform.account.masterPassword.read(
      this.accountId,
    );
    this.isLoaded = true;
    if (answered.ok) {
      // Another state draws other forms, which must not open holding a
      // password typed into the ones before them.
      if (answered.value.state !== this.lastReadState)
        this.forgetTypedPasswords();
      this.lastReadState = answered.value.state;
      this.status = answered.value;
      this.readRefusal = null;
    } else {
      this.status = null;
      this.readRefusal = answered.refusal;
    }
    this.redraw();
  }

  async set(): Promise<void> {
    await this.sendNewPassword((password) =>
      this.platform.account.masterPassword.set(this.accountId, password),
    );
  }

  async change(): Promise<void> {
    await this.sendNewPassword((password) =>
      this.platform.account.masterPassword.change(this.accountId, password),
    );
  }

  async remove(): Promise<void> {
    if (this.isBusy) return;
    const refusal = await this.run(() =>
      this.platform.account.masterPassword.remove(this.accountId),
    );
    this.refusedRemovalBlockers =
      refusal?.kind === "REMOVAL_BLOCKED" ? refusal.removalBlockers : [];
    this.redraw();
  }

  async confirmRemoval(): Promise<void> {
    if (this.isBusy) return;
    await this.run(() =>
      this.platform.account.masterPassword.confirmRemoval(this.accountId),
    );
    this.redraw();
  }

  async unlock(): Promise<void> {
    if (this.isBusy) return;
    const refusal = await this.run(() =>
      this.platform.account.masterPassword.unlock(
        this.accountId,
        this.unlockPassword,
        this.isRemembered,
      ),
    );
    if (refusal === null) this.unlockPassword = "";
    this.redraw();
  }

  private forgetTypedPasswords(): void {
    this.draft = emptyNewPasswordDraft();
    this.unlockPassword = "";
  }

  private async sendNewPassword(
    send: (password: string) => Promise<MasterPasswordResult<null>>,
  ): Promise<void> {
    if (this.isBusy) return;
    const problem = newPasswordDraftProblem(this.draft);
    if (problem !== "") {
      this.error = problem;
      this.redraw();
      return;
    }
    const password = this.draft.password;
    const refusal = await this.run(() => send(password));
    if (refusal === null) this.draft = emptyNewPasswordDraft();
    this.redraw();
  }

  /** Carry one operation out and read the status again, whichever way it
   * ended: a refusal can mean the account's state has moved since it was
   * read. Answers the refusal, or null for an operation that was done. */
  private async run(
    operation: () => Promise<MasterPasswordResult<null>>,
  ): Promise<MasterPasswordRefusal | null> {
    this.isBusy = true;
    this.error = "";
    this.redraw();
    const answered = await operation();
    const refusal = answered.ok ? null : answered.refusal;
    this.error = refusal?.message ?? "";
    await this.read();
    this.isBusy = false;
    return refusal;
  }
}

/** How the question backups raise was answered. */
export type BackupsQuestionAnswer = "SET" | "DECLINED";

/** The question the backups of a workspace raise: whether to set a master
 * password, asked when a workspace that is not on Imbue Cloud is to be backed
 * up under an account that has none. A create with backups asks it, and so
 * does the Backup page when backups are turned on later. Whatever asked it
 * is told the answer, and goes on with what it was about to do. */
export class BackupsQuestionModel {
  /** The account the question is asked of; "" while it is not being asked. */
  accountId = "";
  draft: NewPasswordDraft = emptyNewPasswordDraft();
  isBusy = false;
  error = "";

  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;
  private answered: ((answer: BackupsQuestionAnswer) => void) | null = null;
  /** Called with what a refused set found out: the account already has a
   * master password, so the question no longer stands. */
  private foundSet: (() => void) | null = null;

  constructor(
    platform: PlatformAdapter = getPlatform(),
    redraw: () => void = m.redraw,
  ) {
    this.platform = platform;
    this.redraw = redraw;
  }

  get isAsking(): boolean {
    return this.accountId !== "";
  }

  /** Ask the question of `accountId`. `answered` is called once, with the
   * answer, after it took effect; never for a question that is put away.
   * `foundSet` is called when the account turns out to have a master
   * password already. */
  ask(
    accountId: string,
    answered: (answer: BackupsQuestionAnswer) => void,
    foundSet: () => void,
  ): void {
    this.accountId = accountId;
    this.draft = emptyNewPasswordDraft();
    this.error = "";
    this.isBusy = false;
    this.answered = answered;
    this.foundSet = foundSet;
    this.redraw();
  }

  /** Put the question away unanswered: nothing is created or turned on. */
  cancel(): void {
    if (this.isBusy) return;
    this.close();
    this.redraw();
  }

  /** "Set master password": set the one typed, and go on. */
  async setPassword(): Promise<void> {
    if (!this.isAsking || this.isBusy) return;
    const problem = newPasswordDraftProblem(this.draft);
    if (problem !== "") {
      this.error = problem;
      this.redraw();
      return;
    }
    this.isBusy = true;
    this.error = "";
    this.redraw();
    const done = await this.platform.account.masterPassword.set(
      this.accountId,
      this.draft.password,
    );
    this.isBusy = false;
    if (done.ok) {
      this.finish("SET");
      return;
    }
    if (done.refusal.kind === "ALREADY_SET") this.foundSet?.();
    this.error = done.refusal.message;
    this.redraw();
  }

  /** "Not now": record the answer on this computer, and go on. */
  async decline(): Promise<void> {
    if (!this.isAsking || this.isBusy) return;
    this.isBusy = true;
    this.error = "";
    this.redraw();
    const recorded = await askComputer(
      this.platform,
      "hasComputer",
      (computer) =>
        computer.masterPasswordQuestion.declineLocalBackups(this.accountId),
    );
    this.isBusy = false;
    if (recorded.ok) {
      this.finish("DECLINED");
      return;
    }
    this.error = isReconnectNeeded(outcomeOf(recorded))
      ? WINDOW_LOGIN_LAPSED_SENTENCE
      : fallbackErrorSentence("Couldn't save your answer");
    this.redraw();
  }

  private finish(answer: BackupsQuestionAnswer): void {
    const answered = this.answered;
    this.close();
    this.redraw();
    answered?.(answer);
  }

  private close(): void {
    this.accountId = "";
    this.draft = emptyNewPasswordDraft();
    this.error = "";
    this.answered = null;
    this.foundSet = null;
  }
}

export const CONNECTION_PASSWORD_SET_HEADING = "Set a master password to add a connection";
export const CONNECTION_PASSWORD_SET_SENTENCE =
  "A connection's cloud keys sync to your other devices. Your master password encrypts them, so that nobody " +
  "else, Imbue included, can read them. To keep a connection on this computer alone instead, add it under " +
  "Studio › This computer.";
export const CONNECTION_PASSWORD_ENTER_HEADING = "Enter your master password";
export const CONNECTION_PASSWORD_ENTER_SENTENCE =
  "This account's connections are encrypted with your master password. Enter it to add or change one on this " +
  "computer.";

/** What an account has to do with its master password before it can own a connection on this computer. */
export type ConnectionPasswordNeed = "SET_MASTER_PASSWORD" | "ENTER_MASTER_PASSWORD";

/** The master password an account needs before it can own a cloud connection
 * here: set, for an account that has none, or entered, for one whose password
 * this computer was not given yet. An account that turns out to stand the
 * other way (asked to set one and has one, or asked to enter one and has none)
 * is asked for the other instead. Whatever asked goes on once it is done, and
 * putting the question away does nothing. */
export class ConnectionPasswordModel {
  /** The account that is asked; "" while nothing is being asked. */
  accountId = "";
  need: ConnectionPasswordNeed = "SET_MASTER_PASSWORD";
  draft: NewPasswordDraft = emptyNewPasswordDraft();
  /** The password typed to enter an existing one. */
  password = "";
  isBusy = false;
  error = "";

  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;
  private proceed: (() => void) | null = null;
  private foundOtherwise: (() => void) | null = null;

  constructor(platform: PlatformAdapter = getPlatform(), redraw: () => void = m.redraw) {
    this.platform = platform;
    this.redraw = redraw;
  }

  get isAsking(): boolean {
    return this.accountId !== "";
  }

  /** Ask `accountId` for what it needs. `proceed` is called once, after the
   * password was set or entered; never for a question that is put away.
   * `foundOtherwise` is called when the account turns out not to stand as
   * `need` says: it has a master password already, or no longer has one. */
  ask(accountId: string, need: ConnectionPasswordNeed, proceed: () => void, foundOtherwise: () => void): void {
    this.accountId = accountId;
    this.need = need;
    this.draft = emptyNewPasswordDraft();
    this.password = "";
    this.error = "";
    this.isBusy = false;
    this.proceed = proceed;
    this.foundOtherwise = foundOtherwise;
    this.redraw();
  }

  cancel(): void {
    if (this.isBusy) return;
    this.close();
    this.redraw();
  }

  async submit(): Promise<void> {
    if (!this.isAsking || this.isBusy) return;
    if (this.need === "SET_MASTER_PASSWORD") {
      const problem = newPasswordDraftProblem(this.draft);
      if (problem !== "") {
        this.error = problem;
        this.redraw();
        return;
      }
    }
    this.isBusy = true;
    this.error = "";
    this.redraw();
    const masterPassword = this.platform.account.masterPassword;
    const done =
      this.need === "SET_MASTER_PASSWORD"
        ? await masterPassword.set(this.accountId, this.draft.password)
        : // The key of an account entered here is kept on this computer either way.
          await masterPassword.unlock(this.accountId, this.password, false);
    this.isBusy = false;
    if (!done.ok) {
      this.error = done.refusal.message;
      if (this.need === "SET_MASTER_PASSWORD" && done.refusal.kind === "ALREADY_SET") {
        // No new password can be set for the account, and the one it has can be entered here.
        this.need = "ENTER_MASTER_PASSWORD";
        this.draft = emptyNewPasswordDraft();
        this.foundOtherwise?.();
      } else if (this.need === "ENTER_MASTER_PASSWORD" && done.refusal.kind === "NOT_SET") {
        // The account has no password to enter any more, and can be given one here.
        this.need = "SET_MASTER_PASSWORD";
        this.password = "";
        this.foundOtherwise?.();
      }
      this.redraw();
      return;
    }
    const proceed = this.proceed;
    this.close();
    this.redraw();
    proceed?.();
  }

  private close(): void {
    this.accountId = "";
    this.draft = emptyNewPasswordDraft();
    this.password = "";
    this.error = "";
    this.proceed = null;
    this.foundOtherwise = null;
  }
}
